"""Run lifecycle shared by detector and classifier launchers."""

from __future__ import annotations

import argparse
import contextlib
import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp
from typing import TYPE_CHECKING
from urllib.parse import quote

import mlflow
import torch

from checkpoints import (
    CHECKPOINT_PATTERN,
    PARENT_RUN_TAG,
    TRAINING_WORKFLOW_ENV,
    TRAINING_WORKFLOW_TAG,
    archived_checkpoints_for_run,
    resolve_checkpoint,
    resume_archive_tag,
)

if TYPE_CHECKING:
    from mlflow import MlflowClient
    from mlflow.entities import Run

DESCRIPTION_TAG = "mlflow.note.content"
RUN_NAME_TAG = "mlflow.runName"


def required_environment_value(name: str) -> str:
    """Return a required, non-empty environment value."""
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise RuntimeError(f"required environment variable is not set: {name}")
    return value


def resolve_mlflow_resume_checkpoint(
    trainer_output: Path,
    mlflow_run_id: str,
    training_run: str | None,
    requested_checkpoint: str,
    *,
    child_run_id: str | None = None,
) -> Path | None:
    """Restore a requested MLflow checkpoint into pod-local trainer storage."""
    archive = _find_resume_archive(
        mlflow_run_id, training_run, requested_checkpoint, child_run_id=child_run_id
    )
    if archive is None:
        return None
    name, model_id = archive
    return resolve_checkpoint(trainer_output, name, archives={name: model_id})


def _find_resume_archive(
    mlflow_run_id: str,
    training_run: str | None,
    requested_checkpoint: str,
    *,
    child_run_id: str | None = None,
) -> tuple[str, str] | None:
    """Look up the requested or highest-step archive for the selected run."""
    archives = (
        archived_checkpoints_for_run(mlflow_run_id, training_run)
        if child_run_id is None
        else archived_checkpoints_for_run(
            mlflow_run_id, training_run, child_run_id=child_run_id
        )
    )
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
                f"{name} is not archived for {training_run or child_run_id}"
            )
    return name, archives[name]


def run_and_tee(
    command: list[str],
    cwd: Path,
    environment: dict[str, str],
    log_path: Path,
) -> int:
    """Stream combined trainer output to stdout and a log, then return its exit code."""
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
            """Relay a signal to the trainer while it is still running."""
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
    """Require CUDA to be available in the training pod."""
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is not available in the training pod")


def get_or_create_mlflow_run(
    run_name: str,
    existing_run_id: str | None,
    *,
    experiment_name: str | None = None,
    experiment_id: str | None = None,
    experiment_description: str | None = None,
    parent_name: str | None = None,
    run_description: str | None = None,
    child_run_id: str | None = None,
) -> tuple[MlflowClient, str]:
    """Resolve a parent run and apply any supplied tracking descriptions."""
    client = mlflow.MlflowClient()
    if child_run_id:
        child = client.get_run(child_run_id)
        child_parent_id = child.data.tags.get(PARENT_RUN_TAG)
        if not child_parent_id:
            raise ValueError(f"MLflow run {child_run_id} is not a child run")
        if existing_run_id and existing_run_id != child_parent_id:
            raise ValueError("The MLflow child does not belong to the selected parent run")
        existing_run_id = child_parent_id

    run = client.get_run(existing_run_id) if existing_run_id is not None else None
    if run is not None:
        _validate_run(run, parent_name, None)
        if experiment_id and experiment_id != run.info.experiment_id:
            raise ValueError("The MLflow run does not belong to the selected experiment")
        experiment_id = run.info.experiment_id
        # Old workflow templates pass only the parent ID. They can use it directly.
        if not any((experiment_name, experiment_description, run_description)):
            return client, run.info.run_id

    if experiment_id:
        experiment = client.get_experiment(experiment_id)
        if experiment_name and experiment_name != experiment.name:
            raise ValueError("MLflow experiment name and ID refer to different experiments")
        if experiment.lifecycle_stage != "active":
            raise ValueError("The selected MLflow experiment is deleted")
    else:
        experiment = mlflow.set_experiment(
            experiment_name or required_environment_value("MLFLOW_EXPERIMENT_NAME")
        )
    if run is None and parent_name:
        run = _find_named_run(client, experiment.experiment_id, parent_name)
    if run is None:
        run = client.create_run(
            experiment.experiment_id,
            tags={
                RUN_NAME_TAG: parent_name or run_name,
                TRAINING_WORKFLOW_TAG: run_name,
            },
        )
    if experiment_description:
        client.set_experiment_tag(
            experiment.experiment_id, DESCRIPTION_TAG, experiment_description
        )
    if run_description:
        client.set_tag(run.info.run_id, DESCRIPTION_TAG, run_description)
    return client, run.info.run_id


def _validate_run(run: Run, name: str | None, parent_id: str | None) -> None:
    """Verify that an active run matches the expected name and parent."""
    if run.info.lifecycle_stage != "active":
        raise ValueError(f"MLflow run {run.info.run_id} is deleted")
    if run.data.tags.get(PARENT_RUN_TAG) != parent_id:
        raise ValueError("The selected MLflow run does not match the parent/child hierarchy")
    if name and run.info.run_name != name:
        raise ValueError("MLflow run name and ID refer to different runs")


def _find_named_run(
    client: MlflowClient,
    experiment_id: str,
    name: str,
    parent_id: str | None = None,
) -> Run | None:
    """Find a run by name and parent in an experiment, rejecting duplicates."""
    filters = []
    if parent_id:
        filters.append(f"tags.`{PARENT_RUN_TAG}` = '{parent_id}'")
    # MLflow filters support either quote delimiter, but do not unescape names.
    # Match locally on each page when the name cannot be quoted literally.
    for delimiter in ("'", '"'):
        if delimiter not in name and "\\" not in name:
            filters.append(f"attributes.run_name = {delimiter}{name}{delimiter}")
            break
    match = None
    token = None
    while True:
        page = client.search_runs(
            [experiment_id], filter_string=" AND ".join(filters), page_token=token
        )
        for run in page:
            if run.info.run_name == name and run.data.tags.get(PARENT_RUN_TAG) == parent_id:
                if match is not None:
                    raise ValueError(f"Multiple MLflow runs are named {name!r}. Specify a run ID.")
                match = run
        token = page.token
        if not token:
            return match


@contextlib.contextmanager
def start_training_run() -> Iterator[None]:
    """Open the workflow's child run, or a nested run for standalone training."""
    if os.getenv(TRAINING_WORKFLOW_ENV):
        with mlflow.start_run():
            yield
    else:
        with mlflow.start_run(), mlflow.start_run(nested=True):
            yield


def log_training_params(params: Mapping[str, object]) -> None:
    """Record training parameters once on a workflow-managed child."""
    active = mlflow.active_run()
    existing = (
        mlflow.get_run(active.info.run_id).data.params
        if active is not None and os.getenv(TRAINING_WORKFLOW_ENV)
        else {}
    )
    new_params = {key: value for key, value in params.items() if key not in existing}
    if new_params:
        mlflow.log_params(new_params)


def build_mlflow_run_url(
    public_url: str,
    experiment_id: str,
    run_id: str,
) -> str:
    """Build the public MLflow URL for a run, escaping both IDs."""
    base_url = public_url.rstrip("/")
    return (
        f"{base_url}/#/experiments/{quote(experiment_id, safe='')}"
        f"/runs/{quote(run_id, safe='')}"
    )


def _write_run_file(run_root: Path, filename: str, value: str) -> None:
    """Write a newline-terminated run metadata value to a file."""
    (run_root / filename).write_text(f"{value}\n", encoding="utf-8")


def _write_mlflow_run_url(
    run_root: Path,
    public_url: str,
    experiment_id: str,
    run_id: str,
) -> None:
    """Record the public MLflow run URL in the workflow output directory."""
    run_url = build_mlflow_run_url(public_url, experiment_id, run_id)
    _write_run_file(run_root, "mlflow-run-url", run_url)


def _log_input_artifacts(
    client: MlflowClient,
    run_id: str,
    input_artifacts: tuple[Path, ...],
) -> None:
    """Upload the training inputs to the run's inputs artifact directory."""
    for artifact in input_artifacts:
        client.log_artifact(run_id, str(artifact), artifact_path="inputs")


def _launch_trainer(
    command: list[str],
    dataset_root: Path,
    run_root: Path,
    client: MlflowClient,
    run_id: str,
    child: Run,
    workflow_name: str,
    source_archive: tuple[str, str] | None,
) -> int:
    """Run the trainer on the child run and record the outcome on both runs."""
    environment = os.environ.copy()
    child_id = child.info.run_id
    environment["MLFLOW_RUN_ID"] = child_id
    environment[TRAINING_WORKFLOW_ENV] = workflow_name
    # The Nachet checkpoint callback adds workflow provenance to each archive.
    environment["HF_MLFLOW_LOG_ARTIFACTS"] = "FALSE"
    environment.pop("MLFLOW_NESTED_RUN", None)
    if "output_dir" in child.data.params:
        # Transformers logs paths and TrainingArguments as immutable params.
        environment["MLFLOW_MAX_LOG_PARAMS"] = "0"
    client.update_run(run_id, status="RUNNING")
    client.update_run(child_id, status="RUNNING")
    return_code = run_and_tee(
        command,
        dataset_root,
        environment,
        run_root / "train_log.txt",
    )
    status = "FINISHED" if return_code == 0 else "FAILED"
    if status == "FINISHED" and source_archive is not None:
        client.set_tag(run_id, resume_archive_tag(workflow_name), ":".join(source_archive))
    client.set_terminated(child_id, status=status)
    client.set_terminated(run_id, status=status)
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
            client.log_batch(
                run_id,
                params=[
                    mlflow.entities.Param(key, value)
                    for key, value in release_reference.items()
                ],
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


def _find_legacy_checkpoint(
    client: MlflowClient,
    parent: Run,
    args: argparse.Namespace,
    *,
    continuing: bool,
    child_name: str | None,
) -> tuple[tuple[str, str] | None, Run | None, bool]:
    """Support parent-based resumes and reuse the failed child that saved the checkpoint."""
    parent_id = parent.info.run_id
    archive = None
    from_source = False
    if not child_name:
        archive = _find_resume_archive(parent_id, args.run_id, "latest")
    if archive is None and continuing:
        source_workflow = (
            args.resume_training_run
            or parent.data.tags.get(TRAINING_WORKFLOW_TAG)
            or parent.info.run_name
        )
        archive = _find_resume_archive(
            parent_id, source_workflow, args.resume_checkpoint
        )
        if archive is None:
            raise FileNotFoundError(
                f"no checkpoints are archived for training workflow {source_workflow}"
            )
        from_source = True
    if archive is None:
        return None, None, False

    child = None
    if not child_name:
        _, model_id = archive
        source_id = client.get_logged_model(model_id).source_run_id
        if source_id and source_id != parent_id:
            source = client.get_run(source_id)
            if source.info.status in ("FAILED", "KILLED") or (
                source.info.status == "RUNNING" and parent.info.status in ("FAILED", "KILLED")
            ):
                _validate_run(source, None, parent_id)
                child = source
    return archive, child, from_source


# The runtime supplies the output directory and checkpoint to each launcher.
# This keeps the training command and checkpoint management on the same paths.
def execute_training(
    args: argparse.Namespace,
    command_for_resume: Callable[[Path, Path | None], list[str]],
    input_artifacts: tuple[Path, ...] = (),
    release_reference: dict[str, str] | None = None,
) -> int:
    """Run training and append a retry to the selected MLflow child."""
    resume_id = args.resume_mlflow_run_id
    continuing = resume_id not in (None, "", "none")
    existing_id = args.mlflow_run_id
    if existing_id in (None, "", "none"):
        existing_id = resume_id if continuing else None
    if continuing and existing_id != resume_id:
        raise ValueError("Resume and training refer to different MLflow runs")
    requested_child_id = getattr(args, "mlflow_child_run_id", None) or None
    child_name = getattr(args, "mlflow_child_run_name", None) or None
    child_description = getattr(args, "mlflow_child_run_description", None)

    run_root = args.runs_root / args.run_id
    output_path = run_root / "trainer-output"
    if args.dry_run:
        print(shlex.join(command_for_resume(output_path, None)))
        return 0

    mlflow_client = None
    active_child_id = None
    try:
        client, run_id = (
            get_or_create_mlflow_run(args.run_id, existing_id)
            if not requested_child_id or existing_id is not None
            else get_or_create_mlflow_run(args.run_id, None, child_run_id=requested_child_id)
        )
        if existing_id is not None and run_id != existing_id:
            raise ValueError("MLflow run initialization returned an unexpected run ID")
        run = client.get_run(run_id)
        parent_workflow = run.data.tags.get(TRAINING_WORKFLOW_TAG) or run.info.run_name
        # Existing runs are marked failed only after training takes ownership.
        if not continuing and not requested_child_id and (
            existing_id is None or parent_workflow == args.run_id
        ):
            mlflow_client = client

        mlflow_public_url = required_environment_value("MLFLOW_PUBLIC_URL")
        validate_runtime()
        # Legacy continuations can adopt a child whose name belongs to an earlier
        # workflow. Remember that association before starting an interruptible pod.
        workflow_key = sha256(args.run_id.encode()).hexdigest()
        adopted_child_tag = f"nachet.training.child.{workflow_key}"
        adopted_child_id = (
            run.data.tags.get(adopted_child_tag)
            if not requested_child_id and not child_name
            else None
        )
        child_id = requested_child_id or adopted_child_id
        if child_id:
            child = client.get_run(child_id)
            _validate_run(child, child_name, run_id)
            if child.info.experiment_id != run.info.experiment_id:
                raise ValueError("The MLflow child and parent belong to different experiments")
        else:
            child = _find_named_run(
                client, run.info.experiment_id, child_name or args.run_id, run_id
            )
        _record_training_data(
            client, run_id, run.data.params, args.run_id, release_reference,
            existing_parent=existing_id is not None,
            continuing=continuing or child is not None,
        )
        output_path = _prepare_trainer_output(run_root)
        archive = None
        from_source = False
        legacy_continuation = continuing and not requested_child_id and (
            child is None
            or adopted_child_id is not None
            or child.data.tags.get(TRAINING_WORKFLOW_TAG) == args.run_id
        )
        if child is not None:
            archive = _find_resume_archive(
                run_id, args.run_id, "latest",
                child_run_id=child.info.run_id,
            )
            if archive is None and not legacy_continuation:
                from_source = True
                archive = _find_resume_archive(
                    run_id,
                    args.resume_training_run or None, args.resume_checkpoint,
                    child_run_id=child.info.run_id,
                )
                if archive is None and (
                    args.resume_training_run or args.resume_checkpoint != "latest"
                ):
                    raise FileNotFoundError(
                        f"no matching checkpoints are archived for child run {child.info.run_id}"
                    )
        if archive is None and existing_id is not None and (
            child is None or legacy_continuation
        ):
            archive, legacy_child, from_source = _find_legacy_checkpoint(
                client, run, args, continuing=continuing, child_name=child_name
            )
            if child is None and legacy_child is not None:
                child = legacy_child
                client.set_tag(run_id, adopted_child_tag, child.info.run_id)
        resume_checkpoint = None
        if archive is not None:
            name, model_id = archive
            # Do not upload another copy of the source checkpoint on train begin.
            destination = output_path.parent / "resume" if from_source else output_path
            resume_checkpoint = resolve_checkpoint(destination, name, archives={name: model_id})
        command = command_for_resume(output_path, resume_checkpoint)
        if child is None:
            child = client.create_run(
                run.info.experiment_id,
                tags={
                    PARENT_RUN_TAG: run_id,
                    RUN_NAME_TAG: child_name or args.run_id,
                    TRAINING_WORKFLOW_TAG: args.run_id,
                },
            )
        mlflow_client = client
        active_child_id = child.info.run_id
        if child_description:
            client.set_tag(active_child_id, DESCRIPTION_TAG, child_description)
        _write_run_file(run_root, "mlflow-child-run-id", active_child_id)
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
            child,
            args.run_id,
            archive if from_source else None,
        )
    except Exception:
        if mlflow_client is not None:
            if active_child_id is not None:
                with contextlib.suppress(Exception):
                    mlflow_client.set_terminated(active_child_id, status="FAILED")
            with contextlib.suppress(Exception):
                mlflow_client.set_terminated(run_id, status="FAILED")
        raise
