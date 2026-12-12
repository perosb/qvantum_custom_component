"""Small numeric helpers shared by the pure-math modules.

Nothing here imports Home Assistant: the modules that use it — ``building``,
``dhw_loss``, ``efficiency``, ``plant_analytics``, ``solar_gain`` and
``heating_curve`` — are meant to stay importable on their own, and the
coordinators that also need these coercions would otherwise grow their own copy.
"""

from __future__ import annotations

import math
from collections.abc import Sequence


def finite(value: object) -> float | None:
    """Coerce to a finite float, rejecting bools and non-numeric input."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return numeric if math.isfinite(numeric) else None


def median(values: Sequence[float]) -> float:
    """Median of a non-empty sequence."""
    ordered = sorted(values)
    count = len(ordered)
    middle = count // 2
    if count % 2:
        return ordered[middle]
    return 0.5 * (ordered[middle - 1] + ordered[middle])


def invert_square(matrix: Sequence[Sequence[float]]) -> list[list[float]] | None:
    """Inverse of a small square matrix, or ``None`` when it is singular.

    Gauss-Jordan with partial pivoting. The singularity test is **relative** to
    the matrix's largest entry: an absolute threshold calls a well-scaled matrix
    singular or a hopelessly scaled one invertible depending only on its units,
    and the two statistical fits that share this helper must agree about the
    same house data instead of each carrying its own criterion.
    """
    size = len(matrix)
    scale = max((abs(value) for row in matrix for value in row), default=0.0)
    if size == 0 or scale <= 0.0:
        return None
    augmented = [
        [float(matrix[row][column]) for column in range(size)]
        + [1.0 if row == column else 0.0 for column in range(size)]
        for row in range(size)
    ]
    for column in range(size):
        pivot_row = max(
            range(column, size), key=lambda row: abs(augmented[row][column])
        )
        if abs(augmented[pivot_row][column]) <= 1e-12 * scale:
            return None
        augmented[column], augmented[pivot_row] = (
            augmented[pivot_row],
            augmented[column],
        )
        divisor = augmented[column][column]
        augmented[column] = [value / divisor for value in augmented[column]]
        for row in range(size):
            if row == column:
                continue
            factor = augmented[row][column]
            if factor:
                augmented[row] = [
                    value - factor * base
                    for value, base in zip(
                        augmented[row], augmented[column], strict=True
                    )
                ]
    return [row[size:] for row in augmented]
