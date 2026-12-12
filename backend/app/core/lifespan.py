import asyncio
import logging
import shutil
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core import config
from app.cutter import tasks as cutter_tasks
from app.directories import watcher as directory_watcher
from app.downloader import routes as downloader_routes
from app.downloader import tasks as downloader_tasks

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan with startup and shutdown events."""
    # Startup
    directory_watcher.start_watchers()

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
            downloader_routes.init_downloader()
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
                downloader_routes.shutdown_downloader()
            except Exception:
                logger.exception("Downloader cleanup after a failed start failed")
        else:
            downloader_started = True
            downloader_cleanup_task = asyncio.create_task(downloader_tasks.cleanup_loop())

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
        from app.encoder import tasks as encoder_tasks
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
                default_paths=config.ENCODER_WATCH_PATHS,
                settle_seconds=config.ENCODER_SETTLE_SECONDS,
                valid_extensions=config.VALID_VIDEO_EXT,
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
                encoder_tasks.cleanup_loop(encoder_queue, encoder_store)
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
            downloader_routes.shutdown_downloader()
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
        directory_watcher.stop_watchers()
