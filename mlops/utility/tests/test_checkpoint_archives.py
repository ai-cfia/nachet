"""Exercise legacy and tagged checkpoint archives with a local MLflow client."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from mlflow import MlflowClient
from nachet_utility.checkpoints import (
    REQUIRED_CHECKPOINT_FILES,
    archived_checkpoints_for_run,
    checkpoint_is_complete,
    resolve_checkpoint,
    resume_archive_tag,
)
from nachet_utility.mlflow_run import PARENT_RUN_TAG, TRAINING_WORKFLOW_TAG


class CheckpointArchiveTest(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tracking_uri = (self.root / "mlruns").as_uri()
        self.client = MlflowClient(tracking_uri=self.tracking_uri)
        self.experiment_id = self.client.create_experiment("Seed checkpoints")
        self.parent = self.client.create_run(self.experiment_id).info.run_id
        self.child = self.client.create_run(
            self.experiment_id,
            tags={PARENT_RUN_TAG: self.parent},
        ).info.run_id
        self.client.log_param(
            self.child, "output_dir", "/runs/legacy-workflow/trainer-output"
        )

    def archive(
        self,
        name: str,
        source: str,
        *,
        workflow: str | None = None,
        complete: bool = True,
    ) -> str:
        tags = {TRAINING_WORKFLOW_TAG: workflow} if workflow else None
        model = self.client.create_logged_model(
            self.experiment_id,
            name=name,
            source_run_id=source,
            tags=tags,
        )
        artifacts = self.root / model.model_id
        checkpoint = artifacts / "artifacts" / name
        checkpoint.mkdir(parents=True)
        for filename in REQUIRED_CHECKPOINT_FILES:
            (checkpoint / filename).write_text(filename)
        if complete:
            (checkpoint / "model.safetensors").write_text(model.model_id)
        self.client.log_model_artifacts(model.model_id, str(artifacts))
        self.client.finalize_logged_model(model.model_id, "READY")
        return model.model_id

    def test_archive_discovery_keeps_workflow_provenance_and_continuation_reference(
        self,
    ) -> None:
        legacy = self.archive("checkpoint-2", self.child)
        tagged = self.archive("checkpoint-2", self.child, workflow="tagged-workflow")
        failed = self.archive("checkpoint-9", self.child, workflow="tagged-workflow")
        self.client.finalize_logged_model(failed, "FAILED")
        unrelated = self.client.create_run(self.experiment_id).info.run_id
        self.archive("checkpoint-10", unrelated, workflow="tagged-workflow")

        for workflow, archive in [
            ("legacy-workflow", legacy),
            ("tagged-workflow", tagged),
        ]:
            with self.subTest(workflow=workflow):
                self.assertEqual(
                    archived_checkpoints_for_run(self.client, self.parent, workflow),
                    {"checkpoint-2": archive},
                )
        self.client.set_tag(
            self.parent, resume_archive_tag("continuation"), f"checkpoint-2:{legacy}"
        )
        self.assertEqual(
            archived_checkpoints_for_run(self.client, self.parent, "continuation"),
            {"checkpoint-2": legacy},
        )
        self.assertEqual(
            archived_checkpoints_for_run(
                self.client,
                self.parent,
                "tagged-workflow",
                child_run_id=self.child,
            ),
            {"checkpoint-2": tagged},
        )
        with self.assertRaisesRegex(ValueError, "parent/child hierarchy"):
            archived_checkpoints_for_run(
                self.client,
                unrelated,
                "tagged-workflow",
                child_run_id=self.child,
            )

    def test_download_uses_injected_tracking_uri_and_retains_incomplete_local_copy(
        self,
    ) -> None:
        incomplete = self.archive("checkpoint-1", self.child, complete=False)
        complete = self.archive("checkpoint-1", self.child, complete=True)
        output = self.root / "output"
        local = output / "checkpoint-1"
        local.mkdir(parents=True)
        (local / "partial").write_text("keep this file until a complete download")
        with patch.dict(
            os.environ, {"MLFLOW_TRACKING_URI": (self.root / "other").as_uri()}
        ):
            with self.assertRaisesRegex(ValueError, "archive is incomplete"):
                resolve_checkpoint(
                    self.client, output, local.name, archives={local.name: incomplete}
                )
            self.assertTrue((local / "partial").is_file())
            restored = resolve_checkpoint(
                self.client, output, local.name, archives={local.name: complete}
            )

        self.assertTrue(checkpoint_is_complete(restored))
        self.assertFalse((local / "partial").exists())
        self.assertEqual((restored / "model.safetensors").read_text(), complete)
        self.assertFalse(list(output.glob(".restore-*")))

    def test_installed_cli_checks_and_stages_mlflow_archives(self) -> None:
        archive = self.archive("checkpoint-4", self.child, workflow="tagged-workflow")
        options = self.root / "options"
        selected = self.root / "selected"
        destination = self.root / "pod" / "checkpoint-4"
        command = [
            str(Path(sys.executable).with_name("nachet-checkpoints")),
            "--run-id",
            "tagged-workflow",
            "--mlflow-run-id",
            self.parent,
        ]
        environment = dict(os.environ, MLFLOW_TRACKING_URI=self.tracking_uri)

        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [*command, *args],
                cwd=self.root,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )

        result = run("list", "--output", str(options))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"enum": ["checkpoint-4"]})
        selection = (
            "validate-selection",
            "--checkpoint-options",
            options.read_text(),
            "--selected-checkpoint",
            "checkpoint-4",
            "--output",
            str(selected),
        )
        result = run(*selection)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(selected.read_text(), '["checkpoint-4"]\n')
        result = run(
            "stage", "--checkpoint", "checkpoint-4", "--destination", str(destination)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(checkpoint_is_complete(destination))
        self.assertEqual((destination / "model.safetensors").read_text(), archive)

        self.client.finalize_logged_model(archive, "FAILED")
        selected.unlink()
        result = run(*selection)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is no longer available in MLflow", result.stderr)
        self.assertFalse(selected.exists())
