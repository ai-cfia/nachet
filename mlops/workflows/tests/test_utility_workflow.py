"""Exercise CPU-only workflow commands in the utility environment."""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

import yaml
from mlflow import MlflowClient
from mlops.training.checkpoints import PARENT_RUN_TAG, TRAINING_WORKFLOW_TAG

WORKFLOWS = Path(__file__).resolve().parents[1]


class UtilityWorkflowTest(unittest.TestCase):
    def test_utility_environment_excludes_training_and_export_dependencies(self):
        """Check that the standalone runtime has no model frameworks."""
        for module in ("torch", "torchvision", "transformers", "onnxruntime", "nvidia"):
            with self.subTest(module=module):
                self.assertIsNone(find_spec(module))

    def test_initialize_run_creates_a_named_parent_and_resolves_it_from_a_child(self):
        """Exercise named run creation and failed-child lookup in the utility image."""
        workflow = WORKFLOWS / "classifier-training-workflow-template.yaml"
        spec = yaml.safe_load(workflow.read_text())["spec"]
        defaults = {
            parameter["name"]: parameter.get("value", "")
            for parameter in spec["arguments"]["parameters"]
        }
        container = next(
            template["container"]
            for template in spec["templates"]
            if template["name"] == "initialize-run"
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tracking_uri = (root / "mlruns").as_uri()
            environment = {
                **os.environ,
                **{item["name"]: item["value"] for item in container["env"]},
                "MLFLOW_TRACKING_URI": tracking_uri,
                "PYTHONPATH": str(WORKFLOWS.parent / "training"),
            }

            def initialize_run(parameters):
                """Render and execute the actual Argo container command."""
                values = {"workflow.name": "utility-smoke"} | {
                    f"workflow.parameters.{name}": value
                    for name, value in (defaults | parameters).items()
                }
                args = [
                    re.sub(
                        r"{{([^{}]+)}}", lambda match: values[match[1]], argument
                    ).replace("/tmp/", str(root) + "/")
                    for argument in container["args"]
                ]
                command = [sys.executable, *container["command"][1:], *args]
                subprocess.run(
                    command, env=environment, cwd=root, check=True, timeout=30
                )

            initialize_run(
                {
                    "mlflow-experiment-name": "Utility experiment",
                    "mlflow-run-name": "Utility parent",
                }
            )
            client = MlflowClient(tracking_uri=tracking_uri)
            run_id = (root / "mlflow-run-id").read_text().strip()
            run = client.get_run(run_id)
            self.assertEqual(run.info.run_name, "Utility parent")
            self.assertEqual(run.data.tags[TRAINING_WORKFLOW_TAG], "utility-smoke")
            self.assertEqual(
                client.get_experiment(run.info.experiment_id).name, "Utility experiment"
            )
            expected_url = (
                f"{environment['MLFLOW_PUBLIC_URL']}/#/experiments/"
                f"{run.info.experiment_id}/runs/{run_id}"
            )
            self.assertEqual(
                (root / "mlflow-run-url").read_text().strip(), expected_url
            )

            child = client.create_run(
                run.info.experiment_id, tags={PARENT_RUN_TAG: run_id}
            )
            client.set_terminated(child.info.run_id, status="FAILED")
            for parameters in (
                {"mlflow-child-run-id": child.info.run_id},
                {"resume-mlflow-run-id": run_id},
            ):
                with self.subTest(parameters=parameters):
                    initialize_run(parameters)
                    self.assertEqual(
                        (root / "mlflow-run-id").read_text().strip(), run_id
                    )
                    self.assertEqual(
                        (root / "mlflow-run-url").read_text().strip(), expected_url
                    )


if __name__ == "__main__":
    unittest.main()
