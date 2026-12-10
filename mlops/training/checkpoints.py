"""List checkpoints with the expected resume files and validate a selection."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path

import mlflow
from filelock import FileLock
from transformers import TrainerCallback
from transformers.utils import ENV_VARS_TRUE_VALUES

logger = logging.getLogger(__name__)

CHECKPOINT_PATTERN = re.compile(r"^checkpoint-([1-9][0-9]*)$")
MAX_CHECKPOINT_SELECTIONS = 3
TRAINING_WORKFLOW_ENV = "NACHET_TRAINING_WORKFLOW"
TRAINING_WORKFLOW_TAG = "nachet.training.workflow"
PARENT_RUN_TAG = "mlflow.parentRunId"
REQUIRED_CHECKPOINT_FILES = (
    "optimizer.pt",
    "rng_state.pth",
    "scheduler.pt",
    "trainer_state.json",
    "training_args.bin",
)
MODEL_WEIGHT_FILES = (
    "model.safetensors",
    "pytorch_model.bin",
)


def resume_archive_tag(training_run: str) -> str:
    """Return the tag holding the source archive for a completed continuation."""
    return f"nachet.training.resume.{sha256(training_run.encode()).hexdigest()}"


def checkpoint_is_complete(path: Path) -> bool:
    """Return whether the expected resume files are present."""
    if not path.is_dir():
        return False

    if any(not (path / name).is_file() for name in REQUIRED_CHECKPOINT_FILES):
        return False

    return any((path / name).is_file() for name in MODEL_WEIGHT_FILES)


def list_complete_checkpoints(trainer_output: Path) -> list[Path]:
    """Return checkpoints with the expected resume files, ordered by step."""
    checkpoints = []
    for path in trainer_output.iterdir():
        match = CHECKPOINT_PATTERN.fullmatch(path.name)
        if match is not None and checkpoint_is_complete(path):
            checkpoints.append((int(match.group(1)), path))
    return [path for _step, path in sorted(checkpoints)]


def resolve_trainer_output(runs_root: Path, run_id: str) -> Path:
    """Return the existing trainer output directory for a workflow run."""
    trainer_output = runs_root / run_id / "trainer-output"
    if not trainer_output.is_dir():
        raise FileNotFoundError(f"training output does not exist: {trainer_output}")
    return trainer_output


def list_checkpoints(trainer_output: Path) -> list[str]:
    """Return local and archived checkpoint names in ascending step order."""
    names = {path.name for path in list_complete_checkpoints(trainer_output)}
    names.update(archived_checkpoints(trainer_output.parent))
    if not names:
        raise FileNotFoundError("training completed without a checkpoint directory")
    return sorted(names, key=lambda name: int(name.split("-")[1]))


def archived_checkpoints_for_run(
    mlflow_run_id: str,
    training_run: str | None,
    *,
    child_run_id: str | None = None,
) -> dict[str, str]:
    """Find ready checkpoint archives for a workflow or child run."""
    client = mlflow.MlflowClient()
    parent = client.get_run(mlflow_run_id)
    runs = [parent]
    if child_run_id is not None:
        runs = [client.get_run(child_run_id)]
    else:
        token = None
        while True:
            page = client.search_runs(
                [parent.info.experiment_id],
                filter_string=f"tags.`{PARENT_RUN_TAG}` = '{parent.info.run_id}'",
                page_token=token,
            )
            runs.extend(page)
            token = page.token
            if not token:
                break
    # Older checkpoints can only be traced through their run's original output path.
    sources = {
        run.info.run_id: Path(run.data.params.get("output_dir", "")).parts[-2:]
        for run in runs
    }
    source_ids = ", ".join(f"'{run_id}'" for run_id in sources)
    reference = (
        parent.data.tags.get(resume_archive_tag(training_run))
        if training_run is not None and child_run_id is None
        else None
    )
    source_archive = None
    models = {}
    token = None
    while True:
        page = client.search_logged_models(
            [parent.info.experiment_id],
            filter_string=f"source_run_id IN ({source_ids})",
            page_token=token,
        )
        for model in page:
            if (
                model.status != mlflow.entities.LoggedModelStatus.READY
                or CHECKPOINT_PATTERN.fullmatch(model.name) is None
            ):
                continue
            if reference == f"{model.name}:{model.model_id}":
                source_archive = {model.name: model.model_id}
            workflow = model.tags.get(TRAINING_WORKFLOW_TAG)
            if training_run is not None and (
                workflow != training_run
                if workflow is not None
                else sources.get(model.source_run_id) != (training_run, "trainer-output")
            ):
                continue
            if (
                model.name not in models
                or model.creation_timestamp > models[model.name].creation_timestamp
            ):
                models[model.name] = model
        token = page.token
        if not token:
            break
    if not models and source_archive is not None:
        # A continuation at its final epoch may produce no further checkpoints.
        return source_archive
    return {name: model.model_id for name, model in models.items()}


def archived_checkpoints(run_root: Path) -> dict[str, str]:
    """Find checkpoint archives for the MLflow run recorded in ``run_root``."""
    run_id_file = run_root / "mlflow-run-id"
    if not run_id_file.is_file():
        return {}
    return archived_checkpoints_for_run(
        run_id_file.read_text(encoding="utf-8").strip(), run_root.name
    )


def resolve_checkpoint(
    trainer_output: Path,
    name: str,
    *,
    archives: dict[str, str] | None = None,
    download: bool = True,
) -> Path:
    """Use a local checkpoint or restore its complete MLflow archive."""
    if CHECKPOINT_PATTERN.fullmatch(name) is None:
        raise ValueError(f"invalid checkpoint name: {name}")
    checkpoint = trainer_output / name
    staging = trainer_output / f".restore-{name}"
    if checkpoint_is_complete(checkpoint) and not staging.exists():
        return checkpoint
    # One owner restores this checkpoint. After a killed owner, the next owner
    # clears its staging directory; lock files stay in place to avoid inode races.
    if download:
        trainer_output.mkdir(exist_ok=True)
    lock = FileLock(str(trainer_output / f".{name}.lock")) if download else nullcontext()
    with lock:
        if download:
            shutil.rmtree(staging, ignore_errors=True)
        if checkpoint_is_complete(checkpoint):
            return checkpoint
        if archives is None:
            archives = archived_checkpoints(trainer_output.parent)
        if name not in archives:
            if checkpoint.exists():
                raise ValueError(f"checkpoint is incomplete: {name}")
            raise FileNotFoundError(f"checkpoint is unavailable locally or in MLflow: {name}")
        if not download:
            return checkpoint

        staging.mkdir()
        try:
            model = Path(mlflow.artifacts.download_artifacts(
                artifact_uri=f"models:/{archives[name]}", dst_path=str(staging),
            ))
            restored = model / "artifacts" / name
            if not checkpoint_is_complete(restored):
                raise ValueError(f"MLflow archive is incomplete: {name}")
            # The verified archive replaces an incomplete local copy only.
            if checkpoint.is_dir():
                shutil.rmtree(checkpoint)
            restored.rename(checkpoint)
        finally:
            shutil.rmtree(staging)
    return checkpoint


class RecoverCheckpointArchives(TrainerCallback):
    """Archive workflow checkpoints and recover interrupted uploads on retry."""

    def on_train_begin(self, args, state, control, **kwargs):
        """Upload complete local checkpoints missing from MLflow on startup."""
        if (
            not state.is_world_process_zero
            or "mlflow" not in args.report_to
            or not (
                os.getenv(TRAINING_WORKFLOW_ENV)
                or os.getenv("HF_MLFLOW_LOG_ARTIFACTS", "").upper() in ENV_VARS_TRUE_VALUES
            )
        ):
            return
        output = Path(args.output_dir)
        checkpoints = list_complete_checkpoints(output) if output.is_dir() else []
        if not checkpoints:
            return
        archives = archived_checkpoints(output.parent)
        for checkpoint in checkpoints:
            if checkpoint.name not in archives:
                logger.info("Recovering checkpoint archive: %s", checkpoint.name)
                self._archive(checkpoint)

    def on_save(self, args, state, control, **kwargs):
        """Archive the newly saved checkpoint for an MLflow-tracked workflow."""
        if (
            state.is_world_process_zero
            and "mlflow" in args.report_to
            and os.getenv(TRAINING_WORKFLOW_ENV)
        ):
            self._archive(Path(args.output_dir) / f"checkpoint-{state.global_step}")

    @staticmethod
    def _archive(checkpoint: Path) -> None:
        """Log the checkpoint directory as an MLflow model with its workflow tag."""
        workflow = os.getenv(TRAINING_WORKFLOW_ENV)
        mlflow.pyfunc.log_model(
            name=checkpoint.name,
            artifacts={"model_path": str(checkpoint)},
            python_model=mlflow.pyfunc.PythonModel(),
            tags={TRAINING_WORKFLOW_TAG: workflow} if workflow else None,
        )


def parse_checkpoint_options(value: str) -> list[str]:
    """Parse a JSON enum of distinct, valid checkpoint names."""
    try:
        options = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError("checkpoint options must be valid JSON") from error
    candidates = options.get("enum") if isinstance(options, dict) else None
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("checkpoint options must contain a non-empty enum list")
    if any(not isinstance(item, str) for item in candidates):
        raise ValueError("checkpoint option names must be strings")
    if len(candidates) != len(set(candidates)):
        raise ValueError("checkpoint option names must be unique")
    if any(CHECKPOINT_PATTERN.fullmatch(item) is None for item in candidates):
        raise ValueError("checkpoint options contain an invalid name")
    return candidates


def write_options(args: argparse.Namespace) -> int:
    """Write the required and optional checkpoint dropdown options as JSON."""
    if args.mlflow_run_id is None:
        trainer_output = resolve_trainer_output(args.runs_root, args.run_id)
        checkpoints = list_checkpoints(trainer_output)
    else:
        checkpoints = sorted(
            archived_checkpoints_for_run(args.mlflow_run_id, args.run_id),
            key=lambda name: int(name.split("-")[1]),
        )
        if not checkpoints:
            raise FileNotFoundError("no checkpoint archives are available in MLflow")
    options = {"enum": checkpoints}
    args.output.write_text(json.dumps(options) + "\n", encoding="utf-8")
    # Optional dropdowns include none so users can leave them unused.
    if args.optional_output is not None:
        args.optional_output.write_text(
            json.dumps({"enum": ["none", *options["enum"]]}) + "\n",
            encoding="utf-8",
        )
    print(json.dumps(options))
    return 0


def validate_selection(args: argparse.Namespace) -> int:
    """Verify, restore if needed, and record the selected checkpoints."""
    available = parse_checkpoint_options(args.checkpoint_options)
    choices = [name.strip() for name in args.selected_checkpoint]
    # Argo 4.1.1 may return the options JSON for untouched optional fields.
    optional_options = json.dumps({"enum": ["none", *available]})
    for index, choice in enumerate(choices[1:MAX_CHECKPOINT_SELECTIONS], start=1):
        if choice == optional_options:
            choices[index] = "none"
    if choices[0] == "none":
        raise ValueError("select at least one checkpoint")
    selected = [name for name in choices if name != "none"]
    if len(selected) > MAX_CHECKPOINT_SELECTIONS or len(selected) != len(set(selected)):
        raise ValueError(
            f"select one to {MAX_CHECKPOINT_SELECTIONS} distinct checkpoints"
        )

    for name in selected:
        if name not in available:
            raise ValueError(f"unknown checkpoint selection: {name}")
    if args.mlflow_run_id is None:
        # Recheck after the pause and restore only selected archived checkpoints.
        trainer_output = resolve_trainer_output(args.runs_root, args.run_id)
        archives = (
            archived_checkpoints(trainer_output.parent)
            if any(not checkpoint_is_complete(trainer_output / name) for name in selected)
            else {}
        )
        for name in selected:
            resolve_checkpoint(trainer_output, name, archives=archives)
    else:
        archives = archived_checkpoints_for_run(args.mlflow_run_id, args.run_id)
        for name in selected:
            if name not in archives:
                raise FileNotFoundError(
                    f"checkpoint {name} is no longer available in MLflow"
                )

    args.output.write_text(json.dumps(selected) + "\n", encoding="utf-8")
    print(json.dumps({"selected_checkpoints": selected}))
    return 0


def restore(args: argparse.Namespace) -> int:
    """Restore the requested checkpoint to the trainer output directory."""
    trainer_output = resolve_trainer_output(args.runs_root, args.run_id)
    resolve_checkpoint(trainer_output, args.checkpoint)
    return 0


def stage(args: argparse.Namespace) -> int:
    """Download one checkpoint archive to pod-local temporary storage."""
    destination = args.destination
    if destination.name != args.checkpoint:
        raise ValueError("destination directory name must match --checkpoint")
    archives = archived_checkpoints_for_run(args.mlflow_run_id, args.run_id)
    resolve_checkpoint(destination.parent, args.checkpoint, archives=archives)
    return 0


def parse_args() -> argparse.Namespace:
    """Parse checkpoint commands and validate their required arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs-root", type=Path, default=Path("/runs"))
    parser.add_argument("--run-id", required=True, help="checkpoint-producing training workflow")
    parser.add_argument("--mlflow-run-id")
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list")
    list_parser.add_argument("--output", type=Path, required=True)
    list_parser.add_argument("--optional-output", type=Path)
    list_parser.set_defaults(handler=write_options)

    validate_parser = subparsers.add_parser("validate-selection")
    validate_parser.add_argument("--checkpoint-options", required=True)
    validate_parser.add_argument("--selected-checkpoint", required=True, nargs="+")
    validate_parser.add_argument("--output", type=Path, required=True)
    validate_parser.set_defaults(handler=validate_selection)

    restore_parser = subparsers.add_parser("restore")
    restore_parser.add_argument("--checkpoint", required=True)
    restore_parser.set_defaults(handler=restore)

    stage_parser = subparsers.add_parser("stage")
    stage_parser.add_argument("--checkpoint", required=True)
    stage_parser.add_argument("--destination", required=True, type=Path)
    stage_parser.set_defaults(handler=stage)
    args = parser.parse_args()
    if args.command == "stage" and args.mlflow_run_id is None:
        parser.error("stage requires --mlflow-run-id")
    return args


def main() -> int:
    """Dispatch the checkpoint command and return its exit code."""
    args = parse_args()
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
