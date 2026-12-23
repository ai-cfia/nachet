"""Check Nachet's calls into the organization container publishing workflow."""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github/workflows"
PUBLISHER = "ai-cfia/github-workflows/.github/workflows/workflow-build-push-container-github-registry-mono.yml@a76291e3ecbd89f62c558bcfef08714744abd7fc"
CALLERS = (
    "frontend",
    "backend",
    "mlops-training",
    "mlops-export",
    "mlops-datasets",
    "mlops-preparation",
    "mlops-utility",
)


def workflow(component):
    return yaml.load(
        (WORKFLOWS / (component + "-build.yml")).read_text(), Loader=yaml.BaseLoader
    )


class ImagePublishingTest(unittest.TestCase):
    def test_remote_actions_are_sha_pinned(self):
        pattern = re.compile(r"uses:\s*(?:\n\s*)?([^\s#]+)")
        for path in WORKFLOWS.glob("*.y*ml"):
            for target in pattern.findall(path.read_text()):
                if target.startswith((".", "docker://")):
                    continue
                with self.subTest(path=path.name, target=target):
                    self.assertRegex(
                        target.rsplit("@", 1)[-1],
                        r"^[0-9a-f]{40}$",
                    )

    def test_all_components_publish_main_pushes_through_the_shared_workflow(self):
        for component in CALLERS:
            with self.subTest(component=component):
                config = workflow(component)
                self.assertEqual(config["on"]["push"]["branches"], ["main"])
                self.assertNotIn("closed", config["on"]["pull_request"]["types"])
                self.assertEqual(
                    config["on"]["push"]["paths"], config["on"]["pull_request"]["paths"]
                )
                calls = [
                    job
                    for job in config["jobs"].values()
                    if job.get("uses") == PUBLISHER
                ]
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["with"]["sign-and-publish"], "true")
                self.assertEqual(calls[0]["with"]["tag"], "${{ github.sha }}")
                self.assertEqual(calls[0]["permissions"]["actions"], "read")
                self.assertEqual(calls[0]["permissions"]["id-token"], "write")

    def test_build_contexts_targets_and_caches_are_preserved(self):
        for component, context, dockerfile in (
            ("frontend", "frontend", None),
            ("backend", "backend", None),
            (
                "mlops-training",
                "mlops",
                "mlops/training/${{ matrix.trainer }}/Dockerfile",
            ),
            ("mlops-export", "mlops/export", None),
            ("mlops-datasets", "mlops", "mlops/datasets/Dockerfile"),
            ("mlops-preparation", "mlops", "mlops/preparation/Dockerfile"),
            ("mlops-utility", "mlops", "mlops/utility/Dockerfile"),
        ):
            with self.subTest(component=component):
                call = next(
                    job
                    for job in workflow(component)["jobs"].values()
                    if job.get("uses") == PUBLISHER
                )
                settings = call["with"]
                self.assertEqual(
                    settings.get(
                        "dockerfile-folder-path", settings["working-directory"]
                    ),
                    context,
                )
                self.assertEqual(settings.get("dockerfile-path"), dockerfile)
                if component.startswith("mlops-"):
                    self.assertEqual(settings["platforms"], "linux/amd64")
                    self.assertEqual(settings["registry-cache"], "true")
                else:
                    self.assertNotIn("platforms", settings)
                    self.assertNotIn("registry-cache", settings)
        training = workflow("mlops-training")["jobs"]["build-and-push-trainer"]
        self.assertEqual(
            training["strategy"]["matrix"]["trainer"], ["detector", "classifier"]
        )
        preparation = workflow("mlops-preparation")["jobs"]["build"]
        self.assertEqual(
            preparation["strategy"]["matrix"]["target"], ["cpu", "sam3", "registration"]
        )
        self.assertEqual(preparation["with"]["target"], "${{ matrix.target }}")
        datasets = workflow("mlops-datasets")["jobs"]["build-and-push-datasets"]
        self.assertNotIn("matrix", datasets.get("strategy", {}))
        self.assertEqual(datasets["with"]["target"], "runtime")
        self.assertEqual(datasets["with"]["container-name"], "nachet-dataset-release")
        utility = workflow("mlops-utility")["jobs"]["build-and-push-utility"]
        self.assertEqual(utility["with"]["container-name"], "nachet-utility")

    def test_utility_changes_also_rebuild_the_trainers(self):
        trainer_paths = workflow("mlops-training")["on"]["push"]["paths"]
        for path in workflow("mlops-utility")["on"]["push"]["paths"]:
            if not path.startswith(".github/"):
                with self.subTest(path=path):
                    self.assertIn(path, trainer_paths)

    def test_preparation_keeps_prerelease_versions_for_previews(self):
        steps = workflow("mlops-preparation")["jobs"]["version"]["steps"]
        step = next(step for step in steps if step.get("name") == "Read image version")
        self.assertIn("github.event_name == 'push'", step["env"]["RELEASE"])
        with tempfile.TemporaryDirectory(prefix="preparation-version-test-") as folder:
            root = Path(folder)
            uv = root / "uv"
            uv.write_text("#!/bin/sh\nprintf '0.4.0\n'\n")
            uv.chmod(0o755)
            output = root / "output"
            for release, expected in (("false", "0.4.0-pr.1104"), ("true", "0.4.0")):
                output.write_text("")
                result = subprocess.run(
                    ["bash", "-e", "-c", step["run"]],
                    env={
                        **os.environ,
                        "PATH": folder + os.pathsep + os.environ["PATH"],
                        "RELEASE": release,
                        "PR_NUMBER": "1104",
                        "GITHUB_OUTPUT": str(output),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output.read_text().strip(), "version=" + expected)

    def test_backend_version_check_still_gates_preview_builds(self):
        jobs = workflow("backend")["jobs"]
        self.assertEqual(
            jobs["nachet-pyproject-version-bump"]["if"],
            "github.event_name == 'pull_request'",
        )
        self.assertEqual(jobs["get-version"]["needs"], "nachet-pyproject-version-bump")
        self.assertIn("!failure()", jobs["get-version"]["if"])
        self.assertEqual(jobs["build-and-push-gcr"]["needs"], "get-version")
        self.assertIn("!cancelled()", jobs["build-and-push-gcr"]["if"])
        self.assertIn(
            "needs.get-version.result == 'success'", jobs["build-and-push-gcr"]["if"]
        )


if __name__ == "__main__":
    unittest.main()
