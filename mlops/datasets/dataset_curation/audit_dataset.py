"""Audit FiftyOne splits and normalized boxes, optionally tagging invalid labels."""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import batched
from typing import Any

import fiftyone as fo

from dataset_release.bounding_box import inspect_bounding_box

logger = logging.getLogger(__name__)

VALID_SPLITS = ("train", "test", "validation")
VERIFIED_TAG = "verified"
DEFAULT_ISSUE_TAG = "bbox-needs-repair"
MAX_LOGGED_EXAMPLES = 20


@dataclass(frozen=True)
class BoundingBoxIssue:
    sample_id: str
    label_field: str
    detection_id: str
    detection_index: int
    label: str | None
    bbox: list[Any]
    reasons: tuple[str, ...]
    clipped_bbox: list[float] | None

    @property
    def repairable(self) -> bool:
        return self.clipped_bbox is not None

    def document(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "label_field": self.label_field,
            "detection_id": self.detection_id,
            "detection_index": self.detection_index,
            "label": self.label,
            "bbox": self.bbox,
            "reasons": list(self.reasons),
            "clipped_bbox": self.clipped_bbox,
        }


def detection_fields(dataset: Any) -> list[str]:
    """Return all FiftyOne Detections fields in stable order."""
    return sorted(dataset.get_field_schema(embedded_doc_type=fo.Detections))


def resolve_label_fields(dataset: Any, requested: Iterable[str]) -> list[str]:
    fields = list(dict.fromkeys(requested))
    available = detection_fields(dataset)
    if not fields:
        fields = available
    missing = [field for field in fields if field not in available]
    if missing:
        raise ValueError(
            f"Label fields must contain FiftyOne Detections: {missing!r}; "
            f"available fields={available!r}"
        )
    if not fields:
        raise ValueError("Dataset has no FiftyOne Detections fields to audit")
    return fields


def parse_label_fields(value: str) -> list[str]:
    try:
        fields = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError(
            "--label-fields must be a JSON array of field names"
        ) from error
    if not isinstance(fields, list) or any(
        not isinstance(field, str) or not field.strip() for field in fields
    ):
        raise ValueError("--label-fields must be a JSON array of field names")
    return fields


def _sample_split(sample: Any) -> Any:
    try:
        return sample.get_field("split")
    except (AttributeError, KeyError):
        return None


def _eligible_for_splits(sample: Any, label_field: str) -> bool:
    try:
        species = sample.get_field("source_species")
    except (AttributeError, KeyError):
        species = None
    labels = sample.get_field(label_field)
    return (
        isinstance(species, str)
        and bool(species.strip())
        and labels is not None
        and any(
            VERIFIED_TAG in (detection.tags or ()) for detection in labels.detections
        )
    )


def _tagged(labels: Any, issue_tag: str, indexes: set[int]) -> bool:
    changed = False
    for index in indexes:
        detection = labels.detections[index]
        tags = list(detection.tags or ())
        if issue_tag not in tags:
            detection.tags = [*tags, issue_tag]
            changed = True
    return changed


def audit_dataset(
    dataset_name: str,
    label_fields: Iterable[str] = (),
    *,
    split_label_field: str | None = None,
    tag_issues: bool = False,
    issue_tag: str = DEFAULT_ISSUE_TAG,
) -> dict[str, Any]:
    """Audit normalized boxes and existing splits, optionally tagging bad labels."""
    if not dataset_name.strip():
        raise ValueError("Dataset name must not be empty")
    if not issue_tag.strip() or "." in issue_tag or "\x00" in issue_tag:
        raise ValueError("Issue tag must be a nonempty FiftyOne label tag")
    dataset = fo.load_dataset(dataset_name)
    if dataset.media_type == "group":
        raise ValueError("Dataset audit requires a dataset without group slices")
    fields = resolve_label_fields(dataset, label_fields)
    if split_label_field and split_label_field not in fields:
        raise ValueError(
            f"Split label field must be included in the box audit: "
            f"{split_label_field!r}"
        )

    issues: list[BoundingBoxIssue] = []
    reason_counts = Counter()
    detections_scanned = 0
    samples_scanned = 0
    split_counts = Counter()
    invalid_split_counts = Counter()
    eligible_split_counts = Counter()
    eligible_samples = 0
    schema = dataset.get_field_schema()
    selected_fields = fields + [
        field for field in ("split", "source_species") if field in schema
    ]
    view = dataset.select_fields(selected_fields)
    for samples in batched(view.iter_samples(), 256):
        tag_updates: dict[str, dict[Any, Any]] = {}
        for sample in samples:
            samples_scanned += 1
            split = _sample_split(sample)
            split_counts["<missing>" if split is None else repr(split)] += 1
            if split is not None and split not in VALID_SPLITS:
                invalid_split_counts[repr(split)] += 1
            if split_label_field and _eligible_for_splits(sample, split_label_field):
                eligible_samples += 1
                eligible_split_counts[
                    "<missing>" if split is None else repr(split)
                ] += 1
            for field in fields:
                labels = sample.get_field(field)
                if labels is None:
                    continue
                invalid_indexes = set()
                for index, detection in enumerate(labels.detections):
                    detections_scanned += 1
                    inspection = inspect_bounding_box(
                        getattr(detection, "bounding_box", None),
                        width_limit=1,
                        height_limit=1,
                    )
                    if inspection.is_valid:
                        continue
                    bbox = inspection.raw_bbox
                    reasons = tuple(
                        violation.message for violation in inspection.violations
                    )
                    clipped = (
                        [float(value) for value in inspection.clipped_bbox]
                        if inspection.clipped_bbox is not None
                        else None
                    )
                    reason_counts.update(reasons)
                    issue = BoundingBoxIssue(
                        sample_id=str(sample.id),
                        label_field=field,
                        detection_id=str(getattr(detection, "id", "<missing>")),
                        detection_index=index,
                        label=getattr(detection, "label", None),
                        bbox=bbox,
                        reasons=reasons,
                        clipped_bbox=clipped,
                    )
                    issues.append(issue)
                    invalid_indexes.add(index)
                if (
                    tag_issues
                    and invalid_indexes
                    and _tagged(labels, issue_tag, invalid_indexes)
                ):
                    tag_updates.setdefault(field, {})[sample.id] = labels
        if tag_updates:
            for field, updates in tag_updates.items():
                dataset.set_values(field, updates, key_field="id")

    repairable = sum(issue.repairable for issue in issues)
    report = {
        "dataset": dataset_name,
        "label_fields": fields,
        "samples_scanned": samples_scanned,
        "detections_scanned": detections_scanned,
        "invalid_boxes": len(issues),
        "repairable_boxes": repairable,
        "unrepairable_boxes": len(issues) - repairable,
        "issues_by_reason": dict(sorted(reason_counts.items())),
        "split_counts": dict(split_counts),
        "invalid_split_counts": dict(invalid_split_counts),
        "split_label_field": split_label_field,
        "eligible_split_samples": eligible_samples,
        "eligible_split_counts": dict(eligible_split_counts),
        "tagged_issues": bool(tag_issues and issues),
        "issue_tag": issue_tag,
        "examples": [issue.document() for issue in issues[:MAX_LOGGED_EXAMPLES]],
    }
    logger.info(
        "Dataset audit complete for %r: fields=%s samples=%d detections=%d "
        "invalid_boxes=%d repairable=%d unrepairable=%d issues_by_reason=%s",
        dataset_name,
        fields,
        samples_scanned,
        detections_scanned,
        len(issues),
        repairable,
        len(issues) - repairable,
        dict(reason_counts),
    )
    logger.info(
        "Dataset split audit for %r: field=%r eligible_samples=%d "
        "all_split_values=%s invalid_split_values=%s eligible_split_values=%s",
        dataset_name,
        split_label_field,
        eligible_samples,
        dict(split_counts),
        dict(invalid_split_counts),
        dict(eligible_split_counts),
    )
    for issue in issues[:MAX_LOGGED_EXAMPLES]:
        logger.error(
            "Dataset audit issue: %s", json.dumps(issue.document(), sort_keys=True)
        )
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument(
        "--label-fields",
        default="[]",
        help="JSON array of Detections fields; [] audits every Detections field",
    )
    parser.add_argument("--split-label-field", default="")
    parser.add_argument(
        "--tag-issues",
        choices=("true", "false"),
        default="false",
    )
    parser.add_argument("--issue-tag", default=DEFAULT_ISSUE_TAG)
    parser.add_argument(
        "--fail-on-issues",
        choices=("true", "false"),
        default="true",
    )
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
    report = audit_dataset(
        args.dataset,
        fields,
        split_label_field=args.split_label_field or None,
        tag_issues=args.tag_issues == "true",
        issue_tag=args.issue_tag,
    )
    print(json.dumps(report, sort_keys=True))
    if args.fail_on_issues == "true" and report["invalid_boxes"]:
        raise SystemExit(
            f"Dataset audit failed: {report['invalid_boxes']} invalid bounding "
            f"boxes ({report['repairable_boxes']} repairable, "
            f"{report['unrepairable_boxes']} unrepairable)"
        )


if __name__ == "__main__":
    main()
