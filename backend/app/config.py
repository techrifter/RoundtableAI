from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    groq_model: str

    # Public HTTPS origin of this backend. Agora calls back to it for the custom
    # LLM, so it must be reachable from the internet.
    public_base_url: str

    # Optional local service-account key. Production deployments should use ADC.
    firebase_service_account_path: str = ""

    # 32-byte hex string used for AES-256-GCM encryption of BYOK credentials
    credential_encryption_key: str = ""

    agora_projects_json: str = ""
    agora_agent_start_path: str = "/session/start"

    # EmailJS Alert Settings for exhausted project notifications
    emailjs_service_id: str = ""
    emailjs_template_id: str = ""
    emailjs_public_key: str = ""
    emailjs_private_key: str = ""
    emailjs_to_email: str = ""

settings = Settings()
