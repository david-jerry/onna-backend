import asyncio

from app.core.config import settings
from app.core.logging import CLogger

# --- ORM Specific Imports ---

from tortoise import Tortoise


async def init_db() -> None:
    """Standardized Startup Verification"""
    try:
        CLogger.info("🔌 Connecting to the database...")

        config = settings.tortoise_config
        credentials = config["connections"]["default"]["credentials"]
        CLogger.info(
            f"DB target → host={credentials['host']} "
            f"port={credentials['port']} "
            f"db={credentials['database']} "
            f"user={credentials['user']} "
            f"statement_cache_size={credentials.get('statement_cache_size')}"
        )

        await Tortoise.init(db_url=str(settings.DATABASE_URL), modules={"models": ['app.models']}, _enable_global_fallback=True)


        # Verify the connection is actually usable before declaring success
        conn = Tortoise.get_connection("default")
        await conn.execute_query_dict("SELECT 1 AS alive")

        CLogger.info("✅ Tortoise ORM Initialized and verified")

    except (asyncio.TimeoutError, Exception) as e:
        CLogger.critical(f"❌ Database connection failed: {e}")
        raise


async def close_db() -> None:
    await Tortoise.close_connections()
    CLogger.info("👋 Database connections closed.")
