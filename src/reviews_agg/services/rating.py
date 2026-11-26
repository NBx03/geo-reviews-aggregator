"""Weighted rating calculation across location sources."""

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal


def calculate_weighted_rating(
    sources: Sequence[tuple[Decimal | float | None, int | None]],
) -> tuple[Decimal | None, int]:
    """Compute weighted average rating and total ratings count across valid sources."""
    weighted_sum = Decimal("0")
    total_ratings_count = 0

    for rating, ratings_count in sources:
        if rating is None or ratings_count is None or ratings_count <= 0:
            continue
        rating_decimal = rating if isinstance(rating, Decimal) else Decimal(str(rating))
        weighted_sum += rating_decimal * Decimal(ratings_count)
        total_ratings_count += ratings_count

    if total_ratings_count == 0:
        return None, 0

    weighted_rating = (weighted_sum / Decimal(total_ratings_count)).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )
    return weighted_rating, total_ratings_count
