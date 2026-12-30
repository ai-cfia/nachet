"""Verify that the S3 endpoint rejects bodies that do not match the signed hash."""

from __future__ import annotations

import argparse
import json
import os
import sys
from hashlib import sha256
from io import BytesIO
from typing import Any
from uuid import uuid4

from botocore.exceptions import ClientError
from loguru import logger

from .errors import ConfigurationError
from .providers.s3 import create_s3_client
from .storage import s3_configuration
from .training_release import default_container

MISMATCH_ERROR_CODE = "XAmzContentSHA256Mismatch"


class S3PayloadHashPreflightError(RuntimeError):
    """The S3 endpoint did not enforce the signed payload SHA-256."""


def _tamper_request_body(request, **kwargs: Any) -> None:
    """Replace the body after signing while preserving its signed length and hash."""
    request.body = BytesIO(b"X" * int(request.headers["Content-Length"]))


def verify_payload_hash_support(bucket: str, client: Any | None = None) -> dict:
    """Exercise a matching PUT and a body/hash mismatch against an S3 endpoint."""
    if os.environ.get("DATASET_BLOB_PROVIDER", "s3").strip().lower() != "s3":
        raise ConfigurationError("S3 payload hash preflight requires S3 storage")
    if not bucket.strip():
        raise ConfigurationError("Set --container or DATASET_CONTAINER")

    run_id = uuid4().hex
    bodies = (
        f"nachet-payload-sha256-check-{run_id}-ok".encode(),
        f"nachet-payload-sha256-check-{run_id}-bad".encode(),
    )
    prefix = f"smoke/payload-sha256/{run_id}"
    keys = tuple(f"{prefix}/{sha256(body).hexdigest()}.bin" for body in bodies)
    owned_client = client is None
    if owned_client:
        client = create_s3_client(s3_configuration())

    created: list[str] = []
    registered = False
    failure: BaseException | None = None
    try:
        client.put_object(Bucket=bucket, Key=keys[0], Body=bodies[0])
        created.append(keys[0])
        client.meta.events.register("before-send.s3.PutObject", _tamper_request_body)
        registered = True
        try:
            client.put_object(Bucket=bucket, Key=keys[1], Body=bodies[1])
            created.append(keys[1])
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code != MISMATCH_ERROR_CODE:
                raise S3PayloadHashPreflightError(
                    f"Tampered upload failed with unexpected S3 error: {code or 'unknown'}"
                ) from error
        else:
            raise S3PayloadHashPreflightError(
                "S3 accepted a body that does not match x-amz-content-sha256"
            )
        return {
            "status": "supported",
            "container": bucket,
            "mismatch_error": MISMATCH_ERROR_CODE,
        }
    except BaseException as error:
        failure = error
        raise
    finally:
        if registered:
            client.meta.events.unregister(
                "before-send.s3.PutObject", _tamper_request_body
            )
        cleanup_error: ClientError | None = None
        for key in created:
            try:
                client.delete_object(Bucket=bucket, Key=key)
            except ClientError as error:
                cleanup_error = cleanup_error or error
        if owned_client:
            client.close()
        if cleanup_error:
            if failure is not None:
                logger.warning(
                    "S3 payload hash preflight cleanup failed while handling {}: {}",
                    type(failure).__name__,
                    cleanup_error.response.get("Error", {}).get("Code", "unknown"),
                )
            else:
                raise S3PayloadHashPreflightError(
                    "S3 payload hash preflight could not delete its probe object"
                ) from cleanup_error


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the standalone S3 payload-hash preflight arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--container",
        default="",
        help="Existing dataset S3 bucket; defaults to DATASET_CONTAINER",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the preflight without loading the release registry or database."""
    args = parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(os.environ.get("DATASET_ENV_FILE", ".env"))
    logger.remove()
    logger.add(
        lambda message: sys.stderr.write(message),
        level=os.environ.get("LOGURU_LEVEL", "INFO"),
    )
    try:
        result = verify_payload_hash_support(args.container or default_container())
    except (ConfigurationError, S3PayloadHashPreflightError) as error:
        raise SystemExit(f"S3 payload hash preflight failed: {error}") from None
    except Exception as error:
        raise SystemExit(
            f"S3 payload hash preflight failed: {type(error).__name__}"
        ) from error
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
