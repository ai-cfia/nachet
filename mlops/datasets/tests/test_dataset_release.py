"""Release publication, recovery, integrity and real detector-loader contracts."""

import asyncio
import csv
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from copy import deepcopy
from datetime import UTC, date, datetime
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from blob.exceptions import BlobAlreadyExistsError, BlobNotFoundError
from botocore.exceptions import ClientError
from datasets import Dataset
from datasets import Image as HFImage
from mlflow import MlflowClient
from PIL import Image
from sqlalchemy import MetaData, Table, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dataset_release import cli, eda
from dataset_release.contract import (
    CocoImage,
    DatasetDescription,
    FileReference,
    ReleaseDefinition,
    ReleaseMetadata,
    ReleaseSpec,
    canonical_json,
    sha256,
)
from dataset_release.errors import ConfigurationError
from dataset_release.fiftyone_export import ImageMembership, remap_coco
from dataset_release.providers import create_dataset_blob_storage_client
from dataset_release.providers import s3 as s3_client
from dataset_release.reader import ReleasedDataset
from dataset_release.registry import (
    Base,
    DatasetCrop,
    DatasetMembership,
    DatasetRelease,
)
from dataset_release.release import DatasetController, ReleaseConflict, ReleaseNotReady
from dataset_release.settings import Settings
from dataset_release.storage import BlobStorageAdapter


def s3_storage(client):
    """Use the copied factory and provider, replacing only its SDK transport."""
    with patch("dataset_release.providers.s3.create_s3_client", return_value=client):
        return BlobStorageAdapter(create_dataset_blob_storage_client("s3", {}))


class MemoryStorage:
    """Atomic in-memory object-store boundary, including fault injection."""

    def __init__(self):
        self.objects = {}
        self.fail_on = None
        self.reads = []

    async def upload_blob(self, container, name, data, **kwargs):
        if self.fail_on and name.endswith(self.fail_on):
            raise OSError("Simulated interrupted upload")
        if (container, name) in self.objects and not kwargs.get("overwrite", True):
            raise BlobAlreadyExistsError(container, name)
        self.objects[container, name] = data
        return {}

    async def download_blob(self, container, name, **kwargs):
        self.reads.append(name)
        try:
            return self.objects[container, name]
        except KeyError as error:
            raise BlobNotFoundError(container, name) from error


def png_bytes(color):
    output = BytesIO()
    Image.new("RGB", (12, 10), color).save(output, format="PNG")
    return output.getvalue()


def specification(storage, version="v1", crops=True):
    images = []
    annotations = []
    for index, (color, split) in enumerate(
        (("red", "train"), ("green", "validation"), ("blue", "test")), 1
    ):
        data = png_bytes(color)
        key = f"png/detection/{sha256(data)}.png"
        storage.objects["datasets", key] = data
        images.append(
            {
                "id": index,
                "file_name": key,
                "width": 12,
                "height": 10,
                "split": split,
                "sources": [
                    {
                        "original_path": f"share/batch{index}/tray{index}/seed.tiff",
                        "species": "Avena",
                        "batch": str(index),
                        "tray": str(index),
                        "specimen_group": f"specimen-{index}",
                    }
                ],
            }
        )
        annotations.append(
            {
                "id": index + 10,
                "image_id": index,
                "category_id": 7,
                "bbox": [1.25, 2.5, 4.5, 3.0],
                "iscrowd": 0,
            }
        )
    return ReleaseSpec.model_validate(
        {
            "name": "reviewed-seeds",
            "version": version,
            "author": "reviewer",
            "conversion": {"code_revision": "png-converter-abc123"},
            "generate_crops": crops,
            "coco": {
                "images": images,
                "annotations": annotations,
                "categories": [{"id": 7, "name": "Avena"}],
                "info": {"description": "Reviewed in FiftyOne"},
            },
        }
    )


@pytest_asyncio.fixture
async def release_env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'releases.sqlite'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine)
    storage = MemoryStorage()
    controller = DatasetController(storage, sessions, "datasets")
    try:
        yield controller, storage, sessions
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_release_uses_copied_blob_provider_for_publication_and_reads(
    release_env, blob_provider
):
    _, original_storage, sessions = release_env
    spec = specification(original_storage)
    blob_provider.objects.update(original_storage.objects)
    controller = DatasetController(blob_provider.storage, sessions, "datasets")
    # Interrupt after recording outputs but before marking the row ready.
    # The retry must reuse existing crops via the common conflicts.
    with patch.object(controller, "_validate", side_effect=OSError("Interrupted")):
        with pytest.raises(OSError, match="Interrupted"):
            await controller.publish_release(spec)
    assert (
        await controller.get_release_registration(spec.name, spec.version)
    ).status == "staging"
    interrupted_objects = dict(blob_provider.objects)
    first = await controller.publish_release(spec)
    assert first.status == "ready"
    assert blob_provider.objects == interrupted_objects
    saved_objects = dict(blob_provider.objects)
    assert await controller.publish_release(spec) == first
    assert blob_provider.objects == saved_objects

    reader = await ReleasedDataset.open(
        controller, spec.name, spec.version, first.manifest_sha256
    )
    assert len(reader.manifest.crops) == 3
    records = [record async for record in reader.detector_records("train")]
    crops = [record async for record in reader.classifier_records("train")]
    assert records[0]["image_id"] == crops[0]["image_id"] == 1
    assert (
        records[0]["image"]["bytes"]
        == saved_objects["datasets", spec.coco.images[0].file_name]
    )
    changed = specification(original_storage).model_copy(
        update={"author": "another reviewer"}
    )
    with pytest.raises(ReleaseConflict):
        await controller.publish_release(changed)
    assert blob_provider.objects == saved_objects


@pytest.mark.asyncio
async def test_publish_retry_corrected_version_and_s3_readers(release_env):
    controller, storage, sessions = release_env
    spec = specification(storage)
    first = await controller.publish_release(spec)
    saved_objects = dict(storage.objects)
    again = await controller.publish_release(spec)
    assert again == first
    assert storage.objects == saved_objects
    async with sessions() as session:
        assert (
            await session.scalar(select(func.count()).select_from(DatasetRelease)) == 1
        )

    reader = await ReleasedDataset.open(
        controller, spec.name, spec.version, first.manifest_sha256
    )
    assert reader.coco.model_dump(mode="json") == spec.coco.model_dump(mode="json")
    assert len(reader.manifest.crops) == 3
    detector = [item async for item in reader.detector_records("validation")]
    classifier = [item async for item in reader.classifier_records("validation")]
    assert len(detector) == len(classifier) == 1
    assert detector[0]["objects"]["bbox"] == [[1.25, 2.5, 4.5, 3.0]]
    assert detector[0]["objects"]["category"] == [0]
    assert classifier[0]["image_id"] == detector[0]["image_id"] == 2
    assert classifier[0]["annotation_id"] == 12
    with Image.open(BytesIO(classifier[0]["image"]["bytes"])) as crop:
        assert crop.size == (5, 4)
    reference = reader.training_reference({"max_train_samples": 32})
    assert reference["model_dataset"] == f"{first.id}@sha256:{first.manifest_sha256}"
    assert json.loads(reference["dataset_run_settings"]) == {"max_train_samples": 32}

    corrected = spec.model_dump(mode="json")
    corrected["coco"]["annotations"][0]["bbox"] = [0.5, 1.5, 6.0, 5.0]
    with pytest.raises(ReleaseConflict):
        await controller.publish_release(ReleaseSpec.model_validate(corrected))
    corrected["version"] = "v2"
    second = await controller.publish_release(ReleaseSpec.model_validate(corrected))
    assert second.id != first.id
    assert all(storage.objects[key] == value for key, value in saved_objects.items())
    old = await ReleasedDataset.open(controller, spec.name, "v1", first.manifest_sha256)
    assert old.coco.annotations[0].bbox == [1.25, 2.5, 4.5, 3.0]
    with pytest.raises(ReleaseConflict, match="Pinned"):
        await controller.load_verified_release(spec.name, "v2", first.manifest_sha256)


@pytest.mark.asyncio
async def test_crop_uploads_are_read_once_during_validation(release_env):
    controller, storage, _ = release_env

    await controller.publish_release(specification(storage))

    crop_keys = [
        key for _, key in storage.objects if key.startswith("png/classification/")
    ]
    assert len(crop_keys) == 3
    assert all(storage.reads.count(key) == 1 for key in crop_keys)


@pytest.mark.asyncio
async def test_duplicate_crop_bytes_are_uploaded_and_validated_once(release_env):
    controller, storage, _ = release_env
    spec = specification(storage).model_dump(mode="json")
    duplicate = {**spec["coco"]["annotations"][0], "id": 14}
    spec["coco"]["annotations"].append(duplicate)

    with patch.object(storage, "upload_blob", wraps=storage.upload_blob) as upload:
        await controller.publish_release(ReleaseSpec.model_validate(spec))

    crop_uploads = [
        call
        for call in upload.call_args_list
        if call.args[1].startswith("png/classification/")
    ]
    keys = [call.args[1] for call in crop_uploads]
    assert len(keys) == len(set(keys)) == 3
    duplicate_key = keys[0]
    assert storage.reads.count(duplicate_key) == 1


@pytest.mark.asyncio
async def test_corrupt_crop_collision_is_rejected_during_validation(release_env):
    controller, storage, _ = release_env
    spec = specification(storage)
    with patch.object(controller, "_validate", side_effect=OSError("Interrupted")):
        with pytest.raises(OSError, match="Interrupted"):
            await controller.publish_release(spec)
    crop_key = next(
        key for _, key in storage.objects if key.startswith("png/classification/")
    )
    storage.objects["datasets", crop_key] = b"corrupted"

    with pytest.raises(ReleaseConflict, match="Object checksum/size mismatch"):
        await controller.publish_release(spec)


def test_combined_seed_outliers():
    categories = dict(enumerate("ABCDEFG"))
    seeds = dict(enumerate([0, 9, 10, 11, 12, 13, 40]))
    assert eda.count_outliers(seeds, categories) == {"A": 0, "G": 40}
    assert eda.count_outliers({0: 3}, {0: "A"}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["classifier", "detector"])
async def test_eda_parent_artifacts(kind, release_env, tmp_path, monkeypatch):
    controller, storage, sessions = release_env
    crops = kind == "classifier"
    payload = specification(storage, crops=crops).model_dump(mode="json")
    # A mixed photo with two Avena boxes, a negative test photo and no Validation.
    coco = payload["coco"]
    coco["images"][1]["split"] = "test"
    coco["categories"].append({"id": 8, "name": "Bromus"})
    coco["annotations"][1]["image_id"] = 1
    coco["annotations"].append(dict(coco["annotations"][0], id=14, category_id=8))
    spec = ReleaseSpec.model_validate(payload)
    release = await controller.publish_release(spec)
    storage.reads.clear()
    storage.close = Mock()
    monkeypatch.setattr(BlobStorageAdapter, "from_environment", lambda: storage)
    monkeypatch.setenv("DATASET_DATABASE_URL", str(sessions.kw["bind"].url))
    monkeypatch.setenv("MLFLOW_TRACKING_URI", (tmp_path / "mlruns").as_uri())
    client = MlflowClient()
    experiment = client.create_experiment("eda")
    run_id = client.create_run(experiment).info.run_id
    client.log_param(run_id, "dataset_manifest_sha256", release.manifest_sha256)
    args = [
        f"--dataset-name={spec.name}",
        f"--dataset-version={spec.version}",
        "--dataset-container=datasets",
        f"--expected-manifest-sha256={release.manifest_sha256}",
    ]
    await asyncio.to_thread(
        eda.main, [*args, f"--kind={kind}", f"--parent-run-id={run_id}"]
    )
    assert not any(key.endswith(".png") for key in storage.reads)
    assert len(client.search_runs([experiment])) == 1
    folder = Path(
        client.download_artifacts(run_id, f"dataset/{spec.name}/{spec.version}/{kind}")
    )
    with (folder / "species_distribution.csv").open() as stream:
        rows = list(csv.reader(stream))
    assert len(rows) == 7
    assert ["Avena", "train", "1", "2", "2" if crops else ""] in rows
    assert ["Bromus", "validation", "0", "0", "0" if crops else ""] in rows
    summary = json.loads((folder / "summary.json").read_text())
    assert summary["seed_count_unit"] == (
        "classifier crops" if crops else "detector annotations"
    )
    stats = summary["seeds_per_species"]
    assert stats["train"]["mean"] == 1.5
    assert stats["train"]["cv_percent"] == 47.14
    assert stats["test"]["min"] == 0
    assert stats["validation"]["cv_percent"] is None
    assert stats["combined"]["mean"] == 2
    assert stats["combined"]["outliers"] == {}
    totals = summary["splits"]
    assert totals["train"] == {
        "photos": 1,
        "annotations": 3,
        "crops": 3 if crops else None,
    }
    assert totals["test"]["photos"] == 2
    for filename in ("species_distribution.png", "seed_histogram.png"):
        with Image.open(folder / filename) as chart:
            chart.verify()

    if not crops:
        with pytest.raises(ValueError, match="no classifier crops"):
            await asyncio.to_thread(
                eda.main, [*args, "--kind=classifier", f"--parent-run-id={run_id}"]
            )

    other = client.create_run(experiment).info.run_id
    client.log_param(other, "dataset_manifest_sha256", "b" * 64)
    with pytest.raises(ValueError, match="release differs"):
        await asyncio.to_thread(
            eda.main, [*args, f"--kind={kind}", f"--parent-run-id={other}"]
        )
    assert client.list_artifacts(other) == []


@pytest.mark.asyncio
async def test_metadata_survives_publication_registry_reader_and_inspect(
    release_env, monkeypatch
):
    controller, storage, sessions = release_env
    payload = specification(storage, crops=False).model_dump(mode="json")
    payload.update(
        description="Reviewed seeds from the autumn collection.\nIncludes negatives.",
        dataset_cutoff_date="2026-10-22",
        previous_version="releases/reviewed-seeds/v0/release.json",
    )
    # One image with two objects, one with one object, and one negative image.
    payload["coco"]["annotations"][1]["image_id"] = 1
    payload["coco"]["categories"].append({"id": 8, "name": "Unused category"})
    spec = ReleaseSpec.model_validate(payload)
    registration = await controller.publish_release(spec)
    expected = {
        "description": payload["description"],
        "dataset_cutoff_date": "2026-10-22",
        "previous_version": payload["previous_version"],
        "has_bounding_boxes": True,
        "has_classes": True,
        "num_classes": 2,
        "num_multi_object_images": 1,
        "num_single_object_images": 1,
    }
    assert registration.metadata().model_dump(mode="json") == expected
    assert registration.dataset_cutoff_date == date(2026, 10, 22)
    async with sessions() as session:
        row = await session.get(DatasetRelease, registration.id)
        assert (
            ReleaseMetadata.model_validate(row, from_attributes=True).model_dump(
                mode="json"
            )
            == expected
        )
    reader = await ReleasedDataset.open(controller, spec.name, spec.version)
    for field, value in expected.items():
        assert reader.manifest.model_dump(mode="json")[field] == value
    assert await controller.publish_release(spec) == registration

    monkeypatch.setenv("DATASET_DATABASE_URL", str(sessions.kw["bind"].url))
    monkeypatch.setattr(BlobStorageAdapter, "from_environment", lambda: storage)
    storage.close = Mock()
    result = await cli.run_dataset_release_command(
        cli.parse_args(["--container", "datasets", "inspect", spec.name, spec.version])
    )
    assert {field: result[field] for field in expected} == expected
    storage.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("description", "Changed dataset purpose"),
        ("dataset_cutoff_date", "2026-10-23"),
        ("previous_version", "https://example.org/datasets/v0"),
    ],
)
async def test_metadata_changes_require_a_new_version(release_env, field, value):
    controller, storage, _ = release_env
    spec = specification(storage)
    await controller.publish_release(spec)
    changed = spec.model_dump(mode="json")
    changed[field] = value
    with pytest.raises(ReleaseConflict, match="different inputs"):
        await controller.publish_release(ReleaseSpec.model_validate(changed))


@pytest.mark.asyncio
async def test_recorded_statistics_must_match_coco(release_env):
    controller, storage, _ = release_env
    spec = specification(storage)
    await controller.publish_release(spec)
    _, manifest, coco = await controller.load_verified_release(spec.name, spec.version)
    for field, value in ReleaseMetadata.statistics(coco).items():
        incorrect = int(value) + 1
        if isinstance(value, bool):
            incorrect = not value
        with pytest.raises(ValueError, match=f"Manifest {field} differs"):
            await controller._validate(
                manifest.model_copy(update={field: incorrect}), coco
            )


@pytest.mark.parametrize("value", ["2026-02-30", "not-a-date", "2026-10-22T12:30:00"])
def test_invalid_dataset_cutoff_date_is_rejected(value):
    payload = specification(MemoryStorage()).model_dump(mode="json")
    payload["dataset_cutoff_date"] = value
    with pytest.raises(ValueError):
        ReleaseSpec.model_validate(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("num_classes", -1),
        ("num_classes", True),
        ("num_multi_object_images", -1),
        ("num_single_object_images", 1.5),
        ("has_classes", "true"),
        ("has_bounding_boxes", 1),
    ],
)
def test_invalid_metadata_types_and_counts_are_rejected(field, value):
    with pytest.raises(ValueError):
        ReleaseMetadata.model_validate({field: value})


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ready", "staging"])
async def test_legacy_releases_keep_hashes_and_remain_retryable(release_env, status):
    controller, storage, sessions = release_env
    spec = specification(storage)
    registration = await controller.publish_release(spec)
    key = ("datasets", registration.manifest_key)
    # Recreate a manifest and registration from before metadata was introduced.
    legacy_manifest = json.loads(
        await controller.export_json(spec.name, spec.version, "manifest")
    )
    storage.objects[
        "datasets", legacy_manifest["coco"]["key"]
    ] = await controller.export_json(spec.name, spec.version, "coco")
    for field in ReleaseMetadata.model_fields:
        legacy_manifest.pop(field, None)
    legacy_bytes = canonical_json(legacy_manifest)
    storage.objects[key] = legacy_bytes
    legacy_spec = spec.model_dump(
        mode="json", exclude=set(DatasetDescription.model_fields)
    )
    assert registration.request_sha256 == sha256(
        canonical_json(
            {"spec": legacy_spec, "crop_recipe": legacy_manifest["crop_recipe"]}
        )
    )
    async with sessions.begin() as session:
        row = await session.get(DatasetRelease, registration.id)
        row.database_backed = False
        for field in ReleaseMetadata.model_fields:
            setattr(row, field, None)
        row.status = status
        row.manifest_sha256 = sha256(legacy_bytes) if status == "ready" else None
    saved_objects = dict(storage.objects)
    result = await controller.publish_release(spec)
    assert result.status == "ready"
    assert result.manifest_sha256 == sha256(legacy_bytes)
    assert storage.objects == saved_objects
    _, manifest, _ = await controller.load_verified_release(spec.name, spec.version)
    assert all(
        getattr(manifest, field) is None for field in ReleaseMetadata.model_fields
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["record_image_output", "manifest"])
async def test_interrupted_publication_is_unselectable_and_retryable(
    release_env, failure
):
    controller, storage, sessions = release_env
    spec = specification(storage)
    with patch.object(
        controller.catalog,
        failure,
        side_effect=OSError("Interrupted database publication"),
    ):
        with pytest.raises(OSError):
            await controller.publish_release(spec)
    with pytest.raises(ReleaseNotReady):
        await controller.load_verified_release(spec.name, spec.version)
    ready = await controller.publish_release(spec)
    assert ready.status == "ready"
    async with sessions() as session:
        assert (
            await session.scalar(select(func.count()).select_from(DatasetRelease)) == 1
        )


@pytest.mark.asyncio
async def test_crop_outputs_are_recorded_and_committed_per_image(release_env):
    controller, storage, sessions = release_env
    original = controller.catalog.record_image_output
    recorded_positions = []

    async def record_image_output(release_id, image_id, image, position, crops):
        recorded_positions.append(position)
        await original(release_id, image_id, image, position, crops)
        async with sessions() as session:
            count = await session.scalar(select(func.count()).select_from(DatasetCrop))
            assert count == len(recorded_positions)

    with (
        patch.object(
            controller.catalog,
            "record_image_output",
            side_effect=record_image_output,
        ) as record,
        patch("dataset_release.catalog.CATALOG_READ_BATCH_SIZE", 2),
    ):
        registration = await controller.publish_release(specification(storage))

    assert record.await_count == 3
    assert recorded_positions == [0, 1, 2]
    assert registration.status == "ready"
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(DatasetCrop)) == 3


@pytest.mark.asyncio
async def test_retry_resumes_from_per_image_output_commits(release_env):
    controller, storage, sessions = release_env
    original = controller.catalog.record_image_output
    calls = 0

    async def interrupt_second_image(release_id, image_id, image, position, crops):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("Interrupted after first image")
        await original(release_id, image_id, image, position, crops)

    try:
        with patch.object(
            controller.catalog,
            "record_image_output",
            side_effect=interrupt_second_image,
        ):
            with pytest.raises(OSError, match="Interrupted after first image"):
                await controller.publish_release(specification(storage))
    finally:
        calls = 0

    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(DatasetCrop)) == 1
        assert (
            await session.scalar(
                select(func.count())
                .select_from(DatasetMembership)
                .where(DatasetMembership.size.is_not(None))
            )
            == 1
        )

    storage.reads.clear()
    with patch.object(controller, "_validate", AsyncMock()):
        registration = await controller.publish_release(specification(storage))
    assert registration.status == "ready"
    assert storage.reads == [
        "png/detection/" + sha256(png_bytes("green")) + ".png",
        "png/detection/" + sha256(png_bytes("blue")) + ".png",
    ]
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(DatasetCrop)) == 3


@pytest.mark.asyncio
async def test_duplicate_image_bytes_keep_independent_resume_checkpoints(release_env):
    controller, storage, sessions = release_env
    source = specification(storage)
    value = source.model_dump(mode="json")
    duplicate = deepcopy(value["coco"]["images"][0])
    duplicate["id"] = 4
    value["coco"]["images"].append(duplicate)
    spec = ReleaseSpec.model_validate(value)

    original = controller.catalog.record_image_output
    calls = 0

    async def interrupt_second(release_id, image_id, image, position, crops):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("Interrupted after first duplicate candidate")
        await original(release_id, image_id, image, position, crops)

    with patch.object(
        controller.catalog,
        "record_image_output",
        side_effect=interrupt_second,
    ):
        with pytest.raises(OSError, match="first duplicate candidate"):
            await controller.publish_release(spec)

    registration = await controller.get_release_registration(spec.name, spec.version)
    checkpoints = await controller.catalog.completed_image_outputs(registration.id)
    assert set(checkpoints) == {1}

    storage.reads.clear()
    with patch.object(controller, "_validate", AsyncMock()):
        registration = await controller.publish_release(spec)
    assert registration.status == "ready"
    assert len(storage.reads) == 3


@pytest.mark.asyncio
async def test_resume_still_validates_skipped_media(release_env):
    controller, storage, _ = release_env
    spec = specification(storage)
    with patch.object(
        controller.catalog, "manifest", side_effect=OSError("Interrupted")
    ):
        with pytest.raises(OSError, match="Interrupted"):
            await controller.publish_release(spec)

    key = spec.coco.images[0].file_name
    storage.objects["datasets", key] = b"corrupt"
    storage.reads.clear()
    with pytest.raises(ReleaseConflict, match="Object checksum/size mismatch"):
        await controller.publish_release(spec)
    assert key in storage.reads


@pytest.mark.asyncio
async def test_concurrent_identical_publishers_share_one_registration(release_env):
    controller, storage, sessions = release_env
    spec = specification(storage)
    results = await asyncio.gather(
        controller.publish_release(spec), controller.publish_release(spec)
    )
    assert results[0] == results[1]
    async with sessions() as session:
        assert (
            await session.scalar(select(func.count()).select_from(DatasetRelease)) == 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["parent", "crop", "coco", "manifest"])
async def test_corruption_and_missing_referenced_files_fail(release_env, target):
    controller, storage, sessions = release_env
    spec = specification(storage)
    registration = await controller.publish_release(spec)
    _, manifest, _ = await controller.load_verified_release(spec.name, spec.version)
    # Legacy snapshot corruption remains detectable after the schema change.
    storage.objects["datasets", manifest.coco.key] = await controller.export_json(
        spec.name, spec.version, "coco"
    )
    storage.objects[
        "datasets", registration.manifest_key
    ] = await controller.export_json(spec.name, spec.version, "manifest")
    async with sessions.begin() as session:
        row = await session.get(DatasetRelease, registration.id)
        row.database_backed = False
    key = {
        "parent": spec.coco.images[0].file_name,
        "crop": manifest.crops[0].file.key,
        "coco": manifest.coco.key,
        "manifest": registration.manifest_key,
    }[target]
    original = storage.objects["datasets", key]
    storage.objects["datasets", key] = b"corrupted"
    with pytest.raises(ReleaseConflict):
        await controller.load_verified_release(spec.name, spec.version)
    storage.objects["datasets", key] = original
    del storage.objects["datasets", key]
    with pytest.raises(BlobNotFoundError):
        await controller.load_verified_release(spec.name, spec.version)


@pytest.mark.asyncio
async def test_missing_parent_keeps_release_unready(release_env):
    controller, storage, _ = release_env
    spec = specification(storage)
    parent = storage.objects.pop(("datasets", spec.coco.images[0].file_name))
    with pytest.raises(BlobNotFoundError):
        await controller.publish_release(spec)
    storage.objects["datasets", spec.coco.images[0].file_name] = parent
    with pytest.raises(ReleaseNotReady):
        await controller.load_verified_release(spec.name, spec.version)
    assert (await controller.publish_release(spec)).status == "ready"


@pytest.mark.asyncio
async def test_detection_only_release_and_negative_images_are_preserved(release_env):
    controller, storage, _ = release_env
    spec = specification(storage, crops=False).model_dump(mode="json")
    spec["coco"]["annotations"] = []
    spec = ReleaseSpec.model_validate(spec)
    await controller.publish_release(spec)
    reader = await ReleasedDataset.open(controller, spec.name, spec.version)
    samples = [sample async for sample in reader.detector_records("train")]
    assert len(samples) == 1
    assert samples[0]["objects"]["bbox"] == []
    assert reader.manifest.has_bounding_boxes is False
    assert reader.manifest.has_classes is True
    assert reader.manifest.num_classes == 1
    assert reader.manifest.num_single_object_images == 0
    assert reader.manifest.num_multi_object_images == 0
    with pytest.raises(ReleaseNotReady, match="classifier-ready"):
        _ = [sample async for sample in reader.classifier_records("train")]


@pytest.mark.asyncio
async def test_remapped_release_uses_database_and_reuses_existing_pngs(
    release_env,
):
    controller, storage, _ = release_env
    prepared = specification(storage, crops=False).model_dump(mode="json")
    exported = deepcopy(prepared["coco"])
    members = []
    for image in exported["images"]:
        digest = image["file_name"].rsplit("/", 1)[-1][:-4]
        image["file_name"] = f"/fiftyone/reviewed/{digest}.png"
        members.append(
            ImageMembership(
                file_name=image["file_name"],
                sha256=digest,
                split=image.pop("split"),
                sources=image.pop("sources"),
            )
        )
    prepared["coco"] = remap_coco(exported, members).model_dump(mode="json")
    spec = ReleaseSpec.model_validate(prepared)
    original_images = dict(storage.objects)

    # A labels-only release uploads nothing, including no duplicate JSON.
    async def no_upload(*args, **kwargs):
        pytest.fail(
            "Publication must use the database without uploading JSON or images"
        )

    storage.upload_blob = no_upload
    registration = await controller.publish_release(spec)
    assert registration.status == "ready"
    assert storage.objects == original_images
    for key, data in original_images.items():
        assert storage.objects[key] == data
    _, manifest, coco = await controller.load_verified_release(spec.name, spec.version)
    assert manifest.crops == []
    assert coco.images[0].sha256 == members[0].sha256
    assert await controller.publish_release(spec) == registration


@pytest.mark.asyncio
async def test_media_index_reads_only_requested_samples_and_checks_their_bytes(
    release_env,
):
    controller, storage, _ = release_env
    spec = specification(storage)
    release = await controller.publish_release(spec)
    train_image = spec.coco.images[0]
    storage.objects["datasets", train_image.file_name] = b"corrupt"

    with pytest.raises(ReleaseConflict, match="Object checksum/size mismatch"):
        await ReleasedDataset.open(controller, spec.name, spec.version)

    storage.reads.clear()
    reader = await ReleasedDataset.open(
        controller, spec.name, spec.version, release.manifest_sha256, verify_media=False
    )
    detector = list(reader.detector_index("train"))
    classifier = list(reader.classifier_index("train"))
    assert [row["image_id"] for row in detector] == [train_image.id]
    assert [row["image_id"] for row in classifier] == [train_image.id]
    assert detector[0]["objects"]["category"] == [0]
    assert classifier[0]["label"] == 0
    assert all(not key.startswith("png/") for key in storage.reads)
    with pytest.raises(ReleaseConflict, match="Object checksum/size mismatch"):
        await reader.read_media(detector[0]["image"])
    assert await reader.read_media(classifier[0]["image"])


@pytest.mark.asyncio
async def test_duplicate_bytes_keep_separate_provenance(release_env):
    controller, storage, _ = release_env
    spec = specification(storage).model_dump(mode="json")
    image = deepcopy(spec["coco"]["images"][0])
    image["id"] = 4
    image["sources"][0]["original_path"] = "other-share/same-image.tiff"
    spec["coco"]["images"].append(image)
    spec = ReleaseSpec.model_validate(spec)
    await controller.publish_release(spec)
    _, manifest, coco = await controller.load_verified_release(spec.name, spec.version)
    assert len(manifest.images) == 3
    assert len(coco.images) == 4
    assert manifest.num_single_object_images == 3
    assert manifest.num_multi_object_images == 0
    assert coco.images[-1].sources[0].original_path == "other-share/same-image.tiff"


@pytest.mark.asyncio
async def test_database_workflow_generates_documents_without_saved_json(release_env):
    controller, storage, sessions = release_env
    original = specification(storage, crops=False)
    metadata = ReleaseDefinition.model_validate(original.model_dump(exclude={"coco"}))
    created = await controller.create_release(metadata)
    assert created.status == "draft"
    with pytest.raises(ReleaseNotReady):
        await controller.load_verified_release(metadata.name, metadata.version)
    with pytest.raises(ReleaseNotReady, match="not been prepared"):
        await controller.publish_release(metadata.name, metadata.version)
    for image in original.coco.images:
        await controller.catalog.add_membership(
            metadata.name,
            metadata.version,
            ImageMembership(
                file_name=image.file_name,
                sha256=image.file_name.rsplit("/", 1)[1][:-4],
                split=image.split,
                sources=image.sources,
            ),
        )
    await controller.prepare_coco(
        metadata.name, metadata.version, original.coco.model_dump(mode="json")
    )
    prepared = await controller.catalog.spec(metadata.name, metadata.version)
    before = dict(storage.objects)
    result = await controller.publish_release(metadata.name, metadata.version)
    assert result.status == "ready"
    assert storage.objects == before
    assert json.loads(
        await controller.export_json(metadata.name, metadata.version, "metadata")
    ) == metadata.model_dump(mode="json")
    assert (
        ReleaseSpec.model_validate_json(
            await controller.export_json(metadata.name, metadata.version, "spec")
        )
        == prepared
    )
    manifest_bytes = await controller.export_json(
        metadata.name, metadata.version, "manifest"
    )
    assert sha256(manifest_bytes) == result.manifest_sha256
    assert await controller.publish_release(metadata.name, metadata.version) == result
    with pytest.raises(ReleaseConflict, match="Only draft"):
        await controller.catalog.add_membership(
            metadata.name,
            metadata.version,
            ImageMembership(
                file_name="other.png",
                sha256="f" * 64,
                split="train",
            ),
        )
    with pytest.raises(ReleaseConflict, match="Only draft"):
        await controller.prepare_coco(
            metadata.name, metadata.version, original.coco.model_dump(mode="json")
        )
    async with sessions() as session:
        assert (
            await session.scalar(select(func.count()).select_from(DatasetMembership))
            == 3
        )


@pytest.mark.asyncio
async def test_create_preserves_duplicate_conflict_behavior(release_env):
    controller, storage, _ = release_env
    spec = specification(storage, crops=False)
    metadata = ReleaseDefinition.model_validate(spec.model_dump(exclude={"coco"}))

    created = await controller.create_release(metadata)
    assert created.status == "draft"
    with pytest.raises(ReleaseConflict, match="already exists"):
        await controller.create_release(metadata)


@pytest.mark.asyncio
async def test_preparation_rejects_staging_release(release_env, monkeypatch):
    controller, storage, _ = release_env
    spec = specification(storage, crops=False)
    metadata = ReleaseDefinition.model_validate(spec.model_dump(exclude={"coco"}))
    await controller.create_release(metadata)
    await controller.catalog.prepare(metadata.name, metadata.version, spec.coco)

    with patch.object(controller, "_validate", side_effect=OSError("interrupted")):
        with pytest.raises(OSError, match="interrupted"):
            await controller.publish_release(metadata.name, metadata.version)
    monkeypatch.setattr(
        "dataset_release.fiftyone_export.export_fiftyone_collection",
        export := AsyncMock(return_value=(spec.coco, [])),
    )
    with pytest.raises(ReleaseConflict, match="not a draft"):
        await controller.prepare_fiftyone_release(
            metadata, dataset_name="seeds", label_field="boxes_verified"
        )
    export.assert_not_awaited()


@pytest.mark.asyncio
async def test_preparation_overwrites_staging_release_after_export(
    release_env, monkeypatch
):
    controller, storage, sessions = release_env
    spec = specification(storage)
    metadata = ReleaseDefinition.model_validate(spec.model_dump(exclude={"coco"}))
    await controller.create_release(metadata)
    await controller.catalog.prepare(metadata.name, metadata.version, spec.coco)

    with patch.object(controller, "_validate", side_effect=OSError("interrupted")):
        with pytest.raises(OSError, match="interrupted"):
            await controller.publish_release(metadata.name, metadata.version)
    replacement = spec.coco.model_copy(deep=True)
    replacement = replacement.model_copy(
        update={
            "annotations": [
                replacement.annotations[0].model_copy(
                    update={"bbox": [0.25, 1.25, 5.25, 5.0]}
                ),
                *replacement.annotations[1:],
            ]
        }
    )
    replacement_metadata = metadata.model_copy(
        update={"author": "replacement reviewer"}
    )
    export = AsyncMock(return_value=(replacement, None))
    monkeypatch.setattr(
        "dataset_release.fiftyone_export.export_fiftyone_collection", export
    )

    prepared = await controller.prepare_fiftyone_release(
        replacement_metadata,
        dataset_name="seeds",
        label_field="boxes_verified",
        overwrite=True,
    )

    export.assert_awaited_once()
    assert prepared.author == "replacement reviewer"
    assert prepared.coco == replacement
    registration = await controller.get_release_registration(
        metadata.name, metadata.version
    )
    assert registration.status == "draft"
    assert registration.request_sha256 is None
    assert registration.manifest_sha256 is None
    async with sessions() as session:
        row = await session.get(DatasetRelease, registration.id)
        assert (
            await session.scalar(
                select(func.count())
                .select_from(DatasetMembership)
                .where(
                    DatasetMembership.release_id == row.id,
                    DatasetMembership.size.is_not(None),
                )
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(DatasetCrop)
                .where(DatasetCrop.release_id == row.id)
            )
            == 0
        )


def test_prepare_cli_accepts_workflow_creation_metadata():
    args = cli.parse_args(
        [
            "--container",
            "datasets",
            "prepare",
            "reviewed-seeds",
            "v1",
            "--fiftyone-dataset-name",
            "review-dataset",
            "--label-field",
            "boxes_verified",
            "--author",
            "reviewer",
            "--conversion-revision",
            "converter-v1",
            "--generate-crops",
            "false",
        ]
    )

    assert args.fiftyone_dataset_name == "review-dataset"
    assert args.label_field == "boxes_verified"
    assert args.conversion_revision == "converter-v1"
    assert args.generate_crops is False
    assert args.overwrite is False


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--fiftyone-dataset-name", " "),
        ("--label-field", "\t"),
        ("--author", " "),
        ("--conversion-revision", "\n"),
    ],
)
def test_prepare_cli_rejects_blank_required_metadata(option, value, capsys):
    args = [
        "--container",
        "datasets",
        "prepare",
        "reviewed-seeds",
        "v1",
        "--fiftyone-dataset-name",
        "review-dataset",
        "--label-field",
        "boxes_verified",
        "--author",
        "reviewer",
        "--conversion-revision",
        "png-v1",
        "--generate-crops",
        "false",
    ]
    index = args.index(option)
    args[index + 1] = value

    with pytest.raises(SystemExit):
        cli.parse_args(args)

    assert "must be non-empty" in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["conversion", "membership", "labels", "crop"])
async def test_generated_manifest_detects_database_changes(release_env, target):
    controller, storage, sessions = release_env
    spec = specification(storage)
    registration = await controller.publish_release(spec)
    async with sessions.begin() as session:
        row = await session.get(DatasetRelease, registration.id)
        if target == "conversion":
            row.conversion_revision = "altered"
        elif target == "labels":
            annotations = deepcopy(row.coco_annotations)
            annotations[0]["bbox"] = [0.0, 0.0, 2.0, 2.0]
            row.coco_annotations = annotations
        elif target == "membership":
            member = await session.scalar(
                select(DatasetMembership).where(DatasetMembership.release_id == row.id)
            )
            member.split = "test"
        else:
            crop = await session.scalar(
                select(DatasetCrop).where(DatasetCrop.release_id == row.id)
            )
            crop.size += 1
    with pytest.raises(ReleaseConflict, match="checksum"):
        await controller.load_verified_release(
            spec.name, spec.version, registration.manifest_sha256
        )
    with pytest.raises(ReleaseConflict, match="checksum"):
        await controller.export_json(spec.name, spec.version, "coco")


@pytest.mark.asyncio
async def test_cli_creates_entities_and_exports_without_blob_credentials(
    release_env, monkeypatch, tmp_path
):
    _, _, sessions = release_env
    monkeypatch.setenv("DATASET_DATABASE_URL", str(sessions.kw["bind"].url))
    monkeypatch.setattr(
        BlobStorageAdapter,
        "from_environment",
        Mock(side_effect=AssertionError("No blob access expected")),
    )
    result = await cli.run_dataset_release_command(
        cli.parse_args(
            [
                "--container",
                "datasets",
                "create",
                "from-cli",
                "v1",
                "--author",
                "reviewer",
                "--conversion-revision",
                "png-v1",
            ]
        )
    )
    assert result["status"] == "draft"
    await cli.run_dataset_release_command(
        cli.parse_args(
            [
                "--container",
                "datasets",
                "add-image",
                "from-cli",
                "v1",
                "--file-name",
                "/data/a.png",
                "--sha256",
                "a" * 64,
                "--split",
                "train",
                "--original-path",
                "tray/a.tiff",
                "--specimen-group",
                "seed-1",
            ]
        )
    )
    metadata = await cli.run_dataset_release_command(
        cli.parse_args(
            ["--container", "datasets", "export", "from-cli", "v1", "metadata"]
        )
    )
    assert metadata["conversion"] == {"code_revision": "png-v1"}
    output = tmp_path / "membership.json"
    args = cli.parse_args(
        [
            "--container",
            "datasets",
            "export",
            "from-cli",
            "v1",
            "membership",
            "--output",
            str(output),
        ]
    )
    await cli.run_dataset_release_command(args)
    assert (
        json.loads(output.read_bytes())[0]["sources"][0]["specimen_group"] == "seed-1"
    )
    with pytest.raises(FileExistsError):
        await cli.run_dataset_release_command(args)


@pytest.mark.asyncio
async def test_cli_prepares_release_from_conversion_revision(release_env, monkeypatch):
    _, storage, sessions = release_env
    monkeypatch.setenv("DATASET_DATABASE_URL", str(sessions.kw["bind"].url))
    spec = specification(storage, crops=False)
    prepare = AsyncMock(return_value=spec)
    monkeypatch.setattr(DatasetController, "prepare_fiftyone_release", prepare)
    args = cli.parse_args(
        [
            "--container",
            "datasets",
            "prepare",
            "reviewed-seeds",
            "v1",
            "--fiftyone-dataset-name",
            "review-dataset",
            "--label-field",
            "boxes_verified",
            "--author",
            "reviewer",
            "--conversion-revision",
            "png-converter-abc123",
            "--generate-crops",
            "false",
        ]
    )

    result = await cli.run_dataset_release_command(args)

    assert result == {
        "name": "reviewed-seeds",
        "version": "v1",
        "status": "prepared",
        "images": 3,
        "annotations": 3,
    }
    metadata = prepare.await_args.args[0]
    assert metadata.conversion.code_revision == "png-converter-abc123"
    assert metadata.generate_crops is False
    assert prepare.await_args.kwargs == {
        "dataset_name": "review-dataset",
        "label_field": "boxes_verified",
        "overwrite": False,
    }


@pytest.mark.asyncio
async def test_cli_publishes_database_release_and_exports_manifest(
    release_env, monkeypatch
):
    controller, storage, sessions = release_env
    spec = specification(storage, crops=False)
    await controller.create_release(
        ReleaseDefinition.model_validate(spec.model_dump(exclude={"coco"}))
    )
    await controller.catalog.prepare(spec.name, spec.version, spec.coco)
    monkeypatch.setenv("DATASET_DATABASE_URL", str(sessions.kw["bind"].url))
    monkeypatch.setattr(BlobStorageAdapter, "from_environment", lambda: storage)
    storage.close = Mock()
    result = await cli.run_dataset_release_command(
        cli.parse_args(["--container", "datasets", "publish", spec.name, spec.version])
    )
    document = await cli.run_dataset_release_command(
        cli.parse_args(
            ["--container", "datasets", "export", spec.name, spec.version, "manifest"]
        )
    )
    assert sha256(canonical_json(document)) == result["dataset_manifest_sha256"]
    assert document["schema_version"] == 2
    assert "settings" not in document["conversion"]
    assert storage.close.call_count == 2


def verify_training_args(spec, manifest_sha256, kind):
    return cli.parse_args(
        [
            "verify-training",
            spec.name,
            spec.version,
            "--expected-manifest-sha256",
            manifest_sha256,
            "--kind",
            kind,
        ]
    )


@pytest.fixture
def training_cli_env(release_env, monkeypatch):
    """Point the CLI at the test registry, storage and the Secret's default bucket."""
    controller, storage, sessions = release_env
    monkeypatch.setenv("DATASET_DATABASE_URL", str(sessions.kw["bind"].url))
    monkeypatch.setenv("DATASET_CONTAINER", "datasets")
    monkeypatch.delenv("DATASET_BLOB_PROVIDER", raising=False)
    monkeypatch.setattr(BlobStorageAdapter, "from_environment", lambda: storage)
    storage.close = Mock()
    return controller, storage


@pytest.mark.asyncio
async def test_cli_verifies_training_release_identity_and_media(training_cli_env):
    controller, storage = training_cli_env
    spec = specification(storage)
    registration = await controller.publish_release(spec)
    pin = registration.manifest_sha256

    for kind in ("detector", "classifier"):
        result = await cli.run_dataset_release_command(
            verify_training_args(spec, pin, kind)
        )
        assert result["dataset_release_id"] == str(registration.id)
        assert result["dataset_manifest_sha256"] == pin
        assert result["dataset_split"] == "test"
    assert storage.close.call_count == 2

    with pytest.raises(ReleaseConflict, match="Pinned release differs"):
        await cli.run_dataset_release_command(
            verify_training_args(spec, "b" * 64, "detector")
        )
    # Training streams media without rechecking it, so preflight reads every file.
    held_out = spec.coco.images[1]
    storage.objects["datasets", held_out.file_name] = b"corrupt"
    with pytest.raises(ReleaseConflict, match="Object checksum/size mismatch"):
        await cli.run_dataset_release_command(
            verify_training_args(spec, pin, "detector")
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("detector", "no reviewed bounding boxes in the train split"),
        ("classifier", "not classifier-ready"),
    ],
)
async def test_cli_rejects_release_without_training_labels(
    training_cli_env, kind, message
):
    controller, storage = training_cli_env
    spec = specification(storage, crops=False).model_dump(mode="json")
    spec["coco"]["annotations"] = []
    spec = ReleaseSpec.model_validate(spec)
    registration = await controller.publish_release(spec)

    with pytest.raises(ReleaseNotReady, match=message):
        await cli.run_dataset_release_command(
            verify_training_args(spec, registration.manifest_sha256, kind)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["detector", "classifier"])
async def test_cli_rejects_release_without_a_training_split(training_cli_env, kind):
    controller, storage = training_cli_env
    spec = specification(storage).model_dump(mode="json")
    spec["coco"]["images"][2]["split"] = "train"
    spec = ReleaseSpec.model_validate(spec)
    registration = await controller.publish_release(spec)

    with pytest.raises(ReleaseNotReady, match=f"no {kind} samples in the test split"):
        await cli.run_dataset_release_command(
            verify_training_args(spec, registration.manifest_sha256, kind)
        )


@pytest.mark.asyncio
async def test_cli_verify_training_requires_s3_and_a_container(monkeypatch):
    monkeypatch.setattr(
        Settings,
        "from_environment",
        Mock(side_effect=AssertionError("No registry access expected")),
    )
    args = cli.parse_args(
        [
            "verify-training",
            "seeds",
            "v1",
            "--expected-manifest-sha256",
            "a" * 64,
            "--kind",
            "detector",
        ]
    )
    monkeypatch.delenv("DATASET_CONTAINER", raising=False)
    with pytest.raises(ConfigurationError, match="DATASET_CONTAINER"):
        await cli.run_dataset_release_command(args)
    monkeypatch.setenv("DATASET_CONTAINER", "datasets")
    monkeypatch.setenv("DATASET_BLOB_PROVIDER", "azure")
    with pytest.raises(ConfigurationError, match="S3 storage provider"):
        await cli.run_dataset_release_command(args)


def test_cli_verify_training_requires_a_pin_and_model_kind(capsys):
    for missing in ("--expected-manifest-sha256", "--kind"):
        args = ["verify-training", "seeds", "v1"]
        if missing != "--expected-manifest-sha256":
            args += ["--expected-manifest-sha256", "a" * 64]
        if missing != "--kind":
            args += ["--kind", "detector"]
        with pytest.raises(SystemExit):
            cli.parse_args(args)
        assert missing in capsys.readouterr().err


@pytest.mark.parametrize(
    "change",
    [
        "unsafe_path",
        "duplicate_id",
        "unknown_image",
        "unknown_category",
        "outside_box",
        "negative_box",
        "nan_box",
        "duplicate_split",
        "unknown_field",
        "boolean_box",
        "invalid_area",
    ],
)
def test_invalid_specs_fail_before_publication(change):
    spec = specification(MemoryStorage()).model_dump(mode="json")
    image = spec["coco"]["images"][0]
    annotation = spec["coco"]["annotations"][0]
    if change == "unsafe_path":
        image["file_name"] = "../credentials.png"
    elif change == "duplicate_id":
        spec["coco"]["images"][1]["id"] = image["id"]
    elif change == "unknown_image":
        annotation["image_id"] = 400
    elif change == "unknown_category":
        annotation["category_id"] = 400
    elif change == "outside_box":
        annotation["bbox"] = [1, 1, 400, 400]
    elif change == "negative_box":
        annotation["bbox"] = [-1, 1, 3, 3]
    elif change == "nan_box":
        annotation["bbox"][0] = float("nan")
    elif change == "duplicate_split":
        spec["coco"]["images"][1]["file_name"] = image["file_name"]
    elif change == "unknown_field":
        spec["unrecognized_setting"] = True
    elif change == "boolean_box":
        annotation["bbox"][0] = True
    elif change == "invalid_area":
        annotation["area"] = float("inf")
    with pytest.raises(ValueError):
        ReleaseSpec.model_validate(spec)


@pytest.mark.parametrize("kind", ["images", "categories", "annotations"])
def test_duplicate_coco_ids_report_the_record_type_and_id(kind):
    coco = specification(MemoryStorage()).coco.model_dump(mode="json")
    coco[kind].append(deepcopy(coco[kind][0]))

    with pytest.raises(ValueError) as error:
        ReleaseSpec.model_validate(
            {**specification(MemoryStorage()).model_dump(mode="json"), "coco": coco}
        )
    assert f"Duplicate COCO IDs in {kind}: id={coco[kind][0]['id']}" in str(error.value)


def test_duplicate_category_name_reports_name_and_ids():
    spec = specification(MemoryStorage()).model_dump(mode="json")
    spec["coco"]["categories"].append({"id": 8, "name": "Avena"})
    with pytest.raises(ValueError) as error:
        ReleaseSpec.model_validate(spec)
    assert "Category names must be unique" in str(error.value)
    assert "'Avena'" in str(error.value)
    assert "category IDs=7 and 8" in str(error.value)


@pytest.mark.parametrize(
    ("image_id", "category_id", "missing"),
    [
        (400, 7, ["image_id=400"]),
        (1, 401, ["category_id=401"]),
        (400, 401, ["image_id=400", "category_id=401"]),
    ],
)
def test_invalid_annotation_references_report_missing_ids(
    image_id, category_id, missing
):
    spec = specification(MemoryStorage()).model_dump(mode="json")
    spec["coco"]["annotations"][0].update(image_id=image_id, category_id=category_id)
    with pytest.raises(ValueError) as error:
        ReleaseSpec.model_validate(spec)
    message = str(error.value)
    assert "Invalid reference in annotation 11" in message
    for reference in missing:
        assert reference in message


def test_conflicting_image_splits_report_ids_and_splits():
    spec = specification(MemoryStorage()).model_dump(mode="json")
    images = spec["coco"]["images"]
    images[1]["file_name"] = images[0]["file_name"]
    with pytest.raises(ValueError) as error:
        ReleaseSpec.model_validate(spec)
    message = str(error.value)
    assert images[0]["file_name"] in message
    assert "id=1" in message and "train" in message
    assert "id=2" in message and "validation" in message


def test_invalid_hash_and_object_key_errors_identify_the_values():
    image = specification(MemoryStorage()).coco.images[0].model_dump(mode="json")
    image["sha256"] = "f" * 64
    with pytest.raises(ValueError) as error:
        CocoImage.model_validate(image)
    assert "id=1" in str(error.value)
    assert image["file_name"] in str(error.value)
    assert image["sha256"] in str(error.value)
    with pytest.raises(ValueError) as error:
        FileReference(key="incorrect/path.png", sha256="f" * 64, size=1)
    assert "incorrect/path.png" in str(error.value)
    assert "png/detection/" in str(error.value)


def test_specimen_group_across_splits_warns_without_blocking_release():
    spec = specification(MemoryStorage()).model_dump(mode="json")
    spec["coco"]["images"][1]["sources"] = spec["coco"]["images"][0]["sources"]
    with pytest.warns(UserWarning, match="Known specimen group spans dataset splits"):
        ReleaseSpec.model_validate(spec)


def test_duplicate_image_path_across_splits_still_fails():
    spec = specification(MemoryStorage()).model_dump(mode="json")
    spec["coco"]["images"][1]["file_name"] = spec["coco"]["images"][0]["file_name"]
    with pytest.raises(ValueError, match="Image appears in different splits"):
        ReleaseSpec.model_validate(spec)


@pytest.mark.asyncio
async def test_current_detector_loader_matches_released_records(release_env, tmp_path):
    """Use the exact loader imported by the user's unchanged detector script."""
    repo = os.environ.get("NACHET_MODEL_CCDS")
    if not repo:
        pytest.skip(
            "Set NACHET_MODEL_CCDS to run the existing detector-loader contract"
        )
    module_path = Path(repo) / "nachetmodel" / "coco_to_hf_dataset.py"
    module_spec = importlib.util.spec_from_file_location(
        "existing_detector_loader", module_path
    )
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    controller, storage, _ = release_env
    spec = specification(storage)
    await controller.publish_release(spec)
    reader = await ReleasedDataset.open(controller, spec.name, spec.version)
    # Exercise all saved splits independently; the existing loader is told not
    # to resplit them. These local fixtures are solely compatibility-test inputs.
    for split in ("train", "validation", "test"):
        records = [record async for record in reader.detector_records(split)]
        subset = spec.coco.model_dump(mode="json")
        subset["images"] = [
            image for image in subset["images"] if image["split"] == split
        ]
        image_ids = {image["id"] for image in subset["images"]}
        subset["annotations"] = [
            a for a in subset["annotations"] if a["image_id"] in image_ids
        ]
        for image in subset["images"]:
            path = tmp_path / image["file_name"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(storage.objects["datasets", image["file_name"]])
        coco_path = tmp_path / f"{split}.json"
        coco_path.write_bytes(canonical_json(subset))
        existing, categories = module.load_coco_as_hf_dataset(
            str(tmp_path), str(coco_path), train_val_split=0.0
        )
        released = Dataset.from_list(records).cast_column("image", HFImage())
        assert categories == reader.categories
        assert len(existing["train"]) == len(released)
        assert existing["train"][0]["objects"] == released[0]["objects"]
        assert existing["train"][0]["image"].tobytes() == released[0]["image"].tobytes()


@pytest.mark.asyncio
async def test_migration_matches_orm_and_downgrades(tmp_path):
    migrations = []
    for filename in (
        "a895d501ea01_dataset_releases.py",
        "c83f26d5ea02_database_release_inputs.py",
        "4d7f0f3a5e21_remove_conversion_settings.py",
    ):
        migration = Path(__file__).parents[1] / "migrations/versions" / filename
        spec = importlib.util.spec_from_file_location(filename, migration)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        migrations.append(module)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migration.sqlite'}")

    def check(connection):
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migrations[0].upgrade()
            old_table = Table("dataset_release", MetaData(), autoload_with=connection)
            release_id = uuid4()
            connection.execute(
                old_table.insert().values(
                    id=release_id.hex,
                    name="existing",
                    version="v1",
                    author="reviewer",
                    date_created=datetime.now(UTC),
                    container="datasets",
                    request_sha256="a" * 64,
                    manifest_key="releases/existing/v1/release.json",
                    manifest_sha256="b" * 64,
                    status="ready",
                )
            )
            migrations[1].upgrade()
            migrations[2].upgrade()
        assert compare_metadata(context, Base.metadata) == []
        row = connection.execute(select(DatasetRelease.__table__)).mappings().one()
        assert row["id"] == release_id
        assert row["manifest_sha256"] == "b" * 64
        assert all(row[field] is None for field in ReleaseMetadata.model_fields)
        for field in (
            "num_classes",
            "num_multi_object_images",
            "num_single_object_images",
        ):
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(old_table.update().values({field: -1}))
        assert row["database_backed"] is False
        connection.execute(
            DatasetRelease.__table__.update().values(database_backed=True)
        )
        with (
            Operations.context(context),
            pytest.raises(RuntimeError, match="Cannot downgrade"),
        ):
            migrations[1].downgrade()
        connection.execute(
            DatasetRelease.__table__.update().values(database_backed=False)
        )
        with Operations.context(context):
            migrations[2].downgrade()
            migrations[1].downgrade()
        restored = Table("dataset_release", MetaData(), autoload_with=connection)
        assert connection.execute(select(restored.c.id)).scalar_one() == release_id.hex
        with Operations.context(context):
            migrations[0].downgrade()
        assert compare_metadata(context, MetaData()) == []

    try:
        async with engine.begin() as connection:
            await connection.run_sync(check)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_s3_non_overwriting_upload_uses_atomic_condition():
    client = Mock()
    client.put_object.side_effect = ClientError(
        {"Error": {"Code": "PreconditionFailed"}}, "PutObject"
    )
    operations = s3_storage(client)
    with pytest.raises(BlobAlreadyExistsError):
        await operations.upload_blob(
            "datasets", "releases/a/v1/coco.json", b"{}", overwrite=False
        )
    assert client.put_object.call_args.kwargs["IfNoneMatch"] == "*"
    client.head_object.assert_not_called()


@pytest.mark.asyncio
async def test_s3_successful_upload_preserves_overwrite_behavior():
    client = Mock()
    client.meta.endpoint_url = "https://s3.example.test"
    client.put_object.return_value = {"ETag": '"etag"'}
    client.head_object.return_value = {
        "LastModified": datetime.now(UTC),
        "ContentLength": 2,
    }
    operations = s3_storage(client)
    result = await operations.upload_blob(
        "datasets", "file.json", b"{}", overwrite=False
    )
    assert result["size"] == 2
    assert client.put_object.call_args.kwargs["IfNoneMatch"] == "*"
    await operations.upload_blob("datasets", "file.json", b"{}", overwrite=True)
    assert "IfNoneMatch" not in client.put_object.call_args.kwargs


@pytest.mark.asyncio
async def test_s3_content_addressed_upload_skips_post_upload_head():
    client = Mock()
    client.meta.endpoint_url = "https://s3.example.test"
    client.put_object.return_value = {"ETag": '"etag"'}
    operations = s3_storage(client)

    result = await operations.upload_blob(
        "datasets",
        "png/classification/hash.png",
        b"crop",
        overwrite=False,
        head_after_upload=False,
    )

    assert result["size"] == 4
    assert result["etag"] == "etag"
    client.head_object.assert_not_called()


@pytest.mark.asyncio
async def test_s3_download_closes_stream_and_translates_missing_object():
    client = Mock()
    stream = BytesIO(b"image-bytes")
    client.get_object.return_value = {"Body": stream}
    storage = s3_storage(client)
    assert await storage.download_blob("datasets", "image.png") == b"image-bytes"
    assert stream.closed
    client.get_object.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey"}}, "GetObject"
    )
    with pytest.raises(BlobNotFoundError):
        await storage.download_blob("datasets", "missing.png")


def test_standalone_migration_and_imports_do_not_use_backend(tmp_path, monkeypatch):
    project = Path(__file__).parents[1]
    registry_path = tmp_path / "standalone.sqlite"
    monkeypatch.setenv("DATASET_DATABASE_URL", f"sqlite+aiosqlite:///{registry_path}")
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    with sqlite3.connect(registry_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "select name from sqlite_master where type='table'"
            )
        }
        assert tables == {
            "dataset_release",
            "dataset_release_version",
            "dataset_membership",
            "dataset_crop",
        }
        assert connection.execute(
            "select version_num from dataset_release_version"
        ).fetchone() == ("4d7f0f3a5e21",)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import dataset_release.cli, dataset_release.reader; assert not any(name == 'app' or name.startswith('app.') for name in sys.modules)",
        ],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", "downgrade", "base"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    with sqlite3.connect(registry_path) as connection:
        assert connection.execute(
            "select name from sqlite_master where type='table'"
        ).fetchall() == [("dataset_release_version",)]
        assert (
            connection.execute(
                "select version_num from dataset_release_version"
            ).fetchall()
            == []
        )


def test_postgresql_migration_targets_only_mlops_schema(monkeypatch):
    monkeypatch.setenv(
        "DATASET_DATABASE_URL", "postgresql+psycopg://example@localhost/datasets"
    )
    monkeypatch.delenv("DATASET_REGISTRY_SCHEMA", raising=False)
    output = StringIO()
    config = Config(
        str(Path(__file__).parents[1] / "alembic.ini"), output_buffer=output
    )
    command.upgrade(config, "head", sql=True)
    sql = output.getvalue()
    assert "CREATE TABLE nachet_datasets.dataset_release (" in sql
    assert "CREATE TABLE nachet_datasets.dataset_release_version (" in sql
    assert "description TEXT" in sql
    assert "dataset_cutoff_date DATE" in sql
    assert "has_bounding_boxes BOOLEAN" in sql
    assert "ADD COLUMN description TEXT" not in sql
    assert "alembic_version" not in sql


def test_registry_configuration_is_explicit(monkeypatch):
    monkeypatch.delenv("DATASET_DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="DATASET_DATABASE_URL"):
        Settings.from_environment()
    monkeypatch.setenv(
        "DATASET_DATABASE_URL", "postgresql+psycopg://example@localhost/datasets"
    )
    monkeypatch.setenv("DATASET_REGISTRY_SCHEMA", "nachet_datasets")
    assert Settings.from_environment().registry_schema == "nachet_datasets"
    monkeypatch.setenv("DATASET_REGISTRY_SCHEMA", "bad;schema")
    with pytest.raises(ValueError, match="schema name"):
        Settings.from_environment()


def test_s3_configuration_preserves_standard_region_and_credential_chain(monkeypatch):
    for name in (
        "S3_REGION_NAME",
        "AWS_REGION",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "S3_ENDPOINT_URL",
        "S3_USE_SSL",
        "S3_VERIFY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "garage")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://object-store:3900")
    client = Mock()
    monkeypatch.setenv("DATASET_BLOB_PROVIDER", "s3")
    monkeypatch.setattr(s3_client.boto3, "client", client)
    storage = BlobStorageAdapter.from_environment()
    assert client.call_args.kwargs["region_name"] == "garage"
    assert client.call_args.kwargs["use_ssl"] is False
    assert "aws_access_key_id" not in client.call_args.kwargs
    client.return_value.list_buckets.assert_not_called()
    storage.close()
    client.return_value.close.assert_called_once()
