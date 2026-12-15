from collections import Counter

from dataset_curation.assign_splits import assign_species_splits, parse_percentages


def test_assigns_reproducible_splits_only_for_verified_labels_in_target_field(
    fiftyone, review_name
):
    fo = fiftyone
    dataset = fo.Dataset(review_name)
    samples = []

    for species in ("Avena fatua", "Zea mays"):
        for index in range(25):
            samples.append(
                fo.Sample(
                    filepath=f"/media/{species.replace(' ', '-')}-{index}.png",
                    source_species=species,
                    split="old-split",
                    boxes_review=fo.Detections(
                        detections=[
                            fo.Detection(
                                label=species,
                                bounding_box=[0.1, 0.1, 0.2, 0.2],
                                tags=["verified"],
                            )
                        ]
                    ),
                    boxes_other=fo.Detections(),
                )
            )
    samples.extend(
        [
            fo.Sample(
                filepath="/media/verified-in-other-field.png",
                source_species="Avena fatua",
                split="keep-other-field",
                boxes_review=fo.Detections(
                    detections=[
                        fo.Detection(
                            label="review",
                            bounding_box=[0.1, 0.1, 0.2, 0.2],
                            tags=["not-verified"],
                        )
                    ]
                ),
                boxes_other=fo.Detections(
                    detections=[
                        fo.Detection(
                            label="other",
                            bounding_box=[0.1, 0.1, 0.2, 0.2],
                            tags=["verified"],
                        )
                    ]
                ),
            ),
            fo.Sample(
                filepath="/media/missing-species.png",
                source_species=None,
                split="keep-missing-species",
                boxes_review=fo.Detections(
                    detections=[
                        fo.Detection(
                            label="review",
                            bounding_box=[0.1, 0.1, 0.2, 0.2],
                            tags=["verified"],
                        )
                    ]
                ),
                boxes_other=fo.Detections(),
            ),
            fo.Sample(
                filepath="/media/no-target-detection.png",
                source_species="Avena fatua",
                split="keep-unverified",
                boxes_review=fo.Detections(),
                boxes_other=fo.Detections(),
            ),
        ]
    )
    ids = dataset.add_samples(samples)
    eligible_ids = [str(sample_id) for sample_id in ids[:50]]
    excluded_other_field_id = str(ids[50])
    excluded_species_id = str(ids[51])
    excluded_unverified_id = str(ids[52])

    counts = assign_species_splits(
        review_name,
        "boxes_review",
        parse_percentages("70,15,15"),
        "reproducible-test-seed",
    )
    assert counts == {"train": 34, "test": 8, "validation": 8}
    first_assignments = {
        sample_id: dataset[sample_id].split for sample_id in eligible_ids
    }
    for species in ("Avena fatua", "Zea mays"):
        species_assignments = [
            dataset[sample_id].split
            for sample_id in eligible_ids
            if dataset[sample_id].source_species == species
        ]
        assert Counter(species_assignments) == {
            "train": 17,
            "test": 4,
            "validation": 4,
        }

    assert dataset[excluded_other_field_id].split == "keep-other-field"
    assert dataset[excluded_species_id].split == "keep-missing-species"
    assert dataset[excluded_unverified_id].split == "keep-unverified"

    assign_species_splits(
        review_name,
        "boxes_review",
        parse_percentages("70,15,15"),
        "reproducible-test-seed",
    )
    assert {
        sample_id: dataset[sample_id].split for sample_id in eligible_ids
    } == first_assignments

    assign_species_splits(
        review_name,
        "boxes_review",
        parse_percentages("70,15,15"),
        "different-seed",
    )
    assert {
        sample_id: dataset[sample_id].split for sample_id in eligible_ids
    } != first_assignments
