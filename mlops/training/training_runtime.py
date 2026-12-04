"""Run lifecycle shared by detector and classifier launchers."""

from __future__ import annotations

import argparse
import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from urllib.parse import quote

from checkpoints import (
    CHECKPOINT_PATTERN,
    archived_checkpoints,
    archived_checkpoints_for_run,
    checkpoint_is_complete,
    list_complete_checkpoints,
    resolve_checkpoint,
)

if TYPE_CHECKING:
    from mlflow import MlflowClient


def required_environment_value(name: str) -> str:
    """Return a required, non-empty environment value."""
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise RuntimeError(f"required environment variable is not set: {name}")
    return value


def resolve_resume_checkpoint(
    runs_root: Path,
    resume_run_id: str | None,
    resume_checkpoint: str,
    *,
    download: bool = True,
) -> tuple[Path | None, str | None]:
    if resume_run_id is None:
        return None, None

    source_run = runs_root / resume_run_id
    trainer_output = source_run / "trainer-output"
    if not trainer_output.is_dir():
        raise FileNotFoundError(f"training output does not exist: {trainer_output}")

    archives = None
    if resume_checkpoint == "latest":
        checkpoints = list_complete_checkpoints(trainer_output)
        if not checkpoints:
            archives = archived_checkpoints(source_run)
            if not archives:
                raise FileNotFoundError(
                    f"no checkpoints are available in resumed run {resume_run_id}"
                )
            name = max(archives, key=lambda name: int(name.split("-")[1]))
        else:
            name = checkpoints[-1].name
    else:
        if CHECKPOINT_PATTERN.fullmatch(resume_checkpoint) is None:
            raise ValueError("resume-checkpoint must be latest or checkpoint-<step>")
        name = resume_checkpoint
    checkpoint_path = resolve_checkpoint(
        trainer_output, name, archives=archives, download=download,
    )

    mlflow_run_id = read_mlflow_run_id(source_run)
    if mlflow_run_id is None:
        raise FileNotFoundError(
            f"MLflow run ID does not exist for resumed run {resume_run_id}"
        )
    return checkpoint_path, mlflow_run_id


def resolve_mlflow_resume_checkpoint(
    trainer_output: Path,
    mlflow_run_id: str,
    training_run: str,
    requested_checkpoint: str,
) -> Path | None:
    """Restore a requested MLflow checkpoint into pod-local trainer storage."""
    archives = archived_checkpoints_for_run(mlflow_run_id, training_run)
    if not archives:
        return None
    if requested_checkpoint == "latest":
        name = max(archives, key=lambda value: int(value.split("-")[1]))
    else:
        if CHECKPOINT_PATTERN.fullmatch(requested_checkpoint) is None:
            raise ValueError("resume-checkpoint must be latest or checkpoint-<step>")
        name = requested_checkpoint
        if name not in archives:
            raise FileNotFoundError(
                f"{name} is not archived for training workflow {training_run}"
            )
    return resolve_checkpoint(trainer_output, name, archives=archives)


def read_mlflow_run_id(run_root: Path) -> str | None:
    path = run_root / "mlflow-run-id"
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"MLflow run ID is not a file: {path}")
    run_id = path.read_text(encoding="utf-8").strip()
    if not run_id:
        raise ValueError(f"MLflow run ID is empty: {path}")
    return run_id


def run_succeeded(run_root: Path) -> bool:
    path = run_root / "exit-code"
    if not path.exists():
        return False
    if not path.is_file():
        raise ValueError(f"exit code is not a file: {path}")
    try:
        return int(path.read_text(encoding="utf-8").strip()) == 0
    except ValueError as error:
        raise ValueError(f"exit code is invalid: {path}") from error


def remove_incomplete_checkpoints(output_path: Path) -> None:
    if not output_path.is_dir():
        return

    # A failed save can leave an unusable checkpoint directory. Remove only
    # incomplete checkpoints so the trainer can safely write them again.
    for path in output_path.iterdir():
        if (
            path.is_dir()
            and CHECKPOINT_PATTERN.fullmatch(path.name) is not None
            and not checkpoint_is_complete(path)
        ):
            shutil.rmtree(path)


def run_and_tee(
    command: list[str],
    cwd: Path,
    environment: dict[str, str],
    log_path: Path,
) -> int:
    has_previous_output = log_path.exists() and log_path.stat().st_size > 0
    with log_path.open("a", encoding="utf-8") as log_handle:
        if has_previous_output:
            log_handle.write("\n--- retry ---\n")
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        # The wrapper is PID 1, so it passes termination signals to the trainer.
        previous_handlers: dict[signal.Signals, signal.Handlers] = {}

        def forward_signal(signum: int, _frame: object) -> None:
            if process.poll() is None:
                process.send_signal(signum)

        for forwarded_signal in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[forwarded_signal] = signal.getsignal(forwarded_signal)
            signal.signal(forwarded_signal, forward_signal)

        try:
            if process.stdout is None:
                raise RuntimeError("training process did not expose its output stream")
            for line in process.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                log_handle.write(line)
                log_handle.flush()
            return process.wait()
        finally:
            for forwarded_signal, previous_handler in previous_handlers.items():
                signal.signal(forwarded_signal, previous_handler)


def validate_runtime() -> None:
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is not available in the training pod")


def get_or_create_mlflow_run(
    run_name: str,
    existing_run_id: str | None,
) -> tuple[MlflowClient, str]:
    import mlflow

    client = mlflow.MlflowClient()
    if existing_run_id is None:
        experiment = mlflow.set_experiment(
            required_environment_value("MLFLOW_EXPERIMENT_NAME")
        )
        run = client.create_run(
            experiment.experiment_id,
            tags={"mlflow.runName": run_name},
        )
        run_id = run.info.run_id
    else:
        run_id = existing_run_id
    return client, run_id


def build_mlflow_run_url(
    public_url: str,
    experiment_id: str,
    run_id: str,
) -> str:
    base_url = public_url.rstrip("/")
    return (
        f"{base_url}/#/experiments/{quote(experiment_id, safe='')}"
        f"/runs/{quote(run_id, safe='')}"
    )


# The runtime supplies the output directory and checkpoint to each launcher.
# This keeps the training command and checkpoint management on the same paths.
def execute_training(
    args: argparse.Namespace,
    command_for_resume: Callable[[Path, Path | None], list[str]],
    input_artifacts: tuple[Path, ...] = (),
    release_reference: dict[str, str] | None = None,
) -> int:
    mlflow_run_id = getattr(args, "mlflow_run_id", None)
    resume_mlflow_run_id = getattr(args, "resume_mlflow_run_id", None)
    if mlflow_run_id in (None, "", "none"):
        mlflow_run_id = resume_mlflow_run_id
    if mlflow_run_id not in (None, "", "none"):
        return execute_mlflow_training(
            args,
            mlflow_run_id,
            command_for_resume,
            input_artifacts,
            release_reference,
        )

    run_root = args.runs_root / args.run_id
    output_path = run_root / "trainer-output"
    if run_root.exists() and not run_root.is_dir():
        raise ValueError(f"run path is not a directory: {run_root}")
    retrying = run_root.is_dir()
    if retrying and run_succeeded(run_root):
        return 0

    requested_resume_run_id = (
        None if args.resume_run_id in (None, "", "none") else args.resume_run_id
    )
    if retrying:
        checkpoints = (
            list_complete_checkpoints(output_path) if output_path.is_dir() else []
        )
        resume_checkpoint = checkpoints[-1] if checkpoints else None
        existing_mlflow_run_id = read_mlflow_run_id(run_root)
        if resume_checkpoint is None and existing_mlflow_run_id is not None:
            archives = archived_checkpoints(run_root)
            if archives:
                name = max(archives, key=lambda name: int(name.split("-")[1]))
                resume_checkpoint = output_path / name

        # Prefer progress from this attempt. If it failed before saving a new
        # checkpoint, retry from the checkpoint the run originally received.
        if resume_checkpoint is None and requested_resume_run_id is not None:
            resume_checkpoint, resumed_mlflow_run_id = resolve_resume_checkpoint(
                args.resume_runs_root or args.runs_root,
                requested_resume_run_id,
                args.resume_checkpoint,
                download=False,
            )
            if (
                existing_mlflow_run_id is not None
                and existing_mlflow_run_id != resumed_mlflow_run_id
            ):
                raise ValueError(
                    "retry and resumed checkpoint refer to different MLflow runs"
                )
            existing_mlflow_run_id = resumed_mlflow_run_id
    else:
        resume_checkpoint, existing_mlflow_run_id = resolve_resume_checkpoint(
            args.resume_runs_root or args.runs_root,
            requested_resume_run_id,
            args.resume_checkpoint,
            download=False,
        )
    if resume_checkpoint is None or args.dry_run:
        command = command_for_resume(output_path, resume_checkpoint)
    if args.dry_run:
        print(shlex.join(command))
        return 0

    mlflow_public_url = required_environment_value("MLFLOW_PUBLIC_URL")
    mlflow_client = None
    mlflow_run_id = None
    try:
        validate_runtime()
        client, run_id = get_or_create_mlflow_run(args.run_id, existing_mlflow_run_id)
        run = client.get_run(run_id)
        if existing_mlflow_run_id is not None:
            params = run.data.params
            expected = release_reference or {"dataset_release_id": None}
            if any(params.get(key) != value for key, value in expected.items()):
                raise ValueError("Training data release differs from the resumed MLflow run")
        # A planned archived checkpoint must not write to its source run until
        # the parent MLflow run's dataset identity has been accepted.
        if resume_checkpoint is not None:
            resume_checkpoint = resolve_checkpoint(
                resume_checkpoint.parent, resume_checkpoint.name
            )
            command = command_for_resume(output_path, resume_checkpoint)
        mlflow_client, mlflow_run_id = client, run_id
        if release_reference is not None and existing_mlflow_run_id is None:
            from mlflow.entities import Param

            mlflow_client.log_batch(
                mlflow_run_id,
                params=[Param(key, value) for key, value in release_reference.items()],
            )
        run_root.mkdir(parents=True, exist_ok=True)
        output_path.mkdir(exist_ok=True)
        remove_incomplete_checkpoints(output_path)
        (run_root / "exit-code").unlink(missing_ok=True)
        # Persist the MLflow identity before training so retries reuse the run.
        (run_root / "mlflow-run-id").write_text(
            f"{mlflow_run_id}\n",
            encoding="utf-8",
        )
        for artifact in input_artifacts:
            mlflow_client.log_artifact(
                mlflow_run_id, str(artifact), artifact_path="inputs"
            )
        mlflow_experiment_id = str(run.info.experiment_id)
        mlflow_run_url = build_mlflow_run_url(
            mlflow_public_url,
            mlflow_experiment_id,
            mlflow_run_id,
        )
        (run_root / "mlflow-run-url").write_text(
            f"{mlflow_run_url}\n",
            encoding="utf-8",
        )

        environment = os.environ.copy()
        environment["MLFLOW_RUN_ID"] = mlflow_run_id
        environment["HF_MLFLOW_LOG_ARTIFACTS"] = "TRUE"
        return_code = run_and_tee(
            command,
            args.dataset_root,
            environment,
            run_root / "train_log.txt",
        )
        mlflow_client.set_terminated(
            mlflow_run_id,
            status="FINISHED" if return_code == 0 else "FAILED",
        )
        # Write the exit code last so only a finished attempt is marked successful.
        (run_root / "exit-code").write_text(
            f"{return_code}\n",
            encoding="utf-8",
        )
        return return_code
    except Exception:
        if mlflow_client is not None and mlflow_run_id is not None:
            with contextlib.suppress(Exception):
                mlflow_client.set_terminated(mlflow_run_id, status="FAILED")
        raise


def execute_mlflow_training(
    args: argparse.Namespace,
    mlflow_run_id: str,
    command_for_resume: Callable[[Path, Path | None], list[str]],
    input_artifacts: tuple[Path, ...],
    release_reference: dict[str, str] | None,
) -> int:
    """Train with MLflow as the source of checkpoint and retry state."""
    run_root = args.runs_root / args.run_id
    output_path = run_root / "trainer-output"
    if args.dry_run:
        print(shlex.join(command_for_resume(output_path, None)))
        return 0

    mlflow_public_url = required_environment_value("MLFLOW_PUBLIC_URL")
    mlflow_client = None
    try:
        validate_runtime()
        client, run_id = get_or_create_mlflow_run(args.run_id, mlflow_run_id)
        if run_id != mlflow_run_id:
            raise ValueError("MLflow run initialization returned an unexpected run ID")
        run = client.get_run(run_id)
        continuing = args.resume_mlflow_run_id not in (None, "", "none")
        if continuing and args.resume_mlflow_run_id != run_id:
            raise ValueError("Resume and training refer to different MLflow runs")

        expected = release_reference or {"dataset_release_id": None}
        existing = {key: run.data.params.get(key) for key in expected}
        input_mode = run.data.params.get("dataset_input_mode")
        requested_mode = "release" if release_reference is not None else "pvc"
        if input_mode is not None and input_mode != requested_mode:
            raise ValueError("Training data release differs from the MLflow run")
        if existing != expected:
            # Unmarked parents from older runs may already have PVC checkpoints.
            if (
                continuing
                or any(value is not None for value in existing.values())
                or archived_checkpoints_for_run(run_id, args.run_id)
            ):
                raise ValueError("Training data release differs from the MLflow run")
            if release_reference is not None:
                from mlflow.entities import Param

                client.log_batch(
                    run_id,
                    params=[Param(key, value) for key, value in release_reference.items()],
                )
        if not continuing and input_mode is None:
            client.log_param(run_id, "dataset_input_mode", requested_mode)

        run_root.mkdir(parents=True, exist_ok=True)
        output_path.mkdir(exist_ok=True)
        remove_incomplete_checkpoints(output_path)
        resume_checkpoint = resolve_mlflow_resume_checkpoint(
            output_path,
            run_id,
            args.run_id,
            "latest",
        )
        if continuing and resume_checkpoint is None:
            source_workflow = args.resume_training_run or run.info.run_name
            # Keep the source checkpoint outside this run's trainer output.
            # Otherwise the recovery callback can upload it as current progress.
            resume_checkpoint = resolve_mlflow_resume_checkpoint(
                run_root / "resume",
                run_id,
                source_workflow,
                args.resume_checkpoint,
            )
            if resume_checkpoint is None:
                raise FileNotFoundError(
                    f"no checkpoints are archived for training workflow {source_workflow}"
                )
        command = command_for_resume(output_path, resume_checkpoint)
        mlflow_client = client
        (run_root / "mlflow-run-id").write_text(f"{run_id}\n", encoding="utf-8")
        mlflow_run_url = build_mlflow_run_url(
            mlflow_public_url,
            str(run.info.experiment_id),
            run_id,
        )
        (run_root / "mlflow-run-url").write_text(
            f"{mlflow_run_url}\n", encoding="utf-8"
        )
        for artifact in input_artifacts:
            mlflow_client.log_artifact(run_id, str(artifact), artifact_path="inputs")

        environment = os.environ.copy()
        environment["MLFLOW_RUN_ID"] = run_id
        environment["HF_MLFLOW_LOG_ARTIFACTS"] = "TRUE"
        mlflow_client.update_run(run_id, status="RUNNING")
        return_code = run_and_tee(
            command,
            args.dataset_root,
            environment,
            run_root / "train_log.txt",
        )
        mlflow_client.set_terminated(
            run_id,
            status="FINISHED" if return_code == 0 else "FAILED",
        )
        (run_root / "exit-code").write_text(f"{return_code}\n", encoding="utf-8")
        return return_code
    except Exception:
        if mlflow_client is not None:
            with contextlib.suppress(Exception):
                mlflow_client.set_terminated(mlflow_run_id, status="FAILED")
        raise
