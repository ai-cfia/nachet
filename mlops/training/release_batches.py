"""Prepare verified dataset releases for the Hugging Face trainers."""

import asyncio
import json
from io import BytesIO

from dataset_release.reader import ReleasedDataset
from datasets import ClassLabel, Dataset, DatasetDict
from nachet_utility.training_release import (
    TRAINING_SPLITS,
    ReleaseInput,
    TrainingKind,
    open_release,
    split_rows,
)
from PIL import Image


def load_training_release(
    value: str, kind: TrainingKind
) -> tuple[DatasetDict, ReleasedDataset]:
    """Build in-memory split indexes; fetch PNGs only when a batch needs them."""
    release = ReleaseInput(**json.loads(value))
    reader = asyncio.run(open_release(release, verify_media=False))
    dataset = DatasetDict()
    for split in TRAINING_SPLITS:
        rows = list(split_rows(reader, kind, split))
        dataset[split] = Dataset.from_list(rows)
        if kind == "classifier":
            dataset[split] = dataset[split].cast_column(
                "label", ClassLabel(names=list(reader.categories.values()))
            )
    return dataset, reader


def stream_media(reader: ReleasedDataset, transform):
    """Decode one batch of verified PNGs before applying the existing transform."""

    async def decode(keys):
        """Read and decode the media keys in one batch."""
        images = []
        for key in keys:
            data = await reader.read_media(key)
            with Image.open(BytesIO(data)) as image:
                images.append(image.copy())
        return images

    def transform_batch(batch):
        """Apply the trainer transform to decoded images."""
        batch["image"] = asyncio.run(decode(batch["image"]))
        return transform(batch)

    return transform_batch
