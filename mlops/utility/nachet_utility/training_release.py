"""Verify a pinned dataset release for a training workflow."""

from __future__ import annotations

import asyncio
import json
import os
from argparse import ArgumentParser, Namespace
from dataclasses import asdict, dataclass
from typing import Literal

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker

from dataset_release.contract import SHA256, ReleaseName, Split
from dataset_release.reader import ReleasedDataset
from dataset_release.registry import registry_engine
from dataset_release.release import DatasetController
from dataset_release.settings import Settings
from dataset_release.storage import BlobStorageAdapter

TrainingKind = Literal["detector", "classifier"]
TRAINING_SPLITS = ("train", "validation")


@dataclass(frozen=True)
class ReleaseInput:
    name: str
    version: str
    manifest_sha256: str
    container: str

    @classmethod
    def from_args(cls, args: Namespace) -> ReleaseInput | None:
        """Parse the optional release pin supplied to the training workflow."""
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
        return cls(
            *identity, args.dataset_container or os.environ.get("DATASET_CONTAINER", "")
        )

    def __post_init__(self) -> None:
        """Validate the release identity and storage container."""
        for value in (self.name, self.version):
            TypeAdapter(ReleaseName).validate_python(value)
        TypeAdapter(SHA256).validate_python(self.manifest_sha256)
        if not self.container.strip():
            raise ValueError(
                "Set --dataset-container or DATASET_CONTAINER for release input"
            )

    def trainer_args(self) -> list[str]:
        """Serialize the release pin for the trainer subprocess."""
        return ["--dataset_release", json.dumps(asdict(self))]


def add_release_arguments(parser: ArgumentParser) -> None:
    """Register the release pin and storage arguments on a CLI parser."""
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


async def open_release(release: ReleaseInput, verify_media: bool) -> ReleasedDataset:
    """Open a pinned release and transfer storage ownership to the reader."""
    if os.environ.get("DATASET_BLOB_PROVIDER", "s3").strip().lower() != "s3":
        raise ValueError("Training releases require the S3 storage provider")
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


def split_rows(reader: ReleasedDataset, kind: TrainingKind, split: Split):
    """Select the index for a trainer and dataset split."""
    index = reader.detector_index if kind == "detector" else reader.classifier_index
    return index(split)


def check_training_release(
    release: ReleaseInput, kind: TrainingKind, *, verify_media: bool
) -> dict[str, str]:
    """Check train/validation availability and return the verified MLflow identity."""
    reader = asyncio.run(open_release(release, verify_media))
    try:
        for split in TRAINING_SPLITS:
            rows = split_rows(reader, kind, split)
            if next(rows, None) is None:
                raise ValueError(f"Release has no {kind} samples in the {split} split")
        if kind == "detector" and not any(
            row["objects"]["bbox"] for row in reader.detector_index("train")
        ):
            raise ValueError(
                "Release has no reviewed bounding boxes in the train split"
            )
        return reader.registration.training_reference()
    finally:
        reader.controller.storage.close()


def main() -> None:
    """Verify the published dataset and its media before training."""
    parser = ArgumentParser(description=main.__doc__)
    parser.add_argument("--kind", choices=("classifier", "detector"), required=True)
    add_release_arguments(parser)
    args = parser.parse_args()
    try:
        release = ReleaseInput.from_args(args)
    except ValueError as error:
        parser.error(str(error))
    if release is None:
        parser.error("A dataset release is required")
    check_training_release(release, args.kind, verify_media=True)
    print(f"Verified {release.name}/{release.version} at {release.manifest_sha256}")


if __name__ == "__main__":
    main()
