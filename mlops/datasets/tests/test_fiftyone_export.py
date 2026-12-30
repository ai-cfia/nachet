"""Labels-only export, unambiguous path joins, and release preparation."""

import json
import sys
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dataset_release import fiftyone_export
from dataset_release.contract import (
    CocoImage,
    ConversionRecipe,
    ReleaseDefinition,
    ReleaseSpec,
    sha256,
)
from dataset_release.fiftyone_export import (
    ImageMembership,
    execute,
    export_collection,
    image_digest,
    parse_args,
    prepare,
    remap_coco,
)
from dataset_release.registry import DatasetCrop, DatasetMembership
from dataset_release.release import DatasetController, ReleaseConflict, ReleaseNotReady


@pytest.fixture
def handoff():
    # Same basename in different folders must never be joined by basename.
    paths = ["/datasets/a/seed.png", "/datasets/b/seed.png"]
    coco = {
        "info": {"description": "Corrected labels"},
        "images": [
            {"id": 17, "file_name": paths[0], "width": 20, "height": 10},
            {"id": 29, "file_name": paths[1], "width": 20, "height": 10},
        ],
        "categories": [{"id": 6, "name": "Avena"}],
        "annotations": [
            {
                "id": 81,
                "image_id": 17,
                "category_id": 6,
                "bbox": [1.25, 2.5, 4.5, 3.0],
                "reviewer": "reviewer-1",
            }
        ],
    }
    members = [
        ImageMembership(
            file_name=path,
            sha256=str(index) * 64,
            split=split,
            sources=[{"original_path": path, "specimen_group": f"specimen-{index}"}],
        )
        for index, (path, split) in enumerate(zip(paths, ("train", "test")), 1)
    ]
    return coco, members


def test_remap_preserves_reviewed_labels_and_negative_images(handoff):
    coco, members = handoff
    original = deepcopy(coco)
    result = remap_coco(coco, reversed(members))
    assert coco == original
    assert [image.id for image in result.images] == [17, 29]
    assert [image.file_name for image in result.images] == [
        f"png/detection/{member.sha256}.png" for member in members
    ]
    assert result.images[0].sha256 == members[0].sha256
    assert result.images[1].split == "test"
    assert result.images[0].sources == members[0].sources
    assert result.annotations[0].bbox == coco["annotations"][0]["bbox"]
    assert result.annotations[0].reviewer == "reviewer-1"
    assert result.info == coco["info"]
    assert result.categories[0].id == 6


@pytest.mark.parametrize("failure", ["missing", "extra", "duplicate", "duplicate_coco"])
def test_remap_rejects_incomplete_or_ambiguous_membership(handoff, failure):
    coco, members = handoff
    if failure == "missing":
        members.pop()
    elif failure == "extra":
        members.append(members[0].model_copy(update={"file_name": "/extra.png"}))
    elif failure == "duplicate":
        members.append(members[0])
    else:
        coco["images"].append({**coco["images"][0], "id": 50})
    with pytest.raises(ValueError, match="[Mm]embership|[Dd]uplicate"):
        remap_coco(coco, members)


@pytest.mark.parametrize("field", ["sha256", "split", "sources", "file_name"])
def test_remap_rejects_conflicting_metadata(handoff, field):
    coco, members = handoff
    image = coco["images"][0]
    image[field] = {
        "sha256": "f" * 64,
        "split": "validation",
        "sources": [{"original_path": "some-other-path"}],
        "file_name": f"/datasets/{'f' * 64}.png",
    }[field]
    if field == "file_name":
        members[0] = members[0].model_copy(update={"file_name": image[field]})
    with pytest.raises(ValueError, match="differs|differ"):
        remap_coco(coco, members)


def test_remap_preserves_existing_sources_and_normalizes_windows_separators(handoff):
    coco, members = handoff
    coco["images"][0]["sources"] = [{"original_path": "original.tiff"}]
    members[0] = members[0].model_copy(update={"sources": []})
    for image in coco["images"]:
        image["file_name"] = image["file_name"].replace("/", "\\")
    result = remap_coco(coco, members)
    assert result.images[0].sources[0].original_path == "original.tiff"


@pytest.mark.parametrize(
    "exported_paths",
    [
        ["seed.png", "seed-2.png"],
        ["a/seed.png", "b/seed.png"],
        ["/export/data/seed.png", "/export/data/seed-2.png"],
    ],
)
def test_remap_requires_explicit_membership_for_rewritten_export_paths(
    handoff, exported_paths
):
    coco, members = handoff
    for image, path in zip(coco["images"], exported_paths):
        image["file_name"] = path

    # Original sample paths cannot identify flattened/renamed export paths.
    with pytest.raises(ValueError, match="Absolute paths enabled"):
        remap_coco(coco, members)

    # An explicit mapping using the actual export keys is supported, including
    # relative paths; never infer membership from basename or export order.
    exported_members = [
        member.model_copy(update={"file_name": path})
        for member, path in zip(members, exported_paths)
    ]
    reviewed = remap_coco(coco, reversed(exported_members))
    assert [image.sha256 for image in reviewed.images] == [
        member.sha256 for member in members
    ]
    assert [image.split for image in reviewed.images] == ["train", "test"]


def test_matching_sources_do_not_conflict_when_optional_fields_are_omitted(handoff):
    coco, members = handoff
    coco["images"][0]["sources"] = [
        {"original_path": members[0].file_name, "specimen_group": "specimen-1"}
    ]
    assert remap_coco(coco, members).images[0].sources == members[0].sources


@pytest.mark.parametrize("digest", [None, "invalid", "f" * 64, 123])
def test_explicit_coco_hash_must_match_key(handoff, digest):
    coco, members = handoff
    data = remap_coco(coco, members).images[0].model_dump(mode="json")
    data["sha256"] = digest
    with pytest.raises(ValueError, match="SHA-256"):
        CocoImage.model_validate(data)


def test_legacy_images_keep_their_serialized_shape_without_optional_hash(handoff):
    coco, members = handoff
    data = remap_coco(coco, members).images[0].model_dump(mode="json")
    del data["sha256"]
    assert CocoImage.model_validate(data).model_dump(mode="json") == data


@pytest.mark.parametrize("split", [None, "val", ["train", "test"]])
def test_membership_requires_one_explicit_supported_split(handoff, split):
    data = handoff[1][0].model_dump(mode="json")
    data["split"] = split
    with pytest.raises(ValueError):
        ImageMembership.model_validate(data)


def test_image_hash_uses_exact_bytes_or_stored_identity_without_copying(tmp_path):
    source = tmp_path / "seed.png"
    source.write_bytes(b"exact-file-bytes")
    digest = sha256(source.read_bytes())
    assert image_digest(str(source), None) == digest
    assert image_digest("/not-mounted/seed.png", digest) == digest
    assert image_digest(f"/not-mounted/{digest}.png", None) == digest
    with pytest.raises(ValueError, match="differs"):
        image_digest(f"/not-mounted/{digest}.png", "f" * 64)
    assert list(tmp_path.iterdir()) == [source]


@pytest.fixture
def fiftyone_stub(monkeypatch, handoff):
    coco, members = handoff
    detection_type = object()
    fo = SimpleNamespace(
        Detections=object(),
        ViewField=Mock(),
        types=SimpleNamespace(COCODetectionDataset=detection_type),
    )
    monkeypatch.setitem(sys.modules, "fiftyone", fo)
    samples = []
    for index, member in enumerate(members):
        fields = member.model_dump(mode="json")
        fields["corrected_detections"] = SimpleNamespace(
            detections=(
                [
                    SimpleNamespace(
                        id="detection-0",
                        label="Avena",
                        bounding_box=[
                            coco["annotations"][0]["bbox"][0] / 20,
                            coco["annotations"][0]["bbox"][1] / 10,
                            coco["annotations"][0]["bbox"][2] / 20,
                            coco["annotations"][0]["bbox"][3] / 10,
                        ],
                    )
                ]
                if index == 0
                else []
            )
        )
        if index == 1:
            del fields["sources"]
        samples.append(
            SimpleNamespace(
                filepath=member.file_name,
                id=str(index),
                metadata=SimpleNamespace(width=20, height=10),
                get_field=fields.get,
            )
        )
    collection = MagicMock()
    collection.__len__.return_value = len(samples)
    collection.iter_samples.return_value = iter(samples)

    def export(**kwargs):
        Path(kwargs["labels_path"]).write_text(json.dumps(coco), encoding="utf-8")

    collection.export.side_effect = export
    fo.load_dataset = Mock(return_value=collection)
    monkeypatch.setattr(fiftyone_export, "fo", fo)
    return fo, collection


def test_fiftyone_export_only_requests_labels_with_absolute_paths(
    fiftyone_stub, handoff
):
    fo, collection = fiftyone_stub
    reviewed, members = export_collection(collection, "corrected_detections")
    kwargs = collection.export.call_args.kwargs
    assert kwargs["export_media"] is False
    assert kwargs["abs_paths"] is True
    assert kwargs["extra_attrs"] is True
    assert kwargs["label_field"] == "corrected_detections"
    assert kwargs["dataset_type"] is fo.types.COCODetectionDataset
    assert "export_dir" not in kwargs and "data_path" not in kwargs
    assert not Path(kwargs["labels_path"]).exists()  # temporary JSON is cleaned up
    assert reviewed.images[1].sources[0].fiftyone_sample_id == "1"
    assert reviewed.annotations[0].bbox == handoff[0]["annotations"][0]["bbox"]


def test_fiftyone_export_reports_sample_and_coco_progress(fiftyone_stub):
    _, collection = fiftyone_stub
    reports = []

    export_collection(
        collection,
        "corrected_detections",
        progress=lambda total, completed, current: reports.append(
            (total, completed, current)
        ),
    )

    assert reports[0] == (2, 0, "loading FiftyOne samples")
    assert reports[1][0:2] == (2, 0)
    assert "scan sample_id=0" in reports[1][2]
    assert reports[-4:] == [
        (2, 2, "validated sample_id=1"),
        (2, 2, "writing COCO for 2 releasable samples"),
        (2, 2, "validating COCO images=2 annotations=1"),
        (2, 2, "COCO remapped images=2 annotations=1"),
    ]


def test_fiftyone_export_preserves_edge_aligned_boxes_through_coco(
    fiftyone_stub, handoff
):
    _, collection = fiftyone_stub
    coco, _ = handoff
    bbox = [
        0.09662954012552898,
        0.04173690654613354,
        0.35108997027079264,
        0.9582630934538665,
    ]
    samples = list(collection.iter_samples())
    samples[0].metadata.width = 1920
    samples[0].metadata.height = 1080
    detection = samples[0].get_field("corrected_detections").detections[0]
    detection.bounding_box = list(bbox)
    collection.iter_samples.return_value = iter(samples)
    coco["images"][0].update(width=1920, height=1080)
    pixel_bbox = [
        value * dimension
        for value, dimension in zip(bbox, (1920, 1080, 1920, 1080), strict=True)
    ]
    coco["annotations"][0]["bbox"] = pixel_bbox

    reviewed, _ = export_collection(collection, "corrected_detections")

    assert detection.bounding_box == bbox
    assert reviewed.annotations[0].bbox == pixel_bbox
    collection.export.assert_called_once()


def test_fiftyone_reports_out_of_bounds_detection_before_export(fiftyone_stub):
    _, collection = fiftyone_stub
    samples = list(collection.iter_samples())
    detection = SimpleNamespace(
        id="detection-17",
        label="Avena",
        bounding_box=[
            0.0009531712274,
            -0.0023848275756,
            0.9047520586,
            0.4390240467,
        ],
    )
    samples[0].get_field = Mock(
        wraps=samples[0].get_field,
        side_effect=lambda field: (
            SimpleNamespace(detections=[detection])
            if field == "corrected_detections"
            else samples[0].get_field._mock_wraps(field)
        ),
    )
    collection.iter_samples.return_value = iter(samples)

    with pytest.raises(ValueError) as error:
        export_collection(collection, "corrected_detections")

    message = str(error.value)
    assert "FiftyOne sample 0" in message
    assert "detection detection-17" in message
    assert "label='Avena'" in message
    assert "label_field='corrected_detections'" in message
    assert "normalized_bbox=" in message
    assert "pixel_bbox=" in message
    assert "suggested_clipped_bbox=[0.0009531712274, 0.0, " in message
    assert "y=-0.0023848275756 < 0" in message
    collection.export.assert_not_called()


@pytest.mark.parametrize(
    ("bbox", "reasons"),
    [
        ([-0.1, 1, 2, 3], ["x=-0.1 < 0"]),
        ([1, -0.1, 2, 3], ["y=-0.1 < 0"]),
        ([1, 1, 0, 3], ["width=0.0 <= 0"]),
        ([1, 1, 2, -1], ["height=-1.0 <= 0"]),
        ([19, 1, 2, 3], ["x + width=21.0 > image.width=20"]),
        ([1, 9, 2, 2], ["y + height=11.0 > image.height=10"]),
        (
            [19, 9, 1.000000000001, 2],
            [
                "x + width=20.000000000001 > image.width=20",
                "y + height=11.0 > image.height=10",
            ],
        ),
    ],
)
def test_fiftyone_invalid_box_error_identifies_image_and_failed_checks(
    fiftyone_stub, handoff, bbox, reasons
):
    _, collection = fiftyone_stub
    coco, members = handoff
    coco["annotations"][0]["bbox"] = bbox
    samples = list(collection.iter_samples())
    original_get_field = samples[0].get_field
    samples[0].get_field = lambda field: (
        SimpleNamespace(
            detections=[
                SimpleNamespace(
                    id="detection-17",
                    label="Avena",
                    bounding_box=[0.0625, 0.25, 0.225, 0.3],
                )
            ]
        )
        if field == "corrected_detections"
        else original_get_field(field)
    )
    sources = [
        {
            **members[0].sources[0].model_dump(mode="json"),
            "fiftyone_sample_id": "sample-17",
        }
    ]

    def get_fields(field):
        if field == "sources":
            return sources
        return original_get_field(field)

    samples[0].get_field = get_fields
    collection.iter_samples.return_value = iter(samples)

    with pytest.raises(ValueError) as error:
        export_collection(collection, "corrected_detections")

    message = str(error.value)
    assert "Invalid bounding box in annotation 81" in message
    assert "image_id=17" in message
    assert f"file_name='png/detection/{members[0].sha256}.png'" in message
    assert "image_size=(20, 10)" in message
    assert f"bbox={[float(value) for value in bbox]!r}" in message
    assert "fiftyone_sample_ids=['sample-17']" in message
    for reason in reasons:
        assert reason in message


def test_fiftyone_rejects_non_detection_fields(fiftyone_stub):
    _, collection = fiftyone_stub
    collection.get_field.return_value = None
    with pytest.raises(ValueError, match="Detections"):
        export_collection(collection, "wrong_field")
    collection.export.assert_not_called()


def test_fiftyone_rejects_unreviewed_null_labels(fiftyone_stub):
    _, collection = fiftyone_stub
    with pytest.raises(ValueError, match="Each sample needs reviewed detections"):
        export_collection(collection, "missing_labels")
    collection.export.assert_not_called()


@pytest.mark.parametrize(
    ("split_field", "split"),
    [("split", None), ("split", "val"), ("split", ["train"]), ("review_split", None)],
)
def test_fiftyone_rejects_selection_when_every_sample_has_invalid_split(
    fiftyone_stub, split_field, split
):
    _, collection = fiftyone_stub
    samples = list(collection.iter_samples())
    for sample in samples:
        get_field = sample.get_field
        sample.get_field = lambda field, get_field=get_field, split=split: (
            split if field == split_field else get_field(field)
        )
    collection.iter_samples.return_value = iter(samples)

    with pytest.raises(ValueError, match=rf"valid '{split_field}'.*assign-splits"):
        export_collection(collection, "corrected_detections", split_field=split_field)
    collection.export.assert_not_called()


def test_fiftyone_skips_samples_without_valid_splits(
    fiftyone_stub, handoff, monkeypatch
):
    _, collection = fiftyone_stub
    samples = list(collection.iter_samples())
    get_field = samples[1].get_field
    samples[1].get_field = lambda field: None if field == "split" else get_field(field)
    valid_get_field = samples[0].get_field
    samples[0].get_field = lambda field: (
        "Avena fatua" if field == "source_species" else valid_get_field(field)
    )
    collection.iter_samples.return_value = iter(samples)
    selected = collection.select.return_value
    selected.export.side_effect = lambda **kwargs: Path(
        kwargs["labels_path"]
    ).write_text(
        json.dumps(
            {
                **handoff[0],
                "images": handoff[0]["images"][:1],
                "annotations": handoff[0]["annotations"],
            }
        ),
        encoding="utf-8",
    )
    info = Mock()
    warning = Mock()
    monkeypatch.setattr(fiftyone_export.logger, "info", info)
    monkeypatch.setattr(fiftyone_export.logger, "warning", warning)

    reviewed, members = export_collection(collection, "corrected_detections")

    collection.select.assert_called_once_with(["0"])
    selected.export.assert_called_once()
    collection.export.assert_not_called()
    assert [image.file_name for image in reviewed.images] == [
        f"png/detection/{handoff[1][0].sha256}.png"
    ]
    assert members == [handoff[1][0]]
    assert info.call_args.args == (
        "FiftyOne release selection: species_with_splits={}, split_counts={}, "
        "releasable_samples={}, skipped_without_valid_split={}",
        1,
        "train:1,validation:0,test:0",
        1,
        1,
    )
    assert warning.call_args.args == (
        "Skipped {} selected samples without a valid {} value; they cannot be "
        "released. Run dataset-utilities assign-splits and check source_species "
        "for excluded samples if they should be included",
        1,
        "split",
    )


def test_fiftyone_requires_saved_dimensions_without_reading_media(
    fiftyone_stub, handoff
):
    _, collection = fiftyone_stub
    sample = next(collection.iter_samples())
    sample.metadata = None
    collection.iter_samples.return_value = iter([sample])
    coco, _ = handoff
    collection.export.side_effect = lambda **kwargs: Path(
        kwargs["labels_path"]
    ).write_text(json.dumps({**coco, "images": coco["images"][:1]}), encoding="utf-8")

    with pytest.raises(ValueError, match="saved image metadata"):
        export_collection(collection, "corrected_detections")

    collection.export.assert_not_called()


def test_fiftyone_rejects_silently_dropped_annotations(fiftyone_stub, handoff):
    _, collection = fiftyone_stub
    handoff[0]["annotations"] = []
    with pytest.raises(ValueError, match="retain every reviewed detection"):
        export_collection(collection, "corrected_detections")


@pytest_asyncio.fixture
async def draft(tmp_path, monkeypatch):
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'draft.sqlite'}"
    monkeypatch.setenv("DATASET_DATABASE_URL", database_url)
    monkeypatch.setenv("FIFTYONE_DATABASE_URI", "mongodb://example.test")
    engine = create_async_engine(database_url)

    def migrate(connection):
        config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
        config.attributes["connection"] = connection
        command.upgrade(config, "head")

    async with engine.begin() as connection:
        await connection.run_sync(migrate)
    controller = DatasetController(None, async_sessionmaker(engine), "datasets")
    await controller.create_release(
        ReleaseDefinition(
            name="reviewed-seeds",
            version="v1",
            author="reviewer",
            conversion=ConversionRecipe(code_revision="png-v1"),
        )
    )
    try:
        yield controller
    finally:
        await engine.dispose()


def export_args(*source):
    return parse_args(
        [
            "--container",
            "datasets",
            "--name",
            "reviewed-seeds",
            "--version",
            "v1",
            *source,
        ]
    )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (("--coco", "labels.json", "--label-tag", "verified"), "--coco cannot use"),
        (
            ("--dataset", "seeds", "--label-field", "boxes_sam3", "--label-tag", " "),
            "--label-tag must be non-empty",
        ),
    ],
)
def test_label_tag_cli_rejects_invalid_arguments(source, message, capsys):
    with pytest.raises(SystemExit) as error:
        export_args(*source)
    assert error.value.code == 2
    assert message in capsys.readouterr().err


def test_export_cli_redacts_mongodb_uri_from_errors(monkeypatch):
    uri = "mongodb://operator:secret@mongo.example.test/fiftyone"  # trufflehog:ignore

    async def fail_export(args):
        raise ValueError(f"connection failed for {uri}")

    monkeypatch.setenv("FIFTYONE_DATABASE_URI", uri)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args: None)
    monkeypatch.setattr(fiftyone_export, "execute", fail_export)

    with pytest.raises(SystemExit) as error:
        fiftyone_export.main(
            [
                "--container",
                "datasets",
                "--name",
                "reviewed-seeds",
                "--version",
                "v1",
                "--dataset",
                "seeds",
                "--label-field",
                "boxes",
            ]
        )
    assert "secret" not in str(error.value)
    assert "[redacted]" in str(error.value)


@pytest.mark.asyncio
async def test_dataset_export_requires_explicit_mongodb_uri_before_database_access(
    draft, monkeypatch
):
    monkeypatch.delenv("FIFTYONE_DATABASE_URI", raising=False)
    metadata = AsyncMock()
    monkeypatch.setattr(draft.catalog, "metadata", metadata)

    with pytest.raises(ValueError, match="FIFTYONE_DATABASE_URI is required"):
        await prepare(
            export_args(
                "--dataset",
                "seeds",
                "--label-field",
                "boxes_sam3",
                "--label-tag",
                "verified",
            ),
            draft,
        )
    metadata.assert_not_awaited()


@pytest.mark.asyncio
async def test_dataset_command_saves_membership_and_boxes_from_filtered_view(
    draft, fiftyone_stub, handoff
):
    fo, dataset = fiftyone_stub
    coco, members = handoff
    member = members[0]
    coco["images"] = coco["images"][:1]
    view = dataset.filter_labels.return_value
    view.iter_samples.return_value = [
        SimpleNamespace(
            filepath=member.file_name,
            id="verified-sample",
            metadata=SimpleNamespace(width=20, height=10),
            get_field={
                **member.model_dump(),
                "boxes_sam3": SimpleNamespace(
                    detections=[
                        SimpleNamespace(
                            id="verified-detection",
                            label="Avena",
                            bounding_box=[0.0625, 0.25, 0.225, 0.3],
                        )
                    ]
                ),
            }.get,
        )
    ]
    view.export.side_effect = dataset.export.side_effect

    spec = await execute(
        export_args(
            "--dataset",
            "seeds",
            "--label-field",
            "boxes_sam3",
            "--label-tag",
            "verified",
        )
    )

    fo.ViewField.assert_called_once_with("tags")
    fo.ViewField.literal.assert_called_once_with("verified")
    fo.ViewField.return_value.contains.assert_called_once_with(
        [fo.ViewField.literal.return_value]
    )
    dataset.filter_labels.assert_called_once_with(
        "boxes_sam3", fo.ViewField.return_value.contains.return_value, only_matches=True
    )
    dataset.iter_samples.assert_not_called()
    dataset.export.assert_not_called()
    assert view.export.call_args.kwargs["label_field"] == "boxes_sam3"
    assert spec.coco == remap_coco(coco, [member])
    assert await draft.catalog.memberships("reviewed-seeds", "v1") == [member]


@pytest.mark.asyncio
async def test_verified_fiftyone_export_publishes_the_prepared_release(
    draft, fiftyone_stub, handoff, blob_provider
):
    _, collection = fiftyone_stub
    collection.filter_labels.return_value = collection
    samples = list(collection.iter_samples.return_value)
    collection.iter_samples.return_value = iter(samples)
    _, original_members = handoff
    prepared_media = {}
    for sample, member, color in zip(samples, original_members, ("red", "blue")):
        image = BytesIO()
        Image.new("RGB", (20, 10), color).save(image, format="PNG")
        data = image.getvalue()
        digest = sha256(data)
        sample.get_field.__self__["sha256"] = digest
        sample.get_field.__self__["image_sha256"] = digest
        prepared_media[f"png/detection/{digest}.png"] = data
    blob_provider.objects.update(
        {("datasets", key): data for key, data in prepared_media.items()}
    )

    metadata = await draft.catalog.metadata("reviewed-seeds", "v1")
    reviewed = await draft.prepare_fiftyone_release(
        metadata,
        dataset_name="seeds",
        label_field="corrected_detections",
    )
    publisher = DatasetController(blob_provider.storage, draft.sessions, "datasets")

    registration = await publisher.publish_release("reviewed-seeds", "v1")

    assert registration.status == "ready"
    assert registration.num_classes == 1
    _, manifest, published_coco = await publisher.load_verified_release(
        "reviewed-seeds", "v1", registration.manifest_sha256
    )
    assert published_coco == reviewed.coco
    assert {image.sha256 for image in manifest.images} == {
        member.sha256
        for member in await draft.catalog.memberships("reviewed-seeds", "v1")
    }


@pytest.mark.asyncio
async def test_prepare_release_creates_draft_and_exports_verified_labels(
    draft, fiftyone_stub, handoff
):
    fo, dataset = fiftyone_stub
    dataset.filter_labels.return_value = dataset
    samples = list(dataset.iter_samples.return_value)
    dataset.iter_samples.return_value = iter(samples)
    for sample in samples:
        sample.get_field.__self__["image_sha256"] = sample.get_field.__self__["sha256"]
    metadata = ReleaseDefinition(
        name="new-release",
        version="v1",
        author="reviewer",
        conversion=ConversionRecipe(code_revision="png-v2"),
    )

    spec = await draft.prepare_fiftyone_release(
        metadata,
        dataset_name="seeds",
        label_field="corrected_detections",
    )

    fo.load_dataset.assert_called_once_with("seeds")
    dataset.filter_labels.assert_called_once()
    assert spec.name == metadata.name
    assert spec.version == metadata.version
    assert (await draft.catalog.metadata(spec.name, spec.version)) == metadata
    assert spec.coco.annotations
    registration = await draft.get_release_registration(spec.name, spec.version)
    assert registration.status == "draft"
    dataset.iter_samples.return_value = iter(samples)
    retried = await draft.prepare_fiftyone_release(
        metadata,
        dataset_name="seeds",
        label_field="corrected_detections",
    )
    assert retried == spec
    assert (
        await draft.get_release_registration(spec.name, spec.version)
    ).id == registration.id
    other_container = DatasetController(None, draft.sessions, "another-container")
    dataset.iter_samples.return_value = iter(samples)
    with pytest.raises(ReleaseConflict, match="different container"):
        await other_container.prepare_fiftyone_release(
            metadata,
            dataset_name="seeds",
            label_field="corrected_detections",
        )

    changed = metadata.model_copy(update={"author": "different reviewer"})
    dataset.iter_samples.return_value = iter(samples)
    with pytest.raises(ReleaseConflict, match="metadata differs"):
        await draft.prepare_fiftyone_release(
            changed,
            dataset_name="seeds",
            label_field="corrected_detections",
        )


@pytest.mark.asyncio
async def test_prepare_release_validates_fiftyone_before_creating_draft(
    draft, monkeypatch
):
    metadata = ReleaseDefinition(
        name="uncreated",
        version="v1",
        author="reviewer",
        conversion=ConversionRecipe(code_revision="png-v2"),
    )
    monkeypatch.delenv("FIFTYONE_DATABASE_URI", raising=False)

    with pytest.raises(ValueError, match="FIFTYONE_DATABASE_URI is required"):
        await draft.prepare_fiftyone_release(
            metadata,
            dataset_name="seeds",
            label_field="corrected_detections",
        )
    with pytest.raises(ReleaseNotReady, match="Unknown release uncreated/v1"):
        await draft.get_release_registration("uncreated", "v1")


@pytest.mark.asyncio
async def test_empty_label_tag_selection_leaves_draft_unchanged(draft, fiftyone_stub):
    _, dataset = fiftyone_stub
    view = dataset.filter_labels.return_value
    view.iter_samples.return_value = []

    with pytest.raises(ValueError, match="No detections in 'boxes_sam3'.*'verified'"):
        await execute(
            export_args(
                "--dataset",
                "seeds",
                "--label-field",
                "boxes_sam3",
                "--label-tag",
                "verified",
            )
        )

    view.export.assert_not_called()
    assert await draft.catalog.memberships("reviewed-seeds", "v1") == []


@pytest.mark.asyncio
async def test_offline_preparation_reads_database_and_generates_json_on_request(
    draft, handoff, tmp_path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "fiftyone", None)
    coco, members = handoff
    for member in reversed(members):
        await draft.catalog.add_membership("reviewed-seeds", "v1", member)
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps(coco), encoding="utf-8")
    args = export_args("--coco", str(labels))
    spec = await execute(args)
    assert spec.author == "reviewer"
    assert spec.conversion.code_revision == "png-v1"
    assert spec.coco == remap_coco(coco, members)
    assert not (tmp_path / "release").exists()
    generated = await draft.export_json("reviewed-seeds", "v1", "spec")
    assert ReleaseSpec.model_validate_json(generated) == spec
    exported_members = json.loads(
        await draft.export_json("reviewed-seeds", "v1", "membership")
    )
    assert [member["file_name"] for member in exported_members] == [
        member.file_name for member in members
    ]

    args.output_dir = tmp_path / "release"
    assert await prepare(args, draft) == spec
    assert (args.output_dir / "dataset-release.json").read_bytes() == generated
    with pytest.raises(ValueError, match="already exists"):
        await prepare(args, draft)


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse_export_order", [False, True])
@pytest.mark.parametrize("sources_from_coco", [False, True])
async def test_dataset_command_saves_membership_from_saved_reviewed_view(
    draft, fiftyone_stub, handoff, reverse_export_order, sources_from_coco
):
    fo, view = fiftyone_stub
    coco, original_members = handoff
    if reverse_export_order:
        coco["images"].reverse()
    if sources_from_coco:
        image = next(image for image in coco["images"] if image["id"] == 17)
        image["sources"] = [
            source.model_dump(mode="json") for source in original_members[0].sources
        ]
        samples = list(view.iter_samples())
        get_field = samples[0].get_field
        samples[0].get_field = lambda field: (
            [] if field == "sources" else get_field(field)
        )
        view.iter_samples.return_value = iter(samples)
    dataset = Mock()
    dataset.load_saved_view.return_value = view
    fo.load_dataset.return_value = dataset
    spec = await execute(
        export_args(
            "--dataset",
            "seeds",
            "--view",
            "reviewed",
            "--label-field",
            "corrected_detections",
        ),
    )
    fo.load_dataset.assert_called_once_with("seeds")
    dataset.load_saved_view.assert_called_once_with("reviewed")
    members = await draft.catalog.memberships("reviewed-seeds", "v1")
    assert [item.file_name for item in members] == [
        image["file_name"] for image in coco["images"]
    ]
    by_path = {member.file_name: member for member in members}
    assert by_path["/datasets/b/seed.png"].sources[0].fiftyone_sample_id == "1"
    assert by_path["/datasets/a/seed.png"].sources == original_members[0].sources
    assert [image.id for image in spec.coco.images] == [
        image["id"] for image in coco["images"]
    ]
    assert spec.coco == (await draft.catalog.spec("reviewed-seeds", "v1")).coco


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_field", ["file_name", "sha256", "split", "sources"])
async def test_dataset_preparation_preserves_registered_membership_on_conflict(
    draft, fiftyone_stub, handoff, changed_field
):
    for index, member in enumerate(handoff[1]):
        changes = {"sources": []}
        if index == 0:
            changes[changed_field] = {
                "file_name": "/datasets/another/seed.png",
                "sha256": "f" * 64,
                "split": "validation",
                "sources": [{"original_path": "/different/source.png"}],
            }[changed_field]
        await draft.catalog.add_membership(
            "reviewed-seeds",
            "v1",
            ImageMembership.model_validate({**member.model_dump(), **changes}),
        )
    before = await draft.export_json("reviewed-seeds", "v1", "membership")
    with pytest.raises(ReleaseConflict, match="differ from stored membership"):
        await execute(
            export_args("--dataset", "seeds", "--label-field", "corrected_detections")
        )
    assert await draft.export_json("reviewed-seeds", "v1", "membership") == before
    assert (
        await draft.get_release_registration("reviewed-seeds", "v1")
    ).status == "draft"


@pytest.mark.asyncio
async def test_migrated_export_publishes_database_membership_and_crop_lineage(
    draft, handoff, blob_provider, tmp_path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "fiftyone", None)
    coco, original_members = handoff
    await draft.create_release(
        ReleaseDefinition(
            name="reviewed-seeds",
            version="v2",
            author="reviewer",
            conversion=ConversionRecipe(code_revision="png-v1"),
            generate_crops=True,
        )
    )
    members = []
    for member, color in zip(original_members, ("red", "blue")):
        encoded = BytesIO()
        Image.new("RGB", (20, 10), color).save(encoded, format="PNG")
        data = encoded.getvalue()
        member = member.model_copy(update={"sha256": sha256(data)})
        members.append(member)
        blob_provider.objects["datasets", f"png/detection/{member.sha256}.png"] = data
    # Registration and COCO export order are independent; full paths identify
    # the two images even though they share a basename.
    for member in reversed(members):
        await draft.catalog.add_membership("reviewed-seeds", "v2", member)
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps(coco), encoding="utf-8")
    args = export_args("--coco", str(labels))
    args.version = "v2"
    spec = await execute(args)

    publisher = DatasetController(blob_provider.storage, draft.sessions, "datasets")
    registration = await publisher.publish_release(spec.name, spec.version)
    assert registration.status == "ready"
    assert registration.database_backed is True
    assert registration.num_classes == 1
    _, manifest, reviewed = await publisher.load_verified_release(
        spec.name, spec.version
    )
    assert reviewed == spec.coco
    assert json.loads(
        await publisher.export_json(spec.name, spec.version, "coco")
    ) == spec.coco.model_dump(mode="json")
    async with draft.sessions() as session:
        stored_members = list(
            await session.scalars(
                select(DatasetMembership)
                .where(DatasetMembership.release_id == registration.id)
                .order_by(DatasetMembership.position)
            )
        )
        stored_crop = (
            await session.scalars(
                select(DatasetCrop).where(DatasetCrop.release_id == registration.id)
            )
        ).one()
    assert [member.file_name for member in stored_members] == [
        member.file_name for member in members
    ]
    assert [member.sha256 for member in stored_members] == [
        member.sha256 for member in members
    ]
    assert all(member.size > 0 for member in stored_members)
    assert stored_crop.annotation_id == coco["annotations"][0]["id"]
    assert stored_crop.sha256 == manifest.crops[0].file.sha256
    assert stored_crop.pixel_box == list(manifest.crops[0].pixel_box)
    assert len(blob_provider.objects) == 3  # two existing PNGs and one generated crop
    assert not any(key.startswith("releases/") for _, key in blob_provider.objects)


@pytest.mark.asyncio
async def test_missing_database_membership_leaves_draft_unchanged(
    draft, handoff, tmp_path
):
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps(handoff[0]), encoding="utf-8")
    with pytest.raises(ValueError, match="Missing membership"):
        await prepare(export_args("--coco", str(labels)), draft)
    assert await draft.catalog.memberships("reviewed-seeds", "v1") == []
    assert (
        await draft.get_release_registration("reviewed-seeds", "v1")
    ).status == "draft"


@pytest.mark.asyncio
async def test_draft_membership_rejects_duplicate_normalized_paths(draft, handoff):
    member = handoff[1][0]
    await draft.catalog.add_membership("reviewed-seeds", "v1", member)
    with pytest.raises(ReleaseConflict, match="Duplicate membership"):
        await draft.catalog.add_membership(
            "reviewed-seeds",
            "v1",
            member.model_copy(
                update={"file_name": member.file_name.replace("/", "\\")}
            ),
        )
