"""Check the release/smoke contract, pin propagation, and exit-handler wiring."""

import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1]


class DatasetReleaseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.release = yaml.safe_load(
            (WORKFLOWS / "dataset-release-workflow-template.yaml").read_text(),
        )["spec"]
        self.smoke = yaml.safe_load(
            (WORKFLOWS / "dataset-release-smoke-workflow-template.yaml").read_text(),
        )["spec"]

    def test_training_release_preflight_precedes_gpu_and_checks_the_same_input(self):
        identity = ("dataset-name", "dataset-version", "expected-manifest-sha256")
        for kind in ("detector", "classifier"):
            with self.subTest(kind=kind):
                path = WORKFLOWS / f"{kind}-training-workflow-template.yaml"
                spec = yaml.safe_load(path.read_text())["spec"]
                templates = {item["name"]: item for item in spec["templates"]}
                steps = templates[spec["entrypoint"]]["steps"]
                self.assertEqual(steps[0][0]["template"], "verify-dataset-release")
                self.assertEqual(steps[1][0]["template"], "initialize-run")
                self.assertEqual(steps[2][0]["template"], "train")
                self.assertNotIn("continueOn", steps[0][0])
                self.assertNotIn("download-base-model", templates)
                preflight = templates["verify-dataset-release"]["container"]
                train = templates["train"]["container"]
                utility_image = "{{workflow.parameters.utility-image}}"
                for name in (
                    "verify-dataset-release",
                    "initialize-run",
                    "list-checkpoints",
                    "check-checkpoint-selections",
                ):
                    self.assertEqual(
                        templates[name]["container"]["image"], utility_image
                    )
                    self.assertNotIn("nodeSelector", templates[name])
                evaluation = templates["evaluate-checkpoint"]
                self.assertEqual(
                    evaluation["initContainers"][0]["image"], utility_image
                )
                for container in (train, evaluation["container"]):
                    self.assertEqual(
                        container["image"], "{{workflow.parameters.trainer-image}}"
                    )
                self.assertEqual(
                    preflight["command"],
                    ["python", "-m", "nachet_utility.training_release"],
                )
                self.assertEqual(preflight["args"][:2], ["--kind", kind])
                self.assertEqual(
                    set(preflight["args"][2::2]),
                    {f"--{name}" for name in (*identity, "dataset-container")},
                )
                self.assertNotIn("nvidia.com/gpu", str(preflight.get("resources", {})))
                self.assertEqual(train["resources"]["requests"]["nvidia.com/gpu"], "1")
                defaults = {
                    parameter["name"]: parameter.get("value")
                    for parameter in spec["arguments"]["parameters"]
                }
                self.assertEqual(
                    defaults["utility-image"], "ghcr.io/ai-cfia/nachet-utility:main"
                )
                release = next(
                    step
                    for group in steps
                    for step in group
                    if step["name"] == "release-model"
                )
                self.assertIn(
                    {"name": "utility-image", "value": utility_image},
                    release["arguments"]["parameters"],
                )
                self.assertEqual(defaults["model-source"], "")
                self.assertNotIn("model-path", defaults)
                self.assertNotIn("model-source", steps[0][0]["when"])
                self.assertEqual(
                    [mount["mountPath"] for mount in preflight["volumeMounts"]],
                    ["/tmp"],
                )
                temporary_path = next(
                    env["value"]
                    for env in train["env"]
                    if env["name"] == "NACHET_MODEL_TEMP_DIR"
                )
                model_mount = next(
                    mount
                    for mount in train["volumeMounts"]
                    if mount["mountPath"] == temporary_path
                )
                volumes = {volume["name"]: volume for volume in spec["volumes"]}
                self.assertEqual(
                    volumes[model_mount["name"]]["emptyDir"]["medium"], "Memory"
                )
                dataset_secret = "{{workflow.parameters.dataset-credentials-secret}}"
                local_args = (
                    ("train-dir", "validation-dir")
                    if kind == "classifier"
                    else ("dataset-config",)
                )
                train_args = train["args"]
                self.assertNotIn("--model-path", train_args)
                for name in ("model-source", *local_args):
                    self.assertEqual(
                        train_args[train_args.index(f"--{name}") + 1],
                        "{{workflow.parameters." + name + "}}",
                    )
                for container in (preflight, train):
                    self.assertIn(
                        dataset_secret,
                        [
                            source["secretRef"]["name"]
                            for source in container["envFrom"]
                        ],
                    )
                for name in (*identity, "dataset-container"):
                    self.assertEqual(defaults[name], "")
                    self.assertIn(f"['{name}'] != ''", steps[0][0]["when"])
                    for container in (preflight, train):
                        args = container["args"]
                        self.assertEqual(
                            args[args.index(f"--{name}") + 1],
                            "{{workflow.parameters." + name + "}}",
                        )

    def test_smoke_calls_the_normal_release_and_passes_its_manifest_pin(self):
        templates = {item["name"]: item for item in self.smoke["templates"]}
        steps = [group[0] for group in templates["smoke"]["steps"]]
        self.assertEqual(
            [step["name"] for step in steps], ["seed", "release", "verify"]
        )
        self.assertEqual(
            steps[1]["templateRef"],
            {
                "name": "nachet-dataset-release",
                "template": "release",
            },
        )
        parameters = {
            item["name"]: item["value"] for item in steps[1]["arguments"]["parameters"]
        }
        self.assertEqual(parameters["dataset-name"], "dataset-smoke-{{workflow.uid}}")
        self.assertEqual(parameters["dataset-version"], "v1")
        release = next(
            item for item in self.release["templates"] if item["name"] == "release"
        )
        self.assertEqual(
            set(parameters), {item["name"] for item in release["inputs"]["parameters"]}
        )
        self.assertEqual(
            parameters["container"],
            "{{=jsonpath(steps.seed.outputs.result, '$.container')}}",
        )
        verify_parameters = {
            item["name"]: item["value"] for item in steps[2]["arguments"]["parameters"]
        }
        self.assertEqual(verify_parameters["container"], parameters["container"])
        self.assertEqual(
            verify_parameters["manifest-sha256"],
            "{{steps.release.outputs.parameters.manifest-sha256}}",
        )
        self.assertIn(
            "--expected-manifest-sha256", templates["verify"]["container"]["args"]
        )

    def test_smoke_assigns_one_schema_and_object_namespace_to_all_pods(self):
        patch = yaml.safe_load(self.smoke["podSpecPatch"])
        (main,) = patch["containers"]
        self.assertEqual(main["name"], "main")
        self.assertEqual(
            main["env"],
            [
                {"name": "DATASET_SMOKE_RUN_ID", "value": "{{workflow.uid}}"},
                {
                    "name": "DATASET_REGISTRY_SCHEMA",
                    "value": 'nachet_smoke_{{=sprig.replace("-", "", workflow.uid)}}',
                },
            ],
        )
        self.assertNotIn("podSpecPatch", self.release)

    def test_normal_release_validates_the_exact_hash_returned_by_publication(self):
        templates = {item["name"]: item for item in self.release["templates"]}
        steps = [group[0] for group in templates["release"]["steps"]]
        self.assertEqual([step["name"] for step in steps], ["publish", "validate"])
        parameters = {
            item["name"]: item["value"] for item in steps[1]["arguments"]["parameters"]
        }
        self.assertEqual(
            parameters["manifest-sha256"],
            "{{steps.publish.outputs.parameters.manifest-sha256}}",
        )
        outputs = {
            item["name"]: item for item in templates["publish"]["outputs"]["parameters"]
        }
        self.assertEqual(
            outputs["manifest-sha256"]["valueFrom"]["path"], "/tmp/manifest-sha256"
        )
        self.assertIn(
            "--expected-manifest-sha256", templates["validate"]["container"]["args"]
        )
        # Values are shell arguments, never interpolated into the shell program.
        publish = templates["publish"]["container"]
        self.assertNotIn("{{", publish["args"][0])

    def test_cleanup_runs_on_exit_with_the_same_unique_identity_and_credentials(self):
        self.assertEqual(self.smoke["onExit"], "cleanup")
        templates = {item["name"]: item for item in self.smoke["templates"]}
        self.assertNotIn(
            "retryStrategy", templates["seed"]
        )  # Creation is not idempotent.
        self.assertEqual(templates["cleanup"]["retryStrategy"]["limit"], "2")
        for stage in ("seed", "verify", "cleanup"):
            container = templates[stage]["container"]
            self.assertEqual(
                container["command"],
                ["python", "/opt/workflows/scripts/dataset_release_smoke.py"],
            )
            self.assertIn("dataset-smoke-{{workflow.uid}}", container["args"])
            self.assertEqual(
                container["envFrom"][0]["secretRef"]["name"],
                "{{workflow.parameters.credentials-secret}}",
            )
        defaults = {
            item["name"]: item.get("value")
            for item in self.smoke["arguments"]["parameters"]
        }
        self.assertEqual(defaults["credentials-secret"], "nachet-dataset-release-smoke")
        self.assertEqual(defaults["container"], "")

    def test_referenced_templates_have_the_required_volumes_and_nonroot_runtime(self):
        for spec in (self.release, self.smoke):
            self.assertEqual(spec["serviceAccountName"], "argo-workflow")
            self.assertTrue(spec["securityContext"]["runAsNonRoot"])
            volumes = {item["name"] for item in spec["volumes"]}
            for template in spec["templates"]:
                if "container" not in template:
                    continue
                container = template["container"]
                self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
                self.assertLessEqual(
                    {m["name"] for m in container["volumeMounts"]}, volumes
                )


if __name__ == "__main__":
    unittest.main()
