from slowapi import Limiter
from slowapi.util import get_remote_address

from app.config import get_settings


def _storage_uri() -> str:
    # Shared through Redis, so limits hold across workers and replicas.
    settings = get_settings()
    return settings.rate_limit_storage_uri or settings.redis_url


limiter = Limiter(
    key_func=get_remote_address,
    storage_uri=_storage_uri(),
    key_prefix="ratelimit",
    in_memory_fallback_enabled=True,  # keep limiting if Redis is briefly down
)
