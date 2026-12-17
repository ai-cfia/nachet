from argparse import Namespace
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).parents[1] / "src" / "run_training.py"
sys.path.insert(0, str(SCRIPT.parents[2]))
from training_runtime import execute_training  # noqa: E402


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


class EmptyRunPage(list):
    token = None


class RunTrainingTest(unittest.TestCase):
    def remote_args(self) -> Namespace:
        return Namespace(
            run_id="test-run", runs_root=self.runs, dataset_root=self.dataset,
            mlflow_run_id="parent", resume_mlflow_run_id="parent",
            resume_training_run=None, resume_checkpoint="checkpoint-40",
            dry_run=False,
        )

    def test_remote_retry_prefers_current_workflow_checkpoint(self):
        client = Mock()
        client.search_runs.return_value = EmptyRunPage()
        client.get_logged_model.return_value.source_run_id = "parent"
        client.create_run.return_value.data.params = {}
        client.get_run.return_value = SimpleNamespace(
            info=SimpleNamespace(run_id="parent", experiment_id="experiment", run_name="source"),
            data=SimpleNamespace(params={}, tags={}),
        )
        command = Mock(return_value=["train"])
        args = self.remote_args()
        with (
            patch.dict(os.environ, {"MLFLOW_PUBLIC_URL": "https://mlflow.test"}),
            patch("training_runtime.validate_runtime"),
            patch("training_runtime.mlflow.MlflowClient", return_value=client),
            patch("training_runtime.get_or_create_mlflow_run", return_value="parent"),
            patch("training_runtime.archived_checkpoints_for_run") as archives,
            patch("training_runtime.resolve_checkpoint") as restore,
            patch("training_runtime.run_and_tee", return_value=0),
        ):
            archives.side_effect = lambda _client, _parent, workflow, **_: {
                "test-run": {"checkpoint-60": "m-current"},
                "source": {"checkpoint-40": "m-source"},
            }[workflow]
            restore.side_effect = lambda _client, directory, name, **_: directory / name
            self.assertEqual(execute_training(args, command), 0)
            archives.assert_called_once_with(client, "parent", "test-run", child_run_id=None)
            self.assertEqual(command.call_args.args[1].name, "checkpoint-60")

            archives.reset_mock()
            archives.side_effect = lambda _client, _parent, workflow, **_: {
                "test-run": {},
                "source": {"checkpoint-40": "m-source", "checkpoint-50": "m-other"},
            }[workflow]
            args.mlflow_run_id = None  # Standalone CLI only supplies the public flag.
            self.assertEqual(execute_training(args, command), 0)
            self.assertEqual(
                command.call_args.args[1],
                command.call_args.args[0].parent / "resume/checkpoint-40",
            )

    def test_setup_failure_marks_preinitialized_fresh_run_failed(self):
        for failing_step in ("runtime validation", "model download"):
            with self.subTest(failing_step=failing_step):
                args = self.remote_args()
                args.resume_mlflow_run_id = None  # Argo initialized a fresh parent.
                client = Mock()
                client.search_runs.return_value = EmptyRunPage()
                client.get_run.return_value.data.params = {}
                client.get_run.return_value.data.tags = {}
                client.get_run.return_value.info.run_name = args.run_id
                error = RuntimeError(failing_step)
                with (
                    patch.dict(os.environ, {"MLFLOW_PUBLIC_URL": "https://mlflow.test"}),
                    patch("training_runtime.validate_runtime") as validate,
                    patch("training_runtime.mlflow.MlflowClient", return_value=client),
                    patch("training_runtime.get_or_create_mlflow_run", return_value="parent"),
                    patch("training_runtime.archived_checkpoints_for_run", return_value={}),
                    patch("training_runtime.run_and_tee") as launch,
                ):
                    command = Mock()
                    if failing_step == "runtime validation":
                        validate.side_effect = error
                    else:
                        command.side_effect = error
                    with self.assertRaisesRegex(RuntimeError, failing_step):
                        execute_training(args, command)
                client.set_terminated.assert_called_once_with("parent", status="FAILED")
                launch.assert_not_called()

    def test_setup_failure_keeps_resumed_parent_status(self):
        client = Mock()
        client.search_runs.return_value = EmptyRunPage()
        client.get_run.return_value.data.params = {}
        client.get_run.return_value.data.tags = {}
        with (
            patch.dict(os.environ, {"MLFLOW_PUBLIC_URL": "https://mlflow.test"}),
            patch("training_runtime.validate_runtime"),
            patch("training_runtime.mlflow.MlflowClient", return_value=client),
            patch("training_runtime.get_or_create_mlflow_run", return_value="parent"),
            patch("training_runtime.archived_checkpoints_for_run", return_value={}),
        ):
            with self.assertRaisesRegex(FileNotFoundError, "no checkpoints are archived"):
                execute_training(self.remote_args(), Mock())
        client.set_terminated.assert_not_called()

    def test_remote_resume_rejects_dataset_changes_before_restoring(self):
        release = {"dataset_release_id": "pinned", "dataset_manifest_sha256": "abc"}
        cases = (
            ("parent", release, None),
            ("parent", {}, release),
            ("parent", release, {**release, "dataset_manifest_sha256": "different"}),
            (None, {"dataset_input_mode": "pvc"}, release),
        )
        for source, existing, requested in cases:
            with self.subTest(source=source, existing=existing, requested=requested):
                client = Mock()
                client.search_runs.return_value = EmptyRunPage()
                client.get_run.return_value = SimpleNamespace(
                    info=SimpleNamespace(experiment_id="experiment", run_name="source"),
                    data=SimpleNamespace(params=existing, tags={}),
                )
                with (
                    patch.dict(os.environ, {"MLFLOW_PUBLIC_URL": "https://mlflow.test"}),
                    patch("training_runtime.validate_runtime"),
                    patch("training_runtime.mlflow.MlflowClient", return_value=client),
                    patch("training_runtime.get_or_create_mlflow_run", return_value="parent"),
                    patch("training_runtime.archived_checkpoints_for_run") as archives,
                ):
                    args = self.remote_args()
                    args.resume_mlflow_run_id = source
                    with self.assertRaisesRegex(ValueError, "Training data release differs"):
                        execute_training(args, Mock(), release_reference=requested)
                    archives.assert_not_called()
                    client.log_batch.assert_not_called()
                    client.log_param.assert_not_called()
                    client.update_run.assert_not_called()

    def test_pinned_release_runs_preflight_and_local_inputs_skip_it(self):
        local = self.run_dry()
        self.assertEqual(local.returncode, 0, local.stderr)
        self.assertNotIn("preflight", local.stderr)

        released = self.run_dry(*RELEASE_ARGS)
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertIn("preflight detector verify_media=True", released.stderr)
        command = shlex.split(released.stdout)
        self.assertEqual(
            json.loads(self.command_value(command, "--dataset_release")), RELEASE_PIN
        )
        self.assertNotIn("--dataset_config", command)

    def test_relative_paths_remain_absolute_in_trainer_command(self):
        result = subprocess.run(
            [
                *self.command(), "--dry-run",
                "--dataset-root", "dataset", "--runs-root", "runs",
                "--trainer-path", "train_detector.py",
            ],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        command = shlex.split(result.stdout)
        for flag, expected in {
            "--dataset_config": self.config,
            "--model_name_or_path": self.model,
            "--output_dir": self.runs / "test-run" / "trainer-output",
        }.items():
            actual = Path(command[command.index(flag) + 1])
            self.assertTrue(actual.is_absolute())
            self.assertEqual(actual.resolve(), expected.resolve())
        self.assertTrue(Path(command[1]).is_absolute())
        self.assertEqual(Path(command[1]).resolve(), self.trainer.resolve())

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.dataset = self.root / "dataset"
        self.dataset.mkdir()
        self.config = self.dataset / "training.yaml"
        self.config.write_text("sources: []\n", encoding="utf-8")
        self.model = self.dataset / "model"
        self.model.mkdir()
        self.runs = self.root / "runs"
        self.trainer = self.root / "train_detector.py"
        self.trainer.write_text("print('not executed')\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    @staticmethod
    def write_complete_checkpoint(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        for filename in (
            "model.safetensors",
            "optimizer.pt",
            "rng_state.pth",
            "scheduler.pt",
            "trainer_state.json",
            "training_args.bin",
        ):
            (path / filename).write_text(filename, encoding="utf-8")

    def command(self) -> list[str]:
        return [
            sys.executable,
            "-c",
            MODEL_BOOTSTRAP,
            str(SCRIPT),
            str(self.model),
            "--dataset-root",
            str(self.dataset),
            "--dataset-config",
            self.config.name,
            "--model-source",
            MODEL_SOURCE,
            "--run-profile",
            "smoke",
            "--run-id",
            "test-run",
            "--runs-root",
            str(self.runs),
            "--trainer-path",
            str(self.trainer),
        ]

    def run_dry(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self.command(), "--dry-run", *extra],
            check=False,
            capture_output=True,
            text=True,
        )

    def run_runtime(
        self,
        environment: dict[str, str],
        *extra: str,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self.command(), *extra],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
        )

    @staticmethod
    def command_value(command: list[str], name: str) -> str:
        return command[command.index(name) + 1]

    def runtime_environment(self, module_directory: Path) -> dict[str, str]:
        environment = os.environ.copy()
        environment.update(
            {
                "MLFLOW_EXPERIMENT_NAME": "test-experiment",
                "MLFLOW_PUBLIC_URL": "https://mlflow.test",
                "PYTHONPATH": str(module_directory),
            }
        )
        return environment

    def fake_runtime_modules(self) -> Path:
        fake_modules = self.root / "fake-modules"
        fake_modules.mkdir(exist_ok=True)
        # The launcher imports Transformers, so torch must be real; CI has no GPU.
        (fake_modules / "sitecustomize.py").write_text(
            "import torch\ntorch.cuda.is_available = lambda: True\n",
            encoding="utf-8",
        )
        (fake_modules / "mlflow.py").write_text(
            """
import os
import json
from pathlib import Path
from types import SimpleNamespace

class _Experiment:
    experiment_id = "fake-experiment-id"
    lifecycle_stage = "active"

class _Run:
    def __init__(self, run_id, tags=None):
        tags = tags or {}
        self.info = SimpleNamespace(
            run_id=run_id, experiment_id="fake-experiment-id", lifecycle_stage="active",
            run_name=tags.get("mlflow.runName", run_id),
        )
        self.data = SimpleNamespace(
            params=json.loads(os.environ.get("MLFLOW_PARAMS", "{}")), tags=tags,
        )

class _EmptyRunPage(list):
    token = None

class MlflowClient:
    def get_experiment_by_name(self, _name):
        return _Experiment()

    def create_run(self, _experiment_id, tags=None):
        run_id = "fake-child-id" if "mlflow.parentRunId" in tags else "fake-run-id"
        return _Run(run_id, tags)

    def get_run(self, run_id):
        return _Run(run_id)

    def search_runs(self, *args, **kwargs):
        return _EmptyRunPage()

    def log_param(self, *args):
        pass

    def update_run(self, _run_id, status):
        pass

    def log_artifact(self, _run_id, _path, artifact_path=None):
        return None

    def set_terminated(self, _run_id, status=None):
        status_path = os.environ.get("MLFLOW_STATUS_FILE")
        if status_path:
            with Path(status_path).open("a", encoding="utf-8") as handle:
                handle.write(status + "\\n")
""".lstrip(),
            encoding="utf-8",
        )
        return fake_modules

    def write_recording_trainer(self) -> tuple[Path, Path]:
        arguments_file = self.root / "trainer-arguments"
        run_id_file = self.root / "trainer-run-id"
        self.trainer.write_text(
            "import os\n"
            "import sys\n"
            "from pathlib import Path\n"
            "Path(os.environ['TRAINER_ARGUMENTS_FILE']).write_text(\n"
            "    '\\n'.join(sys.argv[1:]), encoding='utf-8'\n"
            ")\n"
            "Path(os.environ['TRAINER_RUN_ID_FILE']).write_text(\n"
            "    os.environ['MLFLOW_RUN_ID'], encoding='utf-8'\n"
            ")\n"
            "print('trainer attempt')\n",
            encoding="utf-8",
        )
        return arguments_file, run_id_file

    def test_smoke_profile_prints_a_bounded_command(self) -> None:
        result = self.run_dry()

        self.assertEqual(result.returncode, 0, result.stderr)
        command = shlex.split(result.stdout)
        self.assertEqual(self.command_value(command, "--num_train_epochs"), "1")
        self.assertEqual(self.command_value(command, "--save_total_limit"), "1")
        self.assertIn("--max_train_samples", command)
        self.assertIn("--max_eval_samples", command)
        self.assertFalse((self.runs / "test-run").exists())

        full = self.run_dry("--run-profile", "full")
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertEqual(
            self.command_value(shlex.split(full.stdout), "--save_total_limit"), "2"
        )

    def test_profile_values_can_be_overridden(self) -> None:
        result = self.run_dry(
            "--image-size",
            "512",
            "--batch-size",
            "7",
            "--learning-rate",
            "0.0002",
            "--checkpoint-retention",
            "4",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        command = shlex.split(result.stdout)
        self.assertEqual(self.command_value(command, "--image_square_size"), "512")
        self.assertEqual(
            self.command_value(command, "--per_device_train_batch_size"),
            "7",
        )
        self.assertEqual(self.command_value(command, "--learning_rate"), "0.0002")
        self.assertEqual(self.command_value(command, "--save_total_limit"), "4")

    def test_small_learning_rate_is_preserved(self):
        result = self.run_dry("--learning-rate", "1e-16")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            float(self.command_value(shlex.split(result.stdout), "--learning_rate")),
            1e-16,
        )

    def test_required_mlflow_configuration_is_validated(self) -> None:
        fake_modules = self.fake_runtime_modules()
        run_id_path = self.runs / "test-run" / "mlflow-run-id"

        for variable in ("MLFLOW_PUBLIC_URL", "MLFLOW_EXPERIMENT_NAME"):
            with self.subTest(variable=variable):
                environment = self.runtime_environment(fake_modules)
                environment.pop(variable)

                result = self.run_runtime(environment)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(variable, result.stderr)
                self.assertFalse(run_id_path.exists())

    def test_missing_mlflow_id_starts_fresh_even_with_previous_local_success(self):
        args = self.remote_args()
        args.mlflow_run_id = args.resume_mlflow_run_id = None
        run_root = self.runs / args.run_id
        old_output = run_root / "trainer-output"
        self.write_complete_checkpoint(old_output / "checkpoint-40")
        (run_root / "exit-code").write_text("0")
        (run_root / "mlflow-run-id").write_text("old-parent")
        client = Mock()
        client.search_runs.return_value = EmptyRunPage()
        client.get_run.return_value.data.params = {}
        client.get_run.return_value.data.tags = {}
        client.create_run.return_value.data.params = {}
        command = Mock(return_value=["train"])
        with (
            patch.dict(os.environ, {"MLFLOW_PUBLIC_URL": "https://mlflow.test"}),
            patch("training_runtime.validate_runtime"),
            patch("training_runtime.mlflow.MlflowClient", return_value=client),
            patch("training_runtime.get_or_create_mlflow_run", return_value="new") as create,
            patch("training_runtime.archived_checkpoints_for_run") as archives,
            patch("training_runtime.run_and_tee", return_value=0) as launch,
        ):
            self.assertEqual(execute_training(args, command), 0)
        create.assert_called_once_with(client, args.run_id, None, child_run_id=None)
        archives.assert_not_called()
        launch.assert_called_once()
        output, checkpoint = command.call_args.args
        self.assertFalse(list(output.iterdir()))
        self.assertIsNone(checkpoint)
        self.assertTrue((old_output / "checkpoint-40").is_dir())
        self.assertEqual((run_root / "mlflow-run-id").read_text().strip(), "new")

    def test_process_status_and_output_are_retained(self) -> None:
        fake_modules = self.fake_runtime_modules()
        self.trainer.write_text(
            "import os\n"
            "from pathlib import Path\n"
            "Path(os.environ['TRAINER_RUN_ID_FILE']).write_text(\n"
            "    os.environ['MLFLOW_RUN_ID'], encoding='utf-8'\n"
            ")\n"
            "Path(os.environ['TRAINER_ARTIFACT_LOGGING_FILE']).write_text(\n"
            "    os.environ['HF_MLFLOW_LOG_ARTIFACTS'], encoding='utf-8'\n"
            ")\n"
            "print('trainer-output')\n"
            "raise SystemExit(int(os.environ['TRAINER_EXIT_CODE']))\n",
            encoding="utf-8",
        )

        for exit_code in (0, 9):
            with self.subTest(exit_code=exit_code):
                run_id = f"status-{exit_code}"
                environment = self.runtime_environment(fake_modules)
                environment["TRAINER_EXIT_CODE"] = str(exit_code)
                status_file = self.root / f"{run_id}-status"
                trainer_run_id_file = self.root / f"{run_id}-mlflow-run-id"
                artifact_logging_file = self.root / f"{run_id}-artifact-logging"
                environment["MLFLOW_STATUS_FILE"] = str(status_file)
                environment["TRAINER_RUN_ID_FILE"] = str(trainer_run_id_file)
                environment["TRAINER_ARTIFACT_LOGGING_FILE"] = str(
                    artifact_logging_file
                )

                command = self.command()
                command[command.index("test-run")] = run_id
                result = subprocess.run(
                    command,
                    check=False,
                    capture_output=True,
                    text=True,
                    env=environment,
                )

                self.assertEqual(result.returncode, exit_code, result.stderr)
                run_root = self.runs / run_id
                self.assertEqual(trainer_run_id_file.read_text(), "fake-child-id")
                self.assertEqual(artifact_logging_file.read_text(), "FALSE")
                self.assertEqual(
                    (run_root / "mlflow-child-run-id").read_text(), "fake-child-id\n"
                )
                self.assertEqual(
                    (run_root / "mlflow-run-id").read_text(),
                    "fake-run-id\n",
                )
                self.assertEqual(
                    (run_root / "mlflow-run-url").read_text(),
                    (
                        "https://mlflow.test/#/experiments/"
                        "fake-experiment-id/runs/fake-run-id\n"
                    ),
                )
                self.assertEqual(
                    status_file.read_text().splitlines(),
                    ["FINISHED" if exit_code == 0 else "FAILED"] * 2,
                )
                self.assertEqual(
                    (run_root / "exit-code").read_text(),
                    f"{exit_code}\n",
                )
                self.assertEqual(
                    (run_root / "train_log.txt").read_text().strip(),
                    "trainer-output",
                )


if __name__ == "__main__":
    unittest.main()
