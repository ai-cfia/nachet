FROM python:3.12-slim-bookworm@sha256:782412e85d0f0984994c290652577d4018aff08145c85b262bb63dc0c7522254 AS base

COPY --from=ghcr.io/astral-sh/uv:0.11.24@sha256:99ea34acedc870ba4ad11a1f540a1c04267c9f30aadc465a94406f52dfda2c36 /uv /usr/local/bin/uv

WORKDIR /opt/mlops/datasets
RUN apt-get update \
    && apt-get install --yes --no-install-recommends libxcb1 \
    && rm -rf /var/lib/apt/lists/*

# The build context is mlops so the locked sibling package stays beside datasets.
COPY blob /opt/mlops/blob
COPY datasets/pyproject.toml datasets/uv.lock ./
COPY datasets/dataset_release ./dataset_release
COPY datasets/dataset_curation ./dataset_curation
COPY datasets/utility ./utility
ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

FROM base AS checks
RUN uv sync --locked --no-cache
COPY workflows/scripts/dataset_release_smoke.py /opt/workflows/scripts/dataset_release_smoke.py
# Test sources and fixtures are mounted only for the test run.
RUN --mount=type=bind,source=datasets/tests,target=/opt/mlops/datasets/tests \
    --mount=type=bind,source=datasets/migrations,target=/opt/mlops/datasets/migrations \
    --mount=type=bind,source=datasets/alembic.ini,target=/opt/mlops/datasets/alembic.ini \
    --mount=type=bind,source=workflows/tests,target=/opt/workflows/tests \
    --mount=type=bind,source=workflows/dataset-utilities-workflow-template.yaml,target=/opt/workflows/dataset-utilities-workflow-template.yaml \
    --mount=type=bind,source=workflows/dataset-utilities-workflow-template.yaml,target=/opt/mlops/workflows/dataset-utilities-workflow-template.yaml \
    --network=none \
    uv run --no-sync python -I -m pytest -c pyproject.toml \
      tests /opt/workflows/tests/test_dataset_release_smoke.py \
      /opt/workflows/tests/test_dataset_utilities_workflow.py -q

# Exercise curation integrations in a separate dependency environment.
FROM base AS curation-checks
RUN uv sync --locked --group curation --no-cache
RUN --mount=type=bind,source=datasets/tests,target=/opt/mlops/datasets/tests \
    --mount=type=bind,source=workflows/dataset-utilities-workflow-template.yaml,target=/opt/mlops/workflows/dataset-utilities-workflow-template.yaml \
    --network=none \
    uv run --no-sync python -I -m pytest -c pyproject.toml \
      tests/test_dataset_utilities.py tests/test_merge_label_sets.py \
      tests/test_fiftyone_curation.py tests/test_assign_splits_integration.py -q

# Keep FiftyOne in the curation image only; the publisher runtime stays lean.
FROM base AS curation-runtime
RUN uv sync --locked --no-dev --group curation --no-cache
ENV PATH="/opt/mlops/datasets/.venv/bin:$PATH" \
    FIFTYONE_DO_NOT_TRACK=true
COPY --from=curation-checks /opt/mlops/datasets/dataset_curation ./dataset_curation
USER 10001:10001
ENTRYPOINT ["python"]

# Start from base so the runtime excludes the checks stage's test dependencies.
FROM base AS runtime
RUN uv sync --locked --no-dev --no-cache
ENV PATH="/opt/mlops/datasets/.venv/bin:$PATH"
# The smoke workflow upgrades its temporary PostgreSQL schema at runtime.
COPY datasets/alembic.ini ./
COPY datasets/migrations ./migrations
# Require successful checks while copying the runtime smoke helper.
COPY --from=checks /opt/workflows/scripts/dataset_release_smoke.py /opt/workflows/scripts/dataset_release_smoke.py
USER 10001:10001
ENTRYPOINT ["python", "-m", "dataset_release"]
