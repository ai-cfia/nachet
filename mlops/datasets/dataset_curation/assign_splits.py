"""Assign reproducible train, test and validation splits in a FiftyOne dataset."""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
from collections import Counter, defaultdict
from collections.abc import Hashable
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from itertools import batched

import fiftyone as fo

logger = logging.getLogger(__name__)
SPLITS = ("train", "test", "validation")
DEFAULT_PERCENTAGES = "70,15,15"
DEFAULT_SEED = "nachet-dataset-split-v1"
PROGRESS_SAMPLE_INTERVAL = 10_000
VERIFIED_TAG = "verified"


def parse_percentages(value: str) -> tuple[Decimal, Decimal, Decimal]:
    """Parse train,test,validation percentages whose exact total is 100."""
    parts = value.split(",")
    if len(parts) != len(SPLITS):
        raise ValueError("Supply exactly three percentages: train,test,validation")
    try:
        percentages = tuple(Decimal(part.strip()) for part in parts)
    except InvalidOperation as error:
        raise ValueError("Split percentages must be decimal numbers") from error
    if any(not value.is_finite() or value < 0 for value in percentages):
        raise ValueError("Split percentages must be finite and nonnegative")
    if sum(percentages) != Decimal(100):
        raise ValueError("Split percentages must total 100")
    return percentages[0], percentages[1], percentages[2]


def allocate_counts(
    total: int, percentages: tuple[Decimal, Decimal, Decimal]
) -> tuple[int, int, int]:
    """Use largest remainders; ties follow train, test, validation order."""
    exact = [Fraction(value) * total / 100 for value in percentages]
    counts = [value.numerator // value.denominator for value in exact]
    remainder = total - sum(counts)
    priority = sorted(
        range(len(SPLITS)),
        key=lambda index: (-(exact[index] - counts[index]), index),
    )
    for index in priority[:remainder]:
        counts[index] += 1
    return counts[0], counts[1], counts[2]


def _stable_key(seed: str, species: str, sample_id: str) -> bytes:
    return hashlib.sha256(
        seed.encode("utf-8")
        + b"\0"
        + species.encode("utf-8")
        + b"\0"
        + sample_id.encode("utf-8")
    ).digest()


def assign_species_splits(
    dataset_name: str,
    label_field: str,
    percentages: tuple[Decimal, Decimal, Decimal],
    seed: str,
) -> dict[str, int]:
    """Update shared sample splits only for verified labels in one field."""
    if not dataset_name.strip():
        raise ValueError("Dataset name must not be empty")
    if not label_field.strip():
        raise ValueError("Label field must not be empty")
    if not seed.strip():
        raise ValueError("Randomization seed must not be empty")
    percentages = parse_percentages(",".join(str(value) for value in percentages))

    logger.info(
        "Starting per-species split assignment on dataset %r: label field %r, "
        "percentages=%s, seed=%r",
        dataset_name,
        label_field,
        ",".join(str(value) for value in percentages),
        seed,
    )
    dataset = fo.load_dataset(dataset_name)
    if dataset.media_type == "group":
        raise ValueError("Split assignment requires a dataset without group slices")
    field_schema = dataset.get_field_schema()
    string_field_type = fo.StringField
    for name in ("source_species", "split"):
        if not isinstance(field_schema.get(name), string_field_type):
            raise TypeError(f"Dataset field {name!r} must be a FiftyOne StringField")
    detection_fields = dataset.get_field_schema(embedded_doc_type=fo.Detections)
    if label_field not in detection_fields:
        raise ValueError(
            f"Target label field must contain FiftyOne Detections: {label_field!r}"
        )

    grouped_ids: dict[str, list[Hashable]] = defaultdict(list)
    excluded = Counter()
    existing_split_counts = Counter()
    samples_scanned = 0
    eligible_samples = 0
    view = dataset.select_fields(["source_species", "split", label_field])
    for sample in view.iter_samples():
        samples_scanned += 1
        species = sample.get_field("source_species")
        labels = sample.get_field(label_field)
        if not isinstance(species, str) or not species.strip():
            excluded["missing source_species"] += 1
        elif labels is None or not any(
            VERIFIED_TAG in (detection.tags or ()) for detection in labels.detections
        ):
            excluded["no verified detection in target label field"] += 1
        else:
            grouped_ids[species].append(sample.id)
            eligible_samples += 1
            current_split = sample.get_field("split")
            existing_split_counts[
                "<missing>" if current_split is None else repr(current_split)
            ] += 1
        if samples_scanned % PROGRESS_SAMPLE_INTERVAL == 0:
            logger.info(
                "Split assignment scan progress on dataset %r: scanned %d samples, "
                "%d eligible",
                dataset_name,
                samples_scanned,
                eligible_samples,
            )

    logger.info(
        "Split assignment scan complete on dataset %r: scanned %d samples, "
        "%d eligible across %d species, excluded %d: %s",
        dataset_name,
        samples_scanned,
        eligible_samples,
        len(grouped_ids),
        sum(excluded.values()),
        dict(excluded),
    )
    logger.info(
        "Preexisting splits among %d eligible samples on dataset %r: %s; "
        "these values will be overwritten",
        eligible_samples,
        dataset_name,
        dict(existing_split_counts),
    )
    if not grouped_ids:
        raise ValueError(
            f"No samples have verified detections in {label_field!r} "
            "and a nonempty source_species"
        )

    assignments: dict[Hashable, str] = {}
    counts = Counter()
    counts_by_species: dict[str, dict[str, int]] = {}
    for species in sorted(grouped_ids):
        sample_ids = sorted(
            grouped_ids[species],
            key=lambda sample_id: (
                _stable_key(seed, species, str(sample_id)),
                str(sample_id),
            ),
        )
        split_counts = allocate_counts(len(sample_ids), percentages)
        counts_by_species[species] = dict(zip(SPLITS, split_counts, strict=True))
        start = 0
        for split, count in zip(SPLITS, split_counts, strict=True):
            for sample_id in sample_ids[start : start + count]:
                assignments[sample_id] = split
            counts[split] += count
            start += count

    logger.info(
        "Writing %d split assignments to dataset %r in batches",
        len(assignments),
        dataset_name,
    )
    for batch_number, batch in enumerate(batched(assignments.items(), 256), start=1):
        dataset.set_values(
            "split",
            {sample_id: split for sample_id, split in batch},
            key_field="id",
        )
        if batch_number % 100 == 0:
            logger.info(
                "Split assignment write progress on dataset %r: wrote %d of %d",
                dataset_name,
                min(batch_number * 256, len(assignments)),
                len(assignments),
            )

    logger.info(
        "Split assignment counts by species: %s",
        counts_by_species,
    )
    logger.info(
        "Assigned %d verified samples in label field %r across %d species: %s; "
        "excluded %d samples: %s",
        len(assignments),
        label_field,
        len(grouped_ids),
        {split: counts[split] for split in SPLITS},
        sum(excluded.values()),
        dict(excluded),
    )
    return {split: counts[split] for split in SPLITS}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, help="FiftyOne dataset name")
    parser.add_argument(
        "--label-field",
        required=True,
        help="One Detections field; only samples with a verified detection qualify",
    )
    parser.add_argument(
        "--percentages",
        default=DEFAULT_PERCENTAGES,
        help="train,test,validation percentages (default: 70,15,15)",
    )
    parser.add_argument(
        "--seed",
        default=DEFAULT_SEED,
        help=f"Nonempty randomization seed (default: {DEFAULT_SEED})",
    )
    args = parser.parse_args(argv)
    if not os.environ.get("FIFTYONE_DATABASE_URI"):
        parser.error("FIFTYONE_DATABASE_URI is required to select the review database")
    try:
        percentages = parse_percentages(args.percentages)
    except ValueError as error:
        parser.error(str(error))
    if not args.seed.strip():
        parser.error("--seed must not be empty")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    assign_species_splits(args.dataset, args.label_field, percentages, args.seed)


if __name__ == "__main__":
    main()
