"""AQL-style demo sampling rules and deterministic sample selection helpers."""

import random

DEMO_SAMPLING_EDITION = "DEMO-ISO2859-1-GII"
SAMPLING_ALGORITHM = "py-random-sample-v1"
DEMO_FRESH_SEED_PREFIX = "agroscan-demo-v1"

# Adapted from ISO 2859-1 general level II, AQL 2.5 single sampling (demo only).
_DEMO_SAMPLE_TABLE: tuple[tuple[int, int, int], ...] = (
    (1, 1, 1),
    (2, 8, 2),
    (9, 15, 3),
    (16, 25, 5),
    (26, 50, 8),
    (51, 90, 13),
    (91, 150, 20),
    (151, 280, 32),
    (281, 500, 50),
    (501, 1200, 80),
    (1201, 3200, 125),
    (3201, 9999, 200),
)

DEMO_FRESH_ORDERS: list[dict[str, object]] = [
    {
        "order_code": "DEMO-F-01",
        "product_code": "BANANA",
        "supplier": "Tien Giang Fruit Co.",
        "total_boxes": 5,
        "expected_quantity": 150,
    },
    {
        "order_code": "DEMO-F-02",
        "product_code": "APPLE",
        "supplier": "Lam Dong Farm Ltd.",
        "total_boxes": 4,
        "expected_quantity": 120,
    },
    {
        "order_code": "DEMO-F-03",
        "product_code": "ORANGE",
        "supplier": "Vinh Long Citrus Group",
        "total_boxes": 13,
        "expected_quantity": 390,
    },
    {
        "order_code": "DEMO-F-04",
        "product_code": "SHRIMP",
        "supplier": "Ca Mau Seafood JSC",
        "total_boxes": 3,
        "expected_quantity": 90,
    },
    {
        "order_code": "DEMO-F-05",
        "product_code": "SQUID",
        "supplier": "Kien Giang Marine Co.",
        "total_boxes": 20,
        "expected_quantity": 500,
    },
]


def demo_rule_n(total: int) -> int:
    """Return the demo sample size ``n`` for ``total`` boxes (1..9999)."""
    for n_min, n_max, sample_n in _DEMO_SAMPLE_TABLE:
        if n_min <= total <= n_max:
            return sample_n
    raise ValueError(f"Lot size {total} is outside supported demo sampling range (1..9999).")


def sample_positions(seed: str, total: int, n: int) -> list[int]:
    """Deterministically sample ``n`` 1-based box positions in ``1..total`` using a local RNG."""
    if not 1 <= n <= total:
        raise ValueError(f"Sample size {n} must be between 1 and total boxes {total}.")
    return random.Random(seed).sample(range(1, total + 1), n)
