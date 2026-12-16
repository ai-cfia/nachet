"""Released split selection and checkpoint compatibility."""

import unittest
from unittest.mock import AsyncMock, Mock, patch

from dataset_release.training import (
    ReleaseInput,
    check_training_release,
    load_training_release,
    released_validation,
)
from training_runtime import _record_training_data


class TrainingReleaseTests(unittest.TestCase):
    @patch("dataset_release.training._open_release")
    def test_preflight_and_trainer_use_the_same_release_split(self, open_release):
        pin = ReleaseInput("sample", "v1", "a" * 64, "datasets")
        reader = Mock(categories={0: "Avena"})
        open_release.return_value = reader

        def rows(split):
            if split == "validation":
                self.fail("Training must never read released Validation")
            if split != missing:
                yield {"image": split, "label": 0, "objects": {"bbox": [[1, 2, 3, 4]]}}

        for kind in ("classifier", "detector"):
            for has_test in (True, False):
                with self.subTest(kind=kind, has_test=has_test):
                    getattr(reader, kind + "_index").side_effect = rows
                    reader.registration.training_reference.return_value = {}
                    ref = check_training_release(pin, kind, verify_media=False)
                    logs = self.assertNoLogs if has_test else self.assertLogs
                    with logs("dataset_release.training", level="WARNING") as captured:
                        data, _ = load_training_release(pin.trainer_args()[1], kind)
                    if not has_test:
                        self.assertIn(f"no {kind} Test samples", captured.output[0])
                    expected = "test" if has_test else "validation"
                    self.assertEqual(data["train"][0]["image"], "train")
                    self.assertEqual(data["validation"][0]["image"], expected)
                    self.assertEqual(ref.get("dataset_split", "validation"), expected)

                for missing in ("train", "test"):
                    error = f"no {kind} samples in the {missing} split"
                    with self.assertRaisesRegex(ValueError, error):
                        check_training_release(pin, kind, verify_media=False)
                    with self.assertRaisesRegex(ValueError, error):
                        load_training_release(pin.trainer_args()[1], kind)

    def test_resume_rejects_a_run_that_used_validation(self):
        old = {"dataset_release_id": "id"}
        new = {**old, "dataset_split": "test"}
        for previous, requested in ((old, new), (new, old)):
            with self.assertRaisesRegex(ValueError, "differs"):
                _record_training_data(
                    Mock(),
                    "run",
                    previous,
                    "name",
                    requested,
                    existing_parent=True,
                    continuing=True,
                )

    @patch("dataset_release.training._open_release")
    def test_evaluation_reads_only_validation_and_closes_storage(self, open_release):
        from io import BytesIO
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from PIL import Image
        from validation_detector import DetectorValidator, ValidationConfig

        pin = {"name": "seeds", "version": "v1", "manifest_sha256": "a" * 64, "container": "datasets"}
        png = BytesIO()
        Image.new("RGB", (2, 3)).save(png, "PNG")
        reader = open_release.return_value = Mock(categories={0: "A", 1: "B"})
        reader.read_media = AsyncMock(return_value=png.getvalue())
        reader.classifier_index.return_value = [{"image": "crop.png", "label": 1}]
        with released_validation("classifier", pin) as (data, categories):
            reader.classifier_index.assert_called_once_with("validation")
            reader.read_media.assert_not_awaited()
            self.assertEqual(categories, {0: "B"})
            self.assertEqual(data[0]["label"], 0)
        reader.controller.storage.close.assert_called_once()

        reader.detector_index.return_value = [{
            "image_id": 72, "image": "seed.png", "width": 2, "height": 3,
            "objects": {"id": [1], "area": [2], "bbox": [[0, 0, 2, 1]], "category": [1]},
        }]
        with TemporaryDirectory() as root:
            validator = DetectorValidator(ValidationConfig(None, Path(root), validation_release=pin))
            validator.load_data()
            reader.detector_index.assert_called_once_with("validation")
            self.assertEqual(reader.controller.storage.close.call_count, 2)
            image = validator._images["img_0"]
            self.assertEqual(image["file_name"], "72")
            self.assertEqual(image["_pil_image"].getpixel((0, 0)), (0, 0, 0))

        reader.detector_index.return_value = []
        with self.assertRaisesRegex(ValueError, "No Validation"):
            validator.load_data()
        self.assertEqual(reader.controller.storage.close.call_count, 3)
