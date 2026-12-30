"""Release progress at the real database and object-store boundaries."""

from io import BytesIO
from threading import Event
from threading import enumerate as threads
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from loguru import logger
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dataset_release.contract import ReleaseSpec, sha256
from dataset_release.registry import Base
from dataset_release.release import DatasetController


@pytest_asyncio.fixture
async def publication(tmp_path, blob_provider):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'progress.sqlite'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    output = BytesIO()
    Image.new("RGB", (12, 10), "red").save(output, format="PNG")
    data = output.getvalue()
    key = f"png/detection/{sha256(data)}.png"
    blob_provider.objects["datasets", key] = data
    spec = ReleaseSpec.model_validate(
        {
            "name": "progress-test",
            "version": "v1",
            "author": "reviewer",
            "conversion": {"code_revision": "test"},
            "generate_crops": True,
            "coco": {
                "images": [
                    {
                        "id": 1,
                        "file_name": key,
                        "width": 12,
                        "height": 10,
                        "split": "train",
                        "sources": [{"original_path": "seed.png"}],
                    }
                ],
                "annotations": [
                    {
                        "id": 1,
                        "image_id": 1,
                        "category_id": 1,
                        "bbox": [1, 1, 4, 4],
                    }
                ],
                "categories": [{"id": 1, "name": "Avena"}],
            },
        }
    )
    controller = DatasetController(
        blob_provider.storage, async_sessionmaker(engine), "datasets"
    )
    try:
        yield controller, spec
    finally:
        await engine.dispose()


@pytest.fixture
def release_logs():
    records = []
    sink = logger.add(lambda message: records.append(message.record), level="INFO")
    try:
        yield records
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("generate_crops", [False, True])
async def test_publication_reports_media_and_validation_totals(
    publication, release_logs, generate_crops
):
    controller, spec = publication
    spec = spec.model_copy(update={"generate_crops": generate_crops})
    registration = await controller.publish_release(spec)
    assert await controller.publish_release(spec) == registration
    await controller.load_verified_release(spec.name, spec.version)

    messages = [record["message"] for record in release_logs]
    assert registration.status == "ready"
    for stage in ("preparing-media", "validating-release"):
        assert any(
            "completed" in message
            and f"stage={stage}" in message
            and "images=1/1" in message
            and f"crops={int(generate_crops)}/{int(generate_crops)}" in message
            and "elapsed_s=" in message
            and "rate_items_s=" in message
            and "eta_s=0" in message
            for message in messages
        )
    assert any(
        "ready" in message and "release=progress-test/v1" in message
        for message in messages
    )
    assert not any(
        message.startswith(("Uploading blob to S3", "Downloading blob from S3"))
        for message in messages
    )


@pytest.mark.asyncio
async def test_failed_publication_reports_last_operation_without_false_success(
    publication, release_logs, monkeypatch
):
    controller, spec = publication
    before = set(threads())
    monkeypatch.setattr(
        controller.storage,
        "download_blob",
        AsyncMock(side_effect=OSError("password=secret")),
    )
    with pytest.raises(OSError, match="password=secret"):
        await controller.publish_release(spec)

    assert (
        await controller.get_release_registration(spec.name, spec.version)
    ).status == "staging"
    messages = [record["message"] for record in release_logs]
    assert any(
        "failed" in message
        and "stage=preparing-media" in message
        and "images=0/1" in message
        and "image_id=1" in message
        and "error_type=OSError" in message
        for message in messages
    )
    assert not any(
        "completed" in message and "stage=preparing-media" in message
        for message in messages
    )
    assert not any("secret" in message for message in messages)
    assert not any(
        thread not in before and thread.name == "dataset-release-progress"
        for thread in threads()
    )


@pytest.mark.asyncio
async def test_progress_heartbeat_runs_even_when_the_event_loop_is_blocked(
    publication, release_logs, monkeypatch
):
    from dataset_release import progress

    controller, spec = publication
    heartbeat = Event()
    download = controller.storage.download_blob
    monkeypatch.setattr(progress, "PROGRESS_INTERVAL_SECONDS", 0.01)

    def observe(message):
        text = message.record["message"]
        if "release progress:" in text and "stage=preparing-media" in text:
            heartbeat.set()

    sink = logger.add(observe)

    async def blocked_download(*args, **kwargs):
        assert heartbeat.wait(timeout=5), "No heartbeat while the SDK operation waited"
        return await download(*args, **kwargs)

    monkeypatch.setattr(controller.storage, "download_blob", blocked_download)
    try:
        await controller.publish_release(spec)
    finally:
        logger.remove(sink)

    assert any(
        "progress:" in record["message"]
        and "stage=preparing-media" in record["message"]
        and "images=0/1" in record["message"]
        and "eta_s=unknown" in record["message"]
        and "current=download image_id=1" in record["message"]
        for record in release_logs
    )


@pytest.mark.asyncio
async def test_verification_failure_reports_which_file_failed(
    publication, release_logs, monkeypatch
):
    controller, spec = publication
    await controller.publish_release(spec)
    release_logs.clear()
    monkeypatch.setattr(
        controller.storage, "download_blob", AsyncMock(return_value=b"corrupted")
    )
    with pytest.raises(ValueError, match="checksum/size mismatch"):
        await controller.load_verified_release(spec.name, spec.version)

    messages = [record["message"] for record in release_logs]
    assert any(
        "failed" in message
        and "stage=validating-release" in message
        and "current=verify image key=" in message
        and "images=0/1" in message
        for message in messages
    )


def test_progress_reports_measured_throughput_and_remaining_time(
    release_logs, monkeypatch
):
    from dataset_release import progress

    report = progress.ReleaseProgress(
        "seeds", "v1", "preparing-media", total_images=2, total_crops=6, started=100
    )
    report.update(images=1, crops=3, current="crop image_id=2 annotation_id=4")
    monkeypatch.setattr(progress, "monotonic", lambda: 110)

    report.report("progress")

    assert release_logs[-1]["message"] == (
        "Dataset release progress: release=seeds/v1 stage=preparing-media "
        "images=1/2 crops=3/6 elapsed_s=10.0 rate_items_s=0.40 eta_s=10.0 "
        "current=crop image_id=2 annotation_id=4"
    )
