"""Preflight checks for named evaluation datasets."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from dataset_release.contract import Source
from dataset_release.training_release import ReleaseInput
from evaluation_inputs import (
    _file_keys,
    evaluation_info,
    main,
    overlap_note,
    preflight,
    release_membership,
)

PIN = {"name": "review", "version": "v1", "manifest_sha256": "a" * 64, "container": "datasets"}


class EvaluationSetTests(unittest.TestCase):
    def test_overlap_is_disclosed_without_excluding_samples(self):
        specimen = {("specimen", "tray-a")}
        self.assertIn("inflate", overlap_note(specimen, specimen, True))
        for key in ("source", "filename"):
            shared = {(key, "parent.png")}
            self.assertIn("possible overlap", overlap_note(shared, shared, True))
        shared = specimen | {("file", "parent.png")}
        self.assertIn("not independent", overlap_note(shared, shared, False))

    @patch("dataset_release.training_release.open_release")
    def test_detector_checks_only_classes_used_in_the_selected_images(self, open_release):
        reader = open_release.return_value = Mock()
        reader.read_media = AsyncMock(return_value=b"verified bytes")
        reader.categories = {0: "unused", 1: "Avena"}
        reader.images = {7: SimpleNamespace(file_name="seed.png", sources=[])}
        reader.detector_index.return_value = [
            {"image_id": 7, "image": "seed.png", "objects": {"category": [1]}}
        ]
        info = evaluation_info("detector", {"release": PIN}, ["Avena", "Wheat"])
        self.assertEqual(info.class_counts, {"Avena": 1})
        reader.read_media.assert_awaited_once_with("seed.png")
        reader.read_media.reset_mock()
        base = evaluation_info("detector", {"release": PIN}, ["Avena"], reader=reader)
        self.assertEqual(base.class_counts, info.class_counts)
        reader.read_media.assert_not_awaited()
        reader.detector_index.return_value[0]["objects"]["category"] = []
        with self.assertRaisesRegex(ValueError, "No annotated boxes"):
            evaluation_info("detector", {"release": PIN}, ["Avena"], reader=reader)
        reader.controller.storage.close.assert_called_once()

    @patch("dataset_release.training_release.open_release")
    def test_validation_reuses_the_training_reader_even_on_failure(self, open_release):
        reader = open_release.return_value = Mock(categories={0: "Avena"})
        reader.images = {1: SimpleNamespace(file_name="parent.png", sources=[])}
        reader.classifier_index.side_effect = lambda split: iter(
            [] if split == "validation" else [{"image_id": 1, "image": "crop.png"}]
        )
        args = SimpleNamespace(kind="classifier", external="none",
                               evaluation_sets=[{"name": "base", "release": "training"}])
        with self.assertRaisesRegex(ValueError, "base.*No Validation"):
            preflight(args, ReleaseInput(**PIN))
        open_release.assert_awaited_once()
        reader.registration.training_reference.assert_not_called()
        reader.controller.storage.close.assert_called_once()

    @patch("dataset_release.training_release.open_release")
    def test_named_external_set_with_release_training(self, open_release):
        from PIL import Image

        reader = open_release.return_value = Mock(categories={0: "seed"})
        reader.images = {1: SimpleNamespace(file_name="parent.png", sources=[])}
        reader.detector_index.side_effect = lambda split: iter([
            {"image_id": 1, "image": "parent.png", "objects": {"bbox": [[0, 0, 1, 1]]}}
        ])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            images = []
            boxes = []
            for i in range(2):
                name = f"{i}.png"
                Image.new("RGB", (2, 2)).save(root / name)
                images.append({"id": i, "file_name": name, "width": 2, "height": 2})
                boxes.append({"id": i, "image_id": i, "category_id": 1, "bbox": [0, 0, 1, 1]})
            images[0]["sources"] = ["camera-1"]
            coco = root / "annotations.json"
            coco.write_text(json.dumps({"images": images, "annotations": boxes,
                                       "categories": [{"id": 1, "name": "seed"}]}))
            config = root / "config.json"
            config.write_text(json.dumps({"sources": [{"json_path": str(coco), "images_dir": directory}]}))
            output = root / "sets.json"
            argv = ["evaluation_inputs", "--kind", "detector", "--dataset-name", PIN["name"],
                    "--dataset-version", PIN["version"], "--expected-manifest-sha256", PIN["manifest_sha256"],
                    "--dataset-container", PIN["container"], "--sets-output", str(output),
                    "--evaluation-sets", json.dumps([{"name": "uat", "path": str(config)}])]
            with patch("sys.argv", argv):
                main()
            item, = json.loads(output.read_text())
            self.assertEqual(item["name"], "uat")
            self.assertEqual(item["class_counts"], {"seed": 2})
            self.assertIn("could not be fully checked", item["source"]["overlap_note"])

            args = SimpleNamespace(kind="detector", external=str(config),
                                   evaluation_sets=[{"name": "uat", "path": str(config)}])
            sets = preflight(args, ReleaseInput(**PIN))
            self.assertEqual([item["name"] for item in sets], ["base", "uat"])
            args.evaluation_sets = []
            for release in (None, ReleaseInput(**PIN)):
                self.assertEqual(preflight(args, release), [])
            coco.write_text(json.dumps({"images": images, "annotations": [],
                                       "categories": [{"id": 1, "name": "seed"}]}))
            for release in (None, ReleaseInput(**PIN)):
                with self.assertRaisesRegex(ValueError, "No usable detector images"):
                    preflight(args, release)

    def test_external_path_matching_a_release_source_warns_without_claiming_identity(self):
        path = Path("seed.png").resolve()
        image = SimpleNamespace(file_name="parent.png", sources=[Source(original_path=str(path))])
        keys, _ = release_membership(SimpleNamespace(images={1: image}), [{"image_id": 1, "image": "crop"}])
        self.assertIn("possible overlap", overlap_note(keys, set(_file_keys(path)), False))

    def test_preflight_requires_a_release_even_without_evaluation_sets(self):
        for sets in ([], [{"name": "uat", "path": "/missing"}]):
            args = SimpleNamespace(evaluation_sets=sets, external="none")
            with self.subTest(sets=sets), self.assertRaisesRegex(ValueError, "pinned training release"):
                preflight(args, None)

    @patch("evaluation_inputs.release_reader")
    def test_missing_external_input_fails_before_opening_training_data(self, reader):
        for kind in ("classifier", "detector"):
            args = SimpleNamespace(kind=kind, external="/missing/uat", evaluation_sets=[])
            for release in (None, ReleaseInput(**PIN)):
                with self.subTest(kind=kind, release=release), self.assertRaisesRegex(ValueError, "invalid"):
                    preflight(args, release)
        reader.assert_not_called()

    @patch("evaluation_inputs.release_reader")
    def test_invalid_selection_never_opens_a_dataset(self, reader):
        args = SimpleNamespace(kind="detector", external="none")
        valid = {"name": "base", "release": PIN}
        for items in (
            [valid, valid],
            [{**valid, "image_ids": [1]}],
            [{"name": "batch", "release": {**PIN, "image_ids": [1]}}],
            [{"name": "batch", "release": {**PIN, "split": "test"}}],
            [{**valid, "where": {"batch": "A"}}],
            [{"name": "../escape", "path": "data.json"}],
            [{"name": "uat", "path": ""}],
            [{"name": "uat", "path": "/missing/validation.json"}],
            [{"name": "batch", "release": {"version": "v1"}}],
        ):
            with self.subTest(items=items), self.assertRaises(ValueError):
                args.evaluation_sets = items
                preflight(args, ReleaseInput(**PIN))
        reader.assert_not_called()

    def test_crop_keeps_parent_identity_even_without_a_specimen_group(self):
        image = SimpleNamespace(file_name="parent", sources=[Source(original_path="a")])
        reader = SimpleNamespace(images={1: image})
        rows = [{"image_id": 1, "image": "crop"}]
        keys, complete = release_membership(reader, rows)
        self.assertLessEqual({("source", "a"), ("file", "parent"), ("file", "crop")}, keys)
        self.assertFalse(complete)
