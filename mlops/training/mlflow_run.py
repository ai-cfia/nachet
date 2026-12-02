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
    parser.add_argument("--run-name", required=True)
    parser.add_argument("--resume-mlflow-run-id", default="none")
    parser.add_argument("--output-id", type=Path, required=True)
    parser.add_argument("--output-url", type=Path, required=True)
    args = parser.parse_args()

    existing_run_id = (
        None
        if args.resume_mlflow_run_id in ("", "none")
        else args.resume_mlflow_run_id
    )
    client, run_id = get_or_create_mlflow_run(args.run_name, existing_run_id)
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
