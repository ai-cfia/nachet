"""Combine verified FiftyOne detections into a new field on the same dataset."""

from __future__ import annotations

import argparse
import json
import logging
import os
from decimal import Decimal
from itertools import batched
from threading import Event, Thread
from typing import TYPE_CHECKING
from uuid import uuid4

PROGRESS_INTERVAL_SECONDS = 300

if TYPE_CHECKING:
    import fiftyone as fo
    from fiftyone.core.sample import SampleView

type Box = tuple[Decimal, Decimal, Decimal, Decimal]

VERIFIED_TAG = "verified"
IOU_THRESHOLD = Decimal("0.95")
logger = logging.getLogger(__name__)


def _box(detection: fo.Detection) -> Box:
    coordinates = detection.bounding_box
    if coordinates is None or len(coordinates) != 4:
        raise ValueError("Expected a bounding box with four coordinates")
    # Read the stored decimal values so float roundoff cannot move an exact
    # 95% overlap above the threshold.
    x, y, width, height = (Decimal(str(value)) for value in coordinates)
    if not all(value.is_finite() for value in (x, y, width, height)):
        raise ValueError("Bounding box coordinates must be finite")
    if width <= 0 or height <= 0:
        raise ValueError("Bounding box width and height must be positive")
    return x, y, width, height


def _same_object(first: Box, second: Box) -> bool:
    x1, y1, width1, height1 = first
    x2, y2, width2, height2 = second
    intersection_width = min(x1 + width1, x2 + width2) - max(x1, x2)
    intersection_height = min(y1 + height1, y2 + height2) - max(y1, y2)
    if intersection_width <= 0 or intersection_height <= 0:
        return False

    intersection = intersection_width * intersection_height
    union = width1 * height1 + width2 * height2 - intersection
    return intersection > IOU_THRESHOLD * union


def _merge_sample(sample: SampleView, source_fields: list[str]) -> list[fo.Detection]:
    kept_boxes: list[Box] = []
    kept_detections: list[fo.Detection] = []
    for field in source_fields:
        labels = sample[field]
        if labels is None:
            continue
        new_boxes: list[Box] = []
        for detection in labels.detections:
            if VERIFIED_TAG not in (detection.tags or ()):
                continue
            try:
                box = _box(detection)
            except ValueError as error:
                raise ValueError(
                    f"Sample {sample.id}, field {field!r}, detection {detection.id}: {error}"
                ) from error
            if not any(_same_object(box, earlier) for earlier in kept_boxes):
                new_boxes.append(box)
                kept_detections.append(detection)
        kept_boxes.extend(new_boxes)
    return kept_detections


def merge_label_sets(
    dataset_name: str, source_fields: list[str], destination: str
) -> int:
    """Write verified detections to a new field and return the number copied."""
    if not source_fields or any(not field.strip() for field in source_fields):
        raise ValueError("Supply a nonempty array of source label field names")
    if len(set(source_fields)) != len(source_fields):
        raise ValueError("Source label field names must be unique")
    if not destination.strip() or "." in destination or "\x00" in destination:
        raise ValueError("The combined label set must name one top-level field")

    logger.info(
        "Starting label-set merge on dataset %r from %r into %r",
        dataset_name,
        source_fields,
        destination,
    )
    finished = Event()
    samples_written = 0
    phase = "loading and validating source fields"

    def report_progress() -> None:
        while not finished.wait(PROGRESS_INTERVAL_SECONDS):
            logger.info(
                "Label-set merge progress on dataset %r: %s (%d samples written)",
                dataset_name,
                phase,
                samples_written,
            )

    reporter = Thread(
        target=report_progress, name="label-set-merge-progress", daemon=True
    )
    dataset = None
    staging_field = None
    count = 0
    reporter.start()
    try:
        import fiftyone as fo
        from bson import ObjectId
        from fiftyone.core.odm.utils import validate_field_name

        dataset = fo.load_dataset(dataset_name)
        if dataset.media_type == "group":
            raise ValueError("Label-set merge requires a dataset without group slices")
        validate_field_name(destination, media_type=dataset.media_type)
        if destination in dataset.get_field_schema():
            raise ValueError(f"Destination field already exists: {destination!r}")
        detection_fields = dataset.get_field_schema(embedded_doc_type=fo.Detections)
        for field in source_fields:
            if field not in detection_fields:
                raise ValueError(
                    f"Source field must contain FiftyOne Detections: {field!r}"
                )

        phase = "writing staged labels"
        view = dataset.select_fields(source_fields)
        staging_field = "label_merge_" + uuid4().hex
        dataset.add_sample_field(
            staging_field, fo.EmbeddedDocumentField, embedded_doc_type=fo.Detections
        )
        for samples in batched(view.iter_samples(), 256):
            updates = {}
            for sample in samples:
                copies = []
                for detection in _merge_sample(sample, source_fields):
                    duplicate = detection.copy()
                    duplicate.id = str(ObjectId())
                    copies.append(duplicate)
                # Include empty samples so a retry replaces any values from a
                # rename that stopped before FiftyOne published the field schema.
                updates[sample.id] = (
                    fo.Detections(detections=copies) if copies else None
                )
                count += len(copies)
            dataset.set_values(staging_field, updates, key_field="id")
            samples_written += len(samples)
        phase = "publishing the combined field"
        dataset.reload()
        dataset.rename_sample_field(staging_field, destination)
    except BaseException:
        logger.exception(
            "Label-set merge failed on dataset %r during %s",
            dataset_name,
            phase,
        )
        if dataset is not None and staging_field is not None:
            phase = "cleaning up the staged field"
            try:
                dataset.delete_sample_field(staging_field, error_level=2)
            except Exception:
                logger.exception(
                    "Could not clean up label-merge field %r", staging_field
                )
        raise
    finally:
        finished.set()
        reporter.join()
    logger.info(
        "Completed label-set merge on dataset %r: copied %d verified detections to %r",
        dataset_name,
        count,
        destination,
    )
    return count


def main(argv: list[str] | None = None) -> None:
    """Read workflow arguments and merge label sets in the configured database."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, help="FiftyOne dataset name")
    parser.add_argument(
        "--source-label-sets", required=True, help="Ordered JSON array of field names"
    )
    parser.add_argument("--combined-label-set", required=True, help="New field name")
    args = parser.parse_args(argv)
    try:
        sources = json.loads(args.source_label_sets)
    except json.JSONDecodeError:
        parser.error("--source-label-sets must be a JSON array of strings")
    if (
        not isinstance(sources, list)
        or not sources
        or not all(isinstance(field, str) and field.strip() for field in sources)
    ):
        parser.error("--source-label-sets must be a nonempty JSON array of field names")
    if not os.environ.get("FIFTYONE_DATABASE_URI"):
        parser.error("FIFTYONE_DATABASE_URI is required to select the review database")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    merge_label_sets(args.dataset, sources, args.combined_label_set)


if __name__ == "__main__":
    main()
