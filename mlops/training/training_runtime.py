"""Run lifecycle shared by detector and classifier launchers."""

from __future__ import annotations

import argparse
import contextlib
import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import mkdtemp
from typing import TYPE_CHECKING
from urllib.parse import quote

from checkpoints import (
    CHECKPOINT_PATTERN,
    archived_checkpoints_for_run,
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


def _write_run_file(run_root: Path, filename: str, value: str) -> None:
    (run_root / filename).write_text(f"{value}\n", encoding="utf-8")


def _write_mlflow_run_url(
    run_root: Path,
    public_url: str,
    experiment_id: str,
    run_id: str,
) -> None:
    run_url = build_mlflow_run_url(public_url, experiment_id, run_id)
    _write_run_file(run_root, "mlflow-run-url", run_url)


def _log_input_artifacts(
    client: MlflowClient,
    run_id: str,
    input_artifacts: tuple[Path, ...],
) -> None:
    for artifact in input_artifacts:
        client.log_artifact(run_id, str(artifact), artifact_path="inputs")


def _launch_trainer(
    command: list[str],
    dataset_root: Path,
    run_root: Path,
    client: MlflowClient,
    run_id: str,
) -> int:
    environment = os.environ.copy()
    environment["MLFLOW_RUN_ID"] = run_id
    environment["HF_MLFLOW_LOG_ARTIFACTS"] = "TRUE"
    client.update_run(run_id, status="RUNNING")
    return_code = run_and_tee(
        command,
        dataset_root,
        environment,
        run_root / "train_log.txt",
    )
    client.set_terminated(run_id, status="FINISHED" if return_code == 0 else "FAILED")
    # Write the exit code last so only a finished attempt is marked successful.
    _write_run_file(run_root, "exit-code", str(return_code))
    return return_code


def _record_training_data(
    client: MlflowClient,
    run_id: str,
    params: dict[str, str],
    workflow_name: str,
    release_reference: dict[str, str] | None,
    *,
    existing_parent: bool,
    continuing: bool,
) -> None:
    """Record the dataset identity once and verify it before checkpoint restore."""
    expected = release_reference or {"dataset_release_id": None}
    existing = {key: params.get(key) for key in expected}
    input_mode = params.get("dataset_input_mode")
    requested_mode = "release" if release_reference is not None else "pvc"
    if input_mode is not None and input_mode != requested_mode:
        raise ValueError("Training data release differs from the MLflow run")
    if existing != expected:
        # Unmarked parents from older runs may already have PVC checkpoints.
        if (
            continuing
            or any(value is not None for value in existing.values())
            or (existing_parent and archived_checkpoints_for_run(run_id, workflow_name))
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


def _prepare_trainer_output(run_root: Path) -> Path:
    """Allocate an empty output directory, including when a run name is reused."""
    output_path = run_root / "trainer-output"
    run_root.mkdir(parents=True, exist_ok=True)
    try:
        output_path.mkdir()
    except FileExistsError:
        # Keep old files isolated while preserving the workflow name in archive paths.
        attempt = Path(mkdtemp(prefix="attempt-", dir=run_root))
        output_path = attempt / run_root.name / "trainer-output"
        output_path.mkdir(parents=True)

    return output_path


# The runtime supplies the output directory and checkpoint to each launcher.
# This keeps the training command and checkpoint management on the same paths.
def execute_training(
    args: argparse.Namespace,
    command_for_resume: Callable[[Path, Path | None], list[str]],
    input_artifacts: tuple[Path, ...] = (),
    release_reference: dict[str, str] | None = None,
) -> int:
    """Start fresh or restore an explicitly identified MLflow parent."""
    resume_id = args.resume_mlflow_run_id
    continuing = resume_id not in (None, "", "none")
    existing_id = args.mlflow_run_id
    if existing_id in (None, "", "none"):
        existing_id = resume_id if continuing else None
    if continuing and existing_id != resume_id:
        raise ValueError("Resume and training refer to different MLflow runs")

    run_root = args.runs_root / args.run_id
    output_path = run_root / "trainer-output"
    if args.dry_run:
        print(shlex.join(command_for_resume(output_path, None)))
        return 0

    mlflow_client = None
    try:
        client, run_id = get_or_create_mlflow_run(args.run_id, existing_id)
        if existing_id is not None and run_id != existing_id:
            raise ValueError("MLflow run initialization returned an unexpected run ID")
        # A fresh run belongs to this workflow even when Argo created it.
        # A resume takes ownership only after setup succeeds.
        if not continuing:
            mlflow_client = client

        mlflow_public_url = required_environment_value("MLFLOW_PUBLIC_URL")
        validate_runtime()
        run = client.get_run(run_id)
        _record_training_data(
            client, run_id, run.data.params, args.run_id, release_reference,
            existing_parent=existing_id is not None, continuing=continuing,
        )
        output_path = _prepare_trainer_output(run_root)
        resume_checkpoint = None
        if existing_id is not None:
            resume_checkpoint = resolve_mlflow_resume_checkpoint(
                output_path, run_id, args.run_id, "latest",
            )
        if continuing and resume_checkpoint is None:
            source_workflow = args.resume_training_run or run.info.run_name
            # Keep the source checkpoint outside this run's trainer output.
            # Otherwise the recovery callback can upload it as current progress.
            resume_checkpoint = resolve_mlflow_resume_checkpoint(
                output_path.parent / "resume",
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
        _write_run_file(run_root, "mlflow-run-id", run_id)
        _write_mlflow_run_url(
            run_root, mlflow_public_url, str(run.info.experiment_id), run_id
        )
        _log_input_artifacts(client, run_id, input_artifacts)

        return _launch_trainer(
            command,
            args.dataset_root,
            run_root,
            client,
            run_id,
        )
    except Exception:
        if mlflow_client is not None:
            with contextlib.suppress(Exception):
                mlflow_client.set_terminated(run_id, status="FAILED")
        raise
