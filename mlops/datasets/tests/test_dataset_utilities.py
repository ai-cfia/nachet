import logging
import sys
from collections import Counter
from types import SimpleNamespace

import pytest
from dataset_curation import assign_splits, dataset_utilities
from dataset_curation.assign_splits import (
    DEFAULT_PERCENTAGES,
    allocate_counts,
    parse_percentages,
)
from dataset_curation.dataset_utilities import validate_parameters


def validate(**overrides):
    parameters = {
        "dataset": "review",
        "merge_enabled": False,
        "split_enabled": False,
        "source_label_sets": "[]",
        "combined_label_set": "",
        "split_label_set": "",
        "percentages": DEFAULT_PERCENTAGES,
        "seed": "stable-seed",
    }
    parameters.update(overrides)
    validate_parameters(**parameters)


@pytest.mark.parametrize(
    ("percentages", "expected"),
    [
        ("70,15,15", (70, 15, 15)),
        ("0,100,0", (0, 100, 0)),
        ("70.0,15.00,15.000", (70, 15, 15)),
    ],
)
def test_parse_percentages_accepts_valid_train_test_validation_values(
    percentages, expected
):
    parsed = parse_percentages(percentages)
    assert tuple(int(value) for value in parsed) == expected


@pytest.mark.parametrize(
    "percentages",
    [
        "70,15",
        "70,15,14",
        "-1,101,0",
        "NaN,0,100",
        "Infinity,0,0",
        "a,0,100",
    ],
)
def test_parse_percentages_rejects_invalid_values(percentages):
    with pytest.raises(ValueError):
        parse_percentages(percentages)


def test_largest_remainder_rounding_uses_train_test_validation_tie_order():
    percentages = parse_percentages("70,15,15")
    assert allocate_counts(1, percentages) == (1, 0, 0)
    assert allocate_counts(2, percentages) == (2, 0, 0)
    assert allocate_counts(10, percentages) == (7, 2, 1)


def test_workflow_requires_at_least_one_operation():
    with pytest.raises(ValueError, match="Enable merge, split, or both"):
        validate()


def test_merge_only_requires_merge_inputs_but_ignores_split_inputs():
    validate(
        merge_enabled=True,
        source_label_sets='["boxes_first","boxes_second"]',
        combined_label_set="boxes_combined",
        percentages="invalid",
        seed="",
    )


def test_split_only_requires_one_target_and_valid_split_inputs():
    with pytest.raises(ValueError, match="split-label-set"):
        validate(split_enabled=True)
    validate(split_enabled=True, split_label_set="boxes_review")


def test_combined_run_targets_the_merge_destination():
    validate(
        merge_enabled=True,
        split_enabled=True,
        source_label_sets='["boxes_first"]',
        combined_label_set="boxes_combined",
        split_label_set="",
    )


@pytest.mark.parametrize(
    "parameters",
    [
        {"merge_enabled": True, "source_label_sets": "[]", "combined_label_set": "x"},
        {
            "merge_enabled": True,
            "source_label_sets": '["boxes"]',
            "combined_label_set": "boxes",
        },
        {
            "split_enabled": True,
            "split_label_set": "boxes",
            "percentages": "80,10,10",
            "seed": "  ",
        },
    ],
)
def test_workflow_rejects_invalid_operation_inputs(parameters):
    with pytest.raises(ValueError):
        validate(**parameters)


def test_validation_command_logs_selected_operations(monkeypatch, caplog):
    monkeypatch.setenv("FIFTYONE_DATABASE_URI", "mongodb://example.test")
    with caplog.at_level(logging.INFO, logger=dataset_utilities.__name__):
        dataset_utilities.main(
            [
                "--dataset=review",
                "--merge-enabled=true",
                "--split-enabled=true",
                '--source-label-sets=["boxes_a"]',
                "--combined-label-set=boxes_combined",
            ]
        )
    assert any(
        "Validated dataset utilities parameters for dataset 'review': "
        "merge=true, split=true, split target='boxes_combined', "
        "percentages=70,15,15, seed='nachet-dataset-split-v1'" in record.getMessage()
        for record in caplog.records
    )


def test_split_updates_only_samples_with_verified_target_detections(
    monkeypatch, caplog
):
    class StringField:
        pass

    class Detections:
        pass

    class Sample:
        def __init__(self, sample_id, species, split, target_tags, other_tags=()):
            self.id = sample_id
            self.values = {
                "source_species": species,
                "split": split,
                "boxes_review": SimpleNamespace(
                    detections=[SimpleNamespace(tags=list(target_tags))]
                    if target_tags is not None
                    else []
                ),
                "boxes_other": SimpleNamespace(
                    detections=[SimpleNamespace(tags=list(other_tags))]
                ),
            }

        def get_field(self, name):
            return self.values[name]

    class Dataset:
        media_type = "image"

        def __init__(self):
            self.samples = [
                Sample(f"eligible-{index}", "Avena", "old", ["verified"])
                for index in range(4)
            ]
            self.samples.extend(
                [
                    Sample(
                        "other-label-only",
                        "Avena",
                        "preserve-other-field",
                        ["not-verified"],
                        ["verified"],
                    ),
                    Sample("missing-species", None, "preserve-unknown", ["verified"]),
                    Sample("no-target-labels", "Avena", "preserve-empty", None),
                ]
            )
            self.writes = []

        def get_field_schema(self, embedded_doc_type=None):
            if embedded_doc_type is not None:
                return {"boxes_review": object(), "boxes_other": object()}
            return {
                "source_species": StringField(),
                "split": StringField(),
            }

        def select_fields(self, fields):
            assert fields == ["source_species", "split", "boxes_review"]
            return self

        def iter_samples(self):
            return iter(self.samples)

        def set_values(self, field, values, key_field):
            assert field == "split"
            assert key_field == "id"
            self.writes.append(values)
            by_id = {sample.id: sample for sample in self.samples}
            for sample_id, value in values.items():
                by_id[sample_id].values[field] = value

    dataset = Dataset()
    fake_fiftyone = SimpleNamespace(
        StringField=StringField,
        Detections=Detections,
        load_dataset=lambda name: dataset,
    )
    monkeypatch.setitem(sys.modules, "fiftyone", fake_fiftyone)

    with caplog.at_level(logging.INFO, logger=assign_splits.__name__):
        counts = assign_splits.assign_species_splits(
            "review",
            "boxes_review",
            parse_percentages("50,25,25"),
            "fixed-seed",
        )
    assert counts == {"train": 2, "test": 1, "validation": 1}
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == assign_splits.__name__
    ]
    assert messages[0] == (
        "Starting per-species split assignment on dataset 'review': "
        "label field 'boxes_review', percentages=50,25,25, seed='fixed-seed'"
    )
    assert any(
        "scan complete on dataset 'review': scanned 7 samples, 4 eligible" in message
        for message in messages
    )
    assert any(
        "Assigned 4 verified samples in label field 'boxes_review'" in message
        for message in messages
    )
    by_id = {sample.id: sample for sample in dataset.samples}
    assert Counter(sample.values["split"] for sample in dataset.samples[:4]) == {
        "train": 2,
        "test": 1,
        "validation": 1,
    }
    assert by_id["other-label-only"].values["split"] == "preserve-other-field"
    assert by_id["missing-species"].values["split"] == "preserve-unknown"
    assert by_id["no-target-labels"].values["split"] == "preserve-empty"
