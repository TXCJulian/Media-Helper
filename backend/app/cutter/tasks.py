import asyncio
import logging
import os
import shutil
import threading

from app.core import config
from app.cutter import hls
from app.cutter.jobs import cleanup_old_jobs, migrate_jobs

logger = logging.getLogger(__name__)


def startup() -> None:
    """Prepare the cutter: jobs directory, job migration, ffmpeg check, hwaccel + tone-map probe."""
    try:
        os.makedirs(config.CUTTER_JOBS_DIR, exist_ok=True)
    except OSError as e:
        logger.error(
            "Cannot create cutter jobs directory %s: %s — cutter feature may fail",
            config.CUTTER_JOBS_DIR,
            e,
        )
    migrate_jobs()
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        logger.error("Cutter feature requires ffmpeg and ffprobe on PATH")
    else:
        from app.core.hwaccel import warm_up

        # GPU encoder detection, then the HDR tone-map route probe, so the
        # first preview does not pay for either.
        threading.Thread(target=warm_up, daemon=True).start()


_REAP_INTERVAL = 15
_CLEANUP_INTERVAL = 600


async def cleanup_loop():
    """Periodically delete expired jobs and reap idle HLS sessions."""
    since_cleanup = 0
    while True:
        await asyncio.sleep(_REAP_INTERVAL)
        since_cleanup += _REAP_INTERVAL
        try:
            await asyncio.to_thread(hls.reap_idle_sessions)
        except Exception:
            logger.exception("Error reaping idle HLS sessions")
        if since_cleanup >= _CLEANUP_INTERVAL:  # every 10 minutes
            since_cleanup = 0
            try:
                cleanup_old_jobs()
            except Exception:
                logger.exception("Error during cutter job cleanup")
