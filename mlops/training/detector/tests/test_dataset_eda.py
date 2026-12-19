"""The parent run describes the release even when no checkpoints are evaluated."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dataset_eda import main, photo_outliers, write_report
from dataset_release.reader import ReleasedDataset
from mlflow import MlflowClient
from PIL import Image


class DatasetEDATests(unittest.TestCase):
    def test_combined_photo_outliers(self):
        categories = dict(enumerate("ABCDEFG"))
        photos = dict(enumerate([0, 9, 10, 11, 12, 13, 40]))
        self.assertEqual(photo_outliers(photos, categories), {"A": 0, "G": 40})
        self.assertEqual(photo_outliers({0: 3}, {0: "A"}), {})

    @patch("dataset_release.training._open_release")
    def test_parent_artifacts(self, open_release):
        reader = open_release.return_value = Mock(spec=ReleasedDataset)
        reader.categories = {0: "Avena", 1: "Bromus"}
        reader.controller = Mock()
        reader.manifest = SimpleNamespace(name="seeds", version="v1", crop_recipe=None)
        labels = {"train": [[0, 0, 1]], "test": [[0], []], "validation": []}

        def rows_for_split(split):
            for categories in labels[split]:
                yield {"objects": {"category": categories}}

        reader.detector_index.side_effect = rows_for_split
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = MlflowClient(tracking_uri=(root / "mlruns").as_uri())
            experiment = client.create_experiment(
                "eda", artifact_location=(root / "artifacts").as_uri()
            )
            run_id = client.create_run(experiment).info.run_id
            with self.assertRaisesRegex(ValueError, "no classifier crops"):
                write_report(reader, "classifier", root)

            for kind in ("detector", "classifier"):
                crops = kind == "classifier"
                reader.manifest.crop_recipe = {} if crops else None
                argv = [
                    "dataset_eda",
                    f"--parent-run-id={run_id}",
                    f"--kind={kind}",
                    "--dataset-name=seeds",
                    "--dataset-version=v1",
                    "--dataset-container=bucket",
                    "--expected-manifest-sha256=" + "a" * 64,
                ]
                with (
                    patch("sys.argv", argv),
                    patch("dataset_eda.MlflowClient", return_value=client),
                ):
                    main()
                self.assertFalse(open_release.await_args.args[1])
                folder = Path(
                    client.download_artifacts(run_id, f"dataset/seeds/v1/{kind}")
                )
                with (folder / "species_distribution.csv").open() as stream:
                    rows = list(csv.reader(stream))
                self.assertEqual(len(rows), 7)
                self.assertIn(["Avena", "train", "1", "2", "2" if crops else ""], rows)
                self.assertIn(
                    ["Bromus", "validation", "0", "0", "0" if crops else ""], rows
                )
                summary = json.loads((folder / "summary.json").read_text())
                stats = summary["photos_per_species"]
                self.assertEqual(stats["train"]["cv_percent"], 0)
                self.assertEqual(stats["test"]["min"], 0)
                self.assertIsNone(stats["validation"]["cv_percent"])
                self.assertEqual(stats["combined"]["mean"], 1.5)
                totals = summary["splits"]
                self.assertEqual(totals["train"]["photos"], 1)
                self.assertEqual(totals["test"]["photos"], 2)
                self.assertEqual(totals["train"]["annotations"], 3)
                self.assertEqual(totals["train"]["crops"], 3 if crops else None)
                self.assertEqual(stats["combined"]["outliers"], {})
                for filename in ("species_distribution.png", "photo_histogram.png"):
                    with Image.open(folder / filename) as chart:
                        chart.verify()
            self.assertEqual(len(client.search_runs([experiment])), 1)
            reader.read_media.assert_not_called()
