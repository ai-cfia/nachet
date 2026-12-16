"""Released split selection and checkpoint compatibility."""

import unittest
from unittest.mock import Mock, patch

from training_release import ReleaseInput, check_training_release, load_training_release
from training_runtime import _record_training_data


class TrainingReleaseTests(unittest.TestCase):
    @patch("training_release._open_release")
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
            with self.subTest(kind=kind):
                getattr(reader, kind + "_index").side_effect = rows
                reader.registration.training_reference.return_value = {}
                missing = None
                ref = check_training_release(pin, kind, verify_media=False)
                data, _ = load_training_release(pin.trainer_args()[1], kind)
                self.assertEqual(data["train"][0]["image"], "train")
                self.assertEqual(data["validation"][0]["image"], "test")
                self.assertEqual(ref["dataset_split"], "test")

                for missing in ("train", "test"):
                    error = f"no {kind} samples in the {missing} split"
                    with self.assertRaisesRegex(ValueError, error):
                        check_training_release(pin, kind, verify_media=False)
                    with self.assertRaisesRegex(ValueError, error):
                        load_training_release(pin.trainer_args()[1], kind)

    def test_resume_rejects_a_run_that_used_validation(self):
        old = {"dataset_release_id": "id"}
        with self.assertRaisesRegex(ValueError, "differs"):
            _record_training_data(
                Mock(),
                "run",
                old,
                "name",
                {**old, "dataset_split": "test"},
                existing_parent=True,
                continuing=True,
            )
