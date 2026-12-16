"""Verify checkpoint restore and retry with interrupted downloads."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from mlflow import MlflowClient
from nachet_utility.checkpoints import (
    REQUIRED_CHECKPOINT_FILES,
    resolve_checkpoint,
)


class CheckpointRestoreTest(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.run = self.root / "runs" / "training"
        self.output = self.run / "trainer-output"
        self.client = MlflowClient(tracking_uri=(self.root / "mlruns").as_uri())
        model = SimpleNamespace(artifact_location=(self.root / "archive").as_uri())
        get_model = patch.object(self.client, "get_logged_model", return_value=model)
        get_model.start()
        self.addCleanup(get_model.stop)

    def test_dry_run_and_failed_download_leave_no_checkpoint(self):
        self.output.mkdir(parents=True)
        archives = {"checkpoint-1": "m-test"}

        def interrupted_download(*, artifact_uri, dst_path, tracking_uri):
            (Path(dst_path) / "partial-model").write_bytes(b"partial")
            raise OSError("download interrupted")

        with patch(
            "mlflow.artifacts.download_artifacts", side_effect=interrupted_download
        ) as download:
            planned = resolve_checkpoint(
                self.client,
                self.output,
                "checkpoint-1",
                archives=archives,
                download=False,
            )
            self.assertEqual(planned, self.output / "checkpoint-1")
            download.assert_not_called()
            with self.assertRaisesRegex(OSError, "download interrupted"):
                resolve_checkpoint(
                    self.client, self.output, "checkpoint-1", archives=archives
                )
        self.assertEqual(list(self.output.glob("checkpoint-*")), [])
        self.assertEqual(list(self.output.glob(".restore-*")), [])

    def test_invalid_or_unavailable_checkpoint_preserves_partial_local_files(self):
        partial = self.output / "checkpoint-1"
        partial.mkdir(parents=True)
        (partial / "trainer_state.json").write_text("partial")
        for name in ("checkpoint-1", ".."):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "incomplete|invalid"),
            ):
                resolve_checkpoint(self.client, self.output, name, archives={})
        self.assertEqual((partial / "trainer_state.json").read_text(), "partial")

    def test_concurrent_restores_share_one_download_and_clear_stale_staging(self):
        self.output.mkdir(parents=True)
        staging = self.output / ".restore-checkpoint-7"
        staging.mkdir()
        (staging / "abandoned").write_bytes(b"partial")
        entered, release = Event(), Event()

        def download(*, artifact_uri, dst_path, tracking_uri):
            self.assertFalse((Path(dst_path) / "abandoned").exists())
            restored = Path(dst_path) / "model" / "artifacts" / "checkpoint-7"
            restored.mkdir(parents=True)
            for name in (*REQUIRED_CHECKPOINT_FILES, "model.safetensors"):
                (restored / name).touch()
            entered.set()
            if not release.wait(timeout=5):
                raise TimeoutError("test did not release download")
            return restored.parent.parent

        archives = {"checkpoint-7": "fixture-model"}
        with patch(
            "mlflow.artifacts.download_artifacts", side_effect=download
        ) as mocked:
            with ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(
                    resolve_checkpoint,
                    self.client,
                    self.output,
                    "checkpoint-7",
                    archives=archives,
                )
                self.assertTrue(entered.wait(timeout=5))
                second = workers.submit(
                    resolve_checkpoint,
                    self.client,
                    self.output,
                    "checkpoint-7",
                    archives=archives,
                )
                release.set()
                self.assertEqual(first.result(timeout=5), second.result(timeout=5))
            self.assertEqual(mocked.call_count, 1)
        self.assertFalse(staging.exists())
