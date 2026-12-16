"""Exercise run lookup and initialization against a local MLflow store."""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from mlflow import MlflowClient
from nachet_utility.mlflow_run import (
    DESCRIPTION_TAG,
    PARENT_RUN_TAG,
    TRAINING_WORKFLOW_TAG,
    build_mlflow_run_url,
    find_named_run,
    get_or_create_mlflow_run,
)


class MlflowRunTest(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tracking_uri = (self.root / "mlruns").as_uri()
        self.client = MlflowClient(tracking_uri=self.tracking_uri)
        self.experiment_id = self.client.create_experiment("Seeds")
        self.other_experiment_id = self.client.create_experiment("Other seeds")

    def new_parent(self, name: str = "Trial") -> str:
        return get_or_create_mlflow_run(
            self.client,
            "first-workflow",
            None,
            experiment_name="Seeds",
            parent_name=name,
        )

    def test_reuses_named_parent_and_updates_descriptions(self) -> None:
        name = """Trial "a" against 'b'"""
        parent = self.new_parent(name)
        self.client.create_run(
            self.experiment_id, run_name=name, tags={PARENT_RUN_TAG: parent}
        )
        self.assertEqual(
            get_or_create_mlflow_run(
                self.client,
                "continuation",
                None,
                experiment_id=self.experiment_id,
                parent_name=name,
                experiment_description="Seed experiments",
                run_description="Updated trial",
            ),
            parent,
        )
        self.assertEqual(
            self.client.get_run(parent).data.tags[DESCRIPTION_TAG], "Updated trial"
        )
        self.assertEqual(
            self.client.get_run(parent).data.tags[TRAINING_WORKFLOW_TAG],
            "first-workflow",
        )
        self.assertEqual(
            self.client.get_experiment(self.experiment_id).tags[DESCRIPTION_TAG],
            "Seed experiments",
        )

    def test_reuses_explicit_id_when_parent_names_are_ambiguous(self) -> None:
        first = self.new_parent()
        self.client.create_run(self.experiment_id, run_name="Trial")
        with self.assertRaisesRegex(ValueError, "Multiple MLflow runs"):
            self.new_parent()
        self.assertEqual(get_or_create_mlflow_run(self.client, "next", first), first)

    def test_resolves_parent_from_failed_child(self) -> None:
        parent = self.new_parent()
        child = self.client.create_run(
            self.experiment_id, run_name="attempt", tags={PARENT_RUN_TAG: parent}
        ).info.run_id
        self.client.set_terminated(child, status="FAILED")

        actual = get_or_create_mlflow_run(
            self.client, "continuation", None, child_run_id=child
        )
        self.assertEqual(actual, parent)
        found = find_named_run(self.client, self.experiment_id, "attempt", parent)
        self.assertIsNotNone(found)
        self.assertEqual(self.client.get_run(child).info.status, "FAILED")

    def test_rejects_conflicting_ids_and_names(self) -> None:
        parent = self.new_parent()
        other = self.new_parent("Other trial")
        child = self.client.create_run(
            self.experiment_id, tags={PARENT_RUN_TAG: parent}
        ).info.run_id
        cases = (
            (other, {"child_run_id": child}, "does not belong to the selected parent"),
            (child, {}, "parent/child hierarchy"),
            (parent, {"parent_name": "Other trial"}, "run name and ID"),
            (
                parent,
                {"experiment_id": self.other_experiment_id},
                "selected experiment",
            ),
            (parent, {"experiment_name": "Other seeds"}, "experiment name and ID"),
        )
        for run_id, options, message in cases:
            with (
                self.subTest(options=options),
                self.assertRaisesRegex(ValueError, message),
            ):
                get_or_create_mlflow_run(self.client, "next", run_id, **options)

    def test_installed_cli_writes_parent_id_and_url(self) -> None:
        run_id_path = self.root / "run-id"
        url_path = self.root / "run-url"
        command = [
            str(Path(sys.executable).with_name("nachet-mlflow-run")),
            "--workflow-name",
            "workflow",
            "--run-name",
            "New trial",
            "--output-id",
            str(run_id_path),
            "--output-url",
            str(url_path),
        ]
        environment = dict(
            os.environ,
            MLFLOW_TRACKING_URI=self.tracking_uri,
            MLFLOW_EXPERIMENT_NAME="New experiment",
            MLFLOW_PUBLIC_URL="https://mlflow.test/",
        )
        result = subprocess.run(
            command,
            cwd=self.root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = run_id_path.read_text().strip()
        experiment = self.client.get_experiment_by_name("New experiment")
        self.assertIsNotNone(experiment)
        self.assertEqual(
            self.client.get_run(run_id).info.experiment_id, experiment.experiment_id
        )
        self.assertEqual(run_id_path.read_text(), f"{run_id}\n")
        self.assertEqual(
            url_path.read_text(),
            f"https://mlflow.test/#/experiments/{experiment.experiment_id}/runs/{run_id}\n",
        )
        run_id_path.unlink()
        url_path.unlink()
        result = subprocess.run(
            [*command, "--run-id", run_id, "--resume-mlflow-run-id", "other"],
            cwd=self.root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("must identify the same parent", result.stderr)
        self.assertFalse(run_id_path.exists())
        self.assertFalse(url_path.exists())

    def test_run_url_escapes_identifiers(self) -> None:
        self.assertEqual(
            build_mlflow_run_url("https://mlflow.test/base/", "experiment/1", "run 2#"),
            "https://mlflow.test/base/#/experiments/experiment%2F1/runs/run%202%23",
        )
