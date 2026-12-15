"""Create or reuse an MLflow parent run for an Argo training workflow."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import mlflow

if TYPE_CHECKING:
    from mlflow import MlflowClient
    from mlflow.entities import Experiment, Run

DESCRIPTION_TAG = "mlflow.note.content"
PARENT_RUN_TAG = "mlflow.parentRunId"
RUN_NAME_TAG = "mlflow.runName"
TRAINING_WORKFLOW_TAG = "nachet.training.workflow"


def required_environment_value(name: str) -> str:
    """Return a required, non-empty environment value."""
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise RuntimeError(f"required environment variable is not set: {name}")
    return value


def get_or_create_mlflow_run(
    client: MlflowClient,
    run_name: str,
    existing_run_id: str | None,
    *,
    experiment_name: str | None = None,
    experiment_id: str | None = None,
    experiment_description: str | None = None,
    parent_name: str | None = None,
    run_description: str | None = None,
    child_run_id: str | None = None,
) -> str:
    """Resolve a parent run and apply any supplied tracking descriptions."""
    child = client.get_run(child_run_id) if child_run_id else None
    if child is not None:
        child_parent_id = child.data.tags.get(PARENT_RUN_TAG)
        if not child_parent_id:
            raise ValueError(f"MLflow run {child_run_id} is not a child run")
        if existing_run_id and existing_run_id != child_parent_id:
            raise ValueError(
                "The MLflow child does not belong to the selected parent run"
            )
        existing_run_id = child_parent_id

    run = client.get_run(existing_run_id) if existing_run_id is not None else None
    if run is not None:
        validate_run(run, parent_name, None)
        if child is not None:
            validate_child_run(child, run)
        if experiment_id and experiment_id != run.info.experiment_id:
            raise ValueError(
                "The MLflow run does not belong to the selected experiment"
            )
        experiment_id = run.info.experiment_id
        # Old workflow templates pass only the parent ID. They can use it directly.
        if not any((experiment_name, experiment_description, run_description)):
            return run.info.run_id

    if experiment_id:
        experiment = client.get_experiment(experiment_id)
        if experiment_name and experiment_name != experiment.name:
            raise ValueError(
                "MLflow experiment name and ID refer to different experiments"
            )
    else:
        name = experiment_name or required_environment_value("MLFLOW_EXPERIMENT_NAME")
        experiment = _get_or_create_experiment(client, name)
    if experiment.lifecycle_stage != "active":
        raise ValueError("The selected MLflow experiment is deleted")
    if run is None and parent_name:
        run = find_named_run(client, experiment.experiment_id, parent_name)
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
    return run.info.run_id


def validate_run(run: Run, name: str | None, parent_id: str | None) -> None:
    """Verify that an active run matches the expected name and parent."""
    if run.info.lifecycle_stage != "active":
        raise ValueError(f"MLflow run {run.info.run_id} is deleted")
    if run.data.tags.get(PARENT_RUN_TAG) != parent_id:
        raise ValueError(
            "The selected MLflow run does not match the parent/child hierarchy"
        )
    if name and run.info.run_name != name:
        raise ValueError("MLflow run name and ID refer to different runs")


def validate_child_run(child: Run, parent: Run, name: str | None = None) -> None:
    """Verify that a child belongs to the given parent and experiment."""
    validate_run(child, name, parent.info.run_id)
    if child.info.experiment_id != parent.info.experiment_id:
        raise ValueError("The MLflow child and parent belong to different experiments")


def find_named_run(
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
            if (
                run.info.run_name == name
                and run.data.tags.get(PARENT_RUN_TAG) == parent_id
            ):
                if match is not None:
                    raise ValueError(
                        f"Multiple MLflow runs are named {name!r}. Specify a run ID."
                    )
                match = run
        token = page.token
        if not token:
            return match


def _get_or_create_experiment(client: MlflowClient, name: str) -> Experiment:
    experiment = client.get_experiment_by_name(name)
    if experiment is not None:
        return experiment
    try:
        experiment_id = client.create_experiment(name)
    except mlflow.exceptions.MlflowException as error:
        if error.error_code == "RESOURCE_ALREADY_EXISTS":
            # Another process may have created the experiment after the lookup.
            experiment = client.get_experiment_by_name(name)
            if experiment is not None:
                return experiment
        raise
    return client.get_experiment(experiment_id)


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


def main() -> int:
    """Write the MLflow parent run identity for later Argo steps."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflow-name")
    parser.add_argument("--run-name", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--run-description", default="")
    parser.add_argument("--experiment-name", default="")
    parser.add_argument("--experiment-id", default="")
    parser.add_argument("--experiment-description", default="")
    parser.add_argument("--child-run-id", default="")
    parser.add_argument("--resume-mlflow-run-id", default="none")
    parser.add_argument("--output-id", type=Path, required=True)
    parser.add_argument("--output-url", type=Path, required=True)
    args = parser.parse_args()

    resume_id = (
        None if args.resume_mlflow_run_id in ("", "none") else args.resume_mlflow_run_id
    )
    if args.run_id and resume_id and args.run_id != resume_id:
        parser.error(
            "--run-id and --resume-mlflow-run-id must identify the same parent"
        )
    workflow_name = args.workflow_name or args.run_name
    if not workflow_name:
        parser.error("--workflow-name is required when --run-name is omitted")
    client = mlflow.MlflowClient()
    run_id = get_or_create_mlflow_run(
        client,
        workflow_name,
        args.run_id or resume_id,
        experiment_name=args.experiment_name,
        experiment_id=args.experiment_id,
        experiment_description=args.experiment_description,
        parent_name=args.run_name if args.workflow_name else None,
        run_description=args.run_description,
        child_run_id=args.child_run_id,
    )
    run = client.get_run(run_id)
    args.output_id.write_text(f"{run_id}\n", encoding="utf-8")
    args.output_url.write_text(
        build_mlflow_run_url(
            required_environment_value("MLFLOW_PUBLIC_URL"),
            str(run.info.experiment_id),
            run_id,
        )
        + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
