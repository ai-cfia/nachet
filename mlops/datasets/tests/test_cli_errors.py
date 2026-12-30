"""Actionable configuration errors without exposing supplied credentials."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from loguru import logger

from dataset_release import cli
from dataset_release.errors import ConfigurationError
from dataset_release.settings import Settings
from dataset_release.storage import BlobStorageAdapter


@pytest.mark.parametrize("level", [None, "DEBUG"])
def test_cli_progress_uses_stderr_and_preserves_json_stdout(monkeypatch, capsys, level):
    if level is None:
        monkeypatch.delenv("LOGURU_LEVEL", raising=False)
    else:
        monkeypatch.setenv("LOGURU_LEVEL", level)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args: None)

    async def command(args):
        logger.info("release-progress-visible")
        logger.debug("per-object-debug-hidden")
        return {"dataset_name": args.name, "dataset_version": args.version}

    monkeypatch.setattr(cli, "run_dataset_release_command", command)

    assert cli.main(["--container", "datasets", "publish", "seeds", "v1"]) == 0

    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "dataset_name": "seeds",
        "dataset_version": "v1",
    }
    assert "release-progress-visible" in captured.err
    assert ("per-object-debug-hidden" in captured.err) == (level == "DEBUG")


def test_cli_reports_missing_database_setting(monkeypatch):
    monkeypatch.delenv("DATASET_DATABASE_URL", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args: None)
    with pytest.raises(SystemExit) as error:
        cli.main(["--container", "datasets", "inspect", "seeds", "v1"])
    assert (
        str(error.value) == "Dataset release failed: DATASET_DATABASE_URL is required"
    )


@pytest.mark.parametrize(
    ("setting", "value", "message"),
    [
        (
            "DATASET_DATABASE_URL",
            "secret-not-a-url",
            "DATASET_DATABASE_URL must be a valid SQLAlchemy database URL",
        ),
        (
            "DATASET_DATABASE_URL",
            "mysql://user:secret@localhost/db",
            "DATASET_DATABASE_URL must use postgresql+psycopg or sqlite+aiosqlite",
        ),
        (
            "DATASET_REGISTRY_SCHEMA",
            "secret;schema",
            "DATASET_REGISTRY_SCHEMA must be a lowercase PostgreSQL schema name",
        ),
        (
            "DATASET_BLOB_PROVIDER",
            "secret-provider",
            "DATASET_BLOB_PROVIDER must be s3 or azure",
        ),
        ("S3_VERIFY", "secret-value", "S3_VERIFY must be true or false"),
    ],
)
def test_cli_reports_safe_configuration_messages(monkeypatch, setting, value, message):
    monkeypatch.setenv("DATASET_DATABASE_URL", "postgresql+psycopg://user@localhost/db")
    monkeypatch.setenv("DATASET_REGISTRY_SCHEMA", "nachet_datasets")
    monkeypatch.setenv("DATASET_BLOB_PROVIDER", "s3")
    monkeypatch.delenv("S3_ACCESS_KEY", raising=False)
    monkeypatch.delenv("S3_SECRET_KEY", raising=False)
    monkeypatch.setenv(setting, value)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args: None)

    async def validate_configuration(args):
        Settings.from_environment()
        BlobStorageAdapter.from_environment()

    monkeypatch.setattr(cli, "run_dataset_release_command", validate_configuration)
    with pytest.raises(SystemExit) as error:
        cli.main(["--container", "datasets", "inspect", "seeds", "v1"])
    assert str(error.value) == f"Dataset release failed: {message}"
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "error", [ValueError("password=secret"), RuntimeError("token=secret")]
)
def test_cli_keeps_unexpected_errors_redacted(monkeypatch, error):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args: None)
    monkeypatch.setattr(
        cli, "run_dataset_release_command", AsyncMock(side_effect=error)
    )
    with pytest.raises(SystemExit) as result:
        cli.main(["--container", "datasets", "inspect", "seeds", "v1"])
    assert str(result.value) == f"Dataset release failed: {type(error).__name__}"
    assert "secret" not in str(result.value)


def test_prepare_cli_reports_actionable_fiftyone_error_without_uri(monkeypatch):
    uri = "mongodb://operator:secret@mongo.example.test/fiftyone"  # trufflehog:ignore
    monkeypatch.setenv("FIFTYONE_DATABASE_URI", uri)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args: None)
    monkeypatch.setattr(
        "dataset_release.cli.Settings.from_environment",
        Mock(
            return_value=Mock(
                database_url="sqlite+aiosqlite:///:memory:", registry_schema=None
            )
        ),
    )
    monkeypatch.setattr(
        "dataset_release.cli.DatasetController.prepare_fiftyone_release",
        AsyncMock(side_effect=ValueError(f"Connection failed for {uri}")),
    )

    with pytest.raises(SystemExit) as error:
        cli.main(
            [
                "--container",
                "datasets",
                "prepare",
                "reviewed-seeds",
                "v1",
                "--fiftyone-dataset-name",
                "review-dataset",
                "--label-field",
                "boxes_verified",
                "--author",
                "reviewer",
                "--conversion-revision",
                "png-v1",
                "--generate-crops",
                "false",
            ]
        )

    assert "Connection failed" in str(error.value)
    assert "secret" not in str(error.value)
    assert "[redacted]" in str(error.value)


def test_configuration_error_remains_a_value_error():
    assert isinstance(ConfigurationError("Safe configuration message"), ValueError)
