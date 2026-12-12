import logging
import os

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from app.core import config
from app.directories.scanner import (
    _get_all_dirs_cached,
    _get_cutter_dirs_cached,
    _get_download_dirs_cached,
    _get_music_dirs_cached,
)

logger = logging.getLogger(__name__)


def clear_directory_caches() -> None:
    for cache in (
        _get_all_dirs_cached,
        _get_music_dirs_cached,
        _get_cutter_dirs_cached,
        _get_download_dirs_cached,
    ):
        cache.cache_clear()


class DirChangeHandler(FileSystemEventHandler):
    def on_created(self, event):
        if event.is_directory:
            clear_directory_caches()

    def on_deleted(self, event):
        if event.is_directory:
            clear_directory_caches()

    def on_moved(self, event):
        if event.is_directory:
            clear_directory_caches()


# Global observer instances
_observers: list = []


def start_watchers() -> None:
    global _observers

    handler = DirChangeHandler()
    _observers = []
    for bp in config.BASE_PATHS:
        if os.path.isdir(bp):
            obs = Observer()
            obs.schedule(handler, bp, recursive=True)
            obs.start()
            _observers.append(obs)
            logger.info("Watching %s for filesystem changes", bp)
        else:
            logger.warning("Base path does not exist, skipping watch: %s", bp)


def stop_watchers() -> None:
    for obs in _observers:
        obs.stop()
    for obs in _observers:
        obs.join()
    if _observers:
        logger.info("File watchers stopped.")
