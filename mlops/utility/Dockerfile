FROM python:3.12-slim-bookworm@sha256:782412e85d0f0984994c290652577d4018aff08145c85b262bb63dc0c7522254

COPY --from=ghcr.io/astral-sh/uv:0.11.24@sha256:99ea34acedc870ba4ad11a1f540a1c04267c9f30aadc465a94406f52dfda2c36 /uv /usr/local/bin/uv

WORKDIR /opt/mlops/utility

# OpenCV's native libraries depend on libxcb even with the headless wheel.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends libxcb1 \
    && rm -rf /var/lib/apt/lists/*

# Keep the locked sibling packages at their expected relative paths.
COPY blob /opt/mlops/blob
COPY datasets/pyproject.toml /opt/mlops/datasets/
COPY datasets/dataset_release /opt/mlops/datasets/dataset_release
COPY datasets/utility /opt/mlops/datasets/utility
COPY utility/pyproject.toml utility/uv.lock ./
COPY utility/nachet_utility ./nachet_utility
RUN uv sync --locked --no-editable --extra publication --no-dev --no-cache

ENV PATH="/opt/mlops/utility/.venv/bin:$PATH" \
    HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER 10001:10001

# Check the commands and native dataset imports as the workflow user.
RUN --network=none python -c "from importlib.util import find_spec; import cv2; import dataset_release.reader; assert not any(find_spec(name) for name in ('torch', 'transformers', 'onnxruntime', 'nvidia'))" \
    && python -I -m nachet_utility.training_release --help \
    && python -I -m nachet_utility.mlflow_run --help \
    && python -I -m nachet_utility.checkpoints --help \
    && python -I -m nachet_utility.model_release --help

ENTRYPOINT ["python"]
