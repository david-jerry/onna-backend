
# ---------------------------------------------------------------------------
# Dependency function + Annotated alias
# ---------------------------------------------------------------------------

from typing import Annotated

from fastapi import Depends

from app.dependencies.redis_dependency import RedisDep
from app.services.locking_manager import LockManager


def get_lock_manager(redis: RedisDep) -> LockManager:
    """Provide a request-scoped LockManager bound to the shared Redis client."""
    return LockManager(redis)


LockDep = Annotated[LockManager, Depends(get_lock_manager)]
