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
        utilities = yaml.safe_load(
            (WORKFLOWS / "dataset-utilities-workflow-template.yaml").read_text()
        )["spec"]
        utility_templates = {item["name"]: item for item in utilities["templates"]}
        report_template = utility_templates["dataset-eda"]
        for kind in ("detector", "classifier"):
            with self.subTest(kind=kind):
                path = WORKFLOWS / f"{kind}-training-workflow-template.yaml"
                spec = yaml.safe_load(path.read_text())["spec"]
                templates = {item["name"]: item for item in spec["templates"]}
                steps = templates[spec["entrypoint"]]["steps"]
                self.assertEqual(
                    [group[0]["template"] for group in steps[:4]],
                    [
                        "verify-dataset-release",
                        "check-evaluation-sets",
                        "initialize-run",
                        "train",
                    ],
                )
                train_step, eda = steps[3]
                self.assertEqual(train_step["template"], "train")
                self.assertNotIn("continueOn", train_step)
                self.assertEqual(
                    eda["templateRef"],
                    {
                        "name": "nachet-dataset-utilities",
                        "template": "dataset-eda",
                    },
                )
                self.assertNotIn("when", eda)
                self.assertEqual(eda["continueOn"], {"failed": True, "error": True})
                eda_parameters = {
                    item["name"]: item["value"]
                    for item in eda["arguments"]["parameters"]
                }
                self.assertEqual(
                    eda_parameters["parent-run-id"],
                    "{{steps.initialize-run.outputs.parameters.mlflow-run-id}}",
                )
                self.assertEqual(eda_parameters["kind"], kind)
                self.assertEqual(
                    eda_parameters["dataset-image"],
                    "{{workflow.parameters.dataset-image}}",
                )
                report = report_template["container"]
                self.assertEqual(report["image"], "{{inputs.parameters.dataset-image}}")
                self.assertIn("dataset-image", report["imagePullPolicy"])
                self.assertEqual(
                    report["command"], ["python", "-m", "dataset_release.eda"]
                )
                args = report["args"]
                self.assertEqual(
                    args[args.index("--kind") + 1], "{{inputs.parameters.kind}}"
                )
                self.assertEqual(
                    args[args.index("--parent-run-id") + 1],
                    "{{inputs.parameters.parent-run-id}}",
                )
                self.assertNotIn("nvidia.com/gpu", str(report.get("resources", {})))
                self.assertIn(
                    {"secretRef": {"name": "nachet-training-s3"}}, report["envFrom"]
                )
                self.assertNotIn("continueOn", steps[0][0])
                self.assertNotIn("continueOn", steps[1][0])
                self.assertNotIn("download-base-model", templates)
                release_check = templates["verify-dataset-release"]["container"]
                preflight = templates["check-evaluation-sets"]["container"]
                train = templates["train"]["container"]
                self.assertEqual(
                    release_check["image"], "{{workflow.parameters.dataset-image}}"
                )
                self.assertIn("dataset-image", release_check["imagePullPolicy"])
                self.assertEqual(
                    release_check["command"], ["python", "-m", "dataset_release"]
                )
                self.assertEqual(
                    release_check["args"],
                    [
                        "--container",
                        "{{workflow.parameters.dataset-container}}",
                        "verify-training",
                        "{{workflow.parameters.dataset-name}}",
                        "{{workflow.parameters.dataset-version}}",
                        "--expected-manifest-sha256",
                        "{{workflow.parameters.expected-manifest-sha256}}",
                        "--kind",
                        kind,
                    ],
                )
                self.assertEqual(
                    [mount["mountPath"] for mount in release_check["volumeMounts"]],
                    ["/tmp"],
                )
                self.assertEqual(preflight["image"], train["image"])
                self.assertEqual(
                    preflight["command"], ["python", "-m", "evaluation_inputs"]
                )
                self.assertEqual(preflight["args"][:2], ["--kind", kind])
                self.assertEqual(
                    set(preflight["args"][2::2]),
                    {f"--{name}" for name in (*identity, "dataset-container")}
                    | {"--sets-output", "--evaluation-sets"},
                )
                for container in (release_check, preflight):
                    self.assertNotIn(
                        "nvidia.com/gpu", str(container.get("resources", {}))
                    )
                self.assertEqual(train["resources"]["requests"]["nvidia.com/gpu"], "1")
                defaults = {
                    parameter["name"]: parameter.get("value")
                    for parameter in spec["arguments"]["parameters"]
                }
                self.assertEqual(defaults["model-source"], "")
                self.assertEqual(defaults["evaluation-sets"], "[]")
                self.assertEqual(
                    defaults["dataset-image"],
                    "ghcr.io/ai-cfia/nachet-dataset-release:main",
                )
                args = preflight["args"]
                self.assertEqual(
                    args[args.index("--evaluation-sets") + 1],
                    "{{workflow.parameters.evaluation-sets}}",
                )
                self.assertNotIn("--evaluation-sets", train["args"])
                evaluate, release = steps[-2][0], steps[-1][0]
                self.assertEqual(evaluate["when"], release["when"])
                # Without evaluation sets, no CPU pod pulls the trainer image.
                self.assertEqual(steps[1][0]["when"], evaluate["when"])
                self.assertIn("evaluation-sets", evaluate["when"])
                for step, key in (
                    (evaluate, "evaluation-sets"),
                    (release, "resolved-evaluation-sets"),
                ):
                    self.assertNotIn("continueOn", step)
                    params = {
                        p["name"]: p["value"] for p in step["arguments"]["parameters"]
                    }
                    self.assertEqual(
                        params[key],
                        "{{steps.check-evaluation-sets.outputs.parameters.evaluation-sets}}",
                    )
                self.assertEqual(
                    params["checkpoint-results"],
                    "{{steps.evaluate-checkpoints.outputs.result}}",
                )
                self.assertNotIn("when", steps[0][0])
                self.assertNotIn("validation-input", params)
                self.assertEqual(
                    [mount["mountPath"] for mount in preflight["volumeMounts"]],
                    ["/tmp", "/inputs"],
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
                train_args = train["args"]
                self.assertNotIn("--model-path", train_args)
                for name in (
                    "dataset-credentials-secret",
                    "train-dir",
                    "validation-dir",
                    "dataset-config",
                    "external-validation-dir",
                    "external-validation-config",
                ):
                    self.assertNotIn(name, defaults)
                    self.assertNotIn(f"--{name}", train_args)
                self.assertEqual(
                    train_args[train_args.index("--model-source") + 1],
                    "{{workflow.parameters.model-source}}",
                )
                self.assertNotIn(
                    "/inputs", [m["mountPath"] for m in train["volumeMounts"]]
                )
                for container in (
                    release_check,
                    preflight,
                    train,
                    templates["evaluate-checkpoint"]["container"],
                ):
                    self.assertIn(
                        "nachet-training-dataset-release",
                        [
                            source["secretRef"]["name"]
                            for source in container["envFrom"]
                            if not source["secretRef"].get("optional")
                        ],
                    )
                for name in (*identity, "dataset-container"):
                    self.assertEqual(
                        defaults[name], "" if name == "dataset-container" else None
                    )
                    self.assertEqual(
                        eda_parameters[name], "{{workflow.parameters." + name + "}}"
                    )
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
        inputs = {item["name"]: item for item in release["inputs"]["parameters"]}
        self.assertLessEqual(set(parameters), set(inputs))
        for name in set(inputs) - set(parameters):
            self.assertIn("default", inputs[name])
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
        self.assertEqual(
            [step["name"] for step in steps],
            [
                "prepare-release",
                "publish",
                "validate",
            ],
        )
        parameters = {
            item["name"]: item["value"] for item in steps[2]["arguments"]["parameters"]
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

    def test_named_fiftyone_export_is_validated_and_keeps_publish_only_defaults(self):
        parameters = {
            item["name"]: item.get("value")
            for item in self.release["arguments"]["parameters"]
        }
        self.assertEqual(parameters["fiftyone-dataset-name"], "")
        self.assertEqual(parameters["label-set-name"], "")
        self.assertEqual(parameters["source-mode"], "fiftyone")
        source_mode = next(
            item
            for item in self.release["arguments"]["parameters"]
            if item["name"] == "source-mode"
        )
        self.assertEqual(source_mode["enum"], ["fiftyone", "publish-only"])
        self.assertEqual(
            parameters["fiftyone-credentials-secret"], "nachet-preparation-cold-s3"
        )
        self.assertEqual(parameters["generate-crops"], "false")
        self.assertNotIn("conversion-settings", parameters)
        generate_crops = next(
            item
            for item in self.release["arguments"]["parameters"]
            if item["name"] == "generate-crops"
        )
        self.assertIn("classifier", generate_crops["description"])
        self.assertIn("detector-only", generate_crops["description"])

        templates = {item["name"]: item for item in self.release["templates"]}
        release_parameters = {
            item["name"]: item for item in templates["release"]["inputs"]["parameters"]
        }
        for name in (
            "fiftyone-dataset-name",
            "label-set-name",
            "fiftyone-credentials-secret",
            "author",
            "conversion-revision",
            "generate-crops",
            "source-mode",
        ):
            self.assertIn("default", release_parameters[name])

        steps = [group[0] for group in templates["release"]["steps"]]
        self.assertNotIn("validate-parameters", templates)
        self.assertNotIn("create-draft", templates)
        self.assertNotIn("export-reviewed-labels", templates)
        self.assertIn("source-mode", steps[0]["when"])

        exporter = templates["prepare-release"]["container"]
        self.assertEqual(
            exporter["command"],
            ["python", "-m", "dataset_release"],
        )
        self.assertIn("prepare", exporter["args"])
        self.assertNotIn("--settings-json", exporter["args"])
        self.assertEqual(
            exporter["args"][exporter["args"].index("--generate-crops") + 1],
            "{{inputs.parameters.generate-crops}}",
        )
        self.assertIn(
            "{{inputs.parameters.fiftyone-credentials-secret}}",
            str(exporter["env"]),
        )
        self.assertNotIn(
            "{{inputs.parameters.fiftyone-credentials-secret}}",
            str(templates["publish"]["container"]),
        )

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
