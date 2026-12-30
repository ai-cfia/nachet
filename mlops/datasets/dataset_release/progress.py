"""Periodic release-stage heartbeats, including while I/O is blocked."""

from _thread import LockType
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event, Lock, Thread
from time import monotonic

from loguru import logger

PROGRESS_INTERVAL_SECONDS = 30


@dataclass
class ReleaseProgress:
    name: str
    version: str
    stage: str
    total_images: int = 0
    total_crops: int = 0
    images: int = 0
    crops: int = 0
    current: str = "starting"
    started: float = field(default_factory=monotonic)
    _lock: LockType = field(default_factory=Lock, repr=False)

    def update(
        self, *, images: int = 0, crops: int = 0, current: str | None = None
    ) -> None:
        with self._lock:
            self.images += images
            self.crops += crops
            if current is not None:
                self.current = current

    def report(self, status: str, *, error_type: str | None = None) -> None:
        with self._lock:
            images, crops, current = self.images, self.crops, self.current
        elapsed = monotonic() - self.started
        completed = images + crops
        total = self.total_images + self.total_crops
        rate = completed / elapsed if elapsed > 0 else 0
        eta = f"{(total - completed) / rate:.1f}" if rate > 0 and total else "unknown"
        log = logger.error if error_type else logger.info
        log(
            "Dataset release {}: release={}/{} stage={} images={}/{} crops={}/{} "
            "elapsed_s={:.1f} rate_items_s={:.2f} eta_s={} current={}{}",
            status,
            self.name,
            self.version,
            self.stage,
            images,
            self.total_images,
            crops,
            self.total_crops,
            elapsed,
            rate,
            eta,
            current,
            f" error_type={error_type}" if error_type else "",
        )


@contextmanager
def release_stage(
    name: str,
    version: str,
    stage: str,
    *,
    images: int = 0,
    crops: int = 0,
) -> Iterator[ReleaseProgress]:
    progress = ReleaseProgress(name, version, stage, images, crops)
    finished = Event()

    def report_progress() -> None:
        while not finished.wait(PROGRESS_INTERVAL_SECONDS):
            progress.report("progress")

    reporter = Thread(
        target=report_progress, name="dataset-release-progress", daemon=True
    )
    progress.report("started")
    reporter.start()
    error_type = None
    try:
        yield progress
    except BaseException as error:
        error_type = type(error).__name__
        raise
    finally:
        finished.set()
        reporter.join()
        progress.report("failed" if error_type else "completed", error_type=error_type)
