"""Run an evaluator and publish its reports under the training MLflow run."""

import argparse
import contextlib
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

from mlflow import MlflowClient

METRICS = {
    "classifier": "validation_metrics.json",
    "detector": "detection_metrics.json",
}


def set_directory(args, name):
    return args.output_dir / "sets" / args.checkpoint / args.variant / name


def evaluator_command(args, source, reports):
    """Build both native and converted commands here. Detector paths are relative to cwd."""
    command = [
        sys.executable,
        "-m",
        f"validation_{args.kind}",
        "--model_path",
        str(args.model_path),
    ]
    classifier = args.kind == "classifier"
    if "release" in source:
        command += ["--validation-release", json.dumps(source["release"])]
    else:
        command += ["--test_data_path" if classifier else "--config_path", str(source["path"])]
    command += ["--output_path" if classifier else "--output_dir", str(reports)]
    if args.onnx_path:
        command += ["--onnx_path", str(args.onnx_path), "--device", args.device]
    return command


def evaluation_state(client, state_path, identity):
    # Reuse state only for the same checkpoint and evaluator command.
    if state_path.exists():
        state = json.loads(state_path.read_text())
        if state["identity"] != identity:
            raise ValueError("evaluation output belongs to a different invocation")
    else:
        parent = client.get_run(identity["parent_run_id"])
        # A lost response can leave a child run without a local state file.
        # Look it up before creating another run.
        evaluation_key = hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode()
        ).hexdigest()
        children = client.search_runs(
            [parent.info.experiment_id],
            filter_string=f"tags.`nachet.evaluation` = '{evaluation_key}'",
        )
        if len(children) > 1:
            raise ValueError("multiple MLflow runs exist for this evaluation")
        if children:
            child = children[0]
        else:
            tags = {
                "mlflow.parentRunId": identity["parent_run_id"],
                "mlflow.runName": f"evaluate-{identity['checkpoint']}",
                "nachet.evaluation": evaluation_key,
            }
            if name := identity.get("evaluation_set"):
                tags["mlflow.runName"] += f"-{name}-{identity['variant']}"
                tags["nachet.evaluation.set"] = name
                tags["nachet.evaluation.variant"] = identity["variant"]
            child = client.create_run(parent.info.experiment_id, tags=tags)
        state = {"identity": identity, "run_id": child.info.run_id, "computed": False}
        # A fresh Argo retry pod loses its emptyDir. A completed child already
        # has durable reports, so never reopen it for another inference pass.
        if children and "evaluation_set" in identity and child.info.status == "FINISHED":
            return {**state, "published": True}
        save_state(state_path, state)
    return state


def execute(args, client=None, *, selection=None):
    client = client or MlflowClient()
    output = args.output_dir
    if selection:
        from evaluation_inputs import set_name

        name = set_name(selection.get("name"))
        output = set_directory(args, name)
        cwd = selection["source"].get("working_directory")
        if cwd and Path(cwd) != Path.cwd():
            raise ValueError(
                "Run detector evaluation in the preflight working directory"
            )
    output.mkdir(parents=True, exist_ok=True)
    reports = output / "reports"
    state_path = output / "evaluation.json"
    identity = {
        "parent_run_id": args.parent_run_id,
        "checkpoint": args.checkpoint,
    }
    if selection:
        # The report path in the command distinguishes workflows that stage
        # their model at the same /checkpoint path. It stays stable on retry.
        command = evaluator_command(args, selection["source"], reports)
        identity.update(evaluation_set=name, variant=args.variant, selection=selection)
    else:
        command = args.command
    identity["command"] = command

    state = evaluation_state(client, state_path, identity)
    if state["computed"] and report_hashes(reports) != state["reports"]:
        raise ValueError(
            "evaluation reports changed or are missing; use a new output directory"
        )
    if state.get("published"):
        if selection and "result" not in state:
            reports.mkdir(exist_ok=True)
            metric = METRICS[args.kind]
            restored = client.download_artifacts(
                state["run_id"], f"evaluation/{metric}", str(output)
            )
            Path(restored).replace(reports / metric)
            state["result"] = record_result(args, selection, reports, state["run_id"])
            state.update(computed=True, reports=report_hashes(reports))
            save_state(state_path, state)
        return state
    run_id = state["run_id"]
    client.update_run(run_id, status="RUNNING")
    try:
        # Reuse completed reports when only the upload needs retrying.
        if not state["computed"]:
            if reports.exists():
                # Keep failed-attempt reports separate from the next attempt.
                attempt = 1
                while (output / f"failed-reports-{attempt}").exists():
                    attempt += 1
                reports.rename(output / f"failed-reports-{attempt}")
            reports.mkdir()
            subprocess.run(command, check=True, stdout=sys.stderr)
            if selection:
                state["result"] = record_result(args, selection, reports, run_id)
            state["reports"] = report_hashes(reports)
            if not state["reports"]:
                raise ValueError("evaluator completed without producing reports")
            state["computed"] = True
            save_state(state_path, state)
        client.log_artifacts(run_id, str(reports), artifact_path="evaluation")
        client.set_terminated(run_id, status="FINISHED")
    except Exception:
        # Preserve the original error if MLflow also fails during cleanup.
        with contextlib.suppress(Exception):
            client.set_terminated(run_id, status="FAILED")
        raise
    state["published"] = True
    save_state(state_path, state)
    return state


def record_result(args, selection, reports, run_id):
    """Keep full input details with MLflow and return a compact Argo review."""
    metric = METRICS[args.kind]
    metrics = json.loads((reports / metric).read_text())
    scores = (
        metrics["top_k_accuracy"]
        if args.kind == "classifier"
        else {"map": metrics["map"]}
    )
    result = {
        "name": selection["name"],
        "variant": args.variant,
        "checkpoint": args.checkpoint,
        "mlflow_run_id": run_id,
        "artifact": "evaluation/" + metric,
        "sample_count": selection["sample_count"],
        "skipped": selection["skipped"],
        "class_count": len(selection["class_counts"]),
        "scores": scores,
    }
    if note := selection["source"].get("overlap_note"):
        result["overlap_note"] = note
    details = {**selection, **result, "parent_run_id": args.parent_run_id}
    (reports / "evaluation-input.json").write_text(json.dumps(details, indent=2) + "\n")
    return result


def report_hashes(directory: Path) -> dict[str, str]:
    # Detect reports changed or removed between inference and an upload retry.
    hashes = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                hashes[str(path.relative_to(directory))] = hashlib.file_digest(
                    stream, "sha256"
                ).hexdigest()
    return hashes


def save_state(path: Path, state: dict) -> None:
    # Write the complete state file before replacing the previous one.
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n")
    temporary.replace(path)


def evaluate_sets(args, client=None):
    client = client or MlflowClient()
    results = []
    summaries = []
    metric = METRICS[args.kind]
    for item in args.sets:
        state = execute(args, client, selection=item)
        results.append(state["result"])
        if args.onnx_path:
            reports = set_directory(args, item["name"]) / "reports"
            # Keep the bucket and pod filesystem details in MLflow only.
            source = dict(item["source"])
            source.pop("working_directory", None)
            if "release" in source:
                source["release"] = {
                    k: v for k, v in source["release"].items() if k != "container"
                }
            else:
                path = Path(source["path"])
                source["path"] = (
                    str(path.relative_to(Path.cwd()))
                    if path.is_relative_to(Path.cwd())
                    else path.name
                )
            summaries.append(
                {
                    **item,
                    "source": source,
                    **state["result"],
                    "metrics": json.loads((reports / metric).read_text()),
                }
            )
    if summaries:
        # Keep one publication file per variant, with each set's original scores.
        reports = args.output_dir / "reports"
        reports.mkdir(exist_ok=True)
        (reports / metric).write_text(json.dumps({"sets": summaries}, indent=2) + "\n")
    return {"checkpoint": args.checkpoint, "sets": results}


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent-run-id", required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--kind", choices=["classifier", "detector"])
    parser.add_argument("--model-path", type=Path)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--sets", type=json.loads, default=[])
    parser.add_argument(
        "--variant",
        choices=["checkpoint", "fp32", "int8", "browser-fp16"],
        default="checkpoint",
    )
    parser.add_argument("--onnx-path", type=Path)
    parser.add_argument("--device", choices=["cpu", "cuda"])
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command[:1] == ["--"]:
        args.command = args.command[1:]
    if args.kind:
        if (
            not args.model_path
            or args.model_path.name != args.checkpoint
            or not re.fullmatch(r"checkpoint-[0-9]+", args.checkpoint)
        ):
            parser.error("Pass the staged checkpoint directory as --model-path")
        if bool(args.onnx_path) != (args.variant != "checkpoint") or (
            args.onnx_path and not args.device
        ):
            parser.error("Converted variants require an ONNX path and a device")
        if args.sets:
            return evaluate_sets(args)
        if not args.input or args.input == Path("/inputs/none"):
            parser.error("An external input or named evaluation sets are required")
        reports = args.output_dir / "reports"
        if args.kind == "classifier" and not args.onnx_path:
            reports /= args.checkpoint
        args.command = evaluator_command(args, {"path": args.input}, reports)
    if not args.command:
        parser.error("an evaluator command is required after --")
    state = execute(args)
    return {"checkpoint": args.checkpoint, "mlflow_run_id": state["run_id"]}


def main():
    # Argo parses stdout as JSON. HTTP-backed MLflow also prints run links.
    with contextlib.redirect_stdout(sys.stderr):
        result = run()
    print(json.dumps(result))


if __name__ == "__main__":
    main()
