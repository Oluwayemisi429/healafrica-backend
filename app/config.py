import os
from dataclasses import dataclass, field


@dataclass
class Settings:
    database_url: str = field(default_factory=lambda: os.environ.get("DATABASE_URL", ""))
    internal_key: str = field(default_factory=lambda: os.environ.get("INTERNAL_API_KEY", ""))
    n8n_webhook_url: str = field(default_factory=lambda: os.environ.get("N8N_WEBHOOK_URL", ""))
    n8n_header_key: str = field(default_factory=lambda: os.environ.get("N8N_HEADER_KEY", ""))      # sent as X-N8N-Auth
    n8n_shared_secret: str = field(default_factory=lambda: os.environ.get("N8N_SHARED_SECRET", ""))  # HMAC signing key
    allowed_origins: list = field(default_factory=lambda: [o for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o])
    openai_model: str = field(default_factory=lambda: os.environ.get("OPENAI_MODEL", "gpt-4o-mini"))
    jwt_secret: str = field(default_factory=lambda: os.environ.get("SUPABASE_JWT_SECRET", ""))
    supabase_url: str = field(default_factory=lambda: os.environ.get("SUPABASE_URL", "").rstrip("/"))   # e.g. https://abc.supabase.co, used for new style signing keys
    openai_api_key: str = field(default_factory=lambda: os.environ.get("OPENAI_API_KEY", ""))
    rate_limit_per_minute: int = 30
    max_attempts: int = 4
