"""Run the Argo tracking and checkpoint steps with the installed utility package.

The image build runs this suite as a non-root user, outside any source
directory and without network access. CI also runs it against the locked
environment.
"""

import json
import os
import re
import subprocess
import sys
from importlib.metadata import distributions
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from mlflow import MlflowClient
from nachet_utility.checkpoints import REQUIRED_CHECKPOINT_FILES, checkpoint_is_complete
from nachet_utility.mlflow_run import PARENT_RUN_TAG, TRAINING_WORKFLOW_TAG

TRAINING_RUN = "nachet-classifier-training-x7k2p"
CHECKPOINT = "checkpoint-12"
# Training frameworks and GPU runtimes belong in the trainer and export images.
EXCLUDED_DISTRIBUTION_PREFIXES = (
    "cuda",
    "nvidia",
    "onnxruntime",
    "torch",
    "transformers",
)


def normalized_name(name: str) -> str:
    """Return a distribution name in its PEP 503 normalized form."""
    return re.sub(r"[-_.]+", "-", name).lower()


class UtilityImageTest(TestCase):
    def setUp(self) -> None:
        self.root = self.temporary_directory()
        self.volume = self.temporary_directory()
        self.tracking_uri = (self.root / "mlruns").as_uri()
        self.client = MlflowClient(tracking_uri=self.tracking_uri)
        self.environment = dict(
            os.environ,
            MLFLOW_TRACKING_URI=self.tracking_uri,
            MLFLOW_PUBLIC_URL="https://mlflow.test/",
        )

    def temporary_directory(self) -> Path:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def run_module(self, module: str, *args: str) -> str:
        """Run a utility module as the workflow templates do and return stdout."""
        result = subprocess.run(
            [sys.executable, "-I", "-m", module, *args],
            cwd=self.root,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def archive_checkpoint(self, parent_id: str) -> str:
        """Log a complete checkpoint archive from a child training run."""
        experiment_id = self.client.get_run(parent_id).info.experiment_id
        child = self.client.create_run(
            experiment_id, tags={PARENT_RUN_TAG: parent_id}
        ).info.run_id
        model = self.client.create_logged_model(
            experiment_id,
            name=CHECKPOINT,
            source_run_id=child,
            tags={TRAINING_WORKFLOW_TAG: TRAINING_RUN},
        )
        artifacts = self.root / "archive"
        checkpoint = artifacts / "artifacts" / CHECKPOINT
        checkpoint.mkdir(parents=True)
        for name in REQUIRED_CHECKPOINT_FILES:
            (checkpoint / name).write_text(name, encoding="utf-8")
        (checkpoint / "model.safetensors").write_text(model.model_id, encoding="utf-8")
        self.client.log_model_artifacts(model.model_id, str(artifacts))
        self.client.finalize_logged_model(model.model_id, "READY")
        return model.model_id

    def test_runtime_excludes_training_frameworks(self) -> None:
        installed = {normalized_name(dist.metadata["Name"]) for dist in distributions()}
        excluded = sorted(
            name
            for name in installed
            if name.startswith(EXCLUDED_DISTRIBUTION_PREFIXES)
        )
        self.assertEqual(excluded, [])

    @skipUnless(hasattr(os, "getuid"), "POSIX user IDs are unavailable")
    def test_runs_as_non_root_user(self) -> None:
        self.assertNotEqual(os.getuid(), 0)

    def test_initializes_run_then_lists_validates_and_stages_checkpoint(
        self,
    ) -> None:
        run_id_file = self.root / "mlflow-run-id"
        run_url_file = self.root / "mlflow-run-url"
        self.run_module(
            "nachet_utility.mlflow_run",
            "--workflow-name",
            TRAINING_RUN,
            "--run-name",
            "Seed trial",
            "--experiment-name",
            "Seed checkpoints",
            "--output-id",
            str(run_id_file),
            "--output-url",
            str(run_url_file),
        )
        parent_id = run_id_file.read_text(encoding="utf-8").strip()
        self.assertTrue(
            run_url_file.read_text(encoding="utf-8").startswith(
                "https://mlflow.test/#/experiments/"
            )
        )
        archive_id = self.archive_checkpoint(parent_id)
        checkpoints = ("--run-id", TRAINING_RUN, "--mlflow-run-id", parent_id)

        options_file = self.root / "checkpoint-options"
        self.run_module(
            "nachet_utility.checkpoints",
            *checkpoints,
            "list",
            "--output",
            str(options_file),
        )
        options = options_file.read_text(encoding="utf-8")
        self.assertEqual(json.loads(options), {"enum": [CHECKPOINT]})

        selection_file = self.root / "selected-checkpoints"
        self.run_module(
            "nachet_utility.checkpoints",
            *checkpoints,
            "validate-selection",
            "--checkpoint-options",
            options,
            "--selected-checkpoint",
            CHECKPOINT,
            "none",
            "none",
            "--output",
            str(selection_file),
        )
        self.assertEqual(
            json.loads(selection_file.read_text(encoding="utf-8")), [CHECKPOINT]
        )

        destination = self.volume / CHECKPOINT
        self.run_module(
            "nachet_utility.checkpoints",
            *checkpoints,
            "stage",
            "--checkpoint",
            CHECKPOINT,
            "--destination",
            str(destination),
        )
        self.assertTrue(checkpoint_is_complete(destination))
        self.assertEqual(
            (destination / "model.safetensors").read_text(encoding="utf-8"),
            archive_id,
        )
        self.assertEqual(list(self.volume.glob(".restore-*")), [])
