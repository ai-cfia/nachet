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
            if split != "test" or has_test:
                yield {"image": split, "label": 0, "objects": {"bbox": [[1, 2, 3, 4]]}}

        for kind in ("classifier", "detector"):
            for has_test in (True, False):
                with self.subTest(kind=kind, has_test=has_test):
                    getattr(reader, kind + "_index").side_effect = rows
                    reader.registration.training_reference.return_value = {}
                    ref = check_training_release(pin, kind, verify_media=False)
                    logs = self.assertNoLogs if has_test else self.assertLogs
                    with logs("training_release", level="WARNING") as captured:
                        data, _ = load_training_release(pin.trainer_args()[1], kind)
                    if not has_test:
                        self.assertIn(f"no {kind} Test samples", captured.output[0])
                    expected = "test" if has_test else "validation"
                    self.assertEqual(data["train"][0]["image"], "train")
                    self.assertEqual(data["validation"][0]["image"], expected)
                    self.assertEqual(ref.get("dataset_split", "validation"), expected)

    def test_resume_rejects_a_different_partition_of_the_same_release(self):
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
