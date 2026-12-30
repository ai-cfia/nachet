from decimal import Decimal
from math import ulp

import pytest

from dataset_release.bounding_box import inspect_bounding_box


@pytest.mark.parametrize(
    ("bbox", "codes"),
    [
        (None, ["coordinate_count"]),
        ([0, 1, 2], ["coordinate_count"]),
        ([0, 1, 2, 3, 4], ["coordinate_count"]),
        ([0, 1, "2", 3], ["nonnumeric_coordinate"]),
        ([0, 1, True, 3], ["nonnumeric_coordinate"]),
        ([0, 1, float("nan"), 3], ["non_finite_coordinate"]),
        ([0, 1, 2, float("inf")], ["non_finite_coordinate"]),
        ([0, 1, 0, 3], ["nonpositive_width"]),
        ([0, 1, 2, -3], ["nonpositive_height"]),
    ],
)
def test_inspection_reports_malformed_or_nonpositive_boxes(bbox, codes):
    result = inspect_bounding_box(bbox)

    assert not result.is_valid
    assert result.clipped_bbox is None
    assert [violation.code for violation in result.violations] == codes


def test_valid_box_passes_with_or_without_image_bounds():
    bbox = [0.1, 0.2, 0.3, 0.4]

    unbounded = inspect_bounding_box(bbox)
    bounded = inspect_bounding_box(bbox, width_limit=1, height_limit=1)

    assert unbounded.is_valid
    assert bounded.is_valid
    assert unbounded.raw_bbox == bbox
    assert bounded.clipped_bbox is None


@pytest.mark.parametrize("limit", [1, 1080, 1920, 3840])
@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize(
    ("start", "extent"),
    [
        (0.04173690654613354, 0.9582630934538665),
        (0.6405234909590108, 0.3594765090409892),
    ],
)
def test_boundary_roundoff_passes_at_normalized_and_pixel_scales(
    limit, axis, start, extent
):
    bbox = [0, 0, limit, limit]
    bbox[axis] = start * limit
    bbox[axis + 2] = extent * limit

    result = inspect_bounding_box(bbox, width_limit=limit, height_limit=limit)

    assert result.is_valid
    assert result.raw_bbox == bbox
    assert result.clipped_bbox is None


@pytest.mark.parametrize("steps", [1, 2, 3])
def test_boundary_roundoff_allowance_is_limited_to_two_ulps(steps):
    extent = 0.5 + steps * ulp(1.0)
    result = inspect_bounding_box(
        [0.5, 0.5, extent, extent], width_limit=1, height_limit=1
    )

    assert result.is_valid == (steps <= 2)
    if steps > 2:
        assert [violation.code for violation in result.violations] == [
            "right_out_of_bounds",
            "bottom_out_of_bounds",
        ]


@pytest.mark.parametrize(
    ("bbox", "codes"),
    [
        ([-0.1, 0.2, 0.4, 0.3], ["negative_x"]),
        ([0.1, -0.2, 0.3, 0.4], ["negative_y"]),
        ([0.8, 0.7, 0.4, 0.5], ["right_out_of_bounds", "bottom_out_of_bounds"]),
        ([2, 0.2, 0.4, 0.3], ["right_out_of_bounds", "empty_after_clipping"]),
        ([1, 0.2, 1e-17, 0.3], ["right_out_of_bounds", "empty_after_clipping"]),
        ([0.2, 1, 0.3, 1e-17], ["bottom_out_of_bounds", "empty_after_clipping"]),
    ],
)
def test_bounded_inspection_reports_bounds_and_only_safe_clips(bbox, codes):
    result = inspect_bounding_box(bbox, width_limit=1, height_limit=1)

    assert not result.is_valid
    assert [violation.code for violation in result.violations] == codes
    if result.clipped_bbox is not None:
        x, y, width, height = result.clipped_bbox
        assert x >= 0 and y >= 0
        assert width > 0 and height > 0
        assert x + width <= 1 and y + height <= 1


def test_pixel_limits_use_same_validation_and_clipping_rules():
    result = inspect_bounding_box(
        [Decimal("-5.5"), Decimal("10"), Decimal("20"), Decimal("30")],
        width_limit=3840,
        height_limit=2160,
    )

    assert [violation.code for violation in result.violations] == ["negative_x"]
    assert result.clipped_bbox == (
        Decimal(0),
        Decimal(10),
        Decimal("14.5"),
        Decimal(30),
    )


def test_normalized_and_pixel_boxes_share_the_same_violation_rules():
    normalized = inspect_bounding_box(
        [-0.1, 0.2, 0.4, 0.3], width_limit=1, height_limit=1
    )
    pixels = inspect_bounding_box([-10, 20, 40, 30], width_limit=100, height_limit=100)

    assert [violation.code for violation in normalized.violations] == [
        violation.code for violation in pixels.violations
    ]
    assert [float(value * 100) for value in normalized.clipped_bbox] == [
        float(value) for value in pixels.clipped_bbox
    ]


def test_limits_must_be_supplied_as_a_pair():
    with pytest.raises(ValueError, match="supplied together"):
        inspect_bounding_box([0, 0, 1, 1], width_limit=1)
    with pytest.raises(ValueError, match="positive finite"):
        inspect_bounding_box([0, 0, 1, 1], width_limit=0, height_limit=1)
    with pytest.raises(ValueError, match="positive finite"):
        inspect_bounding_box([0, 0, 1, 1], width_limit=1, height_limit=float("inf"))
