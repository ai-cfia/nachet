"""Repair normalized FiftyOne boxes after an explicit dataset audit."""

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
    audit_dataset,
    parse_label_fields,
    resolve_label_fields,
)

logger = logging.getLogger(__name__)


def repair_bounding_boxes(
    dataset_name: str,
    label_fields: list[str],
    *,
    issue_tag: str = DEFAULT_ISSUE_TAG,
) -> dict[str, int]:
    """Clip repairable normalized boxes, refusing all writes if one is unsafe."""
    before = audit_dataset(
        dataset_name,
        label_fields,
        tag_issues=True,
        issue_tag=issue_tag,
    )
    if before["unrepairable_boxes"]:
        raise ValueError(
            "Bounding-box repair refused: "
            f"{before['unrepairable_boxes']} unrepairable boxes require manual "
            "review; no boxes were corrected"
        )
    if not before["repairable_boxes"]:
        logger.info("No repairable bounding boxes found on dataset %r", dataset_name)
        return {"repaired_boxes": 0}

    dataset = fo.load_dataset(dataset_name)
    fields = resolve_label_fields(dataset, label_fields)
    view = dataset.select_fields(fields)
    repaired = 0
    for samples in batched(view.iter_samples(), 256):
        updates: dict[str, dict[Any, Any]] = {}
        for sample in samples:
            for field in fields:
                labels = sample.get_field(field)
                if labels is None:
                    continue
                changed = False
                for detection in labels.detections:
                    inspection = inspect_bounding_box(
                        getattr(detection, "bounding_box", None),
                        width_limit=1,
                        height_limit=1,
                    )
                    if inspection.is_valid:
                        continue
                    if inspection.clipped_bbox is None:
                        raise ValueError(
                            "Bounding box changed after the repair preflight for "
                            f"sample {sample.id}, field {field!r}; no partial repair "
                            "can be completed"
                        )
                    detection.bounding_box = [
                        float(value) for value in inspection.clipped_bbox
                    ]
                    if issue_tag in (detection.tags or ()):
                        detection.tags = [
                            tag for tag in detection.tags if tag != issue_tag
                        ]
                    repaired += 1
                    changed = True
                if changed:
                    updates.setdefault(field, {})[sample.id] = labels
        for field, values in updates.items():
            dataset.set_values(field, values, key_field="id")

    after = audit_dataset(dataset_name, fields)
    if after["invalid_boxes"]:
        raise RuntimeError(
            f"Bounding-box repair left {after['invalid_boxes']} invalid boxes"
        )
    logger.info(
        "Repaired %d bounding boxes on dataset %r in fields %s",
        repaired,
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
        help="JSON array of Detections fields; [] repairs every Detections field",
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
