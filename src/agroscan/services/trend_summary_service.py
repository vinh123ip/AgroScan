"""Optional local English trend summary service for AgroScan Reports (3.5.5.3).

Aggregates already-filtered inspection records and order summaries into a
pure-Python payload, optionally requests a concise English narrative from a
local OpenAI-compatible LLM endpoint (e.g. llama.cpp / LM Studio on loopback),
strictly post-verifies every number and ISO date against the aggregate payload,
and falls back safely to a verified deterministic English summary whenever the
local LLM is unavailable, fails validation, or is configured with a disallowed
non-local URL.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import time
from typing import Any, Optional, Sequence
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from agroscan.models.inspection_models import (
    InspectionRecord,
    OrderSummary,
    ReviewerDecision,
)

DEFAULT_TREND_LLM_URL = "http://127.0.0.1:18080/v1/chat/completions"
DEFAULT_TREND_LLM_MODEL = "qwen2.5-vl"
_REPO_ROOT = Path(__file__).resolve().parents[3]

_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_NUMBER_TOKEN_RE = re.compile(
    r"(?<![\dA-Za-z])-?\d+(?:,\d{3})*(?:\.\d+)?%?|\d+(?:,\d{3})*(?:\.\d+)?%?"
)
_VIETNAMESE_CHAR_RE = re.compile(
    r"[àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
    r"ÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴĐ]"
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects so validated local URLs cannot pivot off-host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirect blocked ({msg})",
            headers,
            fp,
        )


@dataclass
class TrendAggregatePayload:
    """Filtered aggregate KPI payload passed to the trend summary generator."""

    product_code: str
    start_date: str
    end_date: str
    total_orders: int
    total_sessions: int
    reviewed_sessions: int
    passed_boxes: int
    failed_boxes: int
    pending_boxes: int
    pass_rate_pct: float
    daily_outcomes: list[dict[str, Any]]


@dataclass
class TrendSummaryResult:
    """Result returned by ``generate_english_trend_summary``."""

    text_en: str
    source: str  # "empty_dataset" | "local_llm" | "deterministic_fallback"
    verified_numbers: bool
    warning: str = ""
    model: str = ""
    latency_ms: int = 0


def _coerce_date_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    return text[:10] if len(text) >= 10 and _ISO_DATE_RE.match(text[:10]) else text


def _normalize_chat_completions_url(raw_url: str) -> str:
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_TREND_LLM_URL
    parts = urllib.parse.urlsplit(cleaned)
    path = parts.path.rstrip("/")
    if path.endswith("/v1/chat/completions"):
        return cleaned
    if path.endswith("/v1"):
        return f"{cleaned}/chat/completions"
    if not path:
        return f"{cleaned}/v1/chat/completions"
    return cleaned


def _validate_local_endpoint_url(url: str) -> str:
    """Allow only ``http://`` loopback URLs (or private LAN if explicitly enabled)."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("Trend LLM endpoint URL is empty.")
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme.lower() != "http" or not parts.netloc:
        raise ValueError(
            f"Unsupported local LLM URL scheme (expected http://): {cleaned!r}"
        )
    if parts.username or parts.password:
        raise ValueError("Embedded credentials are not permitted in LLM URL.")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ValueError("LLM URL is missing a valid hostname.")
    if host == "localhost":
        return cleaned
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if ip_obj.is_loopback:
            return cleaned
        allow_lan = os.environ.get("AGROSCAN_ALLOW_LAN_VLM", "").strip() == "1"
        if (
            allow_lan
            and ip_obj.is_private
            and not ip_obj.is_unspecified
            and not ip_obj.is_multicast
            and not ip_obj.is_link_local
        ):
            return cleaned
    raise ValueError(
        f"Refusing non-loopback LLM host {host!r} (local-only policy; set AGROSCAN_ALLOW_LAN_VLM=1 for private LAN)."
    )


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _resolve_endpoint_url(endpoint_url: Optional[str]) -> str:
    candidate = (
        (endpoint_url or "").strip()
        or os.environ.get("AGROSCAN_TREND_LLM_URL", "").strip()
        or os.environ.get("AGROSCAN_LLAMA_URL", "").strip()
        or DEFAULT_TREND_LLM_URL
    )
    return _normalize_chat_completions_url(candidate)


def _resolve_bearer_token(api_key: Optional[str], validated_url: str) -> str:
    if api_key and api_key.strip():
        return api_key.strip()
    env_key = os.environ.get("AGROSCAN_VLM_API_KEY", "").strip()
    if env_key:
        return env_key
    key_file_env = os.environ.get("AGROSCAN_LLAMA_KEY_FILE", "").strip()
    if key_file_env:
        key_path = Path(key_file_env)
        if key_path.is_file():
            try:
                content = key_path.read_text(encoding="utf-8").strip()
                if content:
                    return content
            except OSError:
                pass
    if _is_loopback_url(validated_url):
        candidates = [
            _REPO_ROOT / ".sandbox" / "local-ai" / "runtime" / "api-key.txt",
            Path.cwd() / ".sandbox" / "local-ai" / "runtime" / "api-key.txt",
        ]
        if len(_REPO_ROOT.parents) >= 2:
            candidates.append(
                _REPO_ROOT.parents[1] / ".sandbox" / "local-ai" / "runtime" / "api-key.txt"
            )
        for cand in candidates:
            if cand.is_file():
                try:
                    content = cand.read_text(encoding="utf-8").strip()
                    if content:
                        return content
                except OSError:
                    continue
    return ""


def _resolve_timeout_seconds(
    timeout_s: Optional[float],
    settings: Any = None,
) -> float:
    if timeout_s is not None:
        return max(0.2, float(timeout_s))
    if settings is not None:
        cfg = settings.load() if hasattr(settings, "load") else settings
        raw = getattr(cfg, "ai_timeout_s", None)
        if raw is not None:
            return max(0.2, float(raw))
    return 8.0


def build_trend_aggregate_payload(
    records: Sequence[InspectionRecord],
    summaries: Sequence[OrderSummary],
    *,
    product_code: str = "ALL",
    start_date: str = "",
    end_date: str = "",
) -> TrendAggregatePayload:
    """Aggregate filtered ``records`` and ``summaries`` into clean KPI metrics."""
    clean_product = (product_code or "").strip() or "ALL"
    clean_start = _coerce_date_str(start_date)
    clean_end = _coerce_date_str(end_date)

    total_orders = len(summaries)
    total_sessions = len(records)
    reviewed_sessions = sum(1 for r in records if r.review is not None)

    passed_boxes = 0
    failed_boxes = 0
    pending_boxes = 0
    daily_buckets: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])

    for record in records:
        day_key = record.session.started_at.date().isoformat()
        bucket = daily_buckets[day_key]
        if record.review is None or record.review.decision == ReviewerDecision.RE_INSPECT:
            pending_boxes += 1
            bucket[2] += 1
        elif record.review.decision == ReviewerDecision.PASS:
            passed_boxes += 1
            bucket[0] += 1
        else:
            failed_boxes += 1
            bucket[1] += 1

    decided = passed_boxes + failed_boxes
    pass_rate_pct = round(passed_boxes * 100.0 / decided, 1) if decided > 0 else 0.0

    daily_outcomes = [
        {
            "date": day_str,
            "passed": counts[0],
            "failed": counts[1],
            "pending": counts[2],
        }
        for day_str, counts in sorted(daily_buckets.items(), key=lambda item: item[0])
    ]

    return TrendAggregatePayload(
        product_code=clean_product,
        start_date=clean_start,
        end_date=clean_end,
        total_orders=total_orders,
        total_sessions=total_sessions,
        reviewed_sessions=reviewed_sessions,
        passed_boxes=passed_boxes,
        failed_boxes=failed_boxes,
        pending_boxes=pending_boxes,
        pass_rate_pct=pass_rate_pct,
        daily_outcomes=daily_outcomes,
    )


def build_deterministic_trend_summary(payload: TrendAggregatePayload) -> str:
    """Generate a concise 2-3 sentence English summary strictly from ``payload``."""
    if payload.product_code == "ALL":
        scope_label = "all products"
    elif any(ch.isdigit() for ch in payload.product_code):
        scope_label = "the selected product"
    else:
        scope_label = payload.product_code

    period_clause = (
        f"From {payload.start_date} to {payload.end_date}"
        if payload.start_date and payload.end_date
        else "In the active reporting scope"
    )

    if payload.total_sessions == 0:
        return (
            f"{period_clause}, no inspection sessions matched {scope_label} "
            f"({payload.total_sessions} sessions across {payload.total_orders} orders, "
            f"{payload.pass_rate_pct:.1f}% pass rate). "
            "Adjust the product or date filter to review recorded inspections."
        )

    decided = payload.passed_boxes + payload.failed_boxes
    s1 = (
        f"{period_clause}, {payload.total_sessions} inspection sessions were recorded "
        f"across {payload.total_orders} orders for {scope_label} "
        f"({payload.reviewed_sessions} reviewed)."
    )

    if decided == 0:
        s2 = (
            f"All {payload.pending_boxes} sessions remain pending final review "
            f"({payload.passed_boxes} passed, {payload.failed_boxes} failed; "
            f"{payload.pass_rate_pct:.1f}% pass rate over {decided} decided boxes)."
        )
    else:
        s2 = (
            f"Final review outcomes recorded {payload.passed_boxes} passed and "
            f"{payload.failed_boxes} failed boxes ({payload.pass_rate_pct:.1f}% pass rate "
            f"across {decided} decided boxes), with {payload.pending_boxes} pending."
        )

    if payload.daily_outcomes:
        latest = payload.daily_outcomes[-1]
        latest_total = (
            int(latest.get("passed", 0))
            + int(latest.get("failed", 0))
            + int(latest.get("pending", 0))
        )
        s3 = (
            f"On {latest['date']}, {latest_total} sessions were logged "
            f"({int(latest.get('passed', 0))} passed, {int(latest.get('failed', 0))} failed, "
            f"{int(latest.get('pending', 0))} pending)."
        )
        return f"{s1} {s2} {s3}"

    return f"{s1} {s2}"


def _check_clause_metric_bindings(
    text_en: str,
    payload: TrendAggregatePayload,
) -> list[str]:
    """Verify explicit metric labels (passed/failed/pending/orders/sessions) match ``payload``."""
    reasons: list[str] = []
    daily_by_date: dict[str, dict[str, Any]] = {
        str(entry.get("date") or "").strip(): entry
        for entry in payload.daily_outcomes
        if str(entry.get("date") or "").strip()
    }

    # Split narrative into clauses so daily breakdowns (e.g. "On 2026-11-28, 2 boxes passed.")
    # validate against that day's record while overall clauses validate against aggregate totals.
    for raw_clause in re.split(r"[.;\n]+", text_en):
        clause = raw_clause.strip()
        if not clause:
            continue
        dates_in_clause = _ISO_DATE_RE.findall(clause)
        lowered = clause.casefold()
        is_single_day_clause = (
            len(dates_in_clause) == 1
            and dates_in_clause[0] in daily_by_date
            and not re.search(r"\b(?:from|between|across|total)\b", lowered)
        )
        scrubbed_clause = _ISO_DATE_RE.sub(" ", clause)
        pc = (payload.product_code or "").strip()
        if pc and pc != "ALL" and any(ch.isalpha() for ch in pc) and any(ch.isdigit() for ch in pc):
            scrubbed_clause = re.sub(rf"\b{re.escape(pc)}\b", " ", scrubbed_clause)

        if is_single_day_clause:
            day_entry = daily_by_date[dates_in_clause[0]]
            metric_targets = (
                (
                    "daily_passed",
                    int(day_entry.get("passed", 0)),
                    (
                        r"\b(\d+)\s+(?:box(?:es)?\s+)?passed\b",
                        r"\bpassed(?:\s+box(?:es)?)?(?:\s*(?::|=|of|at))?\s+(\d+)\b",
                    ),
                ),
                (
                    "daily_failed",
                    int(day_entry.get("failed", 0)),
                    (
                        r"\b(\d+)\s+(?:box(?:es)?\s+)?failed\b",
                        r"\bfailed(?:\s+box(?:es)?)?(?:\s*(?::|=|of|at))?\s+(\d+)\b",
                    ),
                ),
                (
                    "daily_pending",
                    int(day_entry.get("pending", 0)),
                    (
                        r"\b(\d+)\s+(?:box(?:es)?\s+)?pending\b",
                        r"\bpending(?:\s+box(?:es)?)?(?:\s*(?::|=|of|at))?\s+(\d+)\b",
                    ),
                ),
            )
        else:
            metric_targets = (
                (
                    "total_orders",
                    payload.total_orders,
                    (
                        r"\b(\d+)\s+(?:total\s+|active\s+)?orders?\b",
                        r"\borders?(?:\s*(?:total(?:ed|ing)?|of|:|=))?\s+(\d+)\b",
                    ),
                ),
                (
                    "reviewed_sessions",
                    payload.reviewed_sessions,
                    (
                        r"\b(\d+)\s+reviewed(?:\s+sessions?)?\b",
                        r"\breviewed(?:\s+sessions?)?(?:\s*(?::|=|of))?\s+(\d+)\b",
                    ),
                ),
                (
                    "total_sessions",
                    payload.total_sessions,
                    (
                        r"\b(\d+)\s+(?:(?:completed|inspection|total)\s+)?sessions?\b",
                        r"\bsessions?(?:\s*(?:recorded|completed|total(?:ed|ing)?|of|:|=))?\s+(\d+)\b",
                    ),
                ),
                (
                    "passed_boxes",
                    payload.passed_boxes,
                    (
                        r"\b(\d+)\s+(?:box(?:es)?\s+|lots?\s+)?passed\b",
                        r"\bpassed(?:\s+box(?:es)?)?(?:\s*(?::|=|of|at))?\s+(\d+)\b",
                    ),
                ),
                (
                    "failed_boxes",
                    payload.failed_boxes,
                    (
                        r"\b(\d+)\s+(?:box(?:es)?\s+|lots?\s+)?failed\b",
                        r"\bfailed(?:\s+box(?:es)?)?(?:\s*(?::|=|of|at))?\s+(\d+)\b",
                    ),
                ),
                (
                    "pending_boxes",
                    payload.pending_boxes,
                    (
                        r"\b(\d+)\s+(?:box(?:es)?\s+|lots?\s+)?pending\b",
                        r"\bpending(?:\s+box(?:es)?)?(?:\s*(?::|=|of|at))?\s+(\d+)\b",
                    ),
                ),
            )

        for metric_name, expected_val, patterns in metric_targets:
            for pat in patterns:
                for match in re.finditer(pat, scrubbed_clause, flags=re.IGNORECASE):
                    if metric_name == "total_sessions" and "reviewed" in match.group(0).casefold():
                        continue
                    observed = int(match.group(1))
                    if observed != expected_val:
                        reasons.append(f"metric_mismatch:{metric_name}:{observed}!={expected_val}")
    return reasons


def verify_summary_numbers_match_payload(
    text_en: str,
    payload: TrendAggregatePayload,
) -> tuple[bool, list[str]]:
    """Verify English text contains only numbers/dates grounded in ``payload``."""
    cleaned = unicodedata.normalize("NFC", (text_en or "").strip())
    if not cleaned:
        return False, ["empty_summary"]
    if len(cleaned) < 20:
        return False, ["summary_too_short"]

    reasons: list[str] = []
    if cleaned[0] in ("=", "+", "-", "@"):
        reasons.append("spreadsheet_formula_prefix")
    if _VIETNAMESE_CHAR_RE.search(cleaned):
        reasons.append("vietnamese_diacritics_detected")

    allowed_dates: set[str] = set()
    if payload.start_date:
        allowed_dates.add(payload.start_date.strip())
    if payload.end_date:
        allowed_dates.add(payload.end_date.strip())
    for entry in payload.daily_outcomes:
        day_val = str(entry.get("date") or "").strip()
        if day_val:
            allowed_dates.add(day_val)

    def _replace_iso_date(match: re.Match[str]) -> str:
        iso_date = match.group(0)
        if iso_date not in allowed_dates:
            reasons.append(f"unexpected_date:{iso_date}")
        return " "

    scrubbed = _ISO_DATE_RE.sub(_replace_iso_date, cleaned)

    # Allow an alphanumeric product identifier like "SKU-12" without flagging its code digits.
    pc = (payload.product_code or "").strip()
    if pc and pc != "ALL" and any(ch.isalpha() for ch in pc) and any(ch.isdigit() for ch in pc):
        scrubbed = re.sub(rf"\b{re.escape(pc)}\b", " ", scrubbed)

    decided = payload.passed_boxes + payload.failed_boxes
    rounded_rate = int(round(payload.pass_rate_pct))
    core_ints: set[int] = {
        payload.total_orders,
        payload.total_sessions,
        payload.reviewed_sessions,
        payload.passed_boxes,
        payload.failed_boxes,
        payload.pending_boxes,
        decided,
        rounded_rate,
    }
    valid_ints: set[int] = set(core_ints)
    for entry in payload.daily_outcomes:
        p_val = int(entry.get("passed", 0))
        f_val = int(entry.get("failed", 0))
        pend_val = int(entry.get("pending", 0))
        valid_ints.update((p_val, f_val, pend_val, p_val + f_val + pend_val))

    core_kpi_matches = 0
    for match in _NUMBER_TOKEN_RE.finditer(scrubbed):
        raw_tok = match.group(0)
        is_percent = raw_tok.endswith("%")
        num_str = raw_tok[:-1] if is_percent else raw_tok
        num_str_no_commas = num_str.replace(",", "")

        if is_percent:
            try:
                f_val = float(num_str_no_commas)
            except ValueError:
                reasons.append(f"unverified_number:{raw_tok}")
                continue
            matches_float = abs(f_val - payload.pass_rate_pct) <= 0.05
            matches_rounded = "." not in num_str_no_commas and int(num_str_no_commas) == rounded_rate
            if matches_float or matches_rounded:
                core_kpi_matches += 1
            else:
                reasons.append(f"unverified_number:{raw_tok}")
            continue

        if "." in num_str_no_commas:
            try:
                f_val = float(num_str_no_commas)
            except ValueError:
                reasons.append(f"unverified_number:{raw_tok}")
                continue
            if abs(f_val - payload.pass_rate_pct) <= 0.05:
                core_kpi_matches += 1
            elif f_val.is_integer() and int(f_val) in valid_ints:
                if int(f_val) in core_ints:
                    core_kpi_matches += 1
            else:
                reasons.append(f"unverified_number:{raw_tok}")
            continue

        try:
            i_val = int(num_str_no_commas)
        except ValueError:
            reasons.append(f"unverified_number:{raw_tok}")
            continue
        if i_val in valid_ints:
            if i_val in core_ints:
                core_kpi_matches += 1
        else:
            reasons.append(f"unverified_number:{raw_tok}")

    if core_kpi_matches < 2:
        reasons.append("insufficient_core_kpi_numbers")

    reasons.extend(_check_clause_metric_bindings(cleaned, payload))

    return (len(reasons) == 0), reasons


def _extract_chat_content(decoded: dict[str, Any]) -> str:
    choices = decoded.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("Missing 'choices' in local LLM response.")
    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("Invalid choice entry in local LLM response.")
    msg = first.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
        return msg["content"].strip()
    if isinstance(first.get("text"), str):
        return first["text"].strip()
    raise ValueError("Missing text content in local LLM response.")


def generate_english_trend_summary(
    payload: TrendAggregatePayload,
    *,
    endpoint_url: Optional[str] = None,
    model_name: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout_s: Optional[float] = 8.0,
    settings: Any = None,
) -> TrendSummaryResult:
    """Generate and verify an English trend summary via local LLM with safe fallback."""
    if payload.total_sessions == 0:
        return TrendSummaryResult(
            text_en=build_deterministic_trend_summary(payload),
            source="empty_dataset",
            verified_numbers=True,
            warning="",
            model="",
            latency_ms=0,
        )

    raw_url = _resolve_endpoint_url(endpoint_url)
    try:
        validated_url = _validate_local_endpoint_url(raw_url)
    except ValueError as exc:
        return TrendSummaryResult(
            text_en=build_deterministic_trend_summary(payload),
            source="deterministic_fallback",
            verified_numbers=True,
            warning=f"Blocked non-local LLM endpoint: {exc}",
            model="",
            latency_ms=0,
        )

    resolved_model = (
        (model_name or "").strip()
        or os.environ.get("AGROSCAN_TREND_LLM_MODEL", "").strip()
        or os.environ.get("AGROSCAN_LLAMA_MODEL", "").strip()
        or DEFAULT_TREND_LLM_MODEL
    )
    effective_timeout = _resolve_timeout_seconds(timeout_s, settings=settings)
    bearer_token = _resolve_bearer_token(api_key, validated_url)

    req_body = {
        "model": resolved_model,
        "temperature": 0,
        "max_tokens": 240,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You write concise English quality-inspection trend summaries in 2 to 3 sentences. "
                    "Use ONLY exact numbers and ISO YYYY-MM-DD dates present in the JSON payload. "
                    "Never invent, estimate, or alter any count, percentage, or date, and do not output Vietnamese."
                ),
            },
            {
                "role": "user",
                "content": (
                    "Summarize this AgroScan inspection aggregate JSON in 2-3 clear English sentences, "
                    "explicitly citing exact total_sessions, total_orders, passed_boxes, failed_boxes, "
                    "pending_boxes, and pass_rate_pct:\n"
                    + json.dumps(asdict(payload), ensure_ascii=True)
                ),
            },
        ],
    }

    headers = {"Content-Type": "application/json"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"

    req = urllib.request.Request(
        validated_url,
        data=json.dumps(req_body).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    started = time.perf_counter()
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )
        with opener.open(req, timeout=effective_timeout) as resp:
            raw_text = resp.read().decode("utf-8")
        decoded = json.loads(raw_text)
        if not isinstance(decoded, dict):
            raise ValueError("Response JSON root must be an object.")
        candidate_text = _extract_chat_content(decoded)
    except (
        socket.timeout,
        TimeoutError,
        urllib.error.URLError,
        urllib.error.HTTPError,
        OSError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
        return TrendSummaryResult(
            text_en=build_deterministic_trend_summary(payload),
            source="deterministic_fallback",
            verified_numbers=True,
            warning=f"Local LLM unavailable ({exc}); using verified deterministic summary.",
            model="",
            latency_ms=elapsed_ms,
        )

    elapsed_ms = max(1, int((time.perf_counter() - started) * 1000))
    resp_model = str(decoded.get("model") or resolved_model)

    is_valid, reasons = verify_summary_numbers_match_payload(candidate_text, payload)
    if not is_valid:
        return TrendSummaryResult(
            text_en=build_deterministic_trend_summary(payload),
            source="deterministic_fallback",
            verified_numbers=True,
            warning=(
                "Local LLM summary failed numeric verification "
                f"({', '.join(reasons)}); using verified deterministic summary."
            ),
            model=resp_model,
            latency_ms=elapsed_ms,
        )

    return TrendSummaryResult(
        text_en=candidate_text,
        source="local_llm",
        verified_numbers=True,
        warning="",
        model=resp_model,
        latency_ms=elapsed_ms,
    )
