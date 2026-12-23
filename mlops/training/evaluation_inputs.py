"""Resolve evaluation inputs using the training release and evaluator data contracts."""

import asyncio
import json
import re
from argparse import ArgumentParser
from collections import Counter
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Literal

from dataset_release.training import validation_data
from dataset_release.training_release import (
    TRAINING_SPLITS,
    ReleaseInput,
    add_release_arguments,
    release_reader,
    split_rows,
)
from pydantic import BaseModel, Field, TypeAdapter, ValidationError


def source_identities(sources):
    for source in sources:
        yield ("source", source.original_path)
        if source.specimen_group:
            yield ("specimen", source.specimen_group)


def release_membership(reader, rows):
    keys = set()
    complete = True
    for row in rows:
        image = reader.images[row["image_id"]]
        for key in (image.file_name, row["image"]):
            name = Path(key).name
            keys.add(("file", name))
            keys.add(("filename", name))
        keys.update(source_identities(image.sources))
        if not image.sources or any(not s.specimen_group for s in image.sources):
            complete = False
    return keys, complete


def _file_keys(path):
    path = Path(path).resolve()
    yield ("source", str(path))
    # Released media use content-addressed filenames. Common names like
    # seed.png alone are not evidence of overlap between two directories.
    if re.fullmatch(r"[a-f0-9]{64}\.png", path.name):
        yield ("filename", path.name)


@dataclass
class DatasetInfo:
    class_counts: Counter[str]
    keys: set
    count: int
    skipped: int = 0
    complete: bool = False


def external_rows(data):
    """Use the evaluator's decoder and recover the filename only on failure."""
    from datasets import Image

    for index in range(len(data)):
        try:
            row = data[index]
        except (OSError, ValueError) as exc:
            path = data.cast_column("image", Image(decode=False))[index]["image"]["path"]
            raise ValueError(f"Cannot read {path}: {exc}") from exc
        yield row


def external_identities(entries):
    # External COCO files may use a different provenance schema.
    from dataset_release.contract import Source

    if not isinstance(entries, list):
        return
    for entry in entries:
        try:
            yield from source_identities([Source.model_validate(entry)])
        except ValidationError:
            continue


def detector_info(config, model_labels):
    from validation_detector import (
        build_label_mapping,
        load_source,
        load_validation_config,
    )

    sources, include, single, _ = load_validation_config(config)
    counts, keys = Counter(), set()
    count = total = 0
    for source in sources:
        data, categories, images = load_source(source, include)
        total += len(images)
        by_id = {image["id"]: image for image in images}
        for row in external_rows(data):
            image = by_id[row["image_id"]]
            keys.update(_file_keys(Path(source.images_dir) / image["file_name"]))
            keys.update(external_identities(image.get("sources")))
            counts.update(categories[i] for i in row["objects"]["category"])
            count += 1
    if not count:
        raise ValueError(f"No usable detector images in {config}")
    if model_labels is not None:
        build_label_mapping(dict(enumerate(counts)), model_labels, single)
    return DatasetInfo(counts, keys, count, total - count)


def classifier_paths(dataset):
    from datasets import Image

    files = dataset.cast_column("image", Image(decode=False))["image"]
    return {key for image in files for key in _file_keys(image["path"])}


class ExternalSet(BaseModel, extra="forbid"):
    name: str
    path: Annotated[str, Field(pattern=r"\S")]


class ReleasedSet(BaseModel, extra="forbid"):
    name: str
    release: ReleaseInput | Literal["training"]


def set_name(name):
    if not isinstance(name, str) or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError(f"Invalid evaluation set name: {name!r}")
    return name


def resolve_source(kind, release, item):
    if isinstance(item, ExternalSet):
        path = Path(item.path).resolve()
        if not (path.is_dir() if kind == "classifier" else path.is_file()):
            raise ValueError(f"{item.name}: invalid {kind} input {path}")
        source = {"path": str(path)}
        if kind == "detector":
            source["working_directory"] = str(Path.cwd())
        return source
    pin = release if item.release == "training" else item.release
    return {"release": asdict(pin), "split": "validation"}


def overlap_note(training, membership, complete):
    shared = training & membership
    notes = []
    if any(key == "file" for key, _ in shared):
        notes.append("Overlap with training or internal evaluation. Scores are not independent.")
    elif any(key in {"source", "filename"} for key, _ in shared):
        notes.append("Matching paths or filenames suggest possible overlap. Check the original images.")
    elif shared:
        notes.append("Shared specimens may inflate evaluation metrics.")
    if not complete:
        notes.append("Overlap could not be fully checked.")
    return " ".join(notes)


async def verify_media(reader, keys):
    """Check selected files against the release manifest without decoding pixels."""
    for key in keys:
        await reader.read_media(key)


def evaluation_info(kind, source, labels, *, reader=None):
    model_labels = {v: i for i, v in enumerate(labels)}
    if "release" in source:
        context = nullcontext(reader) if reader is not None else release_reader(
            ReleaseInput(**source["release"]), verify_media=False
        )
        with context as selected:
            data, categories = validation_data(selected, kind)
            # verify-dataset-release already verified every file of the training release.
            if reader is None:
                asyncio.run(verify_media(selected, data["image"]))
            keys, complete = release_membership(selected, data)
            if kind == "detector":
                from validation_detector import build_label_mapping

                used = Counter(i for row in data for i in row["objects"]["category"])
                if not used:
                    raise ValueError("No annotated boxes in the detector Validation split")
                used_categories = {i: categories[i] for i in sorted(used)}
                build_label_mapping(used_categories, model_labels)
                counts = Counter({categories[i]: n for i, n in used.items()})
                return DatasetInfo(counts, keys, len(data), complete=complete)
            return classifier_info(data, list(categories.values()), labels, keys, complete)
    if kind == "detector":
        return detector_info(source["path"], model_labels)
    from validation_classifier import load_test_data

    data, classes = load_test_data(source["path"])
    return classifier_info(data, classes, labels, classifier_paths(data), False, external=True)


def classifier_info(data, classes, labels, keys, complete, *, external=False):
    from validation_classifier import match_labels

    mapping, indices, match = match_labels(data, classes, labels)
    # Only external folders need a readability check here.
    values = (row["label"] for row in external_rows(data)) if external else data["label"]
    counts = Counter(labels[mapping[label]] for label in values if label in mapping)
    return DatasetInfo(counts, keys, len(indices), match["skipped_samples"], complete)


def preflight(args, release):
    """Check each set against training. Two evaluation sets may share samples."""
    selected = TypeAdapter(list[ExternalSet | ReleasedSet]).validate_python(args.evaluation_sets)
    if release is None and (selected or args.external == "none"):
        raise ValueError("Evaluation preflight requires a pinned training release")
    if args.external != "none":
        selected.insert(0, ExternalSet(name="base", path=args.external))
    sources = {}
    for item in selected:
        name = set_name(item.name)
        if name in sources:
            raise ValueError(f"Duplicate evaluation set name: {name}")
        sources[name] = resolve_source(args.kind, release, item)

    if release is None:
        path = sources["base"]["path"]
        if args.kind == "detector":
            detector_info(path, model_labels=None)
        else:
            from validation_classifier import load_test_data

            data, _ = load_test_data(path)
            if not sum(1 for _ in external_rows(data)):
                raise ValueError(f"No classifier images in {path}")
        print("No training release. Label compatibility and overlap were not checked.")
        return []

    if not sources:
        return []
    results = []
    # verify-dataset-release checks the training splits and media on the dataset image.
    with release_reader(release, verify_media=False) as reader:
        labels = list(reader.categories.values())
        rows = (
            row for split in TRAINING_SPLITS.values()
            for row in split_rows(reader, args.kind, split)
        )
        training, known = release_membership(reader, rows)
        training_pin = asdict(release)
        for name, source in sources.items():
            same_release = source.get("release") == training_pin
            try:
                info = evaluation_info(args.kind, source, labels, reader=reader if same_release else None)
            except Exception as exc:
                raise ValueError(f"Evaluation set {name!r}: {exc}") from exc
            note = overlap_note(training, info.keys, known and info.complete)
            if note:
                source["overlap_note"] = note
                print(f"{name}: {note}")
            results.append({"name": name, "source": source, "sample_count": info.count,
                            "class_counts": info.class_counts, "skipped": info.skipped})
    # The single external input still uses the original evaluator and report format.
    return results if args.evaluation_sets else []


def main() -> None:
    """Check all selected inputs before requesting a GPU."""
    parser = ArgumentParser(description=main.__doc__)
    parser.add_argument("--kind", choices=("classifier", "detector"), required=True)
    add_release_arguments(parser)
    parser.add_argument("--evaluation-sets", type=json.loads, default=[])
    parser.add_argument("--external", default="none")
    parser.add_argument("--sets-output", required=True, type=Path)
    args = parser.parse_args()
    sets = preflight(args, ReleaseInput.from_args(args))
    args.sets_output.write_text(json.dumps(sets))


if __name__ == "__main__":
    main()
