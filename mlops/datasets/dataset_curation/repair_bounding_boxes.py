"""Repair only FiftyOne detections carrying the configured audit issue tag."""

from __future__ import annotations

import argparse
import json
import logging
import os
from itertools import batched
from typing import Any

import fiftyone as fo

from dataset_release.bounding_box import inspect_bounding_box

from .audit_dataset import (
    DEFAULT_ISSUE_TAG,
    parse_label_fields,
    resolve_label_fields,
)

logger = logging.getLogger(__name__)

REPAIRED_TAG = "bbox-repaired"


def repair_bounding_boxes(
    dataset_name: str,
    label_fields: list[str],
    *,
    issue_tag: str = DEFAULT_ISSUE_TAG,
) -> dict[str, int]:
    """Preflight tagged boxes once, then clip them without re-auditing the dataset."""
    if not dataset_name.strip():
        raise ValueError("Dataset name must not be empty")
    if not issue_tag.strip() or "." in issue_tag or "\x00" in issue_tag:
        raise ValueError("Issue tag must be a nonempty FiftyOne label tag")
    if issue_tag == REPAIRED_TAG:
        raise ValueError(
            f"Issue tag must differ from the repaired tag {REPAIRED_TAG!r}"
        )
    dataset = fo.load_dataset(dataset_name)
    if dataset.media_type == "group":
        raise ValueError("Bounding-box repair requires a dataset without group slices")
    fields = resolve_label_fields(dataset, label_fields)
    # Match samples, not filtered label lists, so writes retain untagged detections.
    view = dataset.match_labels(tags=[issue_tag], fields=fields).select_fields(fields)
    updates: dict[str, dict[Any, Any]] = {}
    corrections: list[tuple[Any, list[float] | None]] = []
    for sample in view.iter_samples():
        for field in fields:
            labels = sample.get_field(field)
            if labels is None:
                continue
            for detection in labels.detections:
                if issue_tag not in (detection.tags or ()):
                    continue
                inspection = inspect_bounding_box(
                    getattr(detection, "bounding_box", None),
                    width_limit=1,
                    height_limit=1,
                )
                if not inspection.is_valid and inspection.clipped_bbox is None:
                    reasons = "; ".join(
                        violation.message for violation in inspection.violations
                    )
                    raise ValueError(
                        "Bounding-box repair refused: unrepairable tagged box in "
                        f"sample {sample.id}, field {field!r}, "
                        f"detection {detection.id}; bbox={inspection.raw_bbox!r}; "
                        f"{reasons}; no boxes were corrected"
                    )
                clipped = (
                    [float(value) for value in inspection.clipped_bbox]
                    if inspection.clipped_bbox is not None
                    else None
                )
                corrections.append((detection, clipped))
                updates.setdefault(field, {})[sample.id] = labels

    if not corrections:
        logger.info(
            "No detections tagged %r found on dataset %r in fields %s",
            issue_tag,
            dataset_name,
            fields,
        )
        return {"repaired_boxes": 0}

    repaired = 0
    for detection, clipped in corrections:
        if clipped is not None:
            detection.bounding_box = clipped
            repaired += 1
            tags = [tag for tag in detection.tags if tag != issue_tag]
            if REPAIRED_TAG not in tags:
                tags.append(REPAIRED_TAG)
            detection.tags = tags
        else:
            detection.tags = [tag for tag in detection.tags if tag != issue_tag]
    for field, values in updates.items():
        for batch in batched(values.items(), 256):
            dataset.set_values(field, dict(batch), key_field="id")
    logger.info(
        "Repaired %d tagged bounding boxes and cleared %d already-valid issue tags "
        "on dataset %r in fields %s",
        repaired,
        len(corrections) - repaired,
        dataset_name,
        fields,
    )
    return {"repaired_boxes": repaired}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument(
        "--label-fields",
        default="[]",
        help="JSON array of Detections fields; [] checks tags in every Detections field",
    )
    parser.add_argument("--issue-tag", default=DEFAULT_ISSUE_TAG)
    args = parser.parse_args(argv)
    if not os.environ.get("FIFTYONE_DATABASE_URI"):
        parser.error("FIFTYONE_DATABASE_URI is required to select the review database")
    try:
        fields = parse_label_fields(args.label_fields)
    except ValueError as error:
        parser.error(str(error))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    result = repair_bounding_boxes(args.dataset, fields, issue_tag=args.issue_tag)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
