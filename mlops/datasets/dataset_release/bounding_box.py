"""Shared validation and safe clipping for XYWH bounding boxes."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from math import isfinite, ulp
from numbers import Real
from typing import Any


@dataclass(frozen=True)
class BoxViolation:
    """One failed coordinate invariant with a stable, human-readable message."""

    code: str
    message: str


@dataclass(frozen=True)
class BoundingBoxInspection:
    """Parsed XYWH coordinates, validation failures, and an optional safe clip."""

    raw_bbox: list[Any]
    coordinates: tuple[Decimal, Decimal, Decimal, Decimal] | None
    violations: tuple[BoxViolation, ...]
    clipped_bbox: tuple[Decimal, Decimal, Decimal, Decimal] | None

    @property
    def is_valid(self) -> bool:
        return not self.violations

    @property
    def is_repairable(self) -> bool:
        return self.clipped_bbox is not None


def _as_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _format_decimal(value: Decimal) -> str:
    return str(value)


def _exceeds_bound(start: Decimal, extent: Decimal, bound: Decimal) -> bool:
    edge = start + extent
    if edge <= bound:
        return False
    if start >= bound:
        return True
    float_bound = float(bound)
    if not isfinite(float_bound) or float_bound == 0:
        return True
    # Float storage followed by pixel scaling can each introduce round-off.
    return edge - bound > 2 * Decimal.from_float(ulp(float_bound))


def inspect_bounding_box(
    raw_bbox: Any,
    *,
    width_limit: int | float | Decimal | None = None,
    height_limit: int | float | Decimal | None = None,
) -> BoundingBoxInspection:
    """Validate XYWH coordinates, optionally against image width and height.

    Coordinates use the same units as the supplied limits. Right and bottom sums
    allow two binary64 ULPs at the bound for float storage and scaling round-off.
    Clipping is offered only when both limits are given and the clipped box
    retains positive area.
    """
    if (width_limit is None) != (height_limit is None):
        raise ValueError("Both bounding-box limits must be supplied together")

    try:
        bbox = list(raw_bbox)
    except TypeError:
        bbox = [raw_bbox]
    if len(bbox) != 4:
        return BoundingBoxInspection(
            raw_bbox=bbox,
            coordinates=None,
            violations=(
                BoxViolation(
                    "coordinate_count",
                    f"expected four coordinates, got {len(bbox)}",
                ),
            ),
            clipped_bbox=None,
        )

    coordinates = tuple(_as_decimal(value) for value in bbox)
    if any(value is None for value in coordinates):
        return BoundingBoxInspection(
            raw_bbox=bbox,
            coordinates=None,
            violations=(
                BoxViolation(
                    "nonnumeric_coordinate",
                    f"coordinates must be real numbers, not booleans: {bbox!r}",
                ),
            ),
            clipped_bbox=None,
        )
    x, y, width, height = coordinates
    violations: list[BoxViolation] = []
    for name, value in zip(("x", "y", "width", "height"), coordinates, strict=True):
        if not value.is_finite():
            violations.append(
                BoxViolation(
                    "non_finite_coordinate",
                    f"{name}={_format_decimal(value)} is not finite",
                )
            )
    if violations:
        return BoundingBoxInspection(
            raw_bbox=bbox,
            coordinates=coordinates,
            violations=tuple(violations),
            clipped_bbox=None,
        )

    if x < 0:
        violations.append(BoxViolation("negative_x", f"x={x} < 0"))
    if y < 0:
        violations.append(BoxViolation("negative_y", f"y={y} < 0"))
    if width <= 0:
        violations.append(BoxViolation("nonpositive_width", f"width={width} <= 0"))
    if height <= 0:
        violations.append(BoxViolation("nonpositive_height", f"height={height} <= 0"))

    width_bound = _as_decimal(width_limit) if width_limit is not None else None
    height_bound = _as_decimal(height_limit) if height_limit is not None else None
    if width_limit is not None and (
        width_bound is None or not width_bound.is_finite() or width_bound <= 0
    ):
        raise ValueError("Bounding-box width limit must be a positive finite number")
    if height_limit is not None and (
        height_bound is None or not height_bound.is_finite() or height_bound <= 0
    ):
        raise ValueError("Bounding-box height limit must be a positive finite number")
    if width_bound is not None and _exceeds_bound(x, width, width_bound):
        violations.append(
            BoxViolation(
                "right_out_of_bounds",
                f"x + width={x + width} > image.width={width_bound}",
            )
        )
    if height_bound is not None and _exceeds_bound(y, height, height_bound):
        violations.append(
            BoxViolation(
                "bottom_out_of_bounds",
                f"y + height={y + height} > image.height={height_bound}",
            )
        )
    if not violations:
        return BoundingBoxInspection(
            raw_bbox=bbox,
            coordinates=coordinates,
            violations=(),
            clipped_bbox=None,
        )

    if width_bound is None or height_bound is None or width <= 0 or height <= 0:
        return BoundingBoxInspection(
            raw_bbox=bbox,
            coordinates=coordinates,
            violations=tuple(violations),
            clipped_bbox=None,
        )

    clipped_x = min(width_bound, max(Decimal(0), x))
    clipped_y = min(height_bound, max(Decimal(0), y))
    clipped_right = min(width_bound, x + width)
    clipped_bottom = min(height_bound, y + height)
    clipped_width = clipped_right - clipped_x
    clipped_height = clipped_bottom - clipped_y
    if clipped_width <= 0 or clipped_height <= 0:
        violations.append(
            BoxViolation("empty_after_clipping", "clipped box has no positive area")
        )
        clipped_bbox = None
    else:
        clipped_bbox = (clipped_x, clipped_y, clipped_width, clipped_height)

    return BoundingBoxInspection(
        raw_bbox=bbox,
        coordinates=coordinates,
        violations=tuple(violations),
        clipped_bbox=clipped_bbox,
    )
