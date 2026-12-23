import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "src" / "run_training.py"


# Exercise the CLI in a subprocess with a fake S3 model snapshot.
MODEL_BOOTSTRAP = """
from contextlib import nullcontext
from pathlib import Path
import runpy
import sys
from unittest.mock import patch


def check_training_release(release, kind, *, verify_media):
    # Report the preflight call without opening a registry or object store.
    print(f"preflight {kind} verify_media={verify_media}", file=sys.stderr)
    return {"dataset_release_id": "pinned", "dataset_split": "test"}


script, model = sys.argv[1:3]
sys.path.insert(0, str(Path(script).resolve().parents[2]))
sys.argv = [script, *sys.argv[3:]]
with (
    patch("stage_training_model.base_model_directory", return_value=nullcontext(Path(model))),
    patch("dataset_release.training_release.check_training_release", check_training_release),
):
    runpy.run_path(script, run_name="__main__")
"""
MODEL_SOURCE = "s3://test-model-bucket/fixtures/checkpoint/"
RELEASE_PIN = {
    "name": "reviewed-seeds",
    "version": "v1",
    "manifest_sha256": "a" * 64,
    "container": "datasets",
}
RELEASE_ARGS = (
    "--dataset-name", RELEASE_PIN["name"],
    "--dataset-version", RELEASE_PIN["version"],
    "--expected-manifest-sha256", RELEASE_PIN["manifest_sha256"],
    "--dataset-container", RELEASE_PIN["container"],
)


class ClassifierCommandTest(unittest.TestCase):
    def test_empty_validation_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("Training", "model"):
                (root / name).mkdir()
            for value in ("", "   "):
                with self.subTest(value=value):
                    result = subprocess.run(
                        [
                            sys.executable, "-c", MODEL_BOOTSTRAP, str(SCRIPT), str(root / "model"),
                            "--dataset-root", str(root),
                            "--train-dir", "Training", "--model-source", MODEL_SOURCE,
                            "--run-profile", "smoke", "--run-id", "test",
                            "--validation-dir", value, "--dry-run",
                        ],
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(
                        "--validation-dir must be a directory or none", result.stderr
                    )

    def test_pinned_release_runs_preflight_and_local_inputs_skip_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("Training", "model"):
                (root / name).mkdir()
            arguments = [
                sys.executable, "-c", MODEL_BOOTSTRAP, str(SCRIPT), str(root / "model"),
                "--dataset-root", str(root), "--model-source", MODEL_SOURCE,
                "--run-profile", "smoke", "--run-id", "new", "--dry-run",
            ]
            local = subprocess.run(
                [*arguments, "--train-dir", "Training"], capture_output=True, text=True
            )
            self.assertEqual(local.returncode, 0, local.stderr)
            self.assertNotIn("preflight", local.stderr)

            released = subprocess.run(
                [*arguments, *RELEASE_ARGS], capture_output=True, text=True
            )
            self.assertEqual(released.returncode, 0, released.stderr)
            self.assertIn("preflight classifier verify_media=True", released.stderr)
            command = shlex.split(released.stdout)
            release = command[command.index("--dataset_release") + 1]
            self.assertEqual(json.loads(release), RELEASE_PIN)
            self.assertNotIn("--train_dir", command)

    def test_relative_paths_remain_absolute_in_trainer_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("Training", "Validation", "model"):
                (root / "dataset" / name).mkdir(parents=True)
            result = subprocess.run(
                [
                    sys.executable, "-c", MODEL_BOOTSTRAP, str(SCRIPT.resolve()), str(root / "dataset" / "model"),
                    "--dataset-root", "dataset", "--train-dir", "Training",
                    "--validation-dir", "Validation", "--model-source", MODEL_SOURCE,
                    "--runs-root", "runs", "--run-id", "new",
                    "--run-profile", "smoke", "--dry-run",
                ],
                cwd=root, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            command = shlex.split(result.stdout)
            for flag, expected in {
                "--train_dir": root / "dataset" / "Training",
                "--validation_dir": root / "dataset" / "Validation",
                "--model_name_or_path": root / "dataset" / "model",
                "--output_dir": root / "runs" / "new" / "trainer-output",
            }.items():
                actual = Path(command[command.index(flag) + 1])
                self.assertTrue(actual.is_absolute())
                self.assertEqual(actual.resolve(), expected.resolve())

    def test_smoke_inputs_and_overrides(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("Training", "Validation", "model"):
                (root / name).mkdir()
            arguments = [
                sys.executable,
                "-c",
                MODEL_BOOTSTRAP,
                str(SCRIPT),
                str(root / "model"),
                "--dataset-root",
                str(root),
                "--train-dir",
                "Training",
                "--validation-dir",
                "Validation",
                "--run-profile",
                "smoke",
                "--run-id",
                "new",
                "--runs-root",
                str(root / "runs"),
                "--model-source",
                "s3://test-bucket/model/",
                "--batch-size",
                "3",
                "--dry-run",
            ]
            result = subprocess.run(arguments, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            command = shlex.split(result.stdout)
            for flag, value in {
                "--train_dir": str(root / "Training"),
                "--validation_dir": str(root / "Validation"),
                "--num_train_epochs": "1",
                "--save_total_limit": "1",
                "--per_device_train_batch_size": "3",
                "--model_name_or_path": str(root / "model"),
            }.items():
                self.assertEqual(command[command.index(flag) + 1], value)
            self.assertNotIn("--dataset_config", command)
            self.assertNotIn("--eval_do_concat_batches", command)
            self.assertFalse((root / "runs" / "new").exists())

            # Without a validation folder, the trainer creates its own held-out split.
            index = arguments.index("--validation-dir")
            del arguments[index : index + 2]
            result = subprocess.run(arguments, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            command = shlex.split(result.stdout)
            self.assertNotIn("--validation_dir", command)
            self.assertEqual(command[command.index("--train_val_split") + 1], "0.15")

            arguments[arguments.index("--run-profile") + 1] = "full"
            result = subprocess.run(arguments, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            command = shlex.split(result.stdout)
            self.assertEqual(command[command.index("--save_total_limit") + 1], "2")


if __name__ == "__main__":
    unittest.main()
