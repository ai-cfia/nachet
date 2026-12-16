"""Adapt a pinned release for Hugging Face training and checkpoint evaluation."""

from __future__ import annotations

import asyncio
import json
import os
from argparse import ArgumentParser, Namespace
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from io import BytesIO
from typing import Literal

from datasets import ClassLabel, Dataset, DatasetDict
from PIL import Image
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker

from .contract import SHA256, ReleaseName, Split
from .reader import ReleasedDataset
from .registry import registry_engine
from .release import DatasetController
from .settings import Settings
from .storage import BlobStorageAdapter

TrainingKind = Literal["detector", "classifier"]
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
        return cls(
            *identity, args.dataset_container or os.environ.get("DATASET_CONTAINER", "")
        )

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


async def _open_release(release: ReleaseInput, verify_media: bool) -> ReleasedDataset:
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
    index = reader.detector_index if kind == "detector" else reader.classifier_index
    return index(split)


def training_splits(reader: ReleasedDataset, kind: TrainingKind) -> dict[str, Split]:
    """Map the trainer's internal validation slot to the release's Test split."""
    has_test = next(split_rows(reader, kind, "test"), None) is not None
    return {"train": "train", "validation": "test" if has_test else "validation"}


def check_training_release(
    release: ReleaseInput, kind: TrainingKind, *, verify_media: bool
) -> dict[str, str]:
    """Check training inputs and return the verified MLflow identity."""
    with training_reader(release, kind, verify_media=verify_media) as (_, reference):
        return reference


@contextmanager
def training_reader(release: ReleaseInput, kind: TrainingKind, *, verify_media: bool):
    """Keep the verified reader available for overlap checks before training."""
    reader = asyncio.run(_open_release(release, verify_media))
    try:
        splits = training_splits(reader, kind)
        for split in splits.values():
            rows = split_rows(reader, kind, split)
            if next(rows, None) is None:
                raise ValueError(f"Release has no {kind} samples in the {split} split")
        if kind == "detector" and not any(
            row["objects"]["bbox"] for row in reader.detector_index("train")
        ):
            raise ValueError(
                "Release has no reviewed bounding boxes in the train split"
            )
        reference = reader.registration.training_reference()
        if splits["validation"] == "test":
            reference["dataset_split"] = "test"
        yield reader, reference
    finally:
        reader.controller.storage.close()


def load_training_release(
    value: str, kind: TrainingKind
) -> tuple[DatasetDict, ReleasedDataset]:
    """Build in-memory split indexes; fetch PNGs only when a batch needs them."""
    release = ReleaseInput(**json.loads(value))
    reader = asyncio.run(_open_release(release, verify_media=False))
    dataset = DatasetDict()
    splits = training_splits(reader, kind)
    if splits["validation"] == "validation":
        logging.getLogger(__name__).warning(
            "Release %s/%s has no %s Test samples. Using Validation during training. "
            "Use a separate dataset for checkpoint evaluation.",
            release.name,
            release.version,
            kind,
        )
    for trainer_split, release_split in splits.items():
        rows = list(split_rows(reader, kind, release_split))
        dataset[trainer_split] = Dataset.from_list(rows)
        if kind == "classifier":
            dataset[trainer_split] = dataset[trainer_split].cast_column(
                "label", ClassLabel(names=list(reader.categories.values()))
            )
    return dataset, reader


@contextmanager
def released_validation(kind: TrainingKind, pin: dict):
    """Keep the pinned reader open while the evaluator reads selected PNGs."""
    with validation_reader(pin) as reader:
        data, categories = validation_data(reader, kind)
        data.set_transform(stream_media(reader))
        yield data, categories


@contextmanager
def validation_reader(pin: dict):
    reader = asyncio.run(_open_release(ReleaseInput(**pin), verify_media=False))
    try:
        yield reader
    finally:
        reader.controller.storage.close()


def validation_data(reader: ReleasedDataset, kind: TrainingKind):
    """Build the Validation index with media keys, leaving PNG decoding to the evaluator."""
    rows = list(split_rows(reader, kind, "validation"))
    if not rows:
        raise ValueError(f"No Validation samples for {kind} in this release")
    categories = reader.categories
    if kind == "classifier":
        # A subset may omit species. Only expose classes present in the selection.
        ids = sorted({row["label"] for row in rows})
        categories = {i: reader.categories[key] for i, key in enumerate(ids)}
        remap = {key: i for i, key in enumerate(ids)}
        for row in rows:
            row["label"] = remap[row["label"]]
    data = Dataset.from_list(rows)
    if kind == "classifier":
        data = data.cast_column("label", ClassLabel(names=list(categories.values())))
    return data, categories


def stream_media(reader: ReleasedDataset, transform=None):
    """Decode one batch of verified PNGs and apply an optional transform."""

    async def decode(keys):
        images = []
        for key in keys:
            try:
                data = await reader.read_media(key)
                with Image.open(BytesIO(data)) as image:
                    images.append(image.copy())
            except Exception as exc:
                raise ValueError(f"Cannot read released image {key}: {exc}") from exc
        return images

    def transform_batch(batch):
        batch["image"] = asyncio.run(decode(batch["image"]))
        return batch if transform is None else transform(batch)

    return transform_batch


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
