"""Per-job HandBrake log files kept on the media-helper side.

One text file per media-helper job id. A job that is retried appends a new
``=== Attempt N (<note>) ===`` section instead of replacing the earlier ones,
so the log of a failed attempt survives the retry that follows it. The file is
removed together with its job row (user delete or TTL purge).
"""

import os
import tempfile
import threading


class JobLogs:
    def __init__(self, directory: str) -> None:
        self._dir = directory
        self._lock = threading.Lock()

    def path(self, job_id: str) -> str:
        if not job_id or job_id != os.path.basename(job_id) or job_id in (".", ".."):
            raise ValueError(f"Invalid job id: {job_id!r}")
        return os.path.join(self._dir, f"{job_id}.log")

    def exists(self, job_id: str) -> bool:
        try:
            return os.path.isfile(self.path(job_id))
        except ValueError:
            return False

    def read(self, job_id: str) -> str | None:
        try:
            path = self.path(job_id)
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except (ValueError, FileNotFoundError):
            return None

    def append_attempt(self, job_id: str, attempt: int, note: str, text: str) -> None:
        path = self.path(job_id)
        section = f"=== Attempt {attempt} ({note}) ===\n{text.rstrip()}\n\n"
        with self._lock:
            os.makedirs(self._dir, exist_ok=True)
            existing = self.read(job_id) or ""
            fd, tmp = tempfile.mkstemp(dir=self._dir, prefix=f".{job_id}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                    fh.write(existing + section)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    def delete(self, job_id: str) -> None:
        try:
            os.unlink(self.path(job_id))
        except (ValueError, FileNotFoundError):
            pass
