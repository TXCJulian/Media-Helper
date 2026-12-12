import asyncio
import logging

from app.core import config
from app.downloader import routes as downloader_routes

logger = logging.getLogger(__name__)


async def cleanup_loop():
    """Periodically purge expired download jobs."""
    while True:
        await asyncio.sleep(600)  # every 10 minutes
        try:
            downloader_routes.get_store().purge_expired(config.DOWNLOADER_JOB_TTL)
        except Exception:
            logger.exception("Error during download job cleanup")
