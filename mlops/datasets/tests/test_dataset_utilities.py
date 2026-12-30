import logging
from collections import Counter
from decimal import Decimal
from types import SimpleNamespace

import pytest

from dataset_curation import (
    assign_splits,
    audit_dataset,
    dataset_utilities,
    merge_label_sets,
    repair_bounding_boxes,
)
from dataset_curation.assign_splits import (
    DEFAULT_PERCENTAGES,
    allocate_counts,
    parse_percentages,
)
from dataset_curation.dataset_utilities import validate_parameters
from dataset_release.bounding_box import inspect_bounding_box


def validate(**overrides):
    parameters = {
        "dataset": "review",
        "audit_enabled": False,
        "repair_boxes_enabled": False,
        "audit_label_sets": "[]",
        "audit_split_label_set": "",
        "audit_tag_issues": False,
        "box_issue_tag": "bbox-needs-repair",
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
    with pytest.raises(ValueError, match="Enable audit, repair, merge, or split"):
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


def test_audit_and_tagged_repair_can_run_independently():
    validate(audit_enabled=True)
    validate(repair_boxes_enabled=True)


@pytest.mark.parametrize("operation", ["audit_enabled", "repair_boxes_enabled"])
def test_audit_and_repair_validate_fields_and_issue_tag(operation):
    with pytest.raises(ValueError, match="JSON array"):
        validate(**{operation: True}, audit_label_sets='{"boxes": true}')
    with pytest.raises(ValueError, match="Box issue tag"):
        validate(**{operation: True}, box_issue_tag=" ")


def test_repair_issue_tag_must_differ_from_repaired_tag():
    with pytest.raises(ValueError, match="must differ from the repaired tag"):
        validate(repair_boxes_enabled=True, box_issue_tag="bbox-repaired")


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
                "--audit-enabled=true",
                "--repair-boxes-enabled=false",
                "--audit-label-sets=[]",
                "--merge-enabled=true",
                "--split-enabled=true",
                '--source-label-sets=["boxes_a"]',
                "--combined-label-set=boxes_combined",
            ]
        )
    assert any(
        "Validated dataset utilities parameters for dataset 'review': "
        "merge=true, split=true, audit=true, repair=false, "
        "split target='boxes_combined', "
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
    monkeypatch.setattr(assign_splits, "fo", fake_fiftyone)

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
    assert any(
        "Preexisting splits among 4 eligible samples" in message and "'old'" in message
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


class AuditDetections:
    pass


class AuditView:
    def __init__(self, samples):
        self.samples = samples

    def select_fields(self, fields):
        assert set(fields) <= {
            "boxes_review",
            "source_species",
            "split",
        }
        return self

    def iter_samples(self):
        return iter(self.samples)


class AuditDataset(AuditView):
    media_type = "image"

    def __init__(self):
        samples = [
            SimpleNamespace(
                id="bad-box",
                values={
                    "split": "old-split",
                    "source_species": "Avena",
                    "boxes_review": SimpleNamespace(
                        detections=[
                            SimpleNamespace(
                                id="detection-1",
                                label="Avena",
                                tags=["verified"],
                                bounding_box=[0.1, -0.05, 0.2, 0.3],
                            )
                        ]
                    ),
                },
            ),
            SimpleNamespace(
                id="no-split",
                values={
                    "split": None,
                    "source_species": "Avena",
                    "boxes_review": SimpleNamespace(
                        detections=[
                            SimpleNamespace(
                                id="detection-2",
                                label="Avena",
                                tags=["verified"],
                                bounding_box=[0.1, 0.1, 0.2, 0.2],
                            )
                        ]
                    ),
                },
            ),
        ]
        super().__init__(samples)
        for sample in self.samples:
            sample.get_field = sample.values.get
        self.writes = []

    def get_field_schema(self, embedded_doc_type=None):
        if embedded_doc_type is not None:
            return {"boxes_review": AuditDetections()}
        return {
            "source_species": object(),
            "split": object(),
        }

    def match_labels(self, *, tags, fields):
        return AuditView(
            [
                sample
                for sample in self.samples
                if any(
                    set(tags).intersection(detection.tags or ())
                    for field in fields
                    if (labels := sample.get_field(field)) is not None
                    for detection in labels.detections
                )
            ]
        )

    def set_values(self, field, updates, key_field):
        assert key_field == "id"
        self.writes.append((field, updates))


def audit_fake(monkeypatch):
    dataset = AuditDataset()
    fake_fiftyone = SimpleNamespace(
        Detections=AuditDetections,
        load_dataset=lambda name: dataset,
    )
    monkeypatch.setattr(audit_dataset, "fo", fake_fiftyone)
    monkeypatch.setattr(repair_bounding_boxes, "fo", fake_fiftyone)
    return dataset


def test_dataset_audit_reports_boxes_and_preexisting_splits(monkeypatch):
    dataset = audit_fake(monkeypatch)

    report = audit_dataset.audit_dataset(
        "review",
        ["boxes_review"],
        split_label_field="boxes_review",
    )

    assert report["invalid_boxes"] == 1
    assert report["repairable_boxes"] == 1
    assert report["unrepairable_boxes"] == 0
    assert report["split_counts"] == {"'old-split'": 1, "<missing>": 1}
    assert report["invalid_split_counts"] == {"'old-split'": 1}
    assert report["eligible_split_samples"] == 2
    assert report["eligible_split_counts"] == {"'old-split'": 1, "<missing>": 1}
    assert report["examples"][0]["sample_id"] == "bad-box"
    assert dataset.writes == []


def test_gated_repair_corrects_boxes_and_removes_audit_tag(monkeypatch):
    dataset = audit_fake(monkeypatch)
    audit_dataset.audit_dataset("review", ["boxes_review"], tag_issues=True)
    dataset.writes.clear()

    result = repair_bounding_boxes.repair_bounding_boxes("review", ["boxes_review"])

    detection = dataset.samples[0].values["boxes_review"].detections[0]
    assert result == {"repaired_boxes": 1}
    assert detection.bounding_box == pytest.approx([0.1, 0.0, 0.2, 0.25])
    assert detection.tags == ["verified", "bbox-repaired"]
    assert len(dataset.writes) == 1


def test_repaired_boundary_box_passes_validation_after_float_storage(monkeypatch):
    dataset = audit_fake(monkeypatch)
    detection = dataset.samples[0].values["boxes_review"].detections[0]
    detection.bounding_box = [
        0.09662954012552898,
        0.04173690654613354,
        0.35108997027079264,
        1.1,
    ]
    audit_dataset.audit_dataset("review", ["boxes_review"], tag_issues=True)

    result = repair_bounding_boxes.repair_bounding_boxes("review", ["boxes_review"])

    assert result == {"repaired_boxes": 1}
    assert detection.tags == ["verified", "bbox-repaired"]
    assert inspect_bounding_box(
        detection.bounding_box, width_limit=1, height_limit=1
    ).is_valid
    report = audit_dataset.audit_dataset("review", ["boxes_review"])
    assert report["invalid_boxes"] == 0


def test_repair_only_inspects_custom_tagged_detections_once(monkeypatch):
    dataset = audit_fake(monkeypatch)
    labels = dataset.samples[0].values["boxes_review"]
    target = labels.detections[0]
    target.tags.append("custom-issue")
    untagged = SimpleNamespace(
        id="untagged",
        tags=["verified"],
        bounding_box=[2, 0.1, 0.2, 0.2],
    )
    labels.detections.append(untagged)
    inspected = []
    inspect = repair_bounding_boxes.inspect_bounding_box

    def track_inspection(bbox, **kwargs):
        inspected.append(list(bbox))
        return inspect(bbox, **kwargs)

    monkeypatch.setattr(repair_bounding_boxes, "inspect_bounding_box", track_inspection)
    monkeypatch.setattr(
        audit_dataset, "audit_dataset", lambda *a, **k: pytest.fail("Audit reran")
    )

    result = repair_bounding_boxes.repair_bounding_boxes(
        "review", ["boxes_review"], issue_tag="custom-issue"
    )

    assert result == {"repaired_boxes": 1}
    assert inspected == [[0.1, -0.05, 0.2, 0.3]]
    assert target.tags == ["verified", "bbox-repaired"]
    assert untagged.bounding_box == [2, 0.1, 0.2, 0.2]
    assert untagged.tags == ["verified"]
    assert dataset.writes[0][1]["bad-box"].detections == [target, untagged]


def test_repair_without_issue_tags_is_a_logged_noop(monkeypatch, caplog):
    dataset = audit_fake(monkeypatch)
    monkeypatch.setattr(
        repair_bounding_boxes,
        "inspect_bounding_box",
        lambda *a, **k: pytest.fail("Untagged box inspected"),
    )
    with caplog.at_level(logging.INFO, logger=repair_bounding_boxes.__name__):
        result = repair_bounding_boxes.repair_bounding_boxes("review", ["boxes_review"])

    assert result == {"repaired_boxes": 0}
    assert dataset.writes == []
    assert "No detections tagged 'bbox-needs-repair'" in caplog.text


def test_repair_clears_stale_tags_without_changing_valid_coordinates(monkeypatch):
    dataset = audit_fake(monkeypatch)
    detection = dataset.samples[1].values["boxes_review"].detections[0]
    detection.tags.append("bbox-needs-repair")
    original = list(detection.bounding_box)

    result = repair_bounding_boxes.repair_bounding_boxes("review", ["boxes_review"])

    assert result == {"repaired_boxes": 0}
    assert detection.bounding_box == original
    assert detection.tags == ["verified"]
    assert list(dataset.writes[0][1]) == ["no-split"]


def test_merge_box_validation_uses_shared_coordinate_invariants():
    assert merge_label_sets._box(
        SimpleNamespace(bounding_box=[0.1, 0.2, 0.3, 0.4])
    ) == (
        Decimal("0.1"),
        Decimal("0.2"),
        Decimal("0.3"),
        Decimal("0.4"),
    )
    for bbox, expected in (
        ([0.1, 0.2, 0.3], "expected four coordinates"),
        ([0.1, 0.2, float("nan"), 0.4], "is not finite"),
        ([0.1, 0.2, 0, 0.4], "width=0 <= 0"),
    ):
        with pytest.raises(ValueError, match=expected):
            merge_label_sets._box(SimpleNamespace(bounding_box=bbox))


def test_repair_refuses_unrepairable_boxes_without_correcting_any(monkeypatch):
    dataset = audit_fake(monkeypatch)
    detection = dataset.samples[0].values["boxes_review"].detections[0]
    detection.tags.append("bbox-needs-repair")
    unsafe = dataset.samples[1].values["boxes_review"].detections[0]
    unsafe.bounding_box = [2, 0.1, 0.2, 0.2]
    unsafe.tags.append("bbox-needs-repair")
    original = list(detection.bounding_box)

    with pytest.raises(ValueError, match="unrepairable tagged box.*no-split"):
        repair_bounding_boxes.repair_bounding_boxes("review", ["boxes_review"])

    assert detection.bounding_box == original
    assert "bbox-needs-repair" in detection.tags
    assert unsafe.bounding_box == [2, 0.1, 0.2, 0.2]
    assert "bbox-needs-repair" in unsafe.tags
    assert dataset.writes == []
