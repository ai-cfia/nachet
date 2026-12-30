"""Export reviewed COCO and prepare a release without copying image media."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Sequence
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import fiftyone as fo
from loguru import logger

from .bounding_box import inspect_bounding_box
from .contract import (
    ImageMembership,
    ReleaseSpec,
    ReviewedCoco,
    Source,
)


def path_identity(path: str) -> str:
    """Normalize path separators while retaining the complete exported image path."""
    # Normalize separators only; this cannot recover paths rewritten by an export.
    # Membership must use the actual COCO file_name, including any directories.
    return path.replace("\\", "/")


def remap_coco(
    coco: dict[str, Any], memberships: Iterable[ImageMembership]
) -> ReviewedCoco:
    """Join COCO images to memberships by complete paths and assign blob keys.

    Preserve IDs and labels in a copy of the input. Reject duplicate or unmatched
    paths and conflicting hashes, splits, or provenance before validating COCO.
    """
    by_path = {}
    for member in memberships:
        key = path_identity(member.file_name)
        if key in by_path:
            raise ValueError(f"Duplicate membership path: {member.file_name}")
        by_path[key] = member

    result = deepcopy(coco)
    used = set()
    for image in result["images"]:
        key = path_identity(image["file_name"])
        if key not in by_path:
            raise ValueError(
                f"Missing membership for COCO image: {image['file_name']}. "
                "Membership file_name must match the exported COCO file_name. "
                "To match original FiftyOne filepaths, export labels only with "
                "Absolute paths enabled (abs_paths=True)."
            )
        if key in used:
            raise ValueError(f"Duplicate COCO image path: {image['file_name']}")
        used.add(key)
        member = by_path[key]
        if "sha256" in image and image["sha256"] != member.sha256:
            raise ValueError("COCO image SHA-256 differs from membership")
        if "split" in image and image["split"] != member.split:
            raise ValueError("COCO image split differs from membership")
        filename = key.rsplit("/", 1)[-1]
        match = re.fullmatch(r"([a-f0-9]{64})\.png", filename)
        if match and match[1] != member.sha256:
            raise ValueError("COCO image filename hash differs from membership")
        sources = [source.model_dump(mode="json") for source in member.sources]
        if image.get("sources"):
            existing_sources = [
                Source.model_validate(source) for source in image["sources"]
            ]
            if member.sources and existing_sources != member.sources:
                raise ValueError("COCO image sources differ from membership")
            sources = image["sources"]
        image.update(
            file_name=f"png/detection/{member.sha256}.png",
            sha256=member.sha256,
            split=member.split,
            sources=sources,
        )
    if used != by_path.keys():
        raise ValueError("Membership contains images missing from the COCO export")
    return ReviewedCoco.model_validate(result)


def sample_field(sample: Any, field: str) -> Any:
    """Read an optional FiftyOne field, returning None when it is unavailable."""
    try:
        return sample.get_field(field)
    except (AttributeError, KeyError):
        return None


def validate_fiftyone_detection(
    sample: Any,
    label_field: str,
    detection: Any,
    width: int,
    height: int,
) -> None:
    """Give operators actionable coordinates before FiftyOne exports to COCO."""
    raw_bbox = getattr(detection, "bounding_box", None)
    detection_id = getattr(detection, "id", None)
    label = getattr(detection, "label", None)
    context = (
        f"FiftyOne sample {sample.id}, label_field={label_field!r}, "
        f"detection {detection_id!s}, label={label!r}"
    )
    inspection = inspect_bounding_box(raw_bbox, width_limit=1, height_limit=1)
    if inspection.is_valid:
        return
    coordinates = inspection.coordinates
    pixel_box = (
        [
            float(coordinates[0] * width),
            float(coordinates[1] * height),
            float(coordinates[2] * width),
            float(coordinates[3] * height),
        ]
        if coordinates is not None and all(value.is_finite() for value in coordinates)
        else None
    )
    clipped = (
        [float(value) for value in inspection.clipped_bbox]
        if inspection.clipped_bbox is not None
        else None
    )
    reasons = "; ".join(violation.message for violation in inspection.violations)
    raise ValueError(
        f"{context}: invalid normalized_bbox={inspection.raw_bbox!r}, "
        f"pixel_bbox={pixel_box!r}, image_size=({width}, {height}), "
        f"suggested_clipped_bbox={clipped!r}; {reasons}"
    )


def image_digest(filepath: str, stored_digest: Any) -> str:
    """Use the stored digest, a hash filename, or the exact local file bytes.

    Reject a stored digest that conflicts with a hash filename. Hash file bytes
    only when neither stored identity is available, without decoding the image.
    """
    filename = path_identity(filepath).rsplit("/", 1)[-1]
    match = re.fullmatch(r"([a-f0-9]{64})\.png", filename)
    if stored_digest is not None:
        if match and match[1] != stored_digest:
            raise ValueError("FiftyOne SHA-256 differs from the image filename")
        return stored_digest
    if match:
        return match[1]
    # Generic local filenames need their exact bytes hashed, without re-encoding.
    with Path(filepath).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def export_collection(
    collection: Any,
    label_field: str,
    *,
    label_tag: str | None = None,
    sha256_field: str = "sha256",
    split_field: str = "split",
    sources_field: str = "sources",
    progress: Callable[[int, int, str], None] | None = None,
) -> tuple[ReviewedCoco, list[ImageMembership]]:
    """Export reviewed labels and memberships from a FiftyOne dataset or view.

    Use absolute paths and labels-only COCO, leaving media and documents unchanged.
    With a label tag, keep matching detections and the images containing them.
    Otherwise every sample needs Detections, empty for reviewed negatives.
    Return memberships in COCO image order with the provenance retained by
    remapping, ready for database preparation.
    """
    # Offline remapping and publishing never import FiftyOne.
    if collection.get_field(label_field, embedded_doc_type=fo.Detections) is None:
        raise ValueError("The reviewed label field must contain FiftyOne Detections")
    if label_tag is not None:
        tag = fo.ViewField.literal(label_tag)
        collection = collection.filter_labels(
            label_field, fo.ViewField("tags").contains([tag]), only_matches=True
        )
    total_samples = len(collection)
    scanned_samples = 0
    if progress is not None:
        progress(total_samples, 0, "loading FiftyOne samples")
    memberships = []
    valid_sample_ids = []
    image_dimensions = {}
    annotation_count = 0
    skipped_without_valid_split = 0
    species_with_splits = set()
    split_counts = {"train": 0, "validation": 0, "test": 0}
    for sample in collection.iter_samples():
        if progress is not None:
            progress(total_samples, scanned_samples, f"scan sample_id={sample.id}")
        split = sample_field(sample, split_field)
        if not isinstance(split, str) or split not in split_counts:
            skipped_without_valid_split += 1
            scanned_samples += 1
            if progress is not None:
                progress(
                    total_samples,
                    scanned_samples,
                    f"skipped sample_id={sample.id}: no valid {split_field}",
                )
            continue
        filepath = sample.filepath
        metadata = getattr(sample, "metadata", None)
        width = getattr(metadata, "width", None)
        height = getattr(metadata, "height", None)
        if (
            not isinstance(width, int)
            or isinstance(width, bool)
            or width < 1
            or not isinstance(height, int)
            or isinstance(height, bool)
            or height < 1
        ):
            raise ValueError(
                f"FiftyOne sample {sample.id} needs saved image metadata "
                "with positive width and height; media files are not assumed "
                "to be mounted in the export job"
            )
        image_dimensions[path_identity(filepath)] = (width, height)
        detections = sample_field(sample, label_field)
        if detections is None:
            raise ValueError(
                "Each sample needs reviewed detections; use empty Detections "
                "for a reviewed negative image"
            )
        for detection in detections.detections:
            validate_fiftyone_detection(sample, label_field, detection, width, height)
        valid_sample_ids.append(sample.id)
        split_counts[split] += 1
        source_species = sample_field(sample, "source_species")
        if isinstance(source_species, str) and source_species.strip():
            species_with_splits.add(source_species.strip())
        annotation_count += len(detections.detections)
        sources = sample_field(sample, sources_field)
        if sources is None:
            sources = [
                {"original_path": filepath, "fiftyone_sample_id": str(sample.id)}
            ]
        memberships.append(
            ImageMembership(
                file_name=filepath,
                sha256=image_digest(filepath, sample_field(sample, sha256_field)),
                split=split,
                sources=sources,
            )
        )
        scanned_samples += 1
        if progress is not None:
            progress(
                total_samples,
                scanned_samples,
                f"validated sample_id={sample.id}",
            )
    logger.info(
        "FiftyOne release selection: species_with_splits={}, split_counts={}, "
        "releasable_samples={}, skipped_without_valid_split={}",
        len(species_with_splits),
        ",".join(f"{split}:{split_counts[split]}" for split in split_counts),
        len(valid_sample_ids),
        skipped_without_valid_split,
    )
    if skipped_without_valid_split:
        logger.warning(
            "Skipped {} selected samples without a valid {} value; they cannot be "
            "released. Run dataset-utilities assign-splits and check source_species "
            "for excluded samples if they should be included",
            skipped_without_valid_split,
            split_field,
        )
    if (
        label_tag is not None
        and not annotation_count
        and not skipped_without_valid_split
    ):
        raise ValueError(
            f"No detections in {label_field!r} have the label tag {label_tag!r}"
        )
    if not valid_sample_ids:
        raise ValueError(
            f"No selected samples have a valid {split_field!r}; run the "
            "dataset-utilities assign-splits step for the selected label field "
            "before releasing, and check source_species for excluded samples"
        )
    if skipped_without_valid_split:
        collection = collection.select(valid_sample_ids)
    with TemporaryDirectory(prefix="nachet-coco-") as temporary:
        labels = Path(temporary) / "coco.json"
        if progress is not None:
            progress(
                total_samples,
                scanned_samples,
                f"writing COCO for {len(valid_sample_ids)} releasable samples",
            )
        collection.export(
            dataset_type=fo.types.COCODetectionDataset,
            label_field=label_field,
            labels_path=str(labels),
            export_media=False,
            abs_paths=True,
            extra_attrs=True,
        )
        coco = json.loads(labels.read_text(encoding="utf-8"))
    if progress is not None:
        progress(
            total_samples,
            scanned_samples,
            f"validating COCO images={len(coco.get('images', []))} "
            f"annotations={len(coco.get('annotations', []))}",
        )
    for image in coco.get("images", []):
        dimensions = image_dimensions.get(path_identity(image["file_name"]))
        if dimensions is None or dimensions != (
            image.get("width"),
            image.get("height"),
        ):
            raise ValueError(
                "COCO export dimensions differ from saved FiftyOne image metadata"
            )
    if len(coco.get("annotations", [])) != annotation_count:
        raise ValueError(
            "COCO export did not retain every reviewed detection; check the "
            "FiftyOne class definitions and pause edits during export"
        )
    reviewed = remap_coco(coco, memberships)
    # FiftyOne may export images in a different order from iter_samples(). Join
    # by the original full path before handing ordered records to the catalog.
    by_path = {path_identity(member.file_name): member for member in memberships}
    ordered = [
        by_path[path_identity(image["file_name"])].model_copy(
            update={"sources": reviewed.images[index].sources}
        )
        for index, image in enumerate(coco["images"])
    ]
    if progress is not None:
        progress(
            total_samples,
            scanned_samples,
            f"COCO remapped images={len(reviewed.images)} "
            f"annotations={len(reviewed.annotations)}",
        )
    return reviewed, ordered


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse dataset/view or offline COCO input for preparing an existing draft."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", required=True, help="Dataset bucket/container")
    parser.add_argument("--name", required=True, help="Existing draft release name")
    parser.add_argument(
        "--version", required=True, help="Existing draft release version"
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--dataset", help="FiftyOne dataset containing reviewed labels")
    source.add_argument("--coco", type=Path, help="Existing labels-only COCO JSON")
    parser.add_argument("--view", help="Saved reviewed FiftyOne view to export")
    parser.add_argument("--label-field", help="Field containing corrected detections")
    parser.add_argument(
        "--label-tag", help="Export only detections with this FiftyOne label tag"
    )
    parser.add_argument("--sha256-field", default="sha256")
    parser.add_argument("--split-field", default="split")
    parser.add_argument("--sources-field", default="sources")
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="Optionally generate JSON exports in a new folder",
    )
    args = parser.parse_args(argv)
    if args.dataset and not args.label_field:
        parser.error("--dataset requires --label-field")
    if args.coco and (args.view or args.label_field or args.label_tag is not None):
        parser.error("--coco cannot use --view, --label-field or --label-tag")
    if args.label_tag is not None and not args.label_tag.strip():
        parser.error("--label-tag must be non-empty")
    return args


async def prepare(args: argparse.Namespace, controller) -> ReleaseSpec:
    """Save reviewed labels and membership to an existing release draft.

    Export a FiftyOne collection or remap offline COCO using database membership.
    Optionally write generated JSON documents to a new output directory.
    """
    if args.output_dir and args.output_dir.exists():
        raise ValueError("Output folder already exists; choose a new folder")
    if args.dataset:
        _require_fiftyone_database_uri()
    # Fail before connecting to FiftyOne when the draft has not been registered.
    await controller.catalog.metadata(args.name, args.version)
    if args.dataset:
        spec = await prepare_fiftyone_collection(
            controller,
            args.name,
            args.version,
            args.dataset,
            args.label_field,
            view=args.view,
            label_tag=args.label_tag,
            sha256_field=args.sha256_field,
            split_field=args.split_field,
            sources_field=args.sources_field,
        )
    else:
        spec = await controller.prepare_coco(
            args.name, args.version, json.loads(args.coco.read_text(encoding="utf-8"))
        )
    if args.output_dir:
        args.output_dir.mkdir(parents=True)
        for document, filename in (
            ("coco", "coco.json"),
            ("spec", "dataset-release.json"),
        ):
            (args.output_dir / filename).write_bytes(
                await controller.export_json(args.name, args.version, document)
            )
    return spec


async def prepare_fiftyone_collection(
    controller,
    name: str,
    version: str,
    dataset_name: str,
    label_field: str,
    *,
    view: str | None = None,
    label_tag: str | None = None,
    sha256_field: str = "sha256",
    split_field: str = "split",
    sources_field: str = "sources",
) -> ReleaseSpec:
    """Export a FiftyOne collection and atomically prepare an existing draft."""
    coco, members = await export_fiftyone_collection(
        dataset_name,
        label_field,
        view=view,
        label_tag=label_tag,
        sha256_field=sha256_field,
        split_field=split_field,
        sources_field=sources_field,
    )
    await controller.catalog.prepare(name, version, coco, members)
    return await controller.catalog.spec(name, version)


async def export_fiftyone_collection(
    dataset_name: str,
    label_field: str,
    *,
    view: str | None = None,
    label_tag: str | None = None,
    sha256_field: str = "sha256",
    split_field: str = "split",
    sources_field: str = "sources",
    progress: Callable[[int, int, str], None] | None = None,
) -> tuple[ReviewedCoco, list[ImageMembership]]:
    """Load and validate reviewed labels without mutating release state."""
    _require_fiftyone_database_uri()

    collection = fo.load_dataset(dataset_name)
    if view:
        collection = collection.load_saved_view(view)
    coco, members = await asyncio.to_thread(
        export_collection,
        collection,
        label_field,
        label_tag=label_tag,
        sha256_field=sha256_field,
        split_field=split_field,
        sources_field=sources_field,
        progress=progress,
    )
    return coco, members


def _require_fiftyone_database_uri() -> None:
    """Refuse an implicit local FiftyOne database and disable telemetry."""
    if not os.environ.get("FIFTYONE_DATABASE_URI", "").strip():
        raise ValueError(
            "FIFTYONE_DATABASE_URI is required; refusing FiftyOne's implicit "
            "local database"
        )
    os.environ.setdefault("FIFTYONE_DO_NOT_TRACK", "true")


async def execute(args):
    """Run draft preparation with a registry connection and dispose of its engine."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from .registry import registry_engine
    from .release import DatasetController
    from .settings import Settings

    settings = Settings.from_environment()
    engine = registry_engine(settings.database_url, settings.registry_schema)
    try:
        controller = DatasetController(None, async_sessionmaker(engine), args.container)
        return await prepare(args, controller)
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    """Load environment settings, prepare the draft, and print its summary as JSON."""
    args = parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(os.environ.get("DATASET_ENV_FILE", ".env"))
    try:
        spec = asyncio.run(execute(args))
    except ImportError as error:
        raise SystemExit(
            "COCO preparation failed: run --dataset in an environment with FiftyOne "
            "installed, or use --coco with database membership"
        ) from error
    except (OSError, ValueError, KeyError, TypeError) as error:
        message = str(error)
        uri = os.environ.get("FIFTYONE_DATABASE_URI", "")
        if uri:
            message = message.replace(uri, "[redacted]")
        raise SystemExit(f"COCO preparation failed: {message}") from None
    except Exception as error:
        raise SystemExit(f"COCO preparation failed: {type(error).__name__}") from None
    print(
        json.dumps(
            {
                "name": spec.name,
                "version": spec.version,
                "status": "draft",
                "images": len(spec.coco.images),
                "annotations": len(spec.coco.annotations),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
