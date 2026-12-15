"""Download S3 base models for the training launchers."""

import os
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from blob.s3.utils.prefix_download import download_prefix
from blob.validation import validate_container_name
from dataset_release.providers.s3 import create_s3_client
from dataset_release.storage import s3_configuration


def _s3_location(source: str) -> tuple[str, str]:
    uri = urlsplit(source)
    prefix = uri.path.strip("/")
    if uri.scheme != "s3" or not uri.netloc or not prefix or uri.query or uri.fragment:
        raise ValueError("model-source must be an s3://bucket/prefix URI")
    return validate_container_name(uri.netloc), prefix + "/"


@contextmanager
def _model_client():
    config = s3_configuration()
    # The training pod also has AWS credentials for MLflow artifacts.
    if "s3_access_key" not in config:
        raise ValueError("model-source requires S3_ACCESS_KEY and S3_SECRET_KEY")
    with closing(create_s3_client(config)) as client:
        yield client


@contextmanager
def base_model_directory(source: str) -> Iterator[Path]:
    """Download an S3 model into a temporary directory for training."""
    bucket, prefix = _s3_location(source)
    print(f"Downloading base model from s3://{bucket}/{prefix}", flush=True)
    with TemporaryDirectory(
        prefix="nachet-base-model-", dir=os.environ.get("NACHET_MODEL_TEMP_DIR")
    ) as temporary:
        directory = Path(temporary)
        with _model_client() as client:
            download_prefix(client, bucket, prefix, directory)
        if not (directory / "config.json").is_file():
            raise FileNotFoundError(
                f"No model config.json found under s3://{bucket}/{prefix}"
            )
        yield directory


@contextmanager
def training_model_directory(
    source: str, checkpoint: Path | None, *, dry_run: bool
) -> Iterator[Path]:
    """Use a self-contained checkpoint or fall back to the S3 base model."""
    if checkpoint is not None and dry_run:
        from nachet_utility.checkpoints import checkpoint_is_complete

        # A dry run can plan an archived checkpoint without restoring it.
        if not checkpoint_is_complete(checkpoint):
            yield checkpoint
            return
    if checkpoint is not None and all(
        (checkpoint / name).is_file()
        for name in ("config.json", "preprocessor_config.json")
    ):
        yield checkpoint
        return
    if not source:
        raise ValueError(
            "--model-source is required without a self-contained checkpoint"
        )
    with base_model_directory(source) as model_path:
        yield model_path
