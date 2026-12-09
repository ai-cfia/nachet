"""Create or reuse an MLflow parent run for an Argo training workflow."""

from __future__ import annotations

import argparse
from pathlib import Path

from training_runtime import (
    build_mlflow_run_url,
    get_or_create_mlflow_run,
    required_environment_value,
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
        None
        if args.resume_mlflow_run_id in ("", "none")
        else args.resume_mlflow_run_id
    )
    if args.run_id and resume_id and args.run_id != resume_id:
        parser.error("--run-id and --resume-mlflow-run-id must identify the same parent")
    workflow_name = args.workflow_name or args.run_name
    if not workflow_name:
        parser.error("--workflow-name is required when --run-name is omitted")
    client, run_id = get_or_create_mlflow_run(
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
