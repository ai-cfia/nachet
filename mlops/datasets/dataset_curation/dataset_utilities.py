"""Validate options for the optional dataset utilities Argo workflow steps."""

from __future__ import annotations

import argparse
import json
import logging
import os

from .assign_splits import DEFAULT_PERCENTAGES, DEFAULT_SEED, parse_percentages
from .audit_dataset import DEFAULT_ISSUE_TAG, parse_label_fields
from .repair_bounding_boxes import REPAIRED_TAG

logger = logging.getLogger(__name__)


def validate_parameters(
    *,
    dataset: str,
    merge_enabled: bool,
    split_enabled: bool,
    source_label_sets: str,
    combined_label_set: str,
    split_label_set: str,
    percentages: str,
    seed: str,
    audit_enabled: bool = False,
    repair_boxes_enabled: bool = False,
    audit_label_sets: str = "[]",
    audit_split_label_set: str = "",
    audit_tag_issues: bool = False,
    box_issue_tag: str = DEFAULT_ISSUE_TAG,
) -> None:
    """Reject invalid workflow combinations before any dataset mutation."""
    if not dataset.strip():
        raise ValueError("Dataset name must not be empty")
    if (
        not audit_enabled
        and not repair_boxes_enabled
        and not merge_enabled
        and not split_enabled
    ):
        raise ValueError("Enable audit, repair, merge, or split")
    if audit_enabled or repair_boxes_enabled:
        parse_label_fields(audit_label_sets)
        if not box_issue_tag.strip() or "." in box_issue_tag or "\x00" in box_issue_tag:
            raise ValueError("Box issue tag must be nonempty and name a label tag")
        if repair_boxes_enabled and box_issue_tag == REPAIRED_TAG:
            raise ValueError(
                f"Box issue tag must differ from the repaired tag {REPAIRED_TAG!r}"
            )
    if audit_enabled:
        if audit_split_label_set and not audit_split_label_set.strip():
            raise ValueError("Audit split label set must not be blank")
    if merge_enabled:
        try:
            sources = json.loads(source_label_sets)
        except json.JSONDecodeError as error:
            raise ValueError("--source-label-sets must be a JSON array") from error
        if (
            not isinstance(sources, list)
            or not sources
            or not all(isinstance(field, str) and field.strip() for field in sources)
        ):
            raise ValueError(
                "--source-label-sets must be a nonempty JSON array of field names"
            )
        if len(set(sources)) != len(sources):
            raise ValueError("Source label field names must be unique")
        if (
            not combined_label_set.strip()
            or "." in combined_label_set
            or "\x00" in combined_label_set
        ):
            raise ValueError("The combined label set must name one top-level field")
        if combined_label_set in sources:
            raise ValueError("The combined label set must not be a source field")
    if split_enabled:
        target_field = combined_label_set if merge_enabled else split_label_set
        if not target_field.strip():
            raise ValueError(
                "Split-only runs require --split-label-set; combined runs use "
                "--combined-label-set"
            )
        parse_percentages(percentages)
        if not seed.strip():
            raise ValueError("Randomization seed must not be empty")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--audit-enabled", choices=("true", "false"), default="false")
    parser.add_argument(
        "--repair-boxes-enabled", choices=("true", "false"), default="false"
    )
    parser.add_argument("--audit-label-sets", default="[]")
    parser.add_argument("--audit-split-label-set", default="")
    parser.add_argument(
        "--audit-tag-issues", choices=("true", "false"), default="false"
    )
    parser.add_argument("--box-issue-tag", default=DEFAULT_ISSUE_TAG)
    parser.add_argument("--merge-enabled", choices=("true", "false"), required=True)
    parser.add_argument("--split-enabled", choices=("true", "false"), required=True)
    parser.add_argument("--source-label-sets", default="[]")
    parser.add_argument("--combined-label-set", default="")
    parser.add_argument("--split-label-set", default="")
    parser.add_argument("--percentages", default=DEFAULT_PERCENTAGES)
    parser.add_argument("--seed", default=DEFAULT_SEED)
    args = parser.parse_args(argv)
    if not os.environ.get("FIFTYONE_DATABASE_URI"):
        parser.error("FIFTYONE_DATABASE_URI is required to select the review database")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        validate_parameters(
            dataset=args.dataset,
            audit_enabled=args.audit_enabled == "true",
            repair_boxes_enabled=args.repair_boxes_enabled == "true",
            audit_label_sets=args.audit_label_sets,
            audit_split_label_set=args.audit_split_label_set,
            audit_tag_issues=args.audit_tag_issues == "true",
            box_issue_tag=args.box_issue_tag,
            merge_enabled=args.merge_enabled == "true",
            split_enabled=args.split_enabled == "true",
            source_label_sets=args.source_label_sets,
            combined_label_set=args.combined_label_set,
            split_label_set=args.split_label_set,
            percentages=args.percentages,
            seed=args.seed,
        )
    except ValueError as error:
        parser.error(str(error))
    split_target = (
        args.combined_label_set
        if args.merge_enabled == "true"
        else args.split_label_set
    )
    if args.split_enabled == "true":
        logger.info(
            "Validated dataset utilities parameters for dataset %r: merge=%s, "
            "split=%s, audit=%s, repair=%s, split target=%r, percentages=%s, seed=%r",
            args.dataset,
            args.merge_enabled,
            args.split_enabled,
            args.audit_enabled,
            args.repair_boxes_enabled,
            split_target,
            args.percentages,
            args.seed,
        )
    else:
        logger.info(
            "Validated dataset utilities parameters for dataset %r: merge=%s, "
            "split=%s, audit=%s, repair=%s",
            args.dataset,
            args.merge_enabled,
            args.split_enabled,
            args.audit_enabled,
            args.repair_boxes_enabled,
        )


if __name__ == "__main__":
    main()
