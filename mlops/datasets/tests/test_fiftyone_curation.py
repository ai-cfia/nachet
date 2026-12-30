import json
import logging
from pathlib import Path
from threading import Event

import pytest
import yaml

from dataset_curation import merge_label_sets as label_merge
from dataset_curation.merge_label_sets import main, merge_label_sets
from dataset_curation.repair_bounding_boxes import repair_bounding_boxes


def test_tagged_repair_preserves_untagged_detections_and_other_fields(
    fiftyone, review_name
):
    fo = fiftyone
    dataset = fo.Dataset(review_name)
    sample_id = dataset.add_sample(
        fo.Sample(
            filepath="/media/tagged.png",
            boxes_review=fo.Detections(
                detections=[
                    fo.Detection(
                        label="repair",
                        bounding_box=[0.1, -0.05, 0.2, 0.3],
                        tags=["verified", "custom-issue"],
                    ),
                    fo.Detection(
                        label="untagged",
                        bounding_box=[2, 0.1, 0.2, 0.2],
                        tags=["verified"],
                    ),
                ]
            ),
            boxes_other=fo.Detections(
                detections=[
                    fo.Detection(
                        label="other-field",
                        bounding_box=[2, 0.1, 0.2, 0.2],
                        tags=["custom-issue"],
                    )
                ]
            ),
        )
    )
    before = dataset[sample_id].to_dict()

    assert repair_bounding_boxes(
        review_name, ["boxes_review"], issue_tag="custom-issue"
    ) == {"repaired_boxes": 1}

    dataset.reload()
    after = dataset[sample_id].to_dict()
    boxes = after["boxes_review"]["detections"]
    assert len(boxes) == 2
    assert boxes[0]["bounding_box"] == pytest.approx([0.1, 0, 0.2, 0.25])
    assert boxes[0]["tags"] == ["verified", "bbox-repaired"]
    assert boxes[1] == before["boxes_review"]["detections"][1]
    assert after["boxes_other"] == before["boxes_other"]


def test_workflow_merges_verified_boxes_in_source_order(
    fiftyone, review_name, caplog, monkeypatch
):
    fo = fiftyone
    dataset = fo.Dataset(review_name)
    earliest = fo.Detection(
        label="preferred",
        bounding_box=[0.1, 0.1, 0.2, 0.2],
        tags=["verified", "expert"],
        confidence=0.75,
        review_note="reviewed",
    )
    first_sample = fo.Sample(
        filepath="/media/first.png",
        boxes_first=fo.Detections(
            detections=[
                earliest,
                fo.Detection(
                    label="same-source",
                    bounding_box=[0.1, 0.1, 0.2, 0.2],
                    tags=["verified"],
                ),
                fo.Detection(label="unverified", bounding_box=[0.6, 0.6, 0.2, 0.2]),
            ]
        ),
        boxes_second=fo.Detections(
            detections=[
                fo.Detection(
                    label="above",
                    bounding_box=[0.1, 0.1, 0.191, 0.2],
                    tags=["verified"],
                ),
                fo.Detection(
                    label="exact",
                    bounding_box=[0.1, 0.1, 0.19, 0.2],
                    tags=["verified"],
                ),
                fo.Detection(
                    label="below",
                    bounding_box=[0.1, 0.1, 0.189, 0.2],
                    tags=["verified"],
                ),
            ]
        ),
        boxes_third=fo.Detections(
            detections=[
                fo.Detection(
                    label="later-only",
                    bounding_box=[0.6, 0.6, 0.2, 0.2],
                    tags=["verified"],
                ),
            ]
        ),
    )
    second_sample = fo.Sample(
        filepath="/media/second.png",
        boxes_second=fo.Detections(detections=[earliest.copy()]),
        boxes_third=fo.Detections(detections=[earliest.copy()]),
    )
    third_sample = fo.Sample(
        filepath="/media/third.png",
        tags=["verified"],
        boxes_first=fo.Detections(
            detections=[
                fo.Detection(label="unverified", bounding_box=[0.1, 0.1, 0.2, 0.2])
            ]
        ),
    )
    first_id, second_id, third_id = dataset.add_samples(
        [first_sample, second_sample, third_sample]
    )
    source_fields = ["boxes_first", "boxes_second", "boxes_third"]
    source_snapshot = dataset[first_id].to_dict()

    path = (
        Path(__file__).resolve().parents[2]
        / "workflows/dataset-utilities-workflow-template.yaml"
    )
    spec = yaml.safe_load(path.read_text())["spec"]
    templates = {item["name"]: item for item in spec["templates"]}
    assert spec["entrypoint"] == "dataset-utilities"
    container = templates["merge-label-sets"]["container"]
    assert container["command"] == [
        "python",
        "-m",
        "dataset_curation.merge_label_sets",
    ]
    values = {
        "dataset-name": review_name,
        "source-label-sets": json.dumps(source_fields),
        "combined-label-set": "boxes_combined",
    }
    args = []
    for argument in container["args"]:
        for parameter, value in values.items():
            expression = f"""{{{{=sprig.replace("$", "$$", inputs.parameters['{parameter}'])}}}}"""
            argument = argument.replace(expression, value.replace("$", "$$"))
        args.append(argument.replace("$$", "$"))
    publishing = Event()
    publish_reported = Event()
    rename_field = fo.Dataset.rename_sample_field
    log_info = label_merge.logger.info

    def wait_for_progress_before_rename(self, source, destination):
        publishing.set()
        assert publish_reported.wait(timeout=5)
        rename_field(self, source, destination)

    def signal_publish_progress(message, *args):
        log_info(message, *args)
        if publishing.is_set() and "publishing the combined field" in args:
            publish_reported.set()

    with monkeypatch.context() as scoped:
        scoped.setattr(label_merge, "PROGRESS_INTERVAL_SECONDS", 0.01)
        scoped.setattr(
            fo.Dataset, "rename_sample_field", wait_for_progress_before_rename
        )
        scoped.setattr(label_merge.logger, "info", signal_publish_progress)
        with caplog.at_level(logging.INFO, logger=label_merge.__name__):
            main(args)
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == label_merge.__name__ and record.levelno == logging.INFO
    ]
    assert messages[0] == (
        f"Starting label-set merge on dataset {review_name!r} "
        f"from {source_fields!r} into 'boxes_combined'"
    )
    assert (
        f"Label-set merge progress on dataset {review_name!r}: "
        "publishing the combined field (3 samples written)"
    ) in messages
    assert messages[-1] == (
        f"Completed label-set merge on dataset {review_name!r}: "
        "copied 6 verified detections to 'boxes_combined'"
    )

    dataset.reload()
    first_sample = dataset[first_id]
    merged = first_sample.boxes_combined.detections
    assert [box.label for box in merged] == [
        "preferred",
        "same-source",
        "exact",
        "below",
        "later-only",
    ]
    assert merged[0].bounding_box == earliest.bounding_box
    assert merged[0].tags == earliest.tags
    assert merged[0].confidence == earliest.confidence
    assert merged[0].review_note == earliest.review_note
    assert merged[0].id != earliest.id
    assert [box.label for box in dataset[second_id].boxes_combined.detections] == [
        "preferred"
    ]
    assert dataset[third_id].boxes_combined is None
    for field in source_fields:
        assert first_sample.to_dict()[field] == source_snapshot[field]

    merge_label_sets(review_name, ["boxes_second", "boxes_first"], "boxes_reversed")
    reversed_boxes = dataset[first_id].boxes_reversed.detections
    assert reversed_boxes[0].label == "above"
    assert reversed_boxes[0].bounding_box == [0.1, 0.1, 0.191, 0.2]
    assert all(box.label not in {"preferred", "same-source"} for box in reversed_boxes)


def test_merge_refuses_invalid_fields_and_cleans_up_an_interrupted_write(
    fiftyone, review_name, monkeypatch, caplog
):
    fo = fiftyone
    dataset = fo.Dataset(review_name)
    dataset.add_sample(
        fo.Sample(
            filepath="/media/sample.png",
            boxes_first=fo.Detections(
                detections=[
                    fo.Detection(
                        label="verified",
                        bounding_box=[0.1, 0.1, 0.2, 0.2],
                        tags=["verified"],
                    )
                ]
            ),
        )
    )
    original_schema = set(dataset.get_field_schema())
    with pytest.raises(ValueError, match="already exists"):
        merge_label_sets(review_name, ["boxes_first"], "boxes_first")
    with pytest.raises(ValueError, match="must contain FiftyOne Detections"):
        merge_label_sets(review_name, ["boxes_first", "filepath"], "boxes_combined")

    def interrupt_rename(self, source, destination):
        assert self.first()[source].detections
        # FiftyOne renames the stored values before publishing the field schema.
        self._sample_collection.update_one({}, {"$rename": {source: destination}})
        raise RuntimeError("interrupted")

    with monkeypatch.context() as scoped:
        scoped.setattr(fo.Dataset, "rename_sample_field", interrupt_rename)
        with caplog.at_level(logging.INFO, logger=label_merge.__name__):
            with pytest.raises(RuntimeError, match="interrupted"):
                merge_label_sets(review_name, ["boxes_first"], "boxes_combined")
    assert any(
        record.levelno == logging.ERROR
        and "Label-set merge failed" in record.getMessage()
        for record in caplog.records
    )

    dataset.reload()
    assert set(dataset.get_field_schema()) == original_schema
    dataset.untag_labels("verified", label_fields="boxes_first")
    assert merge_label_sets(review_name, ["boxes_first"], "boxes_combined") == 0
    assert dataset.first().boxes_combined is None
