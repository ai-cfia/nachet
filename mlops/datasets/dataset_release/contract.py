"""The versioned release contract, independent of the backend and trainers."""

from __future__ import annotations

import hashlib
import json
import math
import re
import warnings
from collections import Counter
from datetime import date
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)

Split = Literal["train", "validation", "test"]
Identifier = Annotated[StrictInt, Field(ge=0)]
PositiveInt = Annotated[StrictInt, Field(gt=0)]
SHA256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ReleaseName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")]
Coordinate = Annotated[float, Field(strict=True, allow_inf_nan=False)]


def canonical_json(value: Any) -> bytes:
    """Serialize JSON deterministically as UTF-8, rejecting NaN and Infinity."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def sha256(data: bytes) -> str:
    """Return the lowercase SHA-256 digest of the exact supplied bytes."""
    return hashlib.sha256(data).hexdigest()


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Source(BaseModel):
    """Several source records can refer to the same image bytes."""

    model_config = ConfigDict(extra="allow", frozen=True)
    original_path: str = Field(min_length=1)
    collection_date: str | None = None
    species: str | None = None
    batch: str | None = None
    tray: str | None = None
    specimen_group: str | None = None


class CocoImage(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)
    id: Identifier
    file_name: str = Field(pattern=r"^png/detection/[a-f0-9]{64}\.png$")
    width: PositiveInt
    height: PositiveInt
    split: Split
    sources: list[Source] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_sha256(self) -> CocoImage:
        # Keep this optional extra absent on older releases so their serialized
        # specification and immutable request hash do not change on retries.
        if "sha256" in self.model_extra:
            digest = self.model_extra["sha256"]
            if (
                not isinstance(digest, str)
                or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or self.file_name != f"png/detection/{digest}.png"
            ):
                raise ValueError(
                    "COCO image SHA-256 does not match its blob key: "
                    f"id={self.id}, sha256={digest!r}, file_name={self.file_name!r}; "
                    "sha256 must be 64 lowercase hexadecimal characters matching "
                    "the filename"
                )
        return self


class CocoCategory(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)
    id: Identifier
    name: str = Field(min_length=1)


class CocoAnnotation(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)
    id: Identifier
    image_id: Identifier
    category_id: Identifier
    bbox: list[Coordinate] = Field(min_length=4, max_length=4)
    area: Annotated[float, Field(ge=0, strict=True, allow_inf_nan=False)] | None = None
    iscrowd: Annotated[StrictInt, Field(ge=0, le=1)] = 0


class ReviewedCoco(BaseModel):
    """COCO with explicit splits and optional provenance on each image."""

    model_config = ConfigDict(extra="allow", frozen=True)
    images: list[CocoImage] = Field(min_length=1)
    categories: list[CocoCategory] = Field(min_length=1)
    annotations: list[CocoAnnotation]

    @model_validator(mode="after")
    def validate_references(self) -> ReviewedCoco:
        """Reject invalid references while warning about known specimen leakage.

        Image paths must stay within one split. Cross-split specimen groups warn
        because independent sample splitting is supported. Extra COCO metadata
        must also serialize as finite JSON.
        """
        for name in ("images", "categories", "annotations"):
            items = getattr(self, name)
            seen = set()
            for item in items:
                if item.id in seen:
                    raise ValueError(f"Duplicate COCO IDs in {name}: id={item.id}")
                seen.add(item.id)
        category_names = {}
        for category in self.categories:
            if category.name in category_names:
                raise ValueError(
                    f"Category names must be unique: name={category.name!r}, "
                    f"category IDs={category_names[category.name]} and {category.id}"
                )
            category_names[category.name] = category.id
        images = {image.id: image for image in self.images}
        categories = {category.id for category in self.categories}
        image_splits: dict[str, CocoImage] = {}
        specimen_splits: dict[str, set[str]] = {}
        for image in self.images:
            if (
                image.file_name in image_splits
                and image_splits[image.file_name].split != image.split
            ):
                previous = image_splits[image.file_name]
                raise ValueError(
                    f"Image appears in different splits: {image.file_name!r}; "
                    f"id={previous.id} split={previous.split!r}, "
                    f"id={image.id} split={image.split!r}"
                )
            image_splits[image.file_name] = image
            for source in image.sources:
                if source.specimen_group:
                    specimen_splits.setdefault(source.specimen_group, set()).add(
                        image.split
                    )
        for specimen_group, splits in specimen_splits.items():
            if len(splits) > 1:
                warnings.warn(
                    "Known specimen group spans dataset splits; evaluation metrics "
                    f"may be inflated: {specimen_group!r} ({', '.join(sorted(splits))})",
                    UserWarning,
                    stacklevel=2,
                )
        for annotation in self.annotations:
            if (
                annotation.image_id not in images
                or annotation.category_id not in categories
            ):
                missing = []
                if annotation.image_id not in images:
                    missing.append(f"image_id={annotation.image_id}")
                if annotation.category_id not in categories:
                    missing.append(f"category_id={annotation.category_id}")
                raise ValueError(
                    f"Invalid reference in annotation {annotation.id}: "
                    f"not found in COCO: {', '.join(missing)}"
                )
            image = images[annotation.image_id]
            x, y, width, height = annotation.bbox
            if (
                not all(math.isfinite(value) for value in annotation.bbox)
                or min(x, y) < 0
                or min(width, height) <= 0
                or x + width > image.width
                or y + height > image.height
            ):
                reasons = [
                    reason
                    for invalid, reason in (
                        (
                            not all(math.isfinite(value) for value in annotation.bbox),
                            "coordinates must be finite",
                        ),
                        (x < 0, f"x={x!r} < 0"),
                        (y < 0, f"y={y!r} < 0"),
                        (width <= 0, f"width={width!r} <= 0"),
                        (height <= 0, f"height={height!r} <= 0"),
                        (
                            x + width > image.width,
                            f"x + width={x + width!r} > image.width={image.width}",
                        ),
                        (
                            y + height > image.height,
                            f"y + height={y + height!r} > image.height={image.height}",
                        ),
                    )
                    if invalid
                ]
                sample_ids = [
                    sample_id
                    for source in image.sources
                    if (
                        sample_id := (source.model_extra or {}).get(
                            "fiftyone_sample_id"
                        )
                    )
                    is not None
                ]
                raise ValueError(
                    f"Invalid bounding box in annotation {annotation.id}: "
                    f"image_id={image.id}, file_name={image.file_name!r}, "
                    f"image_size=({image.width}, {image.height}), "
                    f"bbox={annotation.bbox!r}, "
                    f"fiftyone_sample_ids={sample_ids!r}; " + "; ".join(reasons)
                )
        # Extra COCO metadata must also be portable, finite JSON.
        canonical_json(self.model_dump(mode="json"))
        return self


class ConversionRecipe(ContractModel):
    code_revision: str = Field(min_length=1)


class DatasetDescription(ContractModel):
    description: str | None = None
    dataset_cutoff_date: date | None = None
    previous_version: str | None = None


class ImageMembership(ContractModel):
    """An exported filename's PNG identity, split and provenance."""

    file_name: str = Field(min_length=1)
    sha256: SHA256
    split: Split
    sources: list[Source] = Field(default_factory=list)


class ReleaseDefinition(DatasetDescription):
    schema_version: Literal[2] = 2
    name: ReleaseName
    version: ReleaseName
    author: str = Field(min_length=1)
    conversion: ConversionRecipe
    generate_crops: StrictBool = False


class ReleaseSpec(ReleaseDefinition):
    coco: ReviewedCoco


class ReleaseMetadata(DatasetDescription):
    # None means unknown for releases published before metadata was recorded.
    has_bounding_boxes: StrictBool | None = None
    has_classes: StrictBool | None = None
    num_classes: Identifier | None = None
    num_multi_object_images: Identifier | None = None
    num_single_object_images: Identifier | None = None

    @classmethod
    def from_spec(cls, spec: ReleaseSpec) -> ReleaseMetadata:
        """Combine the release description with statistics from reviewed COCO."""
        return cls(
            **spec.model_dump(include=set(DatasetDescription.model_fields)),
            **cls.statistics(spec.coco),
        )

    @staticmethod
    def statistics(coco: ReviewedCoco) -> dict[str, bool | int]:
        """Count declared classes and images with one or multiple annotations.

        Unused categories count as classes; images without annotations contribute
        to neither the single-object nor the multi-object count.
        """
        counts = Counter(annotation.image_id for annotation in coco.annotations)
        return {
            "has_bounding_boxes": bool(coco.annotations),
            "has_classes": bool(coco.categories),
            "num_classes": len(coco.categories),
            "num_multi_object_images": sum(count > 1 for count in counts.values()),
            "num_single_object_images": sum(count == 1 for count in counts.values()),
        }


class FileReference(ContractModel):
    key: str
    sha256: SHA256
    size: Annotated[StrictInt, Field(gt=0)]

    @model_validator(mode="after")
    def validate_key(self) -> FileReference:
        """Allow only hash-addressed PNGs and versioned COCO snapshot keys."""
        if not re.fullmatch(
            r"(?:png/(?:detection|classification)/[a-f0-9]{64}\.png|"
            r"releases/[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+/coco\.json)",
            self.key,
        ):
            raise ValueError(
                f"Invalid release object key: {self.key!r}; expected "
                "png/detection/<sha256>.png, png/classification/<sha256>.png, "
                "or releases/<name>/<version>/coco.json"
            )
        return self


class CropReference(ContractModel):
    image_id: Identifier
    annotation_id: Identifier
    category_id: Identifier
    split: Split
    pixel_box: tuple[int, int, int, int]
    file: FileReference


class ReleaseManifest(ReleaseMetadata):
    schema_version: Literal[2] = 2
    release_id: UUID
    name: ReleaseName
    version: ReleaseName
    author: str
    created_at: str
    request_sha256: SHA256
    hash_rule: Literal["sha256-file-bytes"] = "sha256-file-bytes"
    conversion: ConversionRecipe
    crop_recipe: dict[str, Any] | None
    coco: FileReference
    images: list[FileReference]
    crops: list[CropReference]

    def document(self) -> bytes:
        """Preserve the v1 omission of unknown descriptive/statistical metadata."""
        unknown = {
            field
            for field in ReleaseMetadata.model_fields
            if getattr(self, field) is None
        }
        return canonical_json(self.model_dump(mode="json", exclude=unknown))
