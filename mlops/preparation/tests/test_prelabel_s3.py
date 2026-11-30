import copy
import hashlib
import json
from unittest.mock import Mock

import cv2
import numpy as np
import pytest
from blob.exceptions import BlobNotFoundError, BlobStorageError

import prelabel as module
from prepare_images import save_coco


@pytest.fixture
def s3_media(prepare, intake, s3_provider):
    coco = prepare()
    for record in coco["images"]:
        s3_provider.objects["datasets", record["file_name"]] = (
            intake[1] / record["file_name"]
        ).read_bytes()
    return coco, intake[1], s3_provider


def test_s3_and_local_inputs_keep_pixels_annotations_and_metadata(s3_media):
    coco, local, provider = s3_media
    before = copy.deepcopy(coco)
    pixels = []

    def predict(image):
        pixels.append((image.size, image.mode, image.tobytes()))
        return module.Prediction([[10.5, 20.25, 30.75, 40.5]])

    expected = module.prelabel(coco, local, predict)
    local_pixels = pixels[:]
    pixels.clear()
    actual = module.prelabel_s3(coco, provider.storage, "datasets", predict)
    assert actual == expected
    assert pixels == local_pixels
    assert coco == before
    assert provider.client.get_object.call_count == len(coco["images"])
    provider.client.put_object.assert_not_called()
    assert any(
        record["prelabel_reason"] == "high_bit_depth" for record in actual["images"]
    )


def test_s3_rgb16_png_is_flagged_without_lossy_inference(s3_media):
    coco, _, provider = s3_media
    pixels = np.full((5, 7, 3), 40000, dtype=np.uint16)
    ok, encoded = cv2.imencode(".png", pixels)
    assert ok
    data = encoded.tobytes()
    digest = hashlib.sha256(data).hexdigest()
    record = coco["images"][0]
    record.update(
        file_name=f"png/detection/{digest}.png", image_sha256=digest, width=7, height=5
    )
    coco["images"] = [record]
    provider.objects["datasets", record["file_name"]] = data
    predictor = Mock()
    result = module.prelabel_s3(coco, provider.storage, "datasets", predictor)
    assert result["images"][0]["prelabel_reason"] == "high_bit_depth"
    assert result["annotations"] == []
    predictor.assert_not_called()


def test_s3_checkpoints_are_scoped_to_the_storage_identity(s3_media, tmp_path):
    coco, _, provider = s3_media
    calls = []
    options = {
        "checkpoint_dir": tmp_path / "checkpoints",
        "predictor_identity": "model-a",
        "code_revision": "test",
        "storage_identity": "endpoint-a",
    }
    predict = lambda image: calls.append(image.size) or module.Prediction([])
    module.prelabel_s3(coco, provider.storage, "datasets", predict, **options)
    assert len(calls) == 3
    calls.clear()
    provider.client.get_object.reset_mock()
    module.prelabel_s3(coco, provider.storage, "datasets", predict, **options)
    assert calls == []
    provider.client.get_object.assert_not_called()
    options["storage_identity"] = "endpoint-b"
    module.prelabel_s3(coco, provider.storage, "datasets", predict, **options)
    assert len(calls) == 3
    assert provider.client.get_object.call_count == len(coco["images"])


@pytest.mark.parametrize("problem", ["key", "bytes", "missing", "dimensions"])
def test_bad_s3_input_fails_before_inference(s3_media, problem):
    coco, _, provider = s3_media
    record = coco["images"][0]
    if problem == "key":
        record["file_name"] = "png/detection/other.png"
        error, message = ValueError, "PNG key does not match"
    elif problem == "bytes":
        provider.objects["datasets", record["file_name"]] = b"changed"
        error, message = ValueError, "PNG does not match"
    elif problem == "missing":
        provider.client.get_object.side_effect = BlobNotFoundError(
            "datasets", record["file_name"]
        )
        error, message = BlobNotFoundError, "not found"
    else:
        record["width"] += 1
        error, message = ValueError, "COCO dimensions do not match"
    predictor = Mock()
    with pytest.raises(error, match=message):
        module.prelabel_s3(coco, provider.storage, "datasets", predictor)
    predictor.assert_not_called()
    provider.client.put_object.assert_not_called()


@pytest.mark.parametrize("failure", [None, "hash", "model"])
def test_s3_cli_closes_client_and_saves_only_a_completed_draft(
    s3_media, tmp_path, monkeypatch, failure
):
    import s3_storage

    coco, _, provider = s3_media
    index, output = tmp_path / "index.json", tmp_path / "draft.json"
    save_coco(index, coco)
    factory = Mock(return_value=lambda image: module.Prediction([[1, 1, 3, 3]]))
    if failure == "model":
        factory.side_effect = RuntimeError("test model failure")
    elif failure == "hash":
        provider.objects["datasets", coco["images"][0]["file_name"]] = b"changed"
    monkeypatch.setattr(module, "Sam3Predictor", factory)
    monkeypatch.setattr(s3_storage, "create_storage", lambda *a, **kw: provider.storage)
    args = [
        str(index),
        "s3://datasets",
        str(output),
        "--model-path",
        str(tmp_path),
        "--model-revision",
        "test-weights",
        "--device",
        "cpu",
        "--endpoint-url",
        "https://storage.example.test",
        "--region",
        "garage",
    ]
    if failure:
        with pytest.raises((RuntimeError, ValueError)):
            module.main(args)
        assert not output.exists()
    else:
        module.main(args)
        result = json.loads(output.read_text())
        assert len(result["images"]) == len(coco["images"])
        assert result["info"]["prelabel"]["model_revision"] == "test-weights"
        assert len(result["annotations"]) == 3
    provider.client.close.assert_called_once()


@pytest.mark.parametrize(
    "media,options",
    [
        ("s3://datasets", []),
        ("s3://datasets/png", ["--endpoint-url", "https://s3.test", "--region", "x"]),
        ("s3://", []),
        ("/local", ["--region", "x"]),
    ],
)
def test_invalid_s3_configuration_fails_before_loading_the_model(
    tmp_path, monkeypatch, media, options
):
    model = Mock()
    monkeypatch.setattr(module, "Sam3Predictor", model)
    with pytest.raises(SystemExit) as error:
        module.main(
            [
                str(tmp_path / "index"),
                media,
                str(tmp_path / "out"),
                "--model-path",
                str(tmp_path),
                "--model-revision",
                "test",
                "--device",
                "cpu",
                *options,
            ]
        )
    assert error.value.code == 2
    model.assert_not_called()


def test_failed_s3_model_download_leaves_no_snapshot_and_can_retry(
    tmp_path, s3_provider, monkeypatch
):
    provider = s3_provider
    prefix = "base/model/"
    provider.objects["models", f"{prefix}config.json"] = b"{}"
    provider.objects["models", f"{prefix}model.safetensors"] = b"weights"
    path = tmp_path / "model"
    get_object = provider.client.get_object.side_effect

    def fail_weights(**kwargs):
        if kwargs["Key"].endswith(".safetensors"):
            raise RuntimeError("interrupted download")
        return get_object(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(provider.client.get_object, "side_effect", fail_weights)
        with pytest.raises(RuntimeError, match="interrupted download"):
            provider.storage.stage_model("models", prefix, path, "revision")
    assert not list(tmp_path.iterdir())

    provider.storage.stage_model("models", prefix, path, "revision")
    assert (path / "config.json").read_bytes() == b"{}"
    assert (path / "model.safetensors").read_bytes() == b"weights"
    with pytest.raises(FileExistsError, match="different or untracked snapshot"):
        provider.storage.stage_model("models", prefix, path, "different-revision")


def test_s3_model_cannot_supply_the_preparation_receipt(tmp_path, s3_provider):
    prefix = "fixtures/checkpoint/"
    s3_provider.objects["test-model-bucket", f"{prefix}.nachet-model-source.json"] = (
        b"unexpected receipt"
    )

    with pytest.raises(BlobStorageError, match="Invalid S3 model key"):
        s3_provider.storage.stage_model(
            "test-model-bucket", prefix, tmp_path / "model", "revision"
        )

    s3_provider.client.get_object.assert_not_called()
    assert not list(tmp_path.iterdir())
