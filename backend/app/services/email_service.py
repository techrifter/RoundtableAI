import logging
import httpx
from app.config import settings

logger = logging.getLogger("roundtable.email")

EMAILJS_API_URL = "https://api.emailjs.com/api/v1.0/email/send"
EMAIL_COOLDOWN_SECONDS = 3600  # 1 hour cooldown between exhaustion emails to prevent spamming


async def send_exhaustion_alert_email(details: str = "") -> bool:
    """Sends an automated email notification via EmailJS REST API when all Agora projects are exhausted."""
    service_id = getattr(settings, "emailjs_service_id", "").strip()
    template_id = getattr(settings, "emailjs_template_id", "").strip()
    public_key = getattr(settings, "emailjs_public_key", "").strip()
    private_key = getattr(settings, "emailjs_private_key", "").strip()
    to_email = getattr(settings, "emailjs_to_email", "").strip()

    if not (service_id and template_id and public_key):
        logger.warning("EmailJS is not fully configured in environment settings. Skipping exhaustion email alert.")
        return False

    from app.firestore_db import should_send_exhaustion_email
    if not await should_send_exhaustion_email(EMAIL_COOLDOWN_SECONDS):
        logger.info("Exhaustion email alert skipped due to active 1-hour cooldown window in Firestore.")
        return False

    log_details = details or "All managed Agora projects failed or are marked unavailable."

    payload = {
        "service_id": service_id,
        "template_id": template_id,
        "user_id": public_key,  # EmailJS REST API payload parameter for Public Key is "user_id"
        "template_params": {
            "to_name": "Sahil",
            "to_email": to_email,
            "details": log_details,
            "message": log_details,
            "subject": "[ALERT] Roundtable AI - All Managed Project Limits Exhausted",
        },
    }

    if private_key:
        payload["accessToken"] = private_key

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                EMAILJS_API_URL,
                headers={"Content-Type": "application/json"},
                json=payload,
            )
            if response.status_code == 200:
                logger.info("Successfully sent EmailJS exhaustion alert email to %s", to_email)
                return True
            else:
                logger.error("EmailJS API request failed with HTTP %d: %s", response.status_code, response.text)
                return False
    except Exception as exc:
        logger.exception("Failed to send EmailJS exhaustion alert email: %s", exc)
        return False
