"""Copy S3 objects under a prefix into a caller-owned staging directory."""

from collections.abc import Collection
from contextlib import closing
from pathlib import Path
from shutil import copyfileobj

from ...validation import CONTROL_CHARS, validate_container_name


def download_prefix(
    client,
    bucket: str,
    prefix: str,
    directory: Path,
    *,
    reserved_names: Collection[str] = (),
) -> bool:
    """Download files into a fresh directory and report whether any were copied."""
    bucket = validate_container_name(bucket)
    pages = client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=prefix
    )
    downloaded = False
    for page in pages:
        for item in page.get("Contents", []):
            key = item["Key"]
            if key.endswith("/"):
                continue
            name = key.removeprefix(prefix)
            parts = name.split("/")
            if (
                not key.startswith(prefix)
                or CONTROL_CHARS.intersection(name)
                or "\\" in name
                or parts[0] in reserved_names
                or any(part in {"", ".", ".."} for part in parts)
            ):
                raise ValueError(f"Invalid S3 model key: {key!r}")
            target = directory.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            response = client.get_object(Bucket=bucket, Key=key)
            with closing(response["Body"]) as body, target.open("wb") as output:
                copyfileobj(body, output)
            downloaded = True
    return downloaded
