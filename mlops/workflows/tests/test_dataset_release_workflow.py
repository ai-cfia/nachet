"""Check release credentials, manifest pin propagation, and training integration."""

import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1]


class DatasetReleaseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.release = yaml.safe_load(
            (WORKFLOWS / "dataset-release-workflow-template.yaml").read_text(),
        )["spec"]

    def test_publish_has_a_24_hour_and_validation_an_8_hour_execution_budget(self):
        templates = {item["name"]: item for item in self.release["templates"]}
        self.assertEqual(templates["publish"]["activeDeadlineSeconds"], 24 * 60 * 60)
        self.assertEqual(templates["validate"]["activeDeadlineSeconds"], 8 * 60 * 60)
        self.assertEqual(templates["prepare-release"]["activeDeadlineSeconds"], 1800)

    def test_log_level_is_configurable_and_reaches_every_step(self):
        parameters = {
            item["name"]: item for item in self.release["arguments"]["parameters"]
        }
        self.assertEqual(parameters["log-level"]["value"], "INFO")
        self.assertEqual(parameters["log-level"]["enum"], ["INFO", "DEBUG"])
        templates = {item["name"]: item for item in self.release["templates"]}
        steps = [group[0] for group in templates["release"]["steps"]]
        for step in steps:
            self.assertIn(
                {
                    "name": "log-level",
                    "value": "{{inputs.parameters.log-level}}",
                },
                step["arguments"]["parameters"],
            )
        for name in ("prepare-release", "publish", "validate"):
            env = {
                item["name"]: item.get("value")
                for item in templates[name]["container"].get("env", [])
            }
            self.assertEqual(env["LOGURU_LEVEL"], "{{inputs.parameters.log-level}}")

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
                    "ghcr.io/ai-cfia/nachet-dataset-release:0.3.14",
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

    def test_release_uses_fixed_secrets_without_secret_name_parameters(self):
        secret_parameters = {"credentials-secret", "fiftyone-credentials-secret"}
        self.assertTrue(
            secret_parameters.isdisjoint(
                item["name"] for item in self.release["arguments"]["parameters"]
            )
        )
        templates = {item["name"]: item for item in self.release["templates"]}
        for template in templates.values():
            with self.subTest(template=template["name"]):
                self.assertTrue(
                    secret_parameters.isdisjoint(
                        item["name"] for item in template["inputs"]["parameters"]
                    )
                )
                for group in template.get("steps", []):
                    for step in group:
                        self.assertTrue(
                            secret_parameters.isdisjoint(
                                item["name"] for item in step["arguments"]["parameters"]
                            )
                        )
                if "container" in template:
                    self.assertEqual(
                        template["container"]["envFrom"],
                        [{"secretRef": {"name": "nachet-dataset-release"}}],
                    )
        exporter_env = {
            item["name"]: item
            for item in templates["prepare-release"]["container"]["env"]
        }
        for name in ("FIFTYONE_DATABASE_URI", "FIFTYONE_DATABASE_NAME"):
            self.assertEqual(
                exporter_env[name]["valueFrom"]["secretKeyRef"]["name"],
                "nachet-preparation-cold-s3",
            )
        for stage in ("publish", "validate"):
            self.assertEqual(
                [item["name"] for item in templates[stage]["container"]["env"]],
                ["LOGURU_LEVEL"],
            )

    def test_normal_release_validates_the_exact_hash_returned_by_publication(self):
        templates = {item["name"]: item for item in self.release["templates"]}
        steps = [group[0] for group in templates["release"]["steps"]]
        self.assertEqual(
            [step["name"] for step in steps],
            [
                "preflight-s3-payload-hash",
                "prepare-release",
                "publish",
                "validate",
            ],
        )
        parameters = {
            item["name"]: item["value"] for item in steps[3]["arguments"]["parameters"]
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
        preflight = templates["preflight-s3-payload-hash"]["container"]
        self.assertEqual(
            preflight["command"],
            ["python", "-I", "-m", "dataset_release.s3_preflight"],
        )
        self.assertEqual(
            preflight["args"],
            ["--container", "{{inputs.parameters.container}}"],
        )

    def test_named_fiftyone_export_is_validated_and_keeps_publish_only_defaults(self):
        parameters = {
            item["name"]: item.get("value")
            for item in self.release["arguments"]["parameters"]
        }
        self.assertEqual(
            parameters["image"], "ghcr.io/ai-cfia/nachet-dataset-release:0.3.14"
        )
        self.assertEqual(parameters["fiftyone-dataset-name"], "")
        self.assertEqual(parameters["label-set-name"], "")
        self.assertEqual(parameters["container"], "nachet-seed-image-dataset")
        self.assertEqual(parameters["source-mode"], "fiftyone")
        self.assertEqual(parameters["overwrite"], "false")
        source_mode = next(
            item
            for item in self.release["arguments"]["parameters"]
            if item["name"] == "source-mode"
        )
        self.assertEqual(source_mode["enum"], ["fiftyone", "publish-only"])
        self.assertEqual(parameters["generate-crops"], "false")
        self.assertEqual(
            next(
                parameter
                for parameter in self.release["arguments"]["parameters"]
                if parameter["name"] == "generate-crops"
            )["enum"],
            ["false", "true"],
        )
        self.assertNotIn("conversion-settings", parameters)
        generate_crops = next(
            item
            for item in self.release["arguments"]["parameters"]
            if item["name"] == "generate-crops"
        )
        self.assertIn("classifier", generate_crops["description"])
        self.assertIn("detector-only", generate_crops["description"])
        overwrite = next(
            parameter
            for parameter in self.release["arguments"]["parameters"]
            if parameter["name"] == "overwrite"
        )
        self.assertEqual(overwrite["enum"], ["false", "true"])

        templates = {item["name"]: item for item in self.release["templates"]}
        for template_name in (
            "preflight-s3-payload-hash",
            "prepare-release",
            "publish",
            "validate",
        ):
            self.assertEqual(
                templates[template_name]["container"]["image"],
                "{{inputs.parameters.image}}",
            )
        release_parameters = {
            item["name"]: item for item in templates["release"]["inputs"]["parameters"]
        }
        self.assertEqual(
            release_parameters["image"]["default"],
            "ghcr.io/ai-cfia/nachet-dataset-release:0.3.14",
        )
        for name in (
            "fiftyone-dataset-name",
            "label-set-name",
            "container",
            "author",
            "conversion-revision",
            "generate-crops",
            "source-mode",
            "overwrite",
        ):
            self.assertIn("default", release_parameters[name])

        steps = [group[0] for group in templates["release"]["steps"]]
        self.assertNotIn("validate-parameters", templates)
        self.assertNotIn("create-draft", templates)
        self.assertNotIn("export-reviewed-labels", templates)
        self.assertIn("source-mode", steps[1]["when"])

        exporter = templates["prepare-release"]["container"]
        self.assertEqual(
            exporter["command"],
            ["python", "-m", "dataset_release"],
        )
        self.assertEqual(
            exporter["args"][exporter["args"].index("--overwrite") + 1],
            "{{inputs.parameters.overwrite}}",
        )
        self.assertIn("prepare", exporter["args"])
        self.assertNotIn("--settings-json", exporter["args"])
        self.assertEqual(
            exporter["args"][exporter["args"].index("--generate-crops") + 1],
            "{{inputs.parameters.generate-crops}}",
        )

    def test_release_templates_have_the_required_volumes_and_nonroot_runtime(self):
        self.assertEqual(self.release["serviceAccountName"], "argo-workflow")
        self.assertTrue(self.release["securityContext"]["runAsNonRoot"])
        volumes = {item["name"] for item in self.release["volumes"]}
        for template in self.release["templates"]:
            if "container" not in template:
                continue
            container = template["container"]
            self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
            self.assertLessEqual(
                {m["name"] for m in container["volumeMounts"]}, volumes
            )


if __name__ == "__main__":
    unittest.main()
