import subprocess
import sys
import os
import uvicorn
import asyncio
from typing import List, Optional

from tortoise import Tortoise


from app.core.config import settings
from app.core.logging import CLogger

# --- Database & Model Discovery ---

def debug_models():
    """Unified model discovery check for Tortoise or SQLModel."""
    async def _check():
        import pprint
        CLogger.info(f"🔍 Discovering models for ORM: tortoise")

        await Tortoise.init(config=settings.tortoise_config)
        models_list = list(Tortoise.apps)


        CLogger.info("✅ Model Discovery Successful")
        CLogger.info(f"Discovered Entities:\n{pprint.pformat(models_list)}")

    asyncio.run(_check())

# --- Migration Management (Alembic/Aerich) ---

def migrate_init():
    """One-time initialization of migration system (Tortoise only)."""
    if "tortoise" != "tortoise":
        CLogger.warning("migrate-init is only for Tortoise ORM.")
        return
    CLogger.info("📦 Initializing Tortoise native migrations (one-time)...")
    os.environ["TORTOISE_ORM"] = "app.core.config.TORTOISE_ORM"
    subprocess.run(["uv", "run", "tortoise", "init"], check=True)

def migrate_create():
    msg = sys.argv[1] if len(sys.argv) > 1 else "auto"
    CLogger.info(f"🛠️ Tortoise: Creating migration '{msg}'...")
    os.environ["TORTOISE_ORM"] = "app.core.config.TORTOISE_ORM"
    cmd = ["uv", "run", "tortoise", "makemigrations", "--name", msg]
    subprocess.run(cmd, check=True)

def migrate_up():
    CLogger.info("🚀 Tortoise: Applying pending migrations...")
    os.environ["TORTOISE_ORM"] = "app.core.config.TORTOISE_ORM"
    cmd = ["uv", "run", "tortoise", "migrate"]
    result = subprocess.run(cmd)
    if result.returncode != 0:
        CLogger.error("❌ Migration failed.")

def migrate_fix():
    CLogger.info("🔍 Tortoise migration status:")
    os.environ["TORTOISE_ORM"] = "app.core.config.TORTOISE_ORM"
    subprocess.run(["uv", "run", "tortoise", "heads"], check=False)
    print("\n" + "-"*40 + "\n")
    subprocess.run(["uv", "run", "tortoise", "history"], check=False)
    CLogger.info("Tip: Use 'tortoise downgrade <app> <version>' to rollback.")

def shell():
    """Launch interactive shell with Tortoise models loaded."""
    CLogger.info("🐚 Starting Tortoise ORM shell...")
    os.environ["TORTOISE_ORM"] = "app.core.config.TORTOISE_ORM"
    subprocess.run(["uv", "run", "tortoise", "shell"])


# --- Worker & Background Task Management ---

def run_worker():
    """Starts the appropriate worker based on project setup."""
    CLogger.info("👷 Starting Arq Worker...")
    # Points to the specific Arq file
    subprocess.run(["uv", "run", "arq", "app.worker.arq_worker.WorkerSettings"])


# --- Server Start ---

def start():
    """Run the FastAPI server."""
    CLogger.info(f"🔥 Starting {settings.PROJECT_NAME} Development Server")
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)

if __name__ == "__main__":
    start()
