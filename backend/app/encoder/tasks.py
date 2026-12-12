import asyncio
import logging

from app.core import config

logger = logging.getLogger(__name__)


async def cleanup_loop(encoder_queue, encoder_store):
    """Periodically purge expired retained originals and encoder job history.

    Retentions run first: `run_retentions()` is what actually reclaims disk
    (purging a retained original once its TTL has elapsed), and
    `purge_expired()` deletes job rows -- including, as of the fix for the
    retained-original-leak finding, any original a deleted row was still
    pointing at. Running retentions first means a job whose original TTL and
    job TTL happen to land in the same sweep gets the "purge on schedule"
    behaviour rather than the "purge as a side effect of row deletion"
    fallback.
    """
    while True:
        await asyncio.sleep(600)  # every 10 minutes
        try:
            encoder_queue.run_retentions()
        except Exception:
            logger.exception("Error during encoder retention purge")
        try:
            deleted_ids = encoder_store.purge_expired_ids(config.ENCODER_JOB_TTL)
            if deleted_ids:
                from app.encoder import routes as encoder_routes

                events = encoder_routes.get_events()
                for job_id in deleted_ids:
                    events.publish({"type": "deleted", "job_id": job_id})
        except Exception:
            logger.exception("Error during encoder job cleanup")
