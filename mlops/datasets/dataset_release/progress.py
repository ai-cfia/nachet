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
    total_samples: int = 0
    samples: int = 0
    resumed_images: int = 0
    resumed_crops: int = 0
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

    def set_sample_counts(
        self, *, total_samples: int, samples: int, current: str | None = None
    ) -> None:
        with self._lock:
            self.total_samples = total_samples
            self.samples = samples
            if current is not None:
                self.current = current

    def report(self, status: str, *, error_type: str | None = None) -> None:
        with self._lock:
            (
                images,
                crops,
                samples,
                total_images,
                total_crops,
                total_samples,
                resumed_images,
                resumed_crops,
                current,
            ) = (
                self.images,
                self.crops,
                self.samples,
                self.total_images,
                self.total_crops,
                self.total_samples,
                self.resumed_images,
                self.resumed_crops,
                self.current,
            )
        elapsed = monotonic() - self.started
        count_metrics = []
        timing_metrics = []
        if total_samples:
            completed = samples
            total = total_samples
            count_metrics.append(f"samples={samples}/{total_samples}")
        elif total_images or total_crops:
            completed = images + crops
            total = total_images + total_crops
            count_metrics.append(f"images={images}/{total_images}")
            count_metrics.append(f"crops={crops}/{total_crops}")
        else:
            completed = total = 0
        if total:
            attempt_completed = completed - resumed_images - resumed_crops
            rate = attempt_completed / elapsed if elapsed > 0 else 0
            eta = f"{max(total - completed, 0) / rate:.1f}" if rate > 0 else "unknown"
            timing_metrics.extend((f"rate_items_s={rate:.2f}", f"eta_s={eta}"))
        log = logger.error if error_type else logger.info
        log(
            "Dataset release {}: release={}/{} stage={}{} elapsed_s={:.1f}{}{} "
            "current={}{}",
            status,
            self.name,
            self.version,
            self.stage,
            f" {' '.join(count_metrics)}" if count_metrics else "",
            elapsed,
            f" {' '.join(timing_metrics)}" if timing_metrics else "",
            (
                f" resumed images={resumed_images} crops={resumed_crops}"
                if resumed_images or resumed_crops
                else ""
            ),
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
    resumed_images: int = 0,
    resumed_crops: int = 0,
    current: str = "starting",
) -> Iterator[ReleaseProgress]:
    progress = ReleaseProgress(
        name,
        version,
        stage,
        total_images=images,
        total_crops=crops,
        images=resumed_images,
        crops=resumed_crops,
        resumed_images=resumed_images,
        resumed_crops=resumed_crops,
        current=current,
    )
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
