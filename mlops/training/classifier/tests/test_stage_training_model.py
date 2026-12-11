"""Exercise shared model staging without S3 or a GPU."""

import os
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from nachet_utility.training_release import main as verify_release
from stage_training_model import base_model_directory, training_model_directory


class StageTrainingModelTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(TemporaryDirectory()))
        self.bucket = "test-model-bucket"
        self.prefix = "fixtures/checkpoint/"
        self.source = f"s3://{self.bucket}/{self.prefix}"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "NACHET_MODEL_TEMP_DIR": str(self.scratch),
                    "S3_ENDPOINT_URL": "https://s3.example.invalid",
                    "S3_ACCESS_KEY": "fake-access",
                    "S3_SECRET_KEY": "fake-secret",
                },
                clear=True,
            )
        )
        self.client = Mock()
        self.create_client = self.enterContext(
            patch("stage_training_model.create_s3_client", return_value=self.client)
        )

    def list_files(self, *names):
        paginator = self.client.get_paginator.return_value
        paginator.paginate.return_value = [
            {"Contents": [{"Key": self.prefix + name}]} for name in names
        ]

    def test_downloads_nested_files_and_cleans_up_after_use(self):
        self.list_files("", "config.json", "nested/model.safetensors")
        self.client.get_object.side_effect = [
            {"Body": BytesIO(b"config")},
            {"Body": BytesIO(b"weights")},
        ]

        with base_model_directory(self.source) as model:
            self.assertEqual(model.parent, self.scratch)
            self.assertEqual((model / "config.json").read_bytes(), b"config")
            self.assertEqual(
                (model / "nested/model.safetensors").read_bytes(), b"weights"
            )
        self.assertFalse(model.exists())
        self.client.get_paginator.return_value.paginate.assert_called_once_with(
            Bucket=self.bucket, Prefix=self.prefix
        )
        config = self.create_client.call_args.args[0]
        self.assertEqual(config["s3_endpoint_url"], "https://s3.example.invalid")
        self.assertEqual(config["s3_access_key"], "fake-access")
        self.assertEqual(config["s3_secret_key"], "fake-secret")

    def test_failed_download_is_cleaned_up_and_can_be_retried(self):
        self.list_files("config.json", "model.safetensors")
        self.client.get_object.side_effect = [
            {"Body": BytesIO(b"config")},
            OSError("download interrupted"),
            {"Body": BytesIO(b"config")},
            {"Body": BytesIO(b"weights")},
        ]

        with (
            self.assertRaisesRegex(OSError, "download interrupted"),
            base_model_directory(self.source),
        ):
            self.fail("training received an incomplete model")
        self.assertEqual(list(self.scratch.iterdir()), [])
        with base_model_directory(self.source) as model:
            self.assertEqual((model / "model.safetensors").read_bytes(), b"weights")

    def test_empty_prefix_or_unsafe_key_leaves_no_download(self):
        for names, error in ((("",), FileNotFoundError), (("../outside",), ValueError)):
            with self.subTest(names=names):
                self.list_files(*names)
                with (
                    self.assertRaises(error),
                    base_model_directory(self.source),
                ):
                    self.fail("training received an invalid model")
                self.assertEqual(list(self.scratch.iterdir()), [])
        self.client.get_object.assert_not_called()

    def test_model_source_does_not_use_mlflow_credentials(self):
        with (
            patch.dict(
                os.environ,
                {
                    "AWS_ACCESS_KEY_ID": "fake-mlflow-access",
                    "AWS_SECRET_ACCESS_KEY": "fake-mlflow-secret",
                },
                clear=True,
            ),
            self.assertRaisesRegex(ValueError, "model-source requires S3_ACCESS_KEY"),
        ):
            with base_model_directory(self.source):
                self.fail("training used the MLflow credentials")
        self.create_client.assert_not_called()

    def test_checkpoint_missing_processor_uses_the_base_model(self):
        checkpoint = self.scratch / "checkpoint-1"
        checkpoint.mkdir()
        (checkpoint / "config.json").touch()
        self.list_files("config.json")
        self.client.get_object.return_value = {"Body": BytesIO(b"config")}

        with training_model_directory(self.source, checkpoint, dry_run=False) as model:
            self.assertNotEqual(model, checkpoint)
            self.assertEqual((model / "config.json").read_bytes(), b"config")
        self.client.get_object.assert_called_once()

    def test_dataset_verifier_needs_no_model(self):
        args = [
            "nachet_utility.training_release",
            "--kind",
            "classifier",
            "--dataset-name",
            "example",
            "--dataset-version",
            "v1",
            "--expected-manifest-sha256",
            "a" * 64,
            "--dataset-container",
            "test-dataset-bucket",
        ]
        with (
            patch("sys.argv", args),
            patch("nachet_utility.training_release.check_training_release") as check_release,
        ):
            verify_release()
        release, kind = check_release.call_args.args
        self.assertEqual(
            (release.name, release.version, kind), ("example", "v1", "classifier")
        )
        self.assertEqual(check_release.call_args.kwargs, {"verify_media": True})
        self.create_client.assert_not_called()
