import pytest

from dataset_curation.merge_label_sets import main


@pytest.mark.parametrize("sources", ["boxes_a", '"boxes_a"', "[]", "[1]", '[" "]'])
def test_merge_command_requires_a_nonempty_string_array(sources, capsys):
    with pytest.raises(SystemExit) as error:
        main(
            [
                "--dataset=review",
                f"--source-label-sets={sources}",
                "--combined-label-set=boxes_combined",
            ]
        )
    assert error.value.code == 2
    assert "--source-label-sets must be" in capsys.readouterr().err


def test_merge_command_requires_explicit_database(monkeypatch, capsys):
    monkeypatch.delenv("FIFTYONE_DATABASE_URI", raising=False)
    with pytest.raises(SystemExit) as error:
        main(
            [
                "--dataset=review",
                '--source-label-sets=["boxes_a"]',
                "--combined-label-set=boxes_combined",
            ]
        )
    assert error.value.code == 2
    assert "FIFTYONE_DATABASE_URI is required" in capsys.readouterr().err
