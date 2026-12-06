import json
import logging
import time

from fastapi import APIRouter, Request
from sse_starlette.sse import EventSourceResponse

from app.api.jd import get_channel_session_meta, get_profile_for_channel
from app.config import settings
from app.agents.style import SPOKEN_TONE_RULES
from app.evaluation.report import has_report_started, start_report_generation
from app.orchestration.orchestrator import (
    InterviewStage,
    build_stage_system_prompt,
    get_stage_voice_config,
    resolve_focused_stage,
)
from app.services.http_client import get_http_client

router = APIRouter()
logger = logging.getLogger("roundtable.turns")

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"

# Current persona, polled by the Android client to show "who's asking".
_current_stage_by_channel: dict[str, str] = {}

# Channels that already got their intro line. Tracked explicitly rather than
# inferred from the message history — what Agora puts in that history isn't what
# we assumed, and inferring it caused a live regression.
_intro_given_by_channel: set[str] = set()

# Latest history as Agora last sent it; api/session.py's /end scores from this when
# the candidate hangs up before the interview reaches its scripted close.
_last_messages_by_channel: dict[str, list[dict]] = {}

# The candidate's answers, accumulated per channel, plus one wall-clock stamp each.
# Accumulating here keeps the orchestrator's view of the interview complete.
_answers_by_channel: dict[str, list[str]] = {}
_answer_times_by_channel: dict[str, list[float]] = {}

# The interviewer's question that came right before the last recorded answer.
# A new question always means a new answer, even if the candidate says the same
# thing again ("I don't know"). Only text for the same question gets merged.
_last_question_by_channel: dict[str, str] = {}

# Custom Groq API key per channel when user runs in USER_BYOK mode, with TTL expiration
_groq_key_by_channel: dict[str, tuple[str, float]] = {}
GROQ_KEY_TTL_SECONDS = 3600.0  # 1 hour maximum lifetime for in-memory session keys


def _prune_expired_groq_keys() -> None:
    now = time.time()
    expired = [ch for ch, (_, ts) in list(_groq_key_by_channel.items()) if now - ts > GROQ_KEY_TTL_SECONDS]
    for ch in expired:
        clear_channel_state(ch)


def set_channel_groq_key(channel: str, key: str) -> None:
    if key and key.strip():
        _prune_expired_groq_keys()
        _groq_key_by_channel[channel] = (key.strip(), time.time())


def get_channel_groq_key(channel: str) -> str | None:
    _prune_expired_groq_keys()
    entry = _groq_key_by_channel.get(channel)
    return entry[0] if entry else None


def clear_channel_state(channel: str) -> None:
    _current_stage_by_channel.pop(channel, None)
    _intro_given_by_channel.discard(channel)
    _last_messages_by_channel.pop(channel, None)
    _answers_by_channel.pop(channel, None)
    _answer_times_by_channel.pop(channel, None)
    _last_question_by_channel.pop(channel, None)
    _groq_key_by_channel.pop(channel, None)


def record_answer(channel: str, text: str, question: str = "") -> tuple[list[str], list[float]]:
    """Records one candidate answer, or updates the previous one if the
    transcript for the same question is still coming in."""
    answers = _answers_by_channel.setdefault(channel, [])
    times = _answer_times_by_channel.setdefault(channel, [])

    text = (text or "").strip()
    if text:
        same_question = _last_question_by_channel.get(channel) == question
        text_overlaps = bool(answers) and (text.startswith(answers[-1]) or answers[-1].startswith(text))
        if same_question and text_overlaps:
            answers[-1] = text
        else:
            answers.append(text)
            times.append(time.time())
        _last_question_by_channel[channel] = question
    return answers, times


def _question_before_latest_answer(messages: list[dict]) -> str:
    """The interviewer's message just before the candidate's latest message."""
    found_answer = False
    for m in reversed(messages):
        if m.get("role") == "user":
            found_answer = True
        elif m.get("role") == "assistant" and found_answer:
            return (m.get("content") or "").strip()
    return ""


def get_last_messages(channel: str) -> list[dict]:
    return _last_messages_by_channel.get(channel, [])


def get_current_stage(channel: str) -> str | None:
    return _current_stage_by_channel.get(channel)


FALLBACK_SYSTEM_PROMPT = (
    "You are a technical interviewer. This only applies if the interview profile "
    "hasn't been parsed yet; this only applies for direct/manual testing."
)

INTRO_SYSTEM_PROMPT = (
    "You are the interviewer, opening a live interview call with a candidate you have "
    "never spoken to before. A single curt line like 'hello, thanks for joining' is not "
    "enough, that reads as a bot, not a human running an interview. Say two short "
    "sentences: a plain hello and thanks for joining, then a brief, natural line "
    "setting expectations the way a real interviewer would, for example mentioning "
    "this is the technical round, or telling them to take their time and just talk "
    "through their thinking, or that it's a casual conversation, not an exam. Sound "
    "like someone actually talking, not reciting a script. Keep it professional and "
    "neutral, not warm or personal, since you do not know this person yet. Never say "
    "things like 'glad to have you here' or 'excited to have you', that is how a host "
    "greets a guest, not how an interviewer opens an interview. Never thank the "
    "candidate for having you or for the opportunity either, that is something the "
    "candidate would say, not you. Do not ask a question yet, that starts on your "
    "next turn. "
    f"{SPOKEN_TONE_RULES}"
)


@router.post("/chat/completions")
async def chat_completions(request: Request):
    """OpenAI-compatible endpoint Agora's Conversational AI Engine calls as the
    agent's custom LLM. Streams SSE chat.completion.chunk frames.

    The orchestrator picks the active persona deterministically from the assistant
    turn count — never by asking the LLM — and rewrites the system message. Stateless:
    Agora resends full history each call, so stage is recomputed from it.
    """
    body = await request.json()
    messages = body.get("messages", [])
    channel = request.query_params.get("channel")
    intro_only = bool(channel) and channel not in _intro_given_by_channel

    if channel:
        _last_messages_by_channel[channel] = messages

    meta = get_channel_session_meta(channel) if channel else None
    mode = meta.mode if meta else "full"
    target_skill = meta.target_skill if meta else None

    if intro_only:
        if mode == "focused" and target_skill:
            profile = get_profile_for_channel(channel) if channel else None
            stage = resolve_focused_stage(target_skill, profile) if profile else InterviewStage.TECHNICAL
            system_prompt = (
                f"You are the interviewer opening a focused practice drill on {target_skill} with the candidate. "
                "Say two short sentences: hello and thanks for joining, and set expectations that this is a quick "
                f"focused drill specifically on {target_skill} to practice core concepts with instant feedback. "
                "Encourage them to think out loud. Do not ask a question yet, that starts on your next turn. "
                f"{SPOKEN_TONE_RULES}"
            )
        else:
            stage, system_prompt = InterviewStage.TECHNICAL, INTRO_SYSTEM_PROMPT
    else:
        # A live session always has a profile bound by POST /session/start; None
        # here means the backend restarted mid-interview. Keep the conversation
        # going with a generic interviewer rather than dropping the call.
        profile = get_profile_for_channel(channel) if channel else None
        if profile is None:
            stage, system_prompt = "unparsed", FALLBACK_SYSTEM_PROMPT
        else:
            latest = next(
                (m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), ""
            )
            question = _question_before_latest_answer(messages)
            answers, answer_times = record_answer(channel, latest, question) if channel else ([], [])
            try:
                stage, system_prompt = build_stage_system_prompt(
                    profile, answers, answer_times, mode=mode, target_skill=target_skill
                )
            except Exception:
                stage, system_prompt = "unparsed", FALLBACK_SYSTEM_PROMPT

    if channel:
        _current_stage_by_channel[channel] = (
            stage.value if isinstance(stage, InterviewStage) else stage
        )

    if (
        channel
        and stage == InterviewStage.FINAL_EVAL
        and not intro_only
        and not has_report_started(channel)
    ):
        # Kicked off here (not awaited) so the goodbye line streams to TTS
        # immediately — evaluation runs in the background and is picked up by
        # the client polling GET /session/{channel}/report.
        start_report_generation(
            channel,
            profile,
            messages,
            mode=mode,
            target_skill=target_skill,
        )

    if messages and messages[0].get("role") == "system":
        messages = [{"role": "system", "content": system_prompt}, *messages[1:]]
    else:
        messages = [{"role": "system", "content": system_prompt}, *messages]

    # Reinforce active listening, answer evaluation, and spoken constraints at the end of prompt context
    if not intro_only and stage != InterviewStage.FINAL_EVAL:
        messages.append({
            "role": "system",
            "content": (
                "[SYSTEM DIRECTIVE FOR LIVE VOICE INTERVIEW:\n"
                "1. RESUME-GROUNDED: Actively anchor questions in the candidate's real resume experience and project claims.\n"
                "2. EVALUATE & COACH: Accept valid answers directly without nudging; probe trade-offs or scale. If incomplete, target the gap. If incorrect, ask a subtle Socratic question to guide self-correction. Never say 'You're wrong'.\n"
                "3. UNCERTAINTY: If candidate says 'I don't know' or 'Pass', acknowledge briefly without lecturing or teaching, and pivot to another question.\n"
                "4. NATURAL BREVITY: Target 12-25 words, max 30 words. Natural reaction/acknowledgment when appropriate + exactly ONE clear question. No markdown or code.]"
            )
        })

    turn_id = f"{time.time():.3f}"
    logger.info("[%s] STAGE: %s", turn_id, stage)
    user_text = next(
        (m.get("content") for m in reversed(messages) if m.get("role") == "user"), ""
    )
    logger.info("[%s] USER (ASR): %r", turn_id, user_text)

    QUESTION_MARK_LIMIT = 3

    async def event_stream():
        generated = []
        completed_normally = False
        qmark_count = 0
        try:
            if isinstance(stage, InterviewStage):
                # Only the very first chunk of a response may carry object:
                # chat.completion.custom_metadata (Agora ignores it on any later
                # chunk), so it's sent once here before any real content — used to
                # switch TTS voice per persona and, for the closing line, to stop
                # the candidate's speech from cutting off the goodbye mid-sentence.
                metadata = {"tts_params": {"params": {"voice_setting": get_stage_voice_config(stage)}}}
                if stage == InterviewStage.FINAL_EVAL:
                    metadata["interruptable"] = False
                yield {
                    "data": json.dumps(
                        {
                            "id": f"meta-{turn_id}",
                            "object": "chat.completion.custom_metadata",
                            "choices": [],
                            "metadata": metadata,
                        }
                    )
                }

            if stage == InterviewStage.FINAL_EVAL and not intro_only:
                # Directly streaming the deterministic closing message eliminates LLM generation delay
                # for this closing turn and prevents off-prompt conversational drift. Standard network,
                # SSE framing, TTS synthesis, and client audio playback latencies still apply normally.
                from app.orchestration.orchestrator import CLOSING_MESSAGE
                closing_text = CLOSING_MESSAGE
                generated.append(closing_text)
                completed_normally = True
                yield {
                    "data": json.dumps(
                        {
                            "id": turn_id,
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": closing_text}, "finish_reason": None}],
                        }
                    )
                }
                yield {
                    "data": json.dumps(
                        {
                            "id": turn_id,
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        }
                    )
                }
                yield {"data": "[DONE]"}
                if channel:
                    clear_channel_state(channel)
                return

            client = get_http_client()
            
            groq_key = ""
            if channel:
                groq_key = _groq_key_by_channel.get(channel, "")
            
            if not groq_key:
                from app.services.project_manager import get_default_groq_key
                groq_key = get_default_groq_key()
            
            if isinstance(groq_key, tuple):
                groq_key = groq_key[0] if groq_key else ""
                
            groq_key = str(groq_key or "").strip()
            
            if not groq_key:
                logger.error("[%s] GROQ_API_KEY is missing on backend and channel", turn_id)
                fallback = "Groq API Key is missing."
                generated.append(fallback)
                completed_normally = True
                yield {
                    "data": json.dumps(
                        {
                            "id": turn_id,
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": fallback}, "finish_reason": None}],
                        }
                    )
                }
                yield {
                    "data": json.dumps(
                        {
                            "id": turn_id,
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        }
                    )
                }
                yield {"data": "[DONE]"}
                return

            req_json = {
                "model": settings.groq_model,
                "messages": messages,
                "stream": True,
                # Sized for up to ~3 short questions' worth of content.
                "max_completion_tokens": 200,
            }
            if "gpt-oss" in settings.groq_model:
                req_json["reasoning_effort"] = "low"

            async with client.stream(
                "POST",
                GROQ_CHAT_URL,
                headers={"Authorization": f"Bearer {groq_key}"},
                json=req_json,
            ) as upstream:
                if upstream.status_code != 200:
                    # httpx doesn't raise on non-2xx by itself, and a Groq error body
                    # isn't SSE-shaped, so the "data: " line filter below would
                    # silently swallow it entirely — dead air with no exception and
                    # no log. A spoken fallback beats silence on a live call.
                    error_body = (await upstream.aread())[:500]
                    logger.error("[%s] GROQ ERROR %s: %r", turn_id, upstream.status_code, error_body)
                    fallback = "Sorry, could you say that again?"
                    generated.append(fallback)
                    completed_normally = True
                    yield {
                        "data": json.dumps(
                            {
                                "id": turn_id,
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {"role": "assistant", "content": fallback}, "finish_reason": None}],
                            }
                        )
                    }
                    yield {
                        "data": json.dumps(
                            {
                                "id": turn_id,
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            }
                        )
                    }
                    yield {"data": "[DONE]"}
                    return

                if intro_only:
                    # The model ignores "don't ask a question yet" most of the time,
                    # so buffer the whole greeting and strip any question in code.
                    buffered = []
                    async for line in upstream.aiter_lines():
                        if not line or not line.startswith("data: "):
                            continue
                        payload = line[len("data: "):]
                        if payload.strip() == "[DONE]":
                            break
                        chunk = json.loads(payload)
                        forwarded = _strip_reasoning(chunk)
                        if forwarded is None:
                            continue
                        content = forwarded.get("choices", [{}])[0].get("delta", {}).get("content")
                        if content:
                            buffered.append(content)

                    # Fallback only fires if the model's entire reply was a question
                    # with no preceding greeting, which is unlikely but possible.
                    cleaned = _strip_questions(_sanitize_for_tts("".join(buffered))) or "Hi, thanks for joining today."
                    generated.append(cleaned)
                    completed_normally = True
                    if channel:
                        _intro_given_by_channel.add(channel)
                    yield {
                        "data": json.dumps(
                            {
                                "id": turn_id,
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {"role": "assistant", "content": cleaned}, "finish_reason": None}],
                            }
                        )
                    }
                    yield {
                        "data": json.dumps(
                            {
                                "id": turn_id,
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            }
                        )
                    }
                    yield {"data": "[DONE]"}
                    return

                # The rest of the interview is streamed chunk-by-chunk, with a small budget of
                # question marks before the turn is cut off and the candidate gets to speak.
                async for line in upstream.aiter_lines():
                    if not line or not line.startswith("data: "):
                        continue
                    payload = line[len("data: "):]
                    if payload.strip() == "[DONE]":
                        completed_normally = True
                        yield {"data": "[DONE]"}
                        break

                    chunk = json.loads(payload)
                    forwarded = _strip_reasoning(chunk)
                    if forwarded is None:
                        continue

                    delta = forwarded.get("choices", [{}])[0].get("delta", {})
                    limit_hit = False
                    content = delta.get("content")
                    if content:
                        content = _sanitize_for_tts(content)
                        cutoff_idx = None
                        for i, ch in enumerate(content):
                            if ch == "?":
                                qmark_count += 1
                                if qmark_count >= QUESTION_MARK_LIMIT:
                                    cutoff_idx = i
                                    break
                        if cutoff_idx is not None:
                            content = content[: cutoff_idx + 1]
                            limit_hit = True
                        delta["content"] = content
                        generated.append(content)

                    yield {"data": json.dumps(forwarded)}

                    if limit_hit:
                        # Personas are told to ask one question per turn; the model
                        # sometimes reels off several. Cut the turn once it burns a
                        # small budget of question marks — two is a legitimate
                        # lead-in, five is not.
                        completed_normally = True
                        yield {
                            "data": json.dumps(
                                {
                                    "id": forwarded.get("id", turn_id),
                                    "object": "chat.completion.chunk",
                                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                                }
                            )
                        }
                        yield {"data": "[DONE]"}
                        break
        finally:
            full_text = "".join(generated)
            # If Agora barge-in interrupts the agent, it stops reading this stream
            # early and our generator is cancelled before completed_normally is set —
            # so a False value here means the spoken audio was cut short mid-response.
            status = "COMPLETED" if completed_normally else "CUT OFF BY AGORA (likely interrupted)"
            logger.info("[%s] LLM RESPONSE (%s): %r", turn_id, status, full_text)

    return EventSourceResponse(event_stream())


import re

_TTS_UNSAFE_CHARS = {
    "—": ", ",  # em dash
    "–": ", ",  # en dash
    "‘": "'",   # left single quote
    "’": "'",   # right single quote
    "“": '"',   # left double quote
    "”": '"',   # right double quote
    "…": "...",  # ellipsis
    "‑": "-",   # non-breaking hyphen
}


def _sanitize_for_tts(text: str) -> str:
    """LLM output commonly uses em dashes, curly quotes, and ellipsis characters
    that some TTS engines mishandle. Also strip markdown headers, bolding, code
    blocks, and asterisks so the agent speaks concise plain sentences.
    """
    # Remove fenced code blocks ```...```
    text = re.sub(r"```[\s\S]*?```", "", text)
    # Remove inline code backticks `...`
    text = re.sub(r"`([^`]+)`", r"\1", text)
    # Remove markdown headers #, ##, ###
    text = re.sub(r"#{1,6}\s*", "", text)
    # Remove markdown bold/italic **, *
    text = re.sub(r"\*{1,2}([^\*]+)\*{1,2}", r"\1", text)
    # Remove any stray asterisks
    text = text.replace("*", "")

    for unsafe, replacement in _TTS_UNSAFE_CHARS.items():
        text = text.replace(unsafe, replacement)
    return text


def _strip_questions(text: str) -> str:
    """Drops any question and everything after it — used only for the interview's
    opening line, which must be a plain greeting no matter what the model generates.
    Walks back to the previous sentence-ending punctuation before the first "?" so
    the result doesn't end on a dangling lead-in fragment.
    """
    qmark_idx = text.find("?")
    if qmark_idx == -1:
        return text.strip()
    boundary = max(text.rfind(".", 0, qmark_idx), text.rfind("!", 0, qmark_idx))
    return text[: boundary + 1].strip() if boundary != -1 else ""


def _strip_reasoning(chunk: dict) -> dict | None:
    """Reasoning-capable Groq models (e.g. gpt-oss) emit extra 'reasoning'/'channel'
    fields on delta before the real answer. Agora's custom-LLM contract expects plain
    OpenAI chat.completion.chunk shape, so drop reasoning-only chunks and strip the
    non-standard keys from the rest before forwarding.
    """
    choices = chunk.get("choices") or []
    if not choices:
        return chunk

    delta = choices[0].get("delta", {})
    has_content = "content" in delta or "role" in delta
    has_finish = choices[0].get("finish_reason") is not None
    if not has_content and not has_finish:
        return None

    delta.pop("reasoning", None)
    delta.pop("channel", None)
    return chunk
