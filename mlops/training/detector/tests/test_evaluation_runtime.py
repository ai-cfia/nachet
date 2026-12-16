"""Evaluation retries preserve reports and reuse one MLflow child run."""

import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from mlflow import MlflowClient

from evaluation_runtime import evaluate_sets, execute, main


class EvaluationRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.client = MlflowClient(tracking_uri=(self.root / "mlruns").as_uri())
        experiment = self.client.create_experiment(
            "evaluation", artifact_location=(self.root / "artifacts").as_uri()
        )
        self.parent = self.client.create_run(experiment)
        self.client.set_terminated(self.parent.info.run_id)
        output = self.root / "checkpoint-9"
        report = output / "reports" / "metrics.json"
        self.args = argparse.Namespace(
            parent_run_id=self.parent.info.run_id,
            checkpoint="checkpoint-9",
            output_dir=output,
            command=[
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(report)!r}).write_text('{{}}')",
            ],
        )

    def test_failed_uat_retry_reuses_base_and_separates_variants(self):
        item = {
            "source": {"path": str(self.root / "input"), "overlap_note": "Shared image"},
            "class_counts": {"seed": 1}, "sample_count": 1, "skipped": 0,
        }
        args = argparse.Namespace(
            kind="detector", checkpoint="checkpoint-2", variant="fp32", device="cpu",
            model_path=self.root / "checkpoint-2", onnx_path=self.root / "model.onnx",
            output_dir=self.root, parent_run_id=self.parent.info.run_id,
            sets=[dict(item, name=name) for name in ("base", "uat")],
        )
        pin = {"name": "base", "version": "v1", "container": "private", "manifest_sha256": "a" * 64}
        args.sets[0]["source"] = {"release": pin, "split": "validation", "overlap_note": "Shared image"}
        attempts = []

        def infer(command, **kwargs):
            reports = Path(command[command.index("--output_dir") + 1])
            if reports.parent.name == "base":
                self.assertEqual(json.loads(command[command.index("--validation-release") + 1]), pin)
            attempts.append(reports.parent.name)
            if attempts == ["base", "uat"]:
                raise subprocess.CalledProcessError(1, command)
            (reports / "detection_metrics.json").write_text('{"map": 0}')

        with patch("evaluation_runtime.subprocess.run", side_effect=infer):
            with self.assertRaises(subprocess.CalledProcessError):
                evaluate_sets(args, self.client)
            self.assertFalse((self.root / "reports/detection_metrics.json").exists())
            base_state = self.root / "sets/checkpoint-2/fp32/base/evaluation.json"
            base_id = json.loads(base_state.read_text())["run_id"]
            # Argo retries in a new pod without the previous emptyDir.
            (self.root / "sets").rename(self.root / "previous-pod")
            first = evaluate_sets(args, self.client)["sets"]
            self.assertEqual(attempts, ["base", "uat", "uat"])
            self.assertEqual(first[0]["mlflow_run_id"], base_id)
            self.assertEqual(self.client.get_run(base_id).info.status, "FINISHED")
            self.assertEqual(first[0]["scores"]["map"], 0)
            aggregate = json.loads(
                (self.root / "reports/detection_metrics.json").read_text()
            )
            self.assertEqual(
                [r["name"] for r in aggregate["sets"]], ["base", "uat"]
            )
            self.assertEqual(first[0]["overlap_note"], "Shared image")
            published = aggregate["sets"][0]["source"]["release"]
            self.assertNotIn("container", published)
            self.assertEqual(published["manifest_sha256"], pin["manifest_sha256"])
            self.assertEqual(aggregate["sets"][1]["source"]["path"], "input")
            self.assertEqual(aggregate["sets"][0]["overlap_note"], "Shared image")
            details = self.client.download_artifacts(
                first[0]["mlflow_run_id"], "evaluation/evaluation-input.json"
            )
            self.assertEqual(json.loads(Path(details).read_text())["class_counts"], {"seed": 1})
            # A fresh workflow can reuse both the parent and the checkpoint name.
            args.output_dir = self.root / "other"
            other = evaluate_sets(args, self.client)["sets"]
            self.assertEqual(len({r["mlflow_run_id"] for r in first + other}), 4)
            args.variant = "int8"
            args.output_dir = self.root / "int8"
            second = evaluate_sets(args, self.client)["sets"]
            self.assertEqual(len({r["mlflow_run_id"] for r in first + second}), 4)

    def test_argo_receives_only_json_when_mlflow_prints_run_links(self):
        def noisy_run():
            print("View run at https://example.org/run")
            return {"checkpoint": "checkpoint-2"}

        with (
            patch("evaluation_runtime.run", side_effect=noisy_run),
            patch("sys.stdout", new_callable=io.StringIO) as output,
            patch("sys.stderr", new_callable=io.StringIO) as logs,
        ):
            main()
        self.assertEqual(json.loads(output.getvalue()), {"checkpoint": "checkpoint-2"})
        self.assertIn("View run", logs.getvalue())

    def test_empty_set_list_uses_single_external_input_and_flat_report(self):
        argv = [
            "evaluation_runtime", "--kind", "detector", "--checkpoint", "checkpoint-2",
            "--parent-run-id", self.parent.info.run_id, "--output-dir", str(self.root),
            "--model-path", str(self.root / "checkpoint-2"), "--input", "config.json",
            "--sets", "[]", "--variant", "fp32", "--onnx-path", "model.onnx", "--device", "cpu",
        ]

        def infer(command, **kwargs):
            self.assertEqual(command[command.index("--config_path") + 1], "config.json")
            reports = Path(command[command.index("--output_dir") + 1])
            (reports / "detection_metrics.json").write_text('{"map": 0.5}')

        with (
            patch.object(sys, "argv", argv),
            patch("evaluation_runtime.MlflowClient", return_value=self.client),
            patch("evaluation_runtime.subprocess.run", side_effect=infer),
        ):
            main()
        report = self.root / "reports/detection_metrics.json"
        self.assertEqual(json.loads(report.read_text()), {"map": 0.5})

    def test_publish_and_repeat_keep_one_child_and_completed_parent(self):
        state = execute(self.args, self.client)
        with patch("evaluation_runtime.subprocess.run") as run:
            repeated = execute(self.args, self.client)
        run.assert_not_called()
        self.assertEqual(state["run_id"], repeated["run_id"])
        children = self.client.search_runs(
            [self.parent.info.experiment_id],
            filter_string=f"tags.`mlflow.parentRunId` = '{self.parent.info.run_id}'",
        )
        self.assertEqual([child.info.run_id for child in children], [state["run_id"]])
        child = self.client.get_run(state["run_id"])
        self.assertEqual(child.info.status, "FINISHED")
        self.assertEqual(child.data.tags["mlflow.parentRunId"], self.parent.info.run_id)
        self.assertEqual(
            self.client.get_run(self.parent.info.run_id).info.status, "FINISHED"
        )
        self.assertEqual(
            [
                item.path
                for item in self.client.list_artifacts(state["run_id"], "evaluation")
            ],
            ["evaluation/metrics.json"],
        )

    def test_cli_keeps_evaluator_logs_out_of_argo_json_result(self):
        # Argo reads stdout as the result; evaluator logs must stay on stderr.
        command = self.args.command.copy()
        command[-1] += '; print("evaluator progress")'
        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "evaluation_runtime",
                "--parent-run-id",
                self.parent.info.run_id,
                "--checkpoint",
                self.args.checkpoint,
                "--output-dir",
                str(self.args.output_dir),
                "--",
                *command,
            ],
            env=dict(os.environ, MLFLOW_TRACKING_URI=(self.root / "mlruns").as_uri()),
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        result = json.loads(process.stdout)
        self.assertEqual(result["checkpoint"], self.args.checkpoint)
        self.assertEqual(
            self.client.get_run(result["mlflow_run_id"]).info.status, "FINISHED"
        )
        self.assertIn("evaluator progress", process.stderr)

    def test_upload_failure_retries_publication_without_inference(self):
        with patch.object(self.client, "log_artifacts", side_effect=OSError("offline")):
            with self.assertRaisesRegex(OSError, "offline"):
                execute(self.args, self.client)
        with patch("evaluation_runtime.subprocess.run") as run:
            state = execute(self.args, self.client)
        run.assert_not_called()
        self.assertTrue(state["published"])
        self.assertEqual(self.client.get_run(state["run_id"]).info.status, "FINISHED")

    def test_failed_inference_is_not_marked_complete(self):
        with patch(
            "evaluation_runtime.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "evaluator"),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                execute(self.args, self.client)
        failed_state = json.loads(
            (self.args.output_dir / "evaluation.json").read_text()
        )
        self.assertFalse(failed_state["computed"])
        self.assertEqual(
            self.client.get_run(failed_state["run_id"]).info.status, "FAILED"
        )
        state = execute(self.args, self.client)
        self.assertTrue(state["computed"])
        self.assertTrue((self.args.output_dir / "failed-reports-1").exists())

    def test_failure_status_error_preserves_evaluator_error(self):
        error = subprocess.CalledProcessError(1, "evaluator")
        with (
            patch("evaluation_runtime.subprocess.run", side_effect=error),
            patch.object(
                self.client, "set_terminated", side_effect=OSError("MLflow unavailable")
            ),
        ):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                execute(self.args, self.client)
        self.assertIs(raised.exception, error)

    def test_changed_invocation_cannot_reuse_saved_reports(self):
        execute(self.args, self.client)
        self.args.command.append("different")
        with self.assertRaisesRegex(ValueError, "different invocation"):
            execute(self.args, self.client)

    def test_deleted_report_cannot_be_published_as_success(self):
        with patch.object(self.client, "log_artifacts", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                execute(self.args, self.client)
        (self.args.output_dir / "reports" / "metrics.json").unlink()
        with self.assertRaisesRegex(ValueError, "reports.*changed|reports.*missing"):
            execute(self.args, self.client)

    def test_empty_directory_is_not_a_completed_report(self):
        directory = self.args.output_dir / "reports" / "checkpoint-9"
        self.args.command = [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(directory)!r}).mkdir()",
        ]
        with self.assertRaisesRegex(ValueError, "without producing reports"):
            execute(self.args, self.client)

    def test_changed_report_cannot_be_published_as_original_result(self):
        with patch.object(self.client, "log_artifacts", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                execute(self.args, self.client)
        (self.args.output_dir / "reports" / "metrics.json").write_text(
            '{"changed": true}'
        )
        with self.assertRaisesRegex(ValueError, "reports changed"):
            execute(self.args, self.client)

    def test_retry_recovers_child_created_before_receipt_write(self):
        with patch("evaluation_runtime.save_state", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                execute(self.args, self.client)
        state = execute(self.args, self.client)
        children = self.client.search_runs(
            [self.parent.info.experiment_id],
            filter_string=f"tags.`mlflow.parentRunId` = '{self.parent.info.run_id}'",
        )
        self.assertEqual([run.info.run_id for run in children], [state["run_id"]])


if __name__ == "__main__":
    unittest.main()
