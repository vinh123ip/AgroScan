"""Shared theme and statistics for the Excel and PDF inspection reports.

Both exports read the same ``DatabaseReportSnapshot`` through this module, so
their figures always agree. Reports are always written in English.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional

from agroscan.models.inspection_models import DatabaseReportSnapshot

# Red house style (Duy Tan University tone). Hex without "#".
RED = "B3131B"
RED_DARK = "7A0C12"
RED_SOFT = "FBEAEB"
INK = "1F2328"
MUTED = "6B7280"
LINE = "E3D5D6"
ZEBRA = "F7F3F3"
WHITE = "FFFFFF"

PASS = "Pass"
FAIL = "Fail"
PENDING = "Pending review"
REINSPECT = "Re-inspect"
DRAFT = "In progress"
OUTCOMES = (PASS, FAIL, PENDING, REINSPECT, DRAFT)

# outcome -> (chart colour, soft background, text colour)
OUTCOME_COLORS = {
    PASS: ("2E7D4F", "E5F3EA", "1E5C38"),
    FAIL: (RED, "F9DEDF", RED_DARK),
    PENDING: ("D98E04", "FDF0D5", "8A5A00"),
    REINSPECT: ("7C4D9E", "F0E7F6", "5B3578"),
    DRAFT: ("9CA3AF", "EEF0F2", "4B5563"),
}

DASH = "—"


def outcome_of(attempt: dict) -> str:
    """Final standing of one inspection attempt."""
    state = str(attempt.get("db_state", "")).lower()
    if state == "reinspect":
        return REINSPECT
    if state == "submitted":
        return PENDING
    if state == "reviewed":
        return PASS if attempt.get("box_result") == "conforming" else FAIL
    return DRAFT


def machine_label(value: object) -> str:
    text = str(value or "").lower()
    if text in ("conforming", "pass"):
        return PASS
    if text in ("nonconforming", "fail"):
        return FAIL
    if "review" in text:
        return "Needs review"
    return DASH


def findings_text(value: object) -> str:
    """``foreign_material: 0/2`` -> ``foreign material: 0/2``."""
    return str(value or DASH).replace("_", " ")


def naive(value: object) -> Optional[datetime]:
    """Spreadsheet-safe datetime (no timezone) or ``None``."""
    return value.replace(tzinfo=None) if isinstance(value, datetime) else None


@dataclass
class ProductStats:
    name: str
    lots: int = 0
    boxes: int = 0
    sampled: int = 0
    passed: int = 0
    failed: int = 0
    open: int = 0
    not_started: int = 0

    @property
    def completion(self) -> Optional[float]:
        return (self.passed + self.failed) / self.sampled if self.sampled else None

    @property
    def pass_rate(self) -> Optional[float]:
        reviewed = self.passed + self.failed
        return self.passed / reviewed if reviewed else None


@dataclass
class DayStats:
    day: date
    outcomes: Counter = field(default_factory=Counter)
    units: int = 0

    @property
    def total(self) -> int:
        return sum(self.outcomes.values())


@dataclass
class ReportStats:
    total: ProductStats
    products: list[ProductStats]
    outcomes: Counter
    days: list[DayStats]
    inspections: int
    units: int
    signed_lots: int
    exceptions: int


def lot_open_slots(lot: dict) -> int:
    """Sample slots started but without a final box result."""
    return int(lot["pending_slots"]) + int(lot["reinspect_slots"]) + int(lot["draft_slots"])


def lot_decision_text(lot: dict) -> str:
    outcome = str(lot.get("signed_outcome") or DASH)
    if outcome == DASH:
        return DASH
    text = outcome.replace("_", " ").capitalize()
    if lot.get("override_reason") not in (None, "", DASH):
        text += " (exception)"
    return text


def build_stats(snapshot: DatabaseReportSnapshot) -> ReportStats:
    """Slot figures come from the lots; activity figures come from the attempts."""
    total = ProductStats("All products")
    by_product: dict[str, ProductStats] = {}
    signed = exceptions = 0
    for lot in snapshot.lot_rows:
        name = str(lot["product_name"])
        for bucket in (total, by_product.setdefault(name, ProductStats(name))):
            bucket.lots += 1
            bucket.boxes += int(lot["declared_boxes"])
            bucket.sampled += int(lot["active_slots"])
            bucket.passed += int(lot["passed_slots"])
            bucket.failed += int(lot["failed_slots"])
            bucket.open += lot_open_slots(lot)
            bucket.not_started += int(lot["unstarted_slots"]) if int(lot["active_slots"]) else 0
        decision = lot_decision_text(lot)
        signed += decision != DASH
        exceptions += decision.endswith("(exception)")

    outcomes: Counter = Counter()
    days: dict[date, DayStats] = {}
    units = 0
    for attempt in snapshot.attempt_rows:
        outcome = outcome_of(attempt)
        count = int(attempt.get("counted_units") or 0)
        outcomes[outcome] += 1
        units += count
        started = naive(attempt.get("started_at"))
        if started:
            day = days.setdefault(started.date(), DayStats(started.date()))
            day.outcomes[outcome] += 1
            day.units += count

    return ReportStats(
        total=total,
        products=sorted(by_product.values(), key=lambda p: p.name),
        outcomes=outcomes,
        days=[days[key] for key in sorted(days)],
        inspections=len(snapshot.attempt_rows),
        units=units,
        signed_lots=signed,
        exceptions=exceptions,
    )


def sorted_attempts(snapshot: DatabaseReportSnapshot) -> list[dict]:
    """Newest first."""
    return sorted(
        snapshot.attempt_rows,
        key=lambda a: naive(a.get("started_at")) or datetime.min,
        reverse=True,
    )
