"""Verify that a pinned release is ready for training, without loading a trainer."""

from __future__ import annotations

import asyncio
import json
import os
from argparse import ArgumentParser, Namespace
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Literal

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker

from .contract import SHA256, ReleaseName, Split
from .errors import ConfigurationError, ReleaseNotReady
from .reader import ReleasedDataset
from .registry import registry_engine
from .release import DatasetController
from .settings import Settings
from .storage import BlobStorageAdapter

TrainingKind = Literal["detector", "classifier"]
TRAINING_KINDS: tuple[TrainingKind, ...] = ("detector", "classifier")
# The trainer calls its progress dataset "validation". Released Validation stays held out.
TRAINING_SPLITS: dict[str, Split] = {"train": "train", "validation": "test"}


@dataclass(frozen=True)
class ReleaseInput:
    name: str
    version: str
    manifest_sha256: str
    container: str

    @classmethod
    def from_args(cls, args: Namespace) -> ReleaseInput | None:
        identity = (
            args.dataset_name,
            args.dataset_version,
            args.expected_manifest_sha256,
        )
        if not any((*identity, args.dataset_container)):
            return None
        if not all(identity):
            raise ValueError(
                "Supply --dataset-name, --dataset-version and --expected-manifest-sha256 together"
            )
        return cls(*identity, args.dataset_container or default_container())

    def __post_init__(self) -> None:
        for value in (self.name, self.version):
            TypeAdapter(ReleaseName).validate_python(value)
        TypeAdapter(SHA256).validate_python(self.manifest_sha256)
        if not self.container.strip():
            raise ValueError(
                "Set --dataset-container or DATASET_CONTAINER for release input"
            )

    def trainer_args(self) -> list[str]:
        return ["--dataset_release", json.dumps(asdict(self))]


def default_container() -> str:
    """Return the release bucket from the dataset credentials Secret."""
    return os.environ.get("DATASET_CONTAINER", "")


def add_release_arguments(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--dataset-name", default="", help="reviewed dataset release name"
    )
    parser.add_argument(
        "--dataset-version", default="", help="reviewed dataset release version"
    )
    parser.add_argument(
        "--expected-manifest-sha256", default="", help="required release manifest pin"
    )
    parser.add_argument(
        "--dataset-container",
        default="",
        help="S3 bucket; defaults to DATASET_CONTAINER",
    )


def require_s3_storage() -> None:
    """Training streams release media from S3, so preflight checks the same provider."""
    if os.environ.get("DATASET_BLOB_PROVIDER", "s3").strip().lower() != "s3":
        raise ConfigurationError("Training releases require the S3 storage provider")


async def open_release(release: ReleaseInput, verify_media: bool) -> ReleasedDataset:
    """Open the pinned release; the caller closes its storage."""
    require_s3_storage()
    settings = Settings.from_environment()
    engine = registry_engine(settings.database_url, settings.registry_schema)
    try:
        storage = BlobStorageAdapter.from_environment()
        try:
            controller = DatasetController(
                storage, async_sessionmaker(engine), release.container
            )
            return await ReleasedDataset.open(
                controller,
                release.name,
                release.version,
                release.manifest_sha256,
                verify_media=verify_media,
            )
        except BaseException:
            storage.close()
            raise
    finally:
        await engine.dispose()


@contextmanager
def release_reader(
    release: ReleaseInput, *, verify_media: bool
) -> Iterator[ReleasedDataset]:
    """Keep storage open only while the caller needs the release."""
    reader = asyncio.run(open_release(release, verify_media))
    try:
        yield reader
    finally:
        reader.controller.storage.close()


def split_rows(
    reader: ReleasedDataset, kind: TrainingKind, split: Split
) -> Iterator[dict[str, Any]]:
    index = reader.detector_index if kind == "detector" else reader.classifier_index
    return index(split)


def check_training_splits(reader: ReleasedDataset, kind: TrainingKind) -> None:
    """Check the same splits that the trainer will consume."""
    for split in TRAINING_SPLITS.values():
        if next(split_rows(reader, kind, split), None) is None:
            raise ReleaseNotReady(f"Release has no {kind} samples in the {split} split")
    if kind == "detector" and not any(
        row["objects"]["bbox"] for row in reader.detector_index("train")
    ):
        raise ReleaseNotReady(
            "Release has no reviewed bounding boxes in the train split"
        )


def verified_training_reference(
    reader: ReleasedDataset, kind: TrainingKind
) -> dict[str, str]:
    """Check training inputs and return the release identity MLflow records."""
    check_training_splits(reader, kind)
    reference = reader.registration.training_reference()
    reference["dataset_split"] = TRAINING_SPLITS["validation"]
    return reference


def check_training_release(
    release: ReleaseInput, kind: TrainingKind, *, verify_media: bool
) -> dict[str, str]:
    """Open the pinned release, check its training inputs and return its identity."""
    with release_reader(release, verify_media=verify_media) as reader:
        return verified_training_reference(reader, kind)
