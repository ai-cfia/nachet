"""Load the provider fixtures shared with the dataset release workflow tests."""

import os
from uuid import uuid4

import pytest

pytest_plugins = ["mlops.datasets.tests.dataset_blob_fixtures"]


@pytest.fixture
def fiftyone(monkeypatch):
    uri = os.environ.get("DATASET_TEST_MONGO_URI")
    if not uri:
        pytest.skip("DATASET_TEST_MONGO_URI is required for FiftyOne integration tests")
    monkeypatch.setenv("FIFTYONE_DATABASE_URI", uri)
    monkeypatch.setenv("FIFTYONE_DATABASE_NAME", "fiftyone_dataset_test")
    monkeypatch.setenv("FIFTYONE_DO_NOT_TRACK", "true")
    fo = pytest.importorskip("fiftyone")
    # Curation modules import FiftyOne during test collection.
    monkeypatch.setattr(fo.config, "database_uri", uri)
    monkeypatch.setattr(fo.config, "database_name", "fiftyone_dataset_test")
    monkeypatch.setattr(fo.config, "do_not_track", True)
    assert fo.__version__ == "1.22.1"
    return fo


@pytest.fixture
def review_name(fiftyone):
    name = "dataset-test-" + uuid4().hex
    yield name
    if fiftyone.dataset_exists(name):
        fiftyone.delete_dataset(name)
