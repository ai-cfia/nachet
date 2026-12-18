FROM python:3.15-slim-bookworm@sha256:703fe652e2a2e47adbeaad9e7513221004a80f013c7c2e01a5ddccf2854c43cc AS build

# Use the same uv version that generates and validates the project lockfile.
COPY --from=ghcr.io/astral-sh/uv:0.11.24@sha256:99ea34acedc870ba4ad11a1f540a1c04267c9f30aadc465a94406f52dfda2c36 /uv /usr/local/bin/uv

# The build context is mlops so CI shares its .dockerignore with the trainers.
WORKDIR /opt/mlops/utility
COPY utility/pyproject.toml utility/uv.lock ./
COPY utility/*.py ./

# Install a built wheel so the commands never read this source directory.
# The copied environment links to the base image's Python, never a download.
ENV UV_PROJECT_ENVIRONMENT=/opt/nachet-utility \
    UV_PYTHON_DOWNLOADS=never
RUN uv sync --locked --no-dev --no-editable --no-cache

# Start from the base image so the runtime keeps neither uv nor the sources.
FROM python:3.15-slim-bookworm@sha256:703fe652e2a2e47adbeaad9e7513221004a80f013c7c2e01a5ddccf2854c43cc AS runtime

COPY --from=build /opt/nachet-utility /opt/nachet-utility

ENV PATH="/opt/nachet-utility/bin:$PATH" \
    HOME=/tmp \
    MLFLOW_DISABLE_TELEMETRY=true \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /tmp
USER 10001:10001

# Test the runtime without keeping test files in the image.
RUN --mount=type=bind,source=utility/tests,target=/opt/nachet-utility-tests \
    --network=none \
    python -I -m unittest discover -s /opt/nachet-utility-tests -v
