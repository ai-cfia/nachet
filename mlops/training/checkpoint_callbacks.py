"""Save and recover MLflow checkpoint archives from Transformers training."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

import mlflow
from nachet_utility.checkpoints import archived_checkpoints, list_complete_checkpoints
from nachet_utility.mlflow_run import TRAINING_WORKFLOW_TAG
from training_runtime import TRAINING_WORKFLOW_ENV
from transformers import TrainerCallback
from transformers.utils import ENV_VARS_TRUE_VALUES

if TYPE_CHECKING:
    from transformers import TrainerControl, TrainerState, TrainingArguments

logger = logging.getLogger(__name__)


class RecoverCheckpointArchives(TrainerCallback):
    """Archive workflow checkpoints and recover interrupted uploads on retry."""

    def on_train_begin(
        self,
        args: TrainingArguments,
        state: TrainerState,
        control: TrainerControl,
        **kwargs: object,
    ) -> None:
        """Upload complete local checkpoints missing from MLflow on startup."""
        if (
            not state.is_world_process_zero
            or "mlflow" not in args.report_to
            or not (
                os.getenv(TRAINING_WORKFLOW_ENV)
                or os.getenv("HF_MLFLOW_LOG_ARTIFACTS", "").upper()
                in ENV_VARS_TRUE_VALUES
            )
        ):
            return
        output = Path(args.output_dir)
        checkpoints = list_complete_checkpoints(output) if output.is_dir() else []
        if not checkpoints:
            return
        archives = archived_checkpoints(mlflow.MlflowClient(), output.parent)
        for checkpoint in checkpoints:
            if checkpoint.name not in archives:
                logger.info("Recovering checkpoint archive: %s", checkpoint.name)
                self._archive(checkpoint)

    def on_save(
        self,
        args: TrainingArguments,
        state: TrainerState,
        control: TrainerControl,
        **kwargs: object,
    ) -> None:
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
