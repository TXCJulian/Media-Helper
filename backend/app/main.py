import asyncio
import logging
import shutil
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.auth.middleware import AuthMiddleware
from app.auth.routes import router as auth_router
from app.core.config import (
    ALLOWED_ORIGINS,
    AUTH_ENABLED,
    ENCODER_SETTLE_SECONDS,
    ENCODER_WATCH_PATHS,
    VALID_VIDEO_EXT,
)
from app.core import config
from app.cutter import tasks as cutter_tasks
from app.cutter.routes import router as cutter_router
from app.directories.routes import router as directories_router
from app.directories.watcher import start_watchers, stop_watchers
from app.downloader.routes import (
    get_store as get_downloader_store,
)
from app.downloader.routes import (
    init_downloader,
    shutdown_downloader,
)
from app.downloader.routes import (
    router as downloader_router,
)
from app.encoder.routes import (
    register_error_handlers as register_encoder_error_handlers,
)
from app.encoder.routes import (
    router as encoder_router,
)
from app.lyrics.routes import router as lyrics_router
from app.rename.routes import router as rename_router
from app.system.routes import router as system_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def _cleanup_downloader_jobs():
    """Periodically purge expired download jobs."""
    from app.core.config import DOWNLOADER_JOB_TTL

    while True:
        await asyncio.sleep(600)  # every 10 minutes
        try:
            get_downloader_store().purge_expired(DOWNLOADER_JOB_TTL)
        except Exception:
            logger.exception("Error during download job cleanup")


async def _cleanup_encoder_jobs(encoder_queue, encoder_store):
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
    from app.core.config import ENCODER_JOB_TTL

    while True:
        await asyncio.sleep(600)  # every 10 minutes
        try:
            encoder_queue.run_retentions()
        except Exception:
            logger.exception("Error during encoder retention purge")
        try:
            deleted_ids = encoder_store.purge_expired_ids(ENCODER_JOB_TTL)
            if deleted_ids:
                from app.encoder import routes as encoder_routes

                events = encoder_routes.get_events()
                for job_id in deleted_ids:
                    events.publish({"type": "deleted", "job_id": job_id})
        except Exception:
            logger.exception("Error during encoder job cleanup")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan with startup and shutdown events."""
    # Startup
    start_watchers()

    # Start cutter upload cleanup task only if cutter feature is enabled
    cleanup_task = None
    if "cutter" in config.ENABLED_FEATURES_SET:
        cutter_tasks.startup()
        cleanup_task = asyncio.create_task(cutter_tasks.cleanup_loop())

    # Start the downloader worker pool only if the download feature is enabled
    downloader_started = False
    downloader_cleanup_task = None
    if "download" in config.ENABLED_FEATURES_SET:
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            logger.error(
                "Downloader requires ffmpeg and ffprobe on PATH; jobs will fail."
            )
        try:
            init_downloader()
        except Exception:
            # A downloader that cannot reach its data directory is a broken
            # downloader, not a dead application. An unwritable /downloads bind
            # mount or an unopenable SQLite file must not stop episodes, music
            # and cutter from serving — and an exception escaping here would
            # also skip the shutdown below, orphaning the watchdog observers
            # and the cutter cleanup task. Broad on purpose: sqlite3.Error is
            # not an OSError.
            logger.exception(
                "Downloader failed to start; the feature will be unavailable"
            )
            try:
                # Release anything the failed init had already built.
                shutdown_downloader()
            except Exception:
                logger.exception("Downloader cleanup after a failed start failed")
        else:
            downloader_started = True
            downloader_cleanup_task = asyncio.create_task(_cleanup_downloader_jobs())

    # Start the encoder's queue and watcher only if the encoder feature is
    # enabled. The panel and routes stay dark without it (see the
    # conditional include_router below); this starts the background work
    # that backs those routes.
    encoder_runtime = None
    encoder_queue = None
    encoder_cleanup_task = None
    if "encoder" in config.ENABLED_FEATURES_SET:
        from app.encoder import routes as encoder_routes
        from app.encoder.runtime import EncoderRuntime
        from app.encoder.swap import sweep_orphans

        try:
            encoder_store = encoder_routes.get_store()
            encoder_queue = encoder_routes.get_queue()
            # Sweep before recovering: a crash mid-encode leaves partials no
            # live job owns, and they are invisible to the user because the
            # name is dotted.
            #
            # `.hbenc-<id>` filenames carry the *encoder service's* job id
            # (swap.py's OUTPUT_PREFIX docstring), stored on each row as
            # `remote_job_id` -- not `j.id`, which is this renamer's own
            # local uuid4. The two namespaces never intersect, so passing
            # `j.id` here would make every live partial look orphaned and
            # delete it on every restart, wiping out in-progress GPU work.
            encoder_runtime = EncoderRuntime(
                encoder_store,
                encoder_queue,
                default_paths=ENCODER_WATCH_PATHS,
                settle_seconds=ENCODER_SETTLE_SECONDS,
                valid_extensions=VALID_VIDEO_EXT,
                validate_paths=encoder_routes._validate_watch_paths,
            )
            # Unwindowed: list_jobs() caps at the newest 200 rows, and a
            # re-evaluate-all adds hundreds of skipped rows, so a live encode
            # could fall outside it and have its partial swept as an orphan.
            active = encoder_store.remote_job_ids()
            for watch_path in encoder_runtime.watch_paths:
                sweep_orphans(watch_path, active)
            encoder_queue.start()
            encoder_queue.recover()
            encoder_runtime.start()
            encoder_routes.register_runtime(encoder_runtime)
            # Mirrors the downloader's cleanup task: without it, nothing ever
            # calls run_retentions() or purge_expired() in production, so
            # ENCODER_ORIGINAL_TTL and ENCODER_JOB_TTL are documented but
            # inert -- retained originals and job history accumulate
            # unbounded.
            encoder_cleanup_task = asyncio.create_task(
                _cleanup_encoder_jobs(encoder_queue, encoder_store)
            )
        except Exception as exc:
            # This whole block runs before `try: yield` below, so a failure
            # here (a bad ENCODER_DB path, a permissions error in
            # sweep_orphans) would otherwise abort the lifespan generator
            # before the `finally` that stops the queue/watcher is ever
            # entered -- leaking the dispatch worker thread `encoder_queue
            # .start()` may have already spawned. Mirrors the downloader's
            # containment immediately above: log it, tear down whatever
            # partially started, and let the rest of the app come up
            # normally rather than take every feature down with it.
            logger.exception("Encoder failed to start; the feature will be unavailable")
            if encoder_runtime is not None:
                try:
                    encoder_runtime.stop()
                except Exception:
                    logger.exception(
                        "Encoder watcher cleanup after a failed start failed"
                    )
                encoder_runtime = None
            if encoder_queue is not None:
                try:
                    encoder_queue.stop()
                except Exception:
                    logger.exception(
                        "Encoder queue cleanup after a failed start failed"
                    )
                encoder_queue = None
            # Discard the module singletons and make get_store()/get_queue()
            # fail loud from here on. Without this, a route handler calling
            # get_queue() would just lazily rebuild a fresh (never-started)
            # queue -- approve() would then report "queued" for a job that
            # is, silently and permanently, never going to be dispatched.
            encoder_routes.mark_startup_failed(str(exc))

    try:
        yield
    finally:
        # Shutdown. In a finally block so worker threads and the SQLite
        # connection are released even if the application errors out.
        if cleanup_task is not None:
            cleanup_task.cancel()
        if downloader_cleanup_task is not None:
            downloader_cleanup_task.cancel()
        if downloader_started:
            shutdown_downloader()
        if "encoder" in config.ENABLED_FEATURES_SET:
            if encoder_cleanup_task is not None:
                encoder_cleanup_task.cancel()
            if encoder_runtime is not None:
                try:
                    encoder_runtime.stop()
                except Exception:
                    logger.exception("Encoder runtime cleanup failed during shutdown")
            if encoder_queue is not None:
                try:
                    encoder_queue.stop()
                except Exception:
                    logger.exception("Encoder queue cleanup failed during shutdown")
        stop_watchers()


app = FastAPI(lifespan=lifespan)

# Conditional registration is the gate: with the feature off the downloader
# routes do not exist at all, which is stronger than a per-route feature check.
if "download" in config.ENABLED_FEATURES_SET:
    app.include_router(downloader_router)

if "encoder" in config.ENABLED_FEATURES_SET:
    app.include_router(encoder_router)
    register_encoder_error_handlers(app)

app.include_router(system_router)
app.include_router(auth_router)

# Auth added FIRST (inner), CORS added SECOND (outer) - LIFO means CORS runs first
app.add_middleware(AuthMiddleware)
_cors_credentials = AUTH_ENABLED and "*" not in ALLOWED_ORIGINS
if not _cors_credentials and AUTH_ENABLED:
    logger.warning(
        "ALLOWED_ORIGINS contains '*' but AUTH is enabled - credentials cannot be sent. "
        "Set explicit origins in ALLOWED_ORIGINS for auth to work correctly."
    )
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=_cors_credentials,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "X-File-Name"],
)


app.include_router(directories_router)
app.include_router(rename_router)
app.include_router(lyrics_router)
app.include_router(cutter_router)
