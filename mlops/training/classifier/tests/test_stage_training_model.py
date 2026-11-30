"""Exercise shared model staging without S3 or a GPU."""

import os
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from stage_training_model import base_model_directory, check_base_model


class StageTrainingModelTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(TemporaryDirectory()))
        self.local_model = self.scratch / "local-model"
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

    def test_preflight_checks_access_without_downloading(self):
        self.list_files("", "config.json")
        check_base_model(self.local_model, self.source)

        self.client.head_object.assert_called_once_with(
            Bucket=self.bucket, Key=f"{self.prefix}config.json"
        )
        self.client.get_object.assert_not_called()
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_downloads_nested_files_and_cleans_up_after_use(self):
        self.list_files("", "config.json", "nested/model.safetensors")
        self.client.get_object.side_effect = [
            {"Body": BytesIO(b"config")},
            {"Body": BytesIO(b"weights")},
        ]

        with base_model_directory(self.local_model, self.source) as model:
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
            base_model_directory(self.local_model, self.source),
        ):
            self.fail("training received an incomplete model")
        self.assertEqual(list(self.scratch.iterdir()), [])
        with base_model_directory(self.local_model, self.source) as model:
            self.assertEqual((model / "model.safetensors").read_bytes(), b"weights")

    def test_empty_prefix_or_unsafe_key_leaves_no_download(self):
        for names, error in ((("",), FileNotFoundError), (("../outside",), ValueError)):
            with self.subTest(names=names):
                self.list_files(*names)
                with (
                    self.assertRaises(error),
                    base_model_directory(self.local_model, self.source),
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
            check_base_model(self.local_model, self.source)
        self.create_client.assert_not_called()

    def test_blank_source_uses_local_directory_without_s3(self):
        self.local_model.mkdir()

        check_base_model(self.local_model, "")
        with base_model_directory(self.local_model, "") as model:
            self.assertEqual(model, self.local_model)
        self.assertTrue(self.local_model.exists())
        self.create_client.assert_not_called()
