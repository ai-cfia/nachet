"""Report the full published release on the parent MLflow training run."""

import argparse
import csv
import json
import os
import statistics
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from matplotlib.figure import Figure
from mlflow import MlflowClient

from .training_release import ReleaseInput, add_release_arguments, release_reader

SPLITS = ("train", "test", "validation")


def count_stats(counts, categories):
    values = [counts[label] for label in categories]
    mean = statistics.mean(values)
    std = statistics.stdev(values) if len(values) > 1 else None
    return {
        "min": min(values),
        "max": max(values),
        "mean": mean,
        "std": std,
        "cv_percent": round(100 * std / mean, 2) if mean and std is not None else None,
    }


def count_outliers(counts, categories):
    q1, q3 = np.quantile([counts[k] for k in categories], [0.25, 0.75])
    margin = 1.5 * (q3 - q1)
    return {
        name: counts[k]
        for k, name in categories.items()
        if counts[k] < q1 - margin or counts[k] > q3 + margin
    }


def write_report(reader, kind, output):
    totals = {}
    combined_seeds = Counter()
    stats = {}
    # The release validator requires one matching crop per annotation when enabled.
    has_crops = reader.manifest.crop_recipe is not None
    if kind == "classifier" and not has_crops:
        raise ValueError("The release has no classifier crops")
    counts = {}
    with (output / "species_distribution.csv").open(
        "w", newline="", encoding="utf-8"
    ) as stream:
        table = csv.writer(stream)
        table.writerow(["species", "split", "photos", "annotations", "crops"])
        for split in SPLITS:
            photos = Counter()
            annotations = Counter()
            photo_count = 0
            for image in reader.detector_index(split):
                photo_count += 1
                labels = image["objects"]["category"]
                # A mixed photo counts once for each species, but only once in the total.
                photos.update(set(labels))
                annotations.update(labels)
            totals[split] = {
                "photos": photo_count,
                "annotations": annotations.total(),
                "crops": annotations.total() if has_crops else None,
            }
            counts[split] = annotations
            combined_seeds.update(annotations)
            stats[split] = count_stats(annotations, reader.categories)
            for label, name in reader.categories.items():
                table.writerow(
                    [
                        name,
                        split,
                        photos[label],
                        annotations[label],
                        annotations[label] if has_crops else None,
                    ]
                )

    stats["combined"] = count_stats(combined_seeds, reader.categories)
    stats["combined"]["outliers"] = count_outliers(combined_seeds, reader.categories)
    summary = {
        "dataset": reader.manifest.name,
        "version": reader.manifest.version,
        "species": len(reader.categories),
        "splits": totals,
        "seeds_per_species": stats,
        "seed_count_unit": (
            "classifier crops" if kind == "classifier" else "detector annotations"
        ),
    }
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )

    plot_distribution(reader, kind, counts, output / "species_distribution.png")

    plot_histogram(
        [combined_seeds[k] for k in reader.categories],
        stats["combined"]["mean"],
        kind,
        output / "seed_histogram.png",
    )


def plot_histogram(values, mean, kind, path):
    figure = Figure(figsize=(8, 4), layout="constrained")
    axis = figure.subplots()
    axis.hist(values, bins=15, color="#00866a", edgecolor="white")
    axis.set(
        title="Seed counts across all splits",
        xlabel=(
            "Classifier crops per species"
            if kind == "classifier"
            else "Detector annotations per species"
        ),
        ylabel="Number of species",
    )
    axis.axvline(mean, color="#9d3616", linestyle="--", label=f"Mean {mean:.1f}")
    axis.legend(frameon=False)
    axis.yaxis.get_major_locator().set_params(integer=True)
    figure.savefig(path, dpi=120)


def plot_distribution(reader, kind, counts, path):
    labels = sorted(reader.categories, key=lambda k: sum(c[k] for c in counts.values()))
    figure = Figure(
        figsize=(12, max(4, len(labels) * 0.24 + 1.5)), layout="constrained"
    )
    axis = figure.subplots()
    left = [0] * len(labels)
    for split, color in zip(SPLITS, ("#28649a", "#e69f00", "#00866a"), strict=True):
        values = [counts[split][k] for k in labels]
        axis.barh(
            range(len(labels)), values, left=left, label=split.title(), color=color
        )
        left = [x + y for x, y in zip(left, values, strict=True)]
    axis.set_yticks(range(len(labels)), [reader.categories[k] for k in labels])
    axis.set_xlabel(
        "Classifier crops" if kind == "classifier" else "Detector annotations"
    )
    axis.set_axisbelow(True)
    axis.grid(axis="x", alpha=0.2)
    axis.spines[["top", "right"]].set_visible(False)
    figure.suptitle(
        f"{reader.manifest.name} {reader.manifest.version} · Distribution by species"
    )
    axis.legend(loc="lower center", bbox_to_anchor=(0.5, 1), ncols=3, frameon=False)
    figure.savefig(path, dpi=120)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_release_arguments(parser)
    parser.add_argument("--kind", required=True, choices=["classifier", "detector"])
    parser.add_argument("--parent-run-id", required=True)
    args = parser.parse_args(argv)
    try:
        release = ReleaseInput.from_args(args)
    except ValueError as error:
        parser.error(str(error))
    if release is None:
        parser.error("A dataset release is required")
    tracking_uri = os.environ.get("MLFLOW_TRACKING_URI", "").strip()
    if not tracking_uri:
        parser.error("Set MLFLOW_TRACKING_URI to log the dataset report")
    client = MlflowClient(tracking_uri=tracking_uri)
    with TemporaryDirectory() as directory:
        with release_reader(release, verify_media=False) as reader:
            write_report(reader, args.kind, Path(directory))
            reference = reader.registration.training_reference()
        # Training runs in parallel and may not have recorded a new parent's release yet.
        params = client.get_run(args.parent_run_id).data.params
        if params.get("dataset_input_mode", "release") != "release" or any(
            key in params and params[key] != value for key, value in reference.items()
        ):
            raise ValueError("Training data release differs from the MLflow run")
        client.log_artifacts(
            args.parent_run_id,
            directory,
            artifact_path=f"dataset/{release.name}/{release.version}/{args.kind}",
        )


if __name__ == "__main__":
    main()
