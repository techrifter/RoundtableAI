import json
import logging
from pydantic import BaseModel

from app.config import settings

logger = logging.getLogger("roundtable.project_manager")

class AgoraProjectConfig(BaseModel):
    id: str
    agora_app_id: str
    agora_app_certificate: str
    agora_customer_id: str
    agora_customer_secret: str
    groq_api_key: str = ""

def load_projects() -> list[AgoraProjectConfig]:
    projects = []
    
    # Check for Render Secret File path via AGORA_PROJECTS_JSON, defaulting to standard Render mount
    projects_file_path = getattr(settings, "agora_projects_json", "") or "/etc/secrets/roundtable-keys.json"
    
    try:
        import os
        if os.path.exists(projects_file_path):
            with open(projects_file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                for p in data:
                    projects.append(AgoraProjectConfig(**p))
            logger.info("Loaded multi-project configuration from %s", projects_file_path)
        else:
            logger.warning("AGORA_PROJECTS_JSON file not found at %s", projects_file_path)
    except Exception as e:
        logger.error("Failed to parse projects file at %s: %s", projects_file_path, e)
        
    # Fallback to single legacy project config if still empty
    if not projects and getattr(settings, "agora_app_id", "") and getattr(settings, "agora_customer_id", ""):
        projects.append(AgoraProjectConfig(
            id="default",
            agora_app_id=settings.agora_app_id,
            agora_app_certificate=settings.agora_app_certificate,
            agora_customer_id=settings.agora_customer_id,
            agora_customer_secret=settings.agora_customer_secret,
            groq_api_key=getattr(settings, "groq_api_key", "")
        ))
        logger.info("Loaded single-project configuration from legacy environment variables")
            
    return projects

PROJECTS = load_projects()

def get_project_by_id(project_id: str) -> AgoraProjectConfig | None:
    for p in PROJECTS:
        if p.id == project_id:
            return p
    return None

def get_default_groq_key() -> str:
    """Returns the first available Groq API key from the configured projects."""
    for p in PROJECTS:
        if p.groq_api_key and p.groq_api_key.strip():
            return p.groq_api_key.strip()
    key = getattr(settings, "groq_api_key", "")
    if key.__class__.__name__ == 'tuple':
        key = key[0] if key else ""
    return str(key or "").strip()
