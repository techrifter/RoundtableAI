import asyncio
import secrets

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.agents.system_design import build_system_design_persona_prompt
from app.agents.technical import build_technical_persona_prompt
from app.api.jd import (
    bind_profile_to_channel,
    get_channel_session_meta,
    get_profile_for_channel,
    get_stored_profile_async,
)
from app.api.llm import clear_channel_state, get_current_stage, get_last_messages, set_channel_groq_key
from app.auth import verify_token
from app.config import settings
from app.evaluation.report import (
    get_report_status,
    get_report_status_async,
    has_report_started,
    mark_not_applicable,
    start_report_generation,
)
from app.firestore_db import (
    reserve_monthly_quota,
    reserve_byok_session,
    get_global_quota_status,
    get_agora_credentials,
    mark_session_start_failed,
    require_session_owner,
    update_session_agent_id,
    update_session_stage_in_firestore,
)
from app.orchestration.orchestrator import InterviewStage, resolve_focused_stage
from app.services.agora_agent import AGENT_UID, forget_agent_id, get_agent_id, remember_agent_id, start_agent, stop_agent
from app.services.agora_token import build_agent_rtc_rtm_token, build_rtc_token, build_rtm_token

router = APIRouter(prefix="/session")
start_router = APIRouter()

CANDIDATE_UID = 1001


class StartSessionRequest(BaseModel):
    profile_id: str
    mode: str = "full"  # "full" | "focused"
    target_skill: str | None = None
    access_mode: str = "ROUND_TABLE_MANAGED"

class StartSessionResponse(BaseModel):
    app_id: str
    channel_name: str
    candidate_uid: int
    candidate_token: str
    rtm_token: str
    agent_id: str


@router.get("/quota/status")
async def get_quota_status(uid: str = Depends(verify_token)):
    """Returns the global monthly quota and limits."""
    return await get_global_quota_status(uid)

from app.services.project_manager import PROJECTS, get_project_by_id
from app.firestore_db import get_project_health_status, mark_project_unavailable, update_session_agora_project
import httpx

@start_router.post(settings.agora_agent_start_path, response_model=StartSessionResponse)
async def start_session(request: StartSessionRequest, uid: str = Depends(verify_token)):
    """Create a channel, generate tokens for the candidate and the agent, and start
    the Agora Conversational AI agent wired to our custom-LLM endpoint.
    Supports two modes:
    - 'full': 30-40 min multi-stage simulation with all 3 personas.
    - 'focused': 5-15 min targeted practice drill on a single chosen skill.
    """
    profile = await get_stored_profile_async(request.profile_id, uid)
    if profile is None:
        raise HTTPException(status_code=404, detail="Unknown profile_id — call POST /jd/upload first.")

    channel_name = f"roundtable-{secrets.token_hex(16)}"
    
    app_id = ""
    app_certificate = ""
    customer_id = ""
    customer_secret = ""

    if request.access_mode == "USER_BYOK":
        creds = await get_agora_credentials(uid)
        if not creds:
            raise HTTPException(status_code=400, detail="BYOK credentials not configured.")
        app_id = creds.get("app_id", "").strip()
        app_certificate = creds.get("app_certificate", "").strip()
        customer_id = creds.get("customer_id", "").strip()
        customer_secret = creds.get("customer_secret", "").strip()
        
        if not (app_id and app_certificate and customer_id and customer_secret):
            raise HTTPException(status_code=400, detail="Agora keys missing in BYOK Settings.")

        if creds.get("groq_api_key"):
            set_channel_groq_key(channel_name, creds["groq_api_key"])
        await reserve_byok_session(
            uid,
            channel_name,
            request.profile_id,
            mode=request.mode,
            target_skill=request.target_skill,
        )
        
        candidate_token = build_rtc_token(app_id, app_certificate, channel_name, CANDIDATE_UID)
        agent_token = build_agent_rtc_rtm_token(app_id, app_certificate, channel_name, AGENT_UID, str(AGENT_UID))
        rtm_token = build_rtm_token(app_id, app_certificate, str(CANDIDATE_UID))

        bind_profile_to_channel(
            channel_name, profile, mode=request.mode, target_skill=request.target_skill,
        )

        if request.mode == "focused":
            stage = resolve_focused_stage(request.target_skill, profile)
            if stage == InterviewStage.SYSTEM_DESIGN:
                system_prompt = build_system_design_persona_prompt(profile, focus_topic=request.target_skill)
            else:
                system_prompt = build_technical_persona_prompt(profile, focus_topic=request.target_skill)
        else:
            system_prompt = build_technical_persona_prompt(profile)

        try:
            agent_response = await start_agent(
                app_id=app_id,
                customer_id=customer_id,
                customer_secret=customer_secret,
                channel_name=channel_name,
                agent_token=agent_token,
                candidate_uid=CANDIDATE_UID,
                system_prompt=system_prompt,
            )
        except Exception as exc:
            await mark_session_start_failed(channel_name)
            raise HTTPException(status_code=502, detail="Failed to start session. Please try again.") from exc
        
        agent_id = agent_response.get("agent_id", "")
        remember_agent_id(channel_name, agent_id)
        await update_session_agent_id(channel_name, agent_id)
        return StartSessionResponse(
            app_id=app_id, channel_name=channel_name, candidate_uid=CANDIDATE_UID,
            candidate_token=candidate_token, rtm_token=rtm_token, agent_id=agent_id,
        )

    else:
        # Managed mode with Multi-Project Failover
        await reserve_monthly_quota(
            uid,
            channel_name,
            request.profile_id,
            mode=request.mode,
            target_skill=request.target_skill,
        )
        
        health_status = await get_project_health_status()
        
        bind_profile_to_channel(
            channel_name, profile, mode=request.mode, target_skill=request.target_skill,
        )
        if request.mode == "focused":
            stage = resolve_focused_stage(request.target_skill, profile)
            if stage == InterviewStage.SYSTEM_DESIGN:
                system_prompt = build_system_design_persona_prompt(profile, focus_topic=request.target_skill)
            else:
                system_prompt = build_technical_persona_prompt(profile, focus_topic=request.target_skill)
        else:
            system_prompt = build_technical_persona_prompt(profile)
            
        success = False
        agent_id = ""
        candidate_token = ""
        rtm_token = ""
        failed_reasons: list[str] = []
        
        import time
        for project in PROJECTS:
            p_health = health_status.get(project.id, {})
            if p_health.get("status") == "unavailable":
                reason = p_health.get("reason", "Marked unavailable in health ledger")
                failed_reasons.append(f"[{project.id}] {reason}")
                continue

            app_id = project.agora_app_id
            app_certificate = project.agora_app_certificate
            customer_id = project.agora_customer_id
            customer_secret = project.agora_customer_secret
            
            if project.groq_api_key:
                set_channel_groq_key(channel_name, project.groq_api_key)
            
            candidate_token = build_rtc_token(app_id, app_certificate, channel_name, CANDIDATE_UID)
            agent_token = build_agent_rtc_rtm_token(app_id, app_certificate, channel_name, AGENT_UID, str(AGENT_UID))
            rtm_token = build_rtm_token(app_id, app_certificate, str(CANDIDATE_UID))

            try:
                agent_response = await start_agent(
                    app_id=app_id,
                    customer_id=customer_id,
                    customer_secret=customer_secret,
                    channel_name=channel_name,
                    agent_token=agent_token,
                    candidate_uid=CANDIDATE_UID,
                    system_prompt=system_prompt,
                )
                agent_id = agent_response.get("agent_id", "")
                project_id_used = project.id
                success = True
                break
            except Exception as exc:
                # Any exception starting the agent (502, 401 Unauthorized, httpx.HTTPStatusError, etc.)
                # marks the project unavailable permanently.
                error_detail = str(exc)
                try:
                    import httpx
                    if exc.__class__ is httpx.HTTPStatusError:
                        error_detail = f"HTTP {exc.response.status_code}: {exc.response.text}"
                except Exception:
                    pass
                
                fail_msg = f"Agent start failed: {error_detail}"
                failed_reasons.append(f"[{project.id}] {fail_msg}")
                await mark_project_unavailable(project.id, fail_msg)
                continue # Try next project

        if not success:
            await mark_session_start_failed(channel_name)
            from app.services.email_service import send_exhaustion_alert_email
            details_str = "\n".join(failed_reasons) if failed_reasons else "All projects unavailable."
            asyncio.create_task(send_exhaustion_alert_email(details_str))
            raise HTTPException(status_code=503, detail="Our interview capacity is currently exhausted, please switch to BYOK or try again later.")

        remember_agent_id(channel_name, agent_id)
        await update_session_agent_id(channel_name, agent_id)
        await update_session_agora_project(channel_name, project_id_used)

        return StartSessionResponse(
            app_id=app_id,
            channel_name=channel_name,
            candidate_uid=CANDIDATE_UID,
            candidate_token=candidate_token,
            rtm_token=rtm_token,
            agent_id=agent_id,
        )


@router.get("/{channel_name}/stage")
async def get_session_stage(channel_name: str, uid: str = Depends(verify_token)):
    """Polled by the client during a live call to show which persona is
    currently interviewing — the one piece of orchestrator state that's
    actually useful for the candidate to see, not an engineering detail."""
    await require_session_owner(channel_name, uid)
    stage = get_current_stage(channel_name)
    if stage:
        asyncio.create_task(update_session_stage_in_firestore(channel_name, stage))
    return {"stage": stage}


@router.get("/{channel_name}/report")
async def get_session_report(channel_name: str, uid: str = Depends(verify_token)):
    """Polled by the client after the interview ends."""
    await require_session_owner(channel_name, uid)
    return await get_report_status_async(channel_name)


@router.post("/{channel_name}/end")
async def end_session(channel_name: str, uid: str = Depends(verify_token)):
    """Called when the candidate taps End, at any stage.
    Ending early still produces a report, scored on whatever was covered.
    """
    await require_session_owner(channel_name, uid)
    if has_report_started(channel_name):
        return get_report_status(channel_name)

    messages = get_last_messages(channel_name)
    has_any_answer = any((m.get("role") == "user" and (m.get("content") or "").strip()) for m in messages)
    if not has_any_answer:
        mark_not_applicable(channel_name)
        return get_report_status(channel_name)

    profile = get_profile_for_channel(channel_name)
    if profile is None:
        mark_not_applicable(channel_name)
        return get_report_status(channel_name)

    meta = get_channel_session_meta(channel_name)
    mode = meta.mode if meta else "full"
    target_skill = meta.target_skill if meta else None

    start_report_generation(
        channel_name,
        profile,
        messages,
        mode=mode,
        target_skill=target_skill,
    )
    clear_channel_state(channel_name)
    return get_report_status(channel_name)


@router.post("/{channel_name}/cancel")
async def cancel_session(channel_name: str, uid: str = Depends(verify_token)):
    """Called when client initialization or channel joining fails before an interview occurs.
    Refunds the reserved quota, stops the started Agora agent if running, and cleans up all state.
    """
    await require_session_owner(channel_name, uid)
    agent_id = get_agent_id(channel_name)
    if agent_id:
        creds = await get_agora_credentials(uid)
        app_id = (creds.get("app_id") if creds else None) or ""
        customer_id = (creds.get("customer_id") if creds else None) or ""
        customer_secret = (creds.get("customer_secret") if creds else None) or ""
        
        from app.firestore_db import get_db
        db = get_db()
        if db:
            doc = await asyncio.to_thread(lambda: db.collection("sessions").document(channel_name).get())
            if doc.exists:
                data = doc.to_dict() or {}
                if data.get("quota_type") == "MANAGED":
                    agora_project_id = data.get("agora_project_id")
                    if agora_project_id:
                        p = get_project_by_id(agora_project_id)
                        if p:
                            app_id = p.agora_app_id
                            customer_id = p.agora_customer_id
                            customer_secret = p.agora_customer_secret
                    if not app_id:
                        from app.services.project_manager import PROJECTS
                        if PROJECTS:
                            app_id = PROJECTS[0].agora_app_id
                            customer_id = PROJECTS[0].agora_customer_id
                            customer_secret = PROJECTS[0].agora_customer_secret

        try:
            await stop_agent(app_id, customer_id, customer_secret, agent_id)
        except Exception:
            pass
        forget_agent_id(channel_name)

    await mark_session_start_failed(channel_name)
    clear_channel_state(channel_name)
    return {"status": "cancelled"}
