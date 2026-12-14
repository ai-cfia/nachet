from pathlib import Path

import yaml

WORKFLOW_DIR = Path(__file__).resolve().parents[1]


def test_dataset_utilities_workflow_is_ordered_and_optional():
    template = yaml.safe_load(
        (WORKFLOW_DIR / "dataset-utilities-workflow-template.yaml").read_text()
    )
    spec = template["spec"]
    templates = {item["name"]: item for item in spec["templates"]}
    parameters = {item["name"]: item for item in spec["arguments"]["parameters"]}

    assert template["metadata"]["name"] == "nachet-dataset-utilities"
    assert spec["entrypoint"] == "dataset-utilities"
    assert parameters["merge-enabled"]["value"] == "false"
    assert parameters["split-enabled"]["value"] == "false"
    assert parameters["split-percentages"]["value"] == "70,15,15"
    assert parameters["randomization-seed"]["value"] == "nachet-dataset-split-v1"

    steps = templates["dataset-utilities"]["steps"]
    assert [[step["name"] for step in group] for group in steps] == [
        ["validate-parameters"],
        ["merge-label-sets"],
        ["assign-splits"],
    ]
    assert steps[1][0]["when"] == (
        "{{=workflow.parameters['merge-enabled'] == 'true'}}"
    )
    assert steps[2][0]["when"] == (
        "{{=workflow.parameters['split-enabled'] == 'true'}}"
    )
    split_arguments = {
        parameter["name"]: parameter["value"]
        for parameter in steps[2][0]["arguments"]["parameters"]
    }
    assert "combined-label-set" in split_arguments["label-field"]
    assert "split-label-set" in split_arguments["label-field"]
    assert templates["assign-splits"]["container"]["command"] == [
        "python",
        "-m",
        "dataset_curation.assign_splits",
    ]
    assert templates["merge-label-sets"]["container"]["command"] == [
        "python",
        "-m",
        "dataset_curation.merge_label_sets",
    ]
    assert templates["validate-parameters"]["container"]["command"] == [
        "python",
        "-m",
        "dataset_curation.dataset_utilities",
    ]
    assert parameters["curation-image"]["value"] == (
        "ghcr.io/ai-cfia/nachet-dataset-utilities:main"
    )
