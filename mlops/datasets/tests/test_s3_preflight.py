"""S3 payload-hash preflight behavior."""

from unittest.mock import Mock, call

import pytest
from botocore.exceptions import ClientError

from dataset_release.s3_preflight import (
    MISMATCH_ERROR_CODE,
    S3PayloadHashPreflightError,
    _tamper_request_body,
    verify_payload_hash_support,
)


def client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code}}, "PutObject")


def preflight_client(monkeypatch, *, mismatch_code=MISMATCH_ERROR_CODE):
    monkeypatch.setenv("DATASET_BLOB_PROVIDER", "s3")
    client = Mock()
    client.put_object.side_effect = [None, client_error(mismatch_code)]
    return client


def test_preflight_requires_literal_payload_hash_rejection(monkeypatch):
    client = preflight_client(monkeypatch)

    result = verify_payload_hash_support("datasets", client)

    assert result == {
        "status": "supported",
        "container": "datasets",
        "mismatch_error": MISMATCH_ERROR_CODE,
    }
    uploads = client.put_object.call_args_list
    assert len(uploads) == 2
    assert all(
        item.kwargs["Key"].startswith("smoke/payload-sha256/") for item in uploads
    )
    assert client.meta.events.register.call_args == call(
        "before-send.s3.PutObject", _tamper_request_body
    )
    assert client.meta.events.unregister.call_args == call(
        "before-send.s3.PutObject", _tamper_request_body
    )
    client.delete_object.assert_called_once_with(
        Bucket="datasets", Key=uploads[0].kwargs["Key"]
    )
    client.close.assert_not_called()


def test_preflight_fails_when_mismatch_is_accepted_and_cleans_both(monkeypatch):
    client = preflight_client(monkeypatch)
    client.put_object.side_effect = [None, None]

    with pytest.raises(
        S3PayloadHashPreflightError, match="does not match x-amz-content-sha256"
    ):
        verify_payload_hash_support("datasets", client)

    uploads = client.put_object.call_args_list
    assert client.delete_object.call_args_list == [
        call(Bucket="datasets", Key=uploads[0].kwargs["Key"]),
        call(Bucket="datasets", Key=uploads[1].kwargs["Key"]),
    ]


def test_preflight_fails_on_unexpected_rejection(monkeypatch):
    client = preflight_client(monkeypatch, mismatch_code="AccessDenied")

    with pytest.raises(
        S3PayloadHashPreflightError, match="unexpected S3 error: AccessDenied"
    ):
        verify_payload_hash_support("datasets", client)

    client.delete_object.assert_called_once()
    client.meta.events.unregister.assert_called_once()


def test_preflight_does_not_cleanup_after_initial_upload_denied(monkeypatch):
    monkeypatch.setenv("DATASET_BLOB_PROVIDER", "s3")
    client = Mock()
    client.put_object.side_effect = client_error("AccessDenied")

    with pytest.raises(ClientError, match="AccessDenied"):
        verify_payload_hash_support("datasets", client)

    client.delete_object.assert_not_called()
    client.meta.events.register.assert_not_called()
