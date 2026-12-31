"""Database entities for release preparation and generated JSON documents."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .contract import (
    ConversionRecipe,
    CropReference,
    FileReference,
    ImageMembership,
    ReleaseDefinition,
    ReleaseManifest,
    ReleaseMetadata,
    ReleaseSpec,
    ReviewedCoco,
    canonical_json,
    sha256,
)
from .errors import ReleaseConflict, ReleaseNotReady
from .registry import DatasetCrop, DatasetMembership, DatasetRelease

CATALOG_READ_BATCH_SIZE = 5_000

if TYPE_CHECKING:
    from .release import ReleaseRegistration


def definition(row: DatasetRelease) -> ReleaseDefinition:
    """Reconstruct release metadata from a catalog row."""
    return ReleaseDefinition(
        name=row.name,
        version=row.version,
        author=row.author,
        description=row.description,
        dataset_cutoff_date=row.dataset_cutoff_date,
        previous_version=row.previous_version,
        conversion=ConversionRecipe(code_revision=row.conversion_revision),
        generate_crops=row.generate_crops,
    )


def new_release(value: ReleaseDefinition, container: str) -> DatasetRelease:
    """Build an unsaved database-backed draft with a new identity and timestamp."""
    return DatasetRelease(
        id=uuid4(),
        name=value.name,
        version=value.version,
        author=value.author,
        description=value.description,
        dataset_cutoff_date=value.dataset_cutoff_date,
        previous_version=value.previous_version,
        conversion_revision=value.conversion.code_revision,
        generate_crops=value.generate_crops,
        container=container,
        date_created=datetime.now(UTC),
        manifest_key=f"releases/{value.name}/{value.version}/release.json",
        database_backed=True,
        status="draft",
    )


class ReleaseCatalog:
    """Manage release metadata, membership, and generated output references in SQL."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], container: str):
        """Bind registry sessions and the dataset container owned by this catalog."""
        self.sessions = sessions
        self.container = container

    async def row(
        self, session: AsyncSession, name: str, version: str, *, lock: bool = False
    ) -> DatasetRelease:
        """Load a named release in the caller's session, optionally locking its row.

        Reject unknown versions and releases belonging to another container.
        """
        query = select(DatasetRelease).where(
            DatasetRelease.name == name, DatasetRelease.version == version
        )
        if lock:
            query = query.with_for_update()
        row = await session.scalar(query)
        if row is None:
            raise ReleaseNotReady(f"Unknown release {name}/{version}")
        if row.container != self.container:
            raise ReleaseConflict("Release belongs to a different container")
        return row

    @staticmethod
    def require_draft(row: DatasetRelease) -> None:
        """Reject preparation or edits unless the release is a database-backed draft."""
        if row.status != "draft" or not row.database_backed:
            raise ReleaseConflict("Only draft releases can be prepared or edited")

    async def create(self, value: ReleaseDefinition) -> None:
        """Validate and commit a draft, rejecting an existing name/version pair."""
        value = ReleaseDefinition.model_validate(value.model_dump(mode="json"))
        try:
            async with self.sessions.begin() as session:
                session.add(new_release(value, self.container))
        except IntegrityError as error:
            raise ReleaseConflict("Release name/version already exists") from error

    @staticmethod
    def _check_prepare_row(
        row: DatasetRelease,
        value: ReleaseDefinition,
        *,
        overwrite: bool,
    ) -> None:
        if not row.database_backed:
            raise ReleaseConflict("Release is not database-backed")
        if not overwrite and row.status != "draft":
            raise ReleaseConflict(
                "Release is not a draft; retry publication without "
                "FiftyOne inputs or use a new version"
            )
        if not overwrite and definition(row).model_dump(
            mode="json"
        ) != value.model_dump(mode="json"):
            raise ReleaseConflict(
                "Existing draft metadata differs from the requested metadata"
            )

    async def preflight_prepare(
        self, value: ReleaseDefinition, *, overwrite: bool = False
    ) -> None:
        """Check an existing release before expensive reviewed-label export."""
        value = ReleaseDefinition.model_validate(value.model_dump(mode="json"))
        async with self.sessions() as session:
            row = await session.scalar(
                select(DatasetRelease).where(
                    DatasetRelease.name == value.name,
                    DatasetRelease.version == value.version,
                )
            )
            if row is None:
                return
            if row.container != self.container:
                raise ReleaseConflict("Release belongs to a different container")
            self._check_prepare_row(row, value, overwrite=overwrite)

    async def _ensure_draft(
        self, value: ReleaseDefinition, *, overwrite: bool = False
    ) -> None:
        """Create a draft or accept an existing release according to its policy."""
        try:
            await self.create(value)
        except ReleaseConflict as error:
            async with self.sessions() as session:
                row = await self.row(session, value.name, value.version)
                try:
                    self._check_prepare_row(row, value, overwrite=overwrite)
                except ReleaseConflict as conflict:
                    raise conflict from error

    async def metadata(self, name: str, version: str) -> ReleaseDefinition:
        """Read catalog metadata, rejecting legacy releases whose metadata is in blobs."""
        async with self.sessions() as session:
            row = await self.row(session, name, version)
            if not row.database_backed:
                raise ReleaseNotReady("Legacy release metadata lives in its snapshot")
            return definition(row)

    async def members(
        self, session: AsyncSession, row: DatasetRelease
    ) -> list[DatasetMembership]:
        """Load membership entities in their recorded image order using this session."""
        return list(
            await session.scalars(
                select(DatasetMembership)
                .where(DatasetMembership.release_id == row.id)
                .order_by(DatasetMembership.position)
            )
        )

    async def memberships(self, name: str, version: str) -> list[ImageMembership]:
        """Return ordered exported paths, PNG hashes, splits, and source provenance."""
        async with self.sessions() as session:
            row = await self.row(session, name, version)
            return [
                ImageMembership(
                    file_name=member.file_name,
                    sha256=member.sha256,
                    split=member.split,
                    sources=member.sources,
                )
                for member in await self.members(session, row)
            ]

    async def add_membership(
        self, name: str, version: str, member: ImageMembership
    ) -> None:
        """Append an image to a draft before labels fix its membership.

        Normalize path separators and reject duplicate paths within the release.
        """
        member = ImageMembership.model_validate(member.model_dump(mode="json"))
        from .fiftyone_export import path_identity

        async with self.sessions.begin() as session:
            row = await self.row(session, name, version, lock=True)
            self.require_draft(row)
            if row.coco_annotations is not None:
                raise ReleaseConflict(
                    "Membership is fixed after reviewed labels are prepared"
                )
            members = await self.members(session, row)
            if any(
                item.file_name == path_identity(member.file_name) for item in members
            ):
                raise ReleaseConflict("Duplicate membership path")
            session.add(
                DatasetMembership(
                    release_id=row.id,
                    position=len(members),
                    **member.model_dump(mode="json", exclude={"file_name"}),
                    file_name=path_identity(member.file_name),
                )
            )

    async def prepare(
        self,
        name: str,
        version: str,
        coco: ReviewedCoco,
        memberships: list[ImageMembership] | None = None,
        *,
        overwrite: bool = False,
        metadata: ReleaseDefinition | None = None,
    ) -> None:
        """Atomically save reviewed labels, image entities, and derived statistics.

        Supplied memberships follow COCO image order; otherwise derive them from
        the hash-addressed images. Existing paths, hashes, splits, and provenance
        must match, although empty provenance may be filled from reviewed labels.
        """
        coco = ReviewedCoco.model_validate(coco.model_dump(mode="json"))
        from .fiftyone_export import path_identity

        async with self.sessions.begin() as session:
            row = await self.row(session, name, version, lock=True)
            if overwrite:
                if metadata is None:
                    raise ValueError("Overwrite preparation requires release metadata")
                self._check_prepare_row(row, metadata, overwrite=True)
                for field in ReleaseMetadata.model_fields:
                    setattr(row, field, None)
                row.author = metadata.author
                row.description = metadata.description
                row.dataset_cutoff_date = metadata.dataset_cutoff_date
                row.previous_version = metadata.previous_version
                row.conversion_revision = metadata.conversion.code_revision
                row.generate_crops = metadata.generate_crops
                row.request_sha256 = None
                row.manifest_sha256 = None
                row.crop_recipe = None
                row.coco_attributes = None
                row.coco_categories = None
                row.coco_annotations = None
                row.status = "draft"
                await session.execute(
                    delete(DatasetCrop).where(DatasetCrop.release_id == row.id)
                )
                await session.execute(
                    delete(DatasetMembership).where(
                        DatasetMembership.release_id == row.id
                    )
                )
                await session.flush()
            else:
                self.require_draft(row)
            existing = await self.members(session, row)
            if memberships is None:
                memberships = [
                    ImageMembership(
                        file_name=image.file_name,
                        sha256=image.file_name.rsplit("/", 1)[1][:-4],
                        split=image.split,
                        sources=image.sources,
                    )
                    for image in coco.images
                ]
            if len(memberships) != len(coco.images):
                raise ValueError(
                    "Membership must contain one record per reviewed image"
                )
            # Matching by image ID/order is confined to this already-remapped
            # result; raw offline COCO must be joined by explicit exported paths.
            values = []
            for position, (image, member) in enumerate(zip(coco.images, memberships)):
                if (
                    image.file_name != f"png/detection/{member.sha256}.png"
                    or image.split != member.split
                    or image.sources != member.sources
                ):
                    raise ValueError("Prepared image differs from its membership")
                data = image.model_dump(mode="json")
                for field in ("id", "file_name", "width", "height", "split", "sources"):
                    data.pop(field)
                values.append(
                    DatasetMembership(
                        release_id=row.id,
                        position=position,
                        file_name=path_identity(member.file_name),
                        sha256=member.sha256,
                        split=member.split,
                        sources=[
                            source.model_dump(mode="json") for source in member.sources
                        ],
                        image_id=image.id,
                        width=image.width,
                        height=image.height,
                        attributes=data,
                    )
                )
            # Preserve registered paths and splits. Empty sources may be filled
            # from reviewed COCO, but existing provenance cannot be replaced.
            if existing:
                by_path = {item.file_name: item for item in values}
                if len(existing) != len(values):
                    raise ReleaseConflict(
                        "Reviewed images differ from stored membership"
                    )
                for item in existing:
                    prepared = by_path.get(item.file_name)
                    if (
                        prepared is None
                        or prepared.sha256 != item.sha256
                        or prepared.split != item.split
                        or (item.sources and prepared.sources != item.sources)
                    ):
                        raise ReleaseConflict(
                            "Reviewed images differ from stored membership"
                        )
            await session.execute(
                delete(DatasetMembership).where(DatasetMembership.release_id == row.id)
            )
            await session.flush()
            session.add_all(values)
            payload = coco.model_dump(mode="json")
            row.coco_categories = payload.pop("categories")
            row.coco_annotations = payload.pop("annotations")
            payload.pop("images")
            row.coco_attributes = payload
            for field, value in (
                ReleaseMetadata.from_spec(
                    ReleaseSpec(**definition(row).model_dump(), coco=coco)
                )
                .model_dump()
                .items()
            ):
                setattr(row, field, value)

    async def spec(self, name: str, version: str) -> ReleaseSpec:
        """Rebuild a specification from catalog metadata and ordered reviewed images.

        Reject releases whose reviewed labels have not been prepared in SQL.
        """
        async with self.sessions() as session:
            row = await self.row(session, name, version)
            if not row.database_backed or row.coco_annotations is None:
                raise ReleaseNotReady(
                    "Reviewed labels have not been prepared in the database"
                )
            images = []
            for member in await self.members(session, row):
                images.append(
                    {
                        **(member.attributes or {}),
                        "id": member.image_id,
                        "file_name": f"png/detection/{member.sha256}.png",
                        "width": member.width,
                        "height": member.height,
                        "split": member.split,
                        "sources": member.sources,
                    }
                )
            return ReleaseSpec(
                **definition(row).model_dump(),
                coco=ReviewedCoco.model_validate(
                    {
                        **row.coco_attributes,
                        "images": images,
                        "categories": row.coco_categories,
                        "annotations": row.coco_annotations,
                    }
                ),
            )

    async def record_image_output(
        self,
        release_id: UUID,
        image_id: int,
        image: FileReference,
        position: int,
        crops: list[CropReference],
    ) -> None:
        """Record one image's size and crop lineage under the release row lock.

        A staging retry replaces only the crop rows belonging to this image.
        """
        async with self.sessions.begin() as session:
            row = await session.get(DatasetRelease, release_id, with_for_update=True)
            if row.status == "ready":
                return
            result = await session.execute(
                update(DatasetMembership)
                .where(
                    DatasetMembership.release_id == release_id,
                    DatasetMembership.image_id == image_id,
                )
                .values(size=image.size)
            )
            if result.rowcount == 0:
                raise ReleaseConflict(f"Prepared image is not registered: {image.key}")
            annotation_ids = [crop.annotation_id for crop in crops]
            if annotation_ids:
                await session.execute(
                    delete(DatasetCrop).where(
                        DatasetCrop.release_id == release_id,
                        DatasetCrop.annotation_id.in_(annotation_ids),
                    )
                )
                await session.execute(
                    insert(DatasetCrop),
                    [
                        {
                            "id": uuid4(),
                            "release_id": release_id,
                            "position": position + offset,
                            "annotation_id": crop.annotation_id,
                            "pixel_box": list(crop.pixel_box),
                            "sha256": crop.file.sha256,
                            "size": crop.file.size,
                        }
                        for offset, crop in enumerate(crops)
                    ],
                )

    async def completed_image_outputs(self, release_id: UUID) -> dict[int, int]:
        """Return durable per-image checkpoints without loading membership entities."""
        async with self.sessions() as session:
            values = (
                await session.execute(
                    select(DatasetMembership.image_id, DatasetMembership.size).where(
                        DatasetMembership.release_id == release_id,
                        DatasetMembership.size.is_not(None),
                    )
                )
            ).all()
        completed: dict[int, int] = {}
        for image_id, size in values:
            if image_id is None or size is None:
                raise ReleaseConflict(
                    "Completed membership is missing its image identity or size"
                )
            completed[image_id] = size
        return completed

    async def manifest(
        self, registration: ReleaseRegistration, spec: ReleaseSpec
    ) -> ReleaseManifest:
        """Generate a manifest from recorded outputs and the reviewed specification.

        Derive crop lineage from annotations and compute the canonical COCO file
        reference without reading or writing blob objects.
        """
        async with self.sessions() as session:
            row = await session.get(DatasetRelease, registration.id)
            images = {}
            members = await self.members(session, row)
            for member in members:
                key = f"png/detection/{member.sha256}.png"
                images[key] = FileReference(
                    key=key, sha256=member.sha256, size=member.size
                )
                session.expunge(member)
            by_image = {image.id: image for image in spec.coco.images}
            by_annotation = {item.id: item for item in spec.coco.annotations}
            crops = []
            last_position = -1
            while True:
                batch = (
                    await session.scalars(
                        select(DatasetCrop)
                        .where(
                            DatasetCrop.release_id == row.id,
                            DatasetCrop.position > last_position,
                        )
                        .order_by(DatasetCrop.position)
                        .limit(CATALOG_READ_BATCH_SIZE)
                    )
                ).all()
                if not batch:
                    break
                for item in batch:
                    annotation = by_annotation[item.annotation_id]
                    crops.append(
                        CropReference(
                            image_id=annotation.image_id,
                            annotation_id=item.annotation_id,
                            category_id=annotation.category_id,
                            split=by_image[annotation.image_id].split,
                            pixel_box=item.pixel_box,
                            file=FileReference(
                                key=f"png/classification/{item.sha256}.png",
                                sha256=item.sha256,
                                size=item.size,
                            ),
                        )
                    )
                last_position = batch[-1].position
                for item in batch:
                    session.expunge(item)
                if len(batch) < CATALOG_READ_BATCH_SIZE:
                    break
            coco_bytes = canonical_json(spec.coco.model_dump(mode="json"))
            return ReleaseManifest(
                **registration.metadata().model_dump(),
                release_id=row.id,
                name=row.name,
                version=row.version,
                author=row.author,
                created_at=registration.created_at,
                request_sha256=row.request_sha256,
                conversion=spec.conversion,
                crop_recipe=row.crop_recipe,
                coco=FileReference(
                    key=f"releases/{row.name}/{row.version}/coco.json",
                    sha256=sha256(coco_bytes),
                    size=len(coco_bytes),
                ),
                images=sorted(images.values(), key=lambda item: item.key),
                crops=crops,
            )
