"""Adapt a verified release for Hugging Face training and checkpoint evaluation."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from io import BytesIO

from datasets import ClassLabel, Dataset, DatasetDict
from PIL import Image

from . import training_release
from .reader import ReleasedDataset
from .training_release import (
    TRAINING_SPLITS,
    ReleaseInput,
    TrainingKind,
    release_reader,
    split_rows,
)


def load_training_release(
    value: str, kind: TrainingKind
) -> tuple[DatasetDict, ReleasedDataset]:
    """Build in-memory split indexes; fetch PNGs only when a batch needs them."""
    release = ReleaseInput(**json.loads(value))
    reader = asyncio.run(training_release.open_release(release, verify_media=False))
    dataset = DatasetDict()
    try:
        for trainer_split, release_split in TRAINING_SPLITS.items():
            rows = list(split_rows(reader, kind, release_split))
            if not rows:
                raise ValueError(
                    f"Release has no {kind} samples in the {release_split} split"
                )
            dataset[trainer_split] = Dataset.from_list(rows)
            if kind == "classifier":
                dataset[trainer_split] = dataset[trainer_split].cast_column(
                    "label", ClassLabel(names=list(reader.categories.values()))
                )
    except Exception:
        reader.controller.storage.close()
        raise
    return dataset, reader


@contextmanager
def released_validation(kind: TrainingKind, pin: dict):
    """Keep the pinned reader open while the evaluator reads selected PNGs."""
    with release_reader(ReleaseInput(**pin), verify_media=False) as reader:
        data, categories = validation_data(reader, kind)
        data.set_transform(stream_media(reader))
        yield data, categories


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
