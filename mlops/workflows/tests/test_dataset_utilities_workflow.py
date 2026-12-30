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
    assert parameters["audit-enabled"]["value"] == "false"
    assert parameters["repair-boxes-enabled"]["value"] == "false"
    assert parameters["audit-label-sets"]["value"] == "[]"
    assert parameters["audit-split-label-set"]["value"] == ""
    assert parameters["audit-tag-issues"]["value"] == "false"
    assert parameters["box-issue-tag"]["value"] == "bbox-needs-repair"
    assert parameters["split-percentages"]["value"] == "70,15,15"
    assert parameters["randomization-seed"]["value"] == "31337"
    for name in (
        "merge-enabled",
        "split-enabled",
        "audit-enabled",
        "repair-boxes-enabled",
        "audit-tag-issues",
    ):
        assert parameters[name]["enum"] == ["false", "true"]
        assert all(isinstance(value, str) for value in parameters[name]["enum"])

    steps = templates["dataset-utilities"]["steps"]
    assert [[step["name"] for step in group] for group in steps] == [
        ["validate-parameters"],
        ["merge-label-sets"],
        ["audit-dataset"],
        ["repair-boxes"],
        ["assign-splits"],
    ]
    assert steps[1][0]["when"] == (
        "{{=workflow.parameters['merge-enabled'] == 'true'}}"
    )
    assert steps[2][0]["when"] == (
        "{{=workflow.parameters['audit-enabled'] == 'true'}}"
    )
    assert steps[3][0]["when"] == (
        "{{=workflow.parameters['repair-boxes-enabled'] == 'true'}}"
    )
    assert steps[4][0]["when"] == (
        "{{=workflow.parameters['split-enabled'] == 'true'}}"
    )
    audit_arguments = {
        parameter["name"]: parameter["value"]
        for parameter in steps[2][0]["arguments"]["parameters"]
    }
    assert audit_arguments["tag-issues"] == (
        "{{=workflow.parameters['audit-tag-issues'] == 'true' || "
        "workflow.parameters['repair-boxes-enabled'] == 'true' ? 'true' : 'false'}}"
    )
    split_arguments = {
        parameter["name"]: parameter["value"]
        for parameter in steps[4][0]["arguments"]["parameters"]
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
    assert templates["audit-dataset"]["container"]["command"] == [
        "python",
        "-m",
        "dataset_curation.audit_dataset",
    ]
    assert templates["repair-boxes"]["container"]["command"] == [
        "python",
        "-m",
        "dataset_curation.repair_bounding_boxes",
    ]
    assert parameters["curation-image"]["value"] == (
        "ghcr.io/ai-cfia/nachet-dataset-release:0.3.10"
    )


def test_dataset_eda_template_accepts_a_pinned_release():
    template = yaml.safe_load(
        (WORKFLOW_DIR / "dataset-utilities-workflow-template.yaml").read_text()
    )
    eda = next(
        item for item in template["spec"]["templates"] if item["name"] == "dataset-eda"
    )
    inputs = {item["name"] for item in eda["inputs"]["parameters"]}
    assert inputs == {
        "dataset-image",
        "kind",
        "parent-run-id",
        "dataset-name",
        "dataset-version",
        "expected-manifest-sha256",
        "dataset-container",
    }
    assert eda["timeout"] == "10m"
    assert eda["retryStrategy"] == {"limit": "1", "retryPolicy": "OnFailure"}

    container = eda["container"]
    assert container["image"] == "{{inputs.parameters.dataset-image}}"
    assert "dataset-image" in container["imagePullPolicy"]
    assert container["command"] == ["python", "-m", "dataset_release.eda"]
    assert container["args"] == [
        "--kind",
        "{{inputs.parameters.kind}}",
        "--parent-run-id",
        "{{inputs.parameters.parent-run-id}}",
        "--dataset-name",
        "{{inputs.parameters.dataset-name}}",
        "--dataset-version",
        "{{inputs.parameters.dataset-version}}",
        "--expected-manifest-sha256",
        "{{inputs.parameters.expected-manifest-sha256}}",
        "--dataset-container",
        "{{inputs.parameters.dataset-container}}",
    ]
    assert {item["secretRef"]["name"] for item in container["envFrom"]} == {
        "nachet-training-s3",
        "nachet-training-dataset-release",
    }
    assert "nvidia.com/gpu" not in str(container.get("resources", {}))
