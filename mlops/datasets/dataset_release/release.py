"""Publish and resolve reviewed releases with recoverable blob/DB writes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date
from time import monotonic
from typing import Any
from uuid import UUID

from blob.exceptions import BlobAlreadyExistsError
from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from utility.crop import crop_image, crop_recipe, decode_png, pixel_box

from .catalog import ReleaseCatalog, new_release
from .contract import (
    CropReference,
    DatasetDescription,
    FileReference,
    ReleaseDefinition,
    ReleaseManifest,
    ReleaseMetadata,
    ReleaseSpec,
    ReviewedCoco,
    canonical_json,
    sha256,
)
from .errors import ReleaseConflict, ReleaseNotReady
from .progress import release_stage
from .registry import DatasetMembership, DatasetRelease
from .storage import BlobStorage


@dataclass(frozen=True)
class ReleaseRegistration:
    id: UUID
    name: str
    version: str
    author: str
    created_at: str
    container: str
    request_sha256: str | None
    manifest_key: str
    manifest_sha256: str | None
    status: str
    description: str | None
    has_bounding_boxes: bool | None
    has_classes: bool | None
    num_classes: int | None
    num_multi_object_images: int | None
    num_single_object_images: int | None
    dataset_cutoff_date: date | None
    previous_version: str | None
    database_backed: bool

    @classmethod
    def from_row(cls, row: DatasetRelease) -> ReleaseRegistration:
        # SQLite returns naive timestamps; PostgreSQL returns aware timestamps.
        """Copy a registry row into an immutable registration with a UTC timestamp."""
        created_at = row.date_created
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        created_at = created_at.astimezone(UTC)
        return cls(
            row.id,
            row.name,
            row.version,
            row.author,
            created_at.isoformat(),
            row.container,
            row.request_sha256,
            row.manifest_key,
            row.manifest_sha256,
            row.status,
            row.description,
            row.has_bounding_boxes,
            row.has_classes,
            row.num_classes,
            row.num_multi_object_images,
            row.num_single_object_images,
            row.dataset_cutoff_date,
            row.previous_version,
            row.database_backed,
        )

    def metadata(self) -> ReleaseMetadata:
        """Return descriptive metadata and recorded COCO statistics for this release."""
        return ReleaseMetadata.model_validate(self, from_attributes=True)

    def training_reference(self) -> dict[str, str]:
        """Persist these MLflow params and reuse them on resume/evaluation."""
        if self.status != "ready" or self.manifest_sha256 is None:
            raise ReleaseNotReady(f"{self.name}/{self.version}")
        return {
            "dataset_release_id": str(self.id),
            "dataset_name": self.name,
            "dataset_version": self.version,
            "dataset_manifest_key": self.manifest_key,
            "dataset_manifest_sha256": self.manifest_sha256,
            "dataset_container": self.container,
            "model_dataset": f"{self.id}@sha256:{self.manifest_sha256}",
        }


class DatasetController:
    """Administrative MLOps job API, independent of the backend application.

    The factory owns short transactions. Expensive blob reads/cropping happen
    outside them. A staging row reserves an identity before any writes; identical
    retries finish it after a crash. Only the last transaction makes it ready.
    """

    def __init__(
        self,
        storage: BlobStorage | None,
        sessions: async_sessionmaker[AsyncSession],
        container: str,
    ):
        """Bind storage, registry sessions, and the existing dataset container."""
        self.storage = storage
        self.sessions = sessions
        self.container = container
        self.catalog = ReleaseCatalog(sessions, container)

    async def create_release(self, metadata: ReleaseDefinition) -> ReleaseRegistration:
        """Register draft metadata, preserving ordinary duplicate conflicts."""
        await self.catalog.create(metadata)
        return await self.get_release_registration(metadata.name, metadata.version)

    async def prepare_fiftyone_release(
        self,
        metadata: ReleaseDefinition,
        *,
        dataset_name: str,
        label_field: str,
        overwrite: bool = False,
    ) -> ReleaseSpec:
        """Check release state before exporting, then save verified labels."""
        await self.catalog.preflight_prepare(metadata, overwrite=overwrite)
        from . import fiftyone_export

        with release_stage(
            metadata.name,
            metadata.version,
            "exporting-fiftyone",
            current=f"load dataset={dataset_name!r} field={label_field!r}",
        ) as progress:
            coco, members = await fiftyone_export.export_fiftyone_collection(
                dataset_name,
                label_field,
                label_tag="verified",
                sha256_field="image_sha256",
                progress=lambda total, completed, current: progress.set_sample_counts(
                    total_samples=total,
                    samples=completed,
                    current=current,
                ),
            )
        with release_stage(
            metadata.name,
            metadata.version,
            "saving-reviewed-labels",
            current=(
                f"ensure draft and save images={len(coco.images)} "
                f"annotations={len(coco.annotations)}"
            ),
        ) as progress:
            await self.catalog._ensure_draft(metadata, overwrite=overwrite)
            await self.catalog.prepare(
                metadata.name,
                metadata.version,
                coco,
                members,
                overwrite=overwrite,
                metadata=metadata,
            )
            progress.update(
                current=(
                    f"saved reviewed labels images={len(coco.images)} "
                    f"annotations={len(coco.annotations)}"
                )
            )
        with release_stage(
            metadata.name,
            metadata.version,
            "reloading-prepared-release",
            current="read prepared release from registry",
        ):
            return await self.catalog.spec(metadata.name, metadata.version)

    async def prepare_coco(self, name: str, version: str, coco: dict) -> ReleaseSpec:
        """Join offline labels to membership entities, then store reviewed labels."""
        from .fiftyone_export import path_identity, remap_coco

        members = await self.catalog.memberships(name, version)
        reviewed = remap_coco(coco, members)
        by_path = {path_identity(member.file_name): member for member in members}
        ordered = [
            by_path[path_identity(image["file_name"])].model_copy(
                update={"sources": reviewed.images[index].sources}
            )
            for index, image in enumerate(coco["images"])
        ]
        await self.catalog.prepare(name, version, reviewed, ordered)
        return await self.catalog.spec(name, version)

    async def export_json(self, name: str, version: str, document: str) -> bytes:
        """Generate a requested document from the authoritative database records."""
        registration = await self.get_release_registration(name, version)
        if registration.database_backed and registration.status == "ready":
            spec = await self.catalog.spec(name, version)
            manifest = await self.catalog.manifest(registration, spec)
            if sha256(manifest.document()) != registration.manifest_sha256:
                raise ReleaseConflict("Published release manifest checksum mismatch")
        if document == "metadata":
            value = (await self.catalog.metadata(name, version)).model_dump(mode="json")
        elif document == "membership":
            value = [
                member.model_dump(mode="json")
                for member in await self.catalog.memberships(name, version)
            ]
        elif document == "spec":
            value = (await self.catalog.spec(name, version)).model_dump(mode="json")
        elif document == "coco" and registration.database_backed:
            value = (await self.catalog.spec(name, version)).coco.model_dump(
                mode="json"
            )
        elif document in ("coco", "manifest"):
            _, manifest, coco = await self.load_verified_release(name, version)
            if document == "manifest":
                if not registration.database_backed:
                    return await self.storage.download_blob(
                        self.container, registration.manifest_key
                    )
                return manifest.document()
            value = coco.model_dump(mode="json")
        else:
            raise ValueError("Unknown release document")
        return canonical_json(value)

    async def get_release_registration(
        self, name: str, version: str
    ) -> ReleaseRegistration:
        """Look up a release, rejecting unknown versions and container mismatches.

        Staging registrations are returned so interrupted publications can resume.
        """
        async with self.sessions() as session:
            row = await session.scalar(
                select(DatasetRelease).where(
                    DatasetRelease.name == name, DatasetRelease.version == version
                )
            )
            if row is None:
                raise ReleaseNotReady(f"Unknown release {name}/{version}")
            if row.container != self.container:
                raise ReleaseConflict("Release belongs to a different container")
            return ReleaseRegistration.from_row(row)

    async def _claim(
        self, spec: ReleaseSpec, request_hash: str, recipe
    ) -> ReleaseRegistration:
        """Claim a prepared draft or reuse a registration with identical inputs.

        The row lock protects database-backed drafts; the unique name/version
        constraint also handles concurrent initial claims.
        """
        try:
            async with self.sessions.begin() as session:
                row = await session.scalar(
                    select(DatasetRelease)
                    .where(
                        DatasetRelease.name == spec.name,
                        DatasetRelease.version == spec.version,
                    )
                    .with_for_update()
                )
                if row is not None:
                    if row.container != self.container:
                        raise ReleaseConflict(
                            "Release belongs to a different container"
                        )
                    if row.status == "draft":
                        stored = await self.catalog.spec(spec.name, spec.version)
                        if stored != spec:
                            raise ReleaseConflict(
                                "Publication differs from the prepared database release"
                            )
                    elif row.request_sha256 != request_hash:
                        raise ReleaseConflict(
                            "This name/version already has different inputs"
                        )
                else:
                    row = new_release(
                        ReleaseDefinition.model_validate(
                            spec.model_dump(mode="json", exclude={"coco"})
                        ),
                        self.container,
                    )
                    payload = spec.coco.model_dump(mode="json")
                    row.coco_categories = payload.pop("categories")
                    row.coco_annotations = payload.pop("annotations")
                    payload.pop("images")
                    row.coco_attributes = payload
                    session.add(row)
                    await session.flush()
                    for position, image in enumerate(spec.coco.images):
                        data = image.model_dump(mode="json")
                        for field in (
                            "id",
                            "file_name",
                            "width",
                            "height",
                            "split",
                            "sources",
                        ):
                            data.pop(field)
                        session.add(
                            DatasetMembership(
                                release_id=row.id,
                                position=position,
                                file_name=image.file_name,
                                sha256=image.file_name.rsplit("/", 1)[1][:-4],
                                split=image.split,
                                sources=[
                                    source.model_dump(mode="json")
                                    for source in image.sources
                                ],
                                image_id=image.id,
                                width=image.width,
                                height=image.height,
                                attributes=data,
                            )
                        )
                if row.status == "draft":
                    row.request_sha256 = request_hash
                    row.crop_recipe = recipe
                    row.status = "staging"
                    for field, value in (
                        ReleaseMetadata.from_spec(spec).model_dump().items()
                    ):
                        setattr(row, field, value)
        except IntegrityError:
            # The unique constraint also serializes concurrent initial claims.
            existing = await self.get_release_registration(spec.name, spec.version)
            if existing.request_sha256 != request_hash:
                raise ReleaseConflict("This name/version already has different inputs")
            return existing
        return await self.get_release_registration(spec.name, spec.version)

    async def _put_unchanged(
        self, key: str, data: bytes, content_type: str
    ) -> FileReference:
        """Create an object without overwriting and verify its exact stored bytes.

        Identical existing content is safe to reuse on retry; different content
        raises ReleaseConflict.
        """
        try:
            await self.storage.upload_blob(
                self.container,
                key,
                data,
                overwrite=False,
                content_type=content_type,
                head_after_upload=False,
            )
        except BlobAlreadyExistsError:
            # Expected for idempotent retries when the object is already present.
            # Integrity is validated below by downloading and comparing exact bytes.
            pass
        stored = await self.storage.download_blob(self.container, key)
        if stored != data:
            raise ReleaseConflict(f"Object already has different content: {key}")
        return FileReference(key=key, sha256=sha256(data), size=len(data))

    async def _put_content_addressed(
        self, key: str, data: bytes, content_type: str
    ) -> FileReference:
        """Upload content-addressed bytes without an immediate read-back."""
        try:
            await self.storage.upload_blob(
                self.container,
                key,
                data,
                overwrite=False,
                content_type=content_type,
                head_after_upload=False,
            )
        except BlobAlreadyExistsError:
            # The content-addressed key identifies the payload; validation reads it.
            pass
        return FileReference(key=key, sha256=sha256(data), size=len(data))

    async def read_file(self, reference: FileReference) -> bytes:
        """Read a blob or generate database-backed COCO, then verify size and SHA-256."""
        parts = reference.key.split("/")
        if len(parts) == 4 and parts[0] == "releases" and parts[3] == "coco.json":
            registration = await self.get_release_registration(parts[1], parts[2])
        else:
            registration = None
        if registration is not None and registration.database_backed:
            spec = await self.catalog.spec(parts[1], parts[2])
            data = canonical_json(spec.coco.model_dump(mode="json"))
        else:
            data = await self.storage.download_blob(self.container, reference.key)
        if len(data) != reference.size or sha256(data) != reference.sha256:
            raise ReleaseConflict(f"Object checksum/size mismatch: {reference.key}")
        return data

    async def publish_release(
        self, spec: ReleaseSpec | str, version: str | None = None
    ) -> ReleaseRegistration:
        """Publish a prepared database release or retry an existing specification.

        Verify images, generate requested crops, and record outputs before marking
        the release ready. Database-backed JSON is generated from catalog entities;
        legacy snapshots retain their immutable blob representation.
        """
        started = monotonic()
        if isinstance(spec, str):
            if version is None:
                raise ValueError("Publishing by name requires a version")
            with release_stage(
                spec,
                version,
                "loading-specification",
                current="read prepared release from registry",
            ):
                spec = await self.catalog.spec(spec, version)
        with release_stage(
            spec.name,
            spec.version,
            "validating-specification",
            current=(
                f"validate images={len(spec.coco.images)} "
                f"annotations={len(spec.coco.annotations)}"
            ),
        ):
            # Re-validate at the boundary in case nested mutable lists were edited.
            spec = ReleaseSpec.model_validate(spec.model_dump(mode="json"))
            recipe = crop_recipe() if spec.generate_crops else None
            request_hash = self._request_hash(spec, recipe)

        logger.info(
            "Publishing dataset release: release={}/{} images={} annotations={} "
            "generate_crops={}",
            spec.name,
            spec.version,
            len(spec.coco.images),
            len(spec.coco.annotations),
            spec.generate_crops,
        )
        with release_stage(
            spec.name,
            spec.version,
            "claiming-release",
            current="acquire registry lock and claim staging release",
        ):
            registration = await self._claim(spec, request_hash, recipe)
        if registration.status == "ready":
            logger.info(
                "Dataset release already ready; verifying existing media: release={}/{}",
                spec.name,
                spec.version,
            )
            await self.load_verified_release(
                spec.name, spec.version, registration.manifest_sha256
            )
            return registration

        if registration.database_backed:
            # Read the claimed entities rather than trusting the caller's copy.
            with release_stage(
                spec.name,
                spec.version,
                "loading-claimed-specification",
                current="reload claimed database-backed specification",
            ):
                spec = await self.catalog.spec(spec.name, spec.version)

        images, crops = await self._prepare_media(spec, registration)
        if registration.database_backed:
            with release_stage(
                spec.name,
                spec.version,
                "building-manifest",
                current=(
                    f"derive manifest from images={len(spec.coco.images)} "
                    f"crops={len(spec.coco.annotations) if spec.generate_crops else 0}"
                ),
            ):
                manifest = await self.catalog.manifest(registration, spec)
        else:
            key = f"releases/{spec.name}/{spec.version}/coco.json"
            coco_bytes = canonical_json(spec.coco.model_dump(mode="json"))
            with release_stage(
                spec.name,
                spec.version,
                "storing-coco",
                current=f"store key={key} bytes={len(coco_bytes)}",
            ):
                coco = await self._put_unchanged(
                    key,
                    coco_bytes,
                    "application/json",
                )
            manifest = ReleaseManifest(
                **registration.metadata().model_dump(),
                release_id=registration.id,
                name=spec.name,
                version=spec.version,
                author=spec.author,
                created_at=registration.created_at,
                request_sha256=request_hash,
                conversion=spec.conversion,
                crop_recipe=recipe,
                coco=coco,
                images=sorted(images.values(), key=lambda item: item.key),
                crops=crops,
            )
        with release_stage(
            spec.name,
            spec.version,
            "storing-manifest",
            current=(
                f"store key={registration.manifest_key} "
                f"images={len(manifest.images)} crops={len(manifest.crops)}"
            ),
        ):
            manifest_sha256 = await self._store_manifest(registration, manifest)

        # Make the version selectable only after its complete snapshot is verified.
        await self._validate(manifest, spec.coco)
        with release_stage(
            spec.name,
            spec.version,
            "marking-ready",
            current=f"commit manifest_sha256={manifest_sha256} status=ready",
        ):
            result = await self._mark_ready(registration, request_hash, manifest_sha256)
        logger.info(
            "Dataset release ready: release={}/{} images={} crops={} elapsed_s={:.1f}",
            spec.name,
            spec.version,
            len(manifest.images),
            len(manifest.crops),
            monotonic() - started,
        )
        return result

    @staticmethod
    def _request_hash(spec: ReleaseSpec, recipe: dict[str, Any] | None) -> str:
        """Hash publication inputs while preserving retries without optional metadata."""
        request_spec = spec.model_dump(mode="json")
        # Preserve request hashes for specifications written before these fields.
        for field in DatasetDescription.model_fields:
            if request_spec[field] is None:
                del request_spec[field]
        return sha256(
            canonical_json(
                {
                    "spec": request_spec,
                    "crop_recipe": recipe,
                }
            )
        )

    async def _prepare_media(
        self, spec: ReleaseSpec, registration: ReleaseRegistration
    ) -> tuple[dict[str, FileReference], list[CropReference]]:
        """Verify prepared PNGs and upload any requested classification crops.

        Database-backed releases record each image's outputs immediately. Legacy
        releases retain their references to construct an immutable blob manifest.
        """
        annotations: dict[int, list] = {}
        for annotation in spec.coco.annotations:
            annotations.setdefault(annotation.image_id, []).append(annotation)
        completed = (
            await self.catalog.completed_image_outputs(registration.id)
            if registration.database_backed
            else {}
        )
        image_ids = {image.id for image in spec.coco.images}
        unknown_checkpoints = completed.keys() - image_ids
        if unknown_checkpoints:
            raise ReleaseConflict(
                "Recorded image outputs do not match the specification"
            )
        completed_crops = (
            sum(len(annotations.get(image_id, [])) for image_id in completed)
            if spec.generate_crops
            else 0
        )
        images: dict[str, FileReference] = {}
        crops: list[CropReference] = []
        crop_position = 0
        crop_count = 0
        with release_stage(
            spec.name,
            spec.version,
            "preparing-media",
            images=len(spec.coco.images),
            crops=len(spec.coco.annotations) if spec.generate_crops else 0,
            resumed_images=len(completed),
            resumed_crops=completed_crops if spec.generate_crops else 0,
            current=(
                f"resume checkpoint images={len(completed)} crops={completed_crops}; "
                f"verify images={len(spec.coco.images)} "
                f"and generate crops={spec.generate_crops}"
            ),
        ) as progress:
            for image in spec.coco.images:
                image_annotations = (
                    annotations.get(image.id, []) if spec.generate_crops else []
                )
                if image.id in completed:
                    progress.update(
                        current=(
                            f"resume checkpoint image_id={image.id} "
                            f"crops={len(image_annotations)}"
                        )
                    )
                    crop_position += len(image_annotations)
                    crop_count += len(image_annotations)
                    continue
                progress.update(
                    current=f"download image_id={image.id} key={image.file_name}"
                )
                data = await self.storage.download_blob(self.container, image.file_name)
                progress.update(current=f"decode image_id={image.id}")
                digest = sha256(data)
                if image.file_name != f"png/detection/{digest}.png":
                    raise ValueError(
                        f"PNG bytes do not match hash filename: {image.file_name}"
                    )
                try:
                    decoded = decode_png(data, (image.width, image.height))
                except ValueError as error:
                    raise ValueError(
                        f"Image dimensions/format do not match COCO: {image.id}"
                    ) from error
                image_reference = FileReference(
                    key=image.file_name, sha256=digest, size=len(data)
                )
                image_crops: list[CropReference] = []
                crop_files: dict[str, FileReference] = {}
                if spec.generate_crops:
                    for annotation in image_annotations:
                        progress.update(
                            current=f"crop image_id={image.id} annotation_id={annotation.id}"
                        )
                        box, crop = crop_image(decoded, annotation.bbox)
                        key = f"png/classification/{sha256(crop)}.png"
                        reference = crop_files.get(key)
                        if reference is None:
                            reference = await self._put_content_addressed(
                                key, crop, "image/png"
                            )
                            crop_files[key] = reference
                        image_crops.append(
                            CropReference(
                                image_id=image.id,
                                annotation_id=annotation.id,
                                category_id=annotation.category_id,
                                split=image.split,
                                pixel_box=box,
                                file=reference,
                            )
                        )
                        progress.update(crops=1)
                if registration.database_backed:
                    await self.catalog.record_image_output(
                        registration.id,
                        image.id,
                        image_reference,
                        crop_position,
                        image_crops,
                    )
                else:
                    images[image.file_name] = image_reference
                    crops.extend(image_crops)
                crop_position += len(image_crops)
                crop_count += len(image_crops)
                progress.update(images=1)
            if spec.generate_crops and crop_count == 0:
                raise ValueError(
                    "A classifier-ready release requires at least one crop"
                )
        return images, crops

    async def _store_manifest(
        self, registration: ReleaseRegistration, manifest: ReleaseManifest
    ) -> str:
        """Hash the generated manifest and persist a snapshot only for legacy releases.

        Database-backed releases reconstruct their JSON from catalog records.
        Legacy snapshots reuse identical bytes and reject conflicting content.
        """
        manifest_bytes = manifest.document()
        if registration.database_backed:
            return sha256(manifest_bytes)
        try:
            await self.storage.upload_blob(
                self.container,
                registration.manifest_key,
                manifest_bytes,
                overwrite=False,
                content_type="application/json",
                head_after_upload=False,
            )
        except BlobAlreadyExistsError:
            # Expected for idempotent publish/retry when manifest already exists.
            # Integrity is verified immediately below by downloading and comparing bytes.
            pass
        stored = await self.storage.download_blob(
            self.container, registration.manifest_key
        )
        if stored != manifest_bytes:
            raise ReleaseConflict("Release manifest already has different content")
        return sha256(manifest_bytes)

    async def _mark_ready(
        self,
        registration: ReleaseRegistration,
        request_hash: str,
        manifest_sha256: str,
    ) -> ReleaseRegistration:
        """Commit the verified manifest digest under a lock without replacing a release."""
        async with self.sessions.begin() as session:
            row = await session.get(
                DatasetRelease, registration.id, with_for_update=True
            )
            if row is None or row.request_sha256 != request_hash:
                raise ReleaseConflict("Release registration changed during publication")
            if row.status == "ready" and row.manifest_sha256 != manifest_sha256:
                raise ReleaseConflict("Published manifest cannot be replaced")
            row.manifest_sha256 = manifest_sha256
            row.status = "ready"
        return await self.get_release_registration(
            registration.name, registration.version
        )

    async def load_verified_release(
        self,
        name: str,
        version: str,
        expected_manifest_sha256: str | None = None,
        *,
        verify_media: bool = True,
    ) -> tuple[ReleaseRegistration, ReleaseManifest, ReviewedCoco]:
        """Load a ready release and verify its identity, manifest, and files.

        An expected manifest digest pins the selection. Incomplete releases raise
        ReleaseNotReady; conflicting identities or checksums raise ReleaseConflict.
        Set verify_media=False for readers that verify each media object on access.
        """
        with release_stage(
            name,
            version,
            "loading-manifest",
            current="read release registration",
        ) as progress:
            registration = await self.get_release_registration(name, version)
            if registration.status != "ready" or registration.manifest_sha256 is None:
                raise ReleaseNotReady(f"Release is incomplete: {name}/{version}")
            if (
                expected_manifest_sha256
                and expected_manifest_sha256 != registration.manifest_sha256
            ):
                raise ReleaseConflict(
                    "Pinned release differs from the selected version"
                )
            if registration.database_backed:
                progress.update(current="rebuild database-backed manifest")
                spec = await self.catalog.spec(name, version)
                manifest = await self.catalog.manifest(registration, spec)
                data = manifest.document()
            else:
                progress.update(current=f"download key={registration.manifest_key}")
                data = await self.storage.download_blob(
                    self.container, registration.manifest_key
                )
            progress.update(current="verify manifest identity and checksum")
            if sha256(data) != registration.manifest_sha256:
                raise ReleaseConflict("Published release manifest checksum mismatch")
            manifest = ReleaseManifest.model_validate_json(data)
            if (
                manifest.release_id != registration.id
                or manifest.name != name
                or manifest.version != version
                or manifest.author != registration.author
                or manifest.created_at != registration.created_at
                or manifest.request_sha256 != registration.request_sha256
                or ReleaseMetadata.model_validate(
                    manifest.model_dump(include=set(ReleaseMetadata.model_fields))
                )
                != registration.metadata()
            ):
                raise ReleaseConflict(
                    "Manifest identity does not match its registration"
                )
            progress.update(current=f"read and validate COCO key={manifest.coco.key}")
            coco = ReviewedCoco.model_validate_json(await self.read_file(manifest.coco))
        logger.info(
            "Validating dataset release: release={}/{} verify_media={}",
            name,
            version,
            verify_media,
        )
        await self._validate(manifest, coco, verify_media=verify_media)
        return registration, manifest, coco

    async def _validate(
        self,
        manifest: ReleaseManifest,
        coco: ReviewedCoco,
        *,
        verify_media: bool = True,
    ) -> None:
        """Verify snapshot statistics, image membership, crop lineage, and file bytes."""
        with release_stage(
            manifest.name,
            manifest.version,
            "validating-release",
            images=len(manifest.images),
            crops=len(manifest.crops),
            current=f"check manifest with verify_media={verify_media}",
        ) as progress:
            for field, expected in ReleaseMetadata.statistics(coco).items():
                recorded = getattr(manifest, field)
                if recorded is not None and recorded != expected:
                    raise ValueError(f"Manifest {field} differs from reviewed COCO")
            files = {reference.key: reference for reference in manifest.images}
            if len(files) != len(manifest.images) or set(files) != {
                image.file_name for image in coco.images
            }:
                raise ValueError("Manifest image membership differs from COCO")
            for reference in files.values():
                progress.update(current=f"verify image key={reference.key}")
                if reference.key != f"png/detection/{reference.sha256}.png":
                    raise ValueError("Manifest image hash differs from its key")
                if verify_media:
                    await self.read_file(reference)
                progress.update(images=1)
            parents = {image.id: image for image in coco.images}
            annotations = {annotation.id: annotation for annotation in coco.annotations}
            crop_ids = [crop.annotation_id for crop in manifest.crops]
            if manifest.crop_recipe is None:
                if crop_ids:
                    raise ValueError("Crop mappings have no generation recipe")
            elif len(crop_ids) != len(set(crop_ids)) or set(crop_ids) != set(
                annotations
            ):
                raise ValueError(
                    "Classifier crop mappings are incomplete or duplicated"
                )
            verified_crop_keys: set[str] = set()
            for crop in manifest.crops:
                progress.update(
                    current=f"verify crop image_id={crop.image_id} annotation_id={crop.annotation_id}"
                )
                annotation = annotations[crop.annotation_id]
                parent = parents[annotation.image_id]
                if (
                    crop.image_id != parent.id
                    or crop.category_id != annotation.category_id
                    or crop.split != parent.split
                    or crop.pixel_box != pixel_box(annotation.bbox)
                    or crop.file.key != f"png/classification/{crop.file.sha256}.png"
                ):
                    raise ValueError(
                        "Crop mapping does not match its reviewed annotation"
                    )
                if verify_media and crop.file.key not in verified_crop_keys:
                    await self.read_file(crop.file)
                    verified_crop_keys.add(crop.file.key)
                progress.update(crops=1)
