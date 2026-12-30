"""Check utility-image wiring and run the utility steps against local MLflow.

Run this suite with the locked utility environment or inside the utility image.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from mlflow import MlflowClient
from nachet_utility.checkpoints import REQUIRED_CHECKPOINT_FILES, checkpoint_is_complete
from nachet_utility.mlflow_run import PARENT_RUN_TAG, TRAINING_WORKFLOW_TAG

WORKFLOWS = Path(__file__).resolve().parents[1]
KINDS = ("classifier", "detector")
DEFAULT_IMAGE = "ghcr.io/ai-cfia/nachet-utility:0.2.0"
PINNED_IMAGE = "registry.test/nachet-utility@sha256:" + "a" * 64
TRAINING_RUN = "training-x7k2p"
RELEASE_OPTIONS = "{{=toJson({'enum': jsonpath(inputs.parameters.checkpoints, '$')})}}"

EXPORT_STEPS = {("export", "stage-checkpoint"), ("prepare-browser", "stage-checkpoint")}
RELEASE_STEPS = {
    ("check-selection", "main"),
    ("evaluate-converted", "stage-checkpoint"),
    ("publish", "stage-checkpoint"),
}
TRAINING_STEPS = {
    ("initialize-run", "main"),
    ("list-checkpoints", "main"),
    ("check-checkpoint-selections", "main"),
    ("evaluate-checkpoint", "stage-checkpoint"),
}


def load_spec(name):
    path = WORKFLOWS / f"{name}-workflow-template.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["spec"]


SPECS = {
    "nachet-classifier-training": load_spec("classifier-training"),
    "nachet-dataset-utilities": load_spec("dataset-utilities"),
    "nachet-detector-training": load_spec("detector-training"),
    "nachet-model-export": load_spec("model-export"),
    "nachet-model-release": load_spec("model-release"),
}
UTILITY_STEPS = {
    "nachet-classifier-training": TRAINING_STEPS,
    "nachet-detector-training": TRAINING_STEPS,
    "nachet-model-export": EXPORT_STEPS,
    "nachet-model-release": RELEASE_STEPS,
}
# Training calls release, and release calls export.
NESTED_UTILITY_STEPS = {
    "nachet-classifier-training": TRAINING_STEPS | RELEASE_STEPS | EXPORT_STEPS,
    "nachet-detector-training": TRAINING_STEPS | RELEASE_STEPS | EXPORT_STEPS,
    "nachet-model-export": EXPORT_STEPS,
    "nachet-model-release": RELEASE_STEPS | EXPORT_STEPS,
}


def find_template(workflow, name):
    return next(item for item in SPECS[workflow]["templates"] if item["name"] == name)


def containers(template):
    """Yield each container in a template with its step name."""
    for container in template.get("initContainers", []):
        yield container["name"], container
    if "container" in template:
        yield "main", template["container"]


def runs_utility(container):
    # Training containers may rely on the image entrypoint.
    command = container.get("command", [])
    return any(part.startswith("nachet_utility.") for part in command)


def render(value, inputs, arguments):
    """Replace plain parameter references. Leave Argo expressions unchanged."""
    for scope, parameters in (("inputs", inputs), ("workflow", arguments)):
        for name, replacement in parameters.items():
            value = value.replace(f"{{{{{scope}.parameters.{name}}}}}", replacement)
    return value


def nested_utility_images(workflow, name, supplied, arguments):
    """Yield the step and resolved image of every reachable utility container."""
    template = find_template(workflow, name)
    inputs = {
        item["name"]: supplied.get(item["name"], item.get("default", ""))
        for item in template.get("inputs", {}).get("parameters", [])
    }
    for step_name, container in containers(template):
        if runs_utility(container):
            yield (name, step_name), render(container["image"], inputs, arguments)
    for step in (step for group in template.get("steps", []) for step in group):
        reference = step.get("templateRef")
        parameters = {
            item["name"]: render(item["value"], inputs, arguments)
            for item in step.get("arguments", {}).get("parameters", [])
        }
        yield from nested_utility_images(
            reference["name"] if reference else workflow,
            reference["template"] if reference else step["template"],
            parameters,
            arguments,
        )


class UtilityImageWiringTests(unittest.TestCase):
    def test_only_utility_steps_use_the_utility_image(self):
        for workflow, expected in UTILITY_STEPS.items():
            steps = {
                (template["name"], step_name): container
                for template in SPECS[workflow]["templates"]
                for step_name, container in containers(template)
            }
            utility_steps = {key for key, step in steps.items() if runs_utility(step)}
            self.assertEqual(utility_steps, expected)
            for key, container in steps.items():
                with self.subTest(workflow=workflow, step=key):
                    for field in ("image", "imagePullPolicy"):
                        self.assertEqual(
                            "utility-image" in container[field], key in expected
                        )

    def test_default_and_pinned_images_reach_every_nested_utility_step(self):
        for workflow, expected in NESTED_UTILITY_STEPS.items():
            spec = SPECS[workflow]
            defaults = {
                item["name"]: item.get("value", "")
                for item in spec["arguments"]["parameters"]
            }
            for image in (DEFAULT_IMAGE, PINNED_IMAGE):
                with self.subTest(workflow=workflow, image=image):
                    arguments = dict(defaults)
                    if image != DEFAULT_IMAGE:
                        arguments["utility-image"] = image
                    # Argo passes workflow arguments to the entrypoint's inputs.
                    steps = list(
                        nested_utility_images(
                            workflow, spec["entrypoint"], arguments, arguments
                        )
                    )
                    self.assertEqual({step for step, _ in steps}, expected)
                    self.assertEqual({used for _, used in steps}, {image})

    def test_called_templates_default_to_the_published_image(self):
        for workflow, entrypoint in (
            ("nachet-model-export", "export-model"),
            ("nachet-model-release", "release-selected"),
        ):
            inputs = find_template(workflow, entrypoint)["inputs"]["parameters"]
            (image,) = (item for item in inputs if item["name"] == "utility-image")
            self.assertEqual(image["default"], DEFAULT_IMAGE)


class UtilityStepTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        self.volume = self.root / "checkpoint"
        self.volume.mkdir()
        self.tracking_uri = (self.root / "mlruns").as_uri()
        self.client = MlflowClient(tracking_uri=self.tracking_uri)

    def run_step(self, workflow, template_name, step_name="main", **parameters):
        """Run the command in the YAML, substituting parameters and mount paths."""
        template = find_template(workflow, template_name)
        container = dict(containers(template))[step_name]
        values = {
            item["name"]: item.get("value", "")
            for item in SPECS[workflow]["arguments"]["parameters"]
        }
        values.update({key.replace("_", "-"): item for key, item in parameters.items()})
        replacements = {
            "{{workflow.name}}": TRAINING_RUN,
            "/checkpoint/": f"{self.volume}/",
            "/tmp/": f"{self.tmp}/",
        }
        if "checkpoints" in parameters:
            replacements[RELEASE_OPTIONS] = json.dumps(
                {"enum": json.loads(parameters["checkpoints"])}
            )
        for name, value in values.items():
            replacements[f"{{{{inputs.parameters.{name}}}}}"] = value
            replacements[f"{{{{workflow.parameters.{name}}}}}"] = value
        # Replace in one pass so mount paths inside rendered values are kept.
        pattern = re.compile("|".join(map(re.escape, replacements)))
        arguments = [
            pattern.sub(lambda match: replacements[match.group()], argument)
            for argument in [*container["command"], *container["args"]]
        ]
        self.assertNotIn("{{", " ".join(arguments))
        self.assertEqual(arguments[0], "python")
        environment = dict(
            os.environ,
            MLFLOW_TRACKING_URI=self.tracking_uri,
            **{item["name"]: item["value"] for item in container.get("env", [])},
        )
        return subprocess.run(
            [sys.executable, *arguments[1:]],
            cwd=self.tmp,
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def run_ok(self, *args, **parameters):
        process = self.run_step(*args, **parameters)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

    def output(self, name):
        return (self.tmp / name).read_text(encoding="utf-8").strip()

    def initialize_run(self, workflow, **parameters):
        """Run initialize-run and return the parent ID used by later steps."""
        self.run_ok(workflow, "initialize-run", **parameters)
        run_id = self.output("mlflow-run-id")
        experiment_id = self.client.get_run(run_id).info.experiment_id
        self.assertEqual(
            self.output("mlflow-run-url"),
            "https://mlflow.inspection.alpha.canada.ca/#/experiments/"
            f"{experiment_id}/runs/{run_id}",
        )
        return run_id

    def create_child(self, parent_id):
        experiment_id = self.client.get_run(parent_id).info.experiment_id
        return self.client.create_run(
            experiment_id, tags={PARENT_RUN_TAG: parent_id}
        ).info.run_id

    def archive(self, child_id, name, missing=()):
        """Archive a checkpoint and return the ID stored as its weights."""
        model = self.client.create_logged_model(
            self.client.get_run(child_id).info.experiment_id,
            name=name,
            source_run_id=child_id,
            tags={TRAINING_WORKFLOW_TAG: TRAINING_RUN},
        )
        source = self.root / "archives" / model.model_id
        checkpoint = source / "artifacts" / name
        checkpoint.mkdir(parents=True)
        for file in {*REQUIRED_CHECKPOINT_FILES, "model.safetensors"} - set(missing):
            (checkpoint / file).write_text(model.model_id, encoding="utf-8")
        self.client.log_model_artifacts(model.model_id, str(source))
        self.client.finalize_logged_model(model.model_id, "READY")
        return model.model_id

    def list_and_select(self, workflow, parent_id, names, selected):
        """Check the dropdowns, then submit a review with the selected names."""
        self.run_ok(workflow, "list-checkpoints", mlflow_run_id=parent_id)
        options = self.output("checkpoint-options")
        self.assertEqual(json.loads(options), {"enum": names})
        optional = self.output("optional-checkpoint-options")
        self.assertEqual(json.loads(optional), {"enum": ["none", *names]})
        choices = [*selected, "none", "none"]
        self.run_ok(
            workflow,
            "check-checkpoint-selections",
            mlflow_run_id=parent_id,
            checkpoint_options=options,
            selected_checkpoint_1=choices[0],
            selected_checkpoint_2=choices[1],
            selected_checkpoint_3=choices[2],
        )
        self.assertEqual(json.loads(self.output("selected-checkpoints")), selected)

    def stage_steps(self, kind):
        """Yield every init container that stages a checkpoint for this model."""
        for workflow in (
            f"nachet-{kind}-training",
            "nachet-model-export",
            "nachet-model-release",
        ):
            for template, step in sorted(UTILITY_STEPS[workflow]):
                if step == "stage-checkpoint":
                    yield workflow, template, step

    def test_fresh_run_reaches_evaluation_export_and_release(self):
        names = ["checkpoint-2", "checkpoint-10", "checkpoint-12"]
        for kind in KINDS:
            workflow = f"nachet-{kind}-training"
            parent_id = self.initialize_run(workflow)
            child_id = self.create_child(parent_id)
            weights = {name: self.archive(child_id, name) for name in names}
            for count in range(1, len(names) + 1):
                with self.subTest(kind=kind, selected=count):
                    self.list_and_select(workflow, parent_id, names, names[:count])
            inputs = {
                "training_run": TRAINING_RUN,
                "mlflow_run_id": parent_id,
                "checkpoint": names[1],
            }
            self.run_ok(
                "nachet-model-release",
                "check-selection",
                checkpoints=json.dumps(names),
                **inputs,
            )
            self.assertEqual(json.loads(self.output("release-selection")), [names[1]])
            for index, step in enumerate(self.stage_steps(kind)):
                with self.subTest(kind=kind, step=step):
                    # Each pod starts with its own empty checkpoint volume.
                    self.volume = self.root / f"{kind}-pod-{index}"
                    self.volume.mkdir()
                    self.run_ok(*step, **inputs)
                    staged = self.volume / names[1]
                    self.assertTrue(checkpoint_is_complete(staged))
                    self.assertEqual(
                        (staged / "model.safetensors").read_text(encoding="utf-8"),
                        weights[names[1]],
                    )

    def test_failed_child_resumes_under_its_original_parent(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                workflow = f"nachet-{kind}-training"
                parent_id = self.initialize_run(workflow)
                child_id = self.create_child(parent_id)
                self.client.set_terminated(child_id, status="FAILED")
                resumed_id = self.initialize_run(workflow, mlflow_child_run_id=child_id)
                self.assertEqual(resumed_id, parent_id)
                self.archive(child_id, "checkpoint-4")
                self.list_and_select(
                    workflow, resumed_id, ["checkpoint-4"], ["checkpoint-4"]
                )

    def test_missing_or_incomplete_archive_blocks_every_main_container(self):
        parent_id = self.initialize_run("nachet-classifier-training")
        child_id = self.create_child(parent_id)
        self.archive(child_id, "checkpoint-1", missing=["optimizer.pt"])
        steps = {step for kind in KINDS for step in self.stage_steps(kind)}
        for step in sorted(steps):
            for name, message in (
                ("checkpoint-1", "MLflow archive is incomplete"),
                ("checkpoint-9", "checkpoint is unavailable"),
            ):
                with self.subTest(step=step, checkpoint=name):
                    process = self.run_step(
                        *step,
                        training_run=TRAINING_RUN,
                        mlflow_run_id=parent_id,
                        checkpoint=name,
                    )
                    self.assertNotEqual(process.returncode, 0)
                    self.assertIn(message, process.stderr)
                    self.assertFalse((self.volume / name).exists())


if __name__ == "__main__":
    unittest.main()
