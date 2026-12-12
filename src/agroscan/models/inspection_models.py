"""Domain models for the AgroScan inspection workflow.

Defines all shared dataclasses and enumerations used across UI, services,
and (future) AI integration layers. No UI or PySide6 dependency here.

Structure (D-019, D-022): an ``Order`` groups many boxes; each box carries
its own QR code ``AGS:<order_code>-<box_no>/<total>`` and is inspected in
one or more ``InspectionSession`` (re-inspection creates a new session, D-021).
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional

from agroscan.models.vlm_models import VlmAnalysis


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class SessionStatus(Enum):
    """Vòng đời của một phiên kiểm tra hộp (D-020)."""

    IN_PROGRESS    = "In Progress"
    PENDING_REVIEW = "Pending Review"
    COMPLETED      = "Completed"


class AiRecommendation(Enum):
    """Đề xuất do hệ thống (YOLO + rule engine) đưa ra — chưa phải kết luận."""

    PASS         = "Pass"
    FAIL         = "Fail"
    NEEDS_REVIEW = "Needs Review"


class ReviewerDecision(Enum):
    """Quyết định cuối cùng của reviewer (bước 7)."""

    PASS       = "Pass"
    FAIL       = "Fail"
    RE_INSPECT = "Re-inspect"


class BoxZone(Enum):
    """Bề mặt / góc chụp của hộp để đánh giá độ phủ toàn hộp (3.4.5.1)."""

    TOP    = "top"
    LEFT   = "left"
    RIGHT  = "right"
    BOTTOM = "bottom"
    INNER  = "inner"


#: 4 bề mặt bắt buộc để đạt 100% độ phủ toàn bộ hộp (INNER là góc bổ sung).
REQUIRED_COVERAGE_ZONES: tuple[BoxZone, ...] = (
    BoxZone.TOP,
    BoxZone.LEFT,
    BoxZone.RIGHT,
    BoxZone.BOTTOM,
)


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


@dataclass
class DefectCriterion:
    """Ngưỡng cho một loại lỗi của sản phẩm (D-023). Cấu hình, không hardcode."""

    defect_class: str          # Ví dụ: "bruised", "rotten"
    max_ratio:    float        # 0.0 – 1.0; vượt ngưỡng → đề xuất Fail
    is_critical:  bool = False # Có là đề xuất Fail ngay
    operator: str = "gt"


@dataclass
class Product:
    """Loại sản phẩm, gắn với model YOLO chuyên hóa riêng (D-024)."""

    code:           str
    name:           str
    category:       str
    model_file:     str                       # Ví dụ: "banana_defect.onnx"
    detect_classes: list[str]                 # Lớp YOLO model trả về
    criteria:       list[DefectCriterion] = field(default_factory=list)
    min_objects:    int   = 5                 # Ít hơn → Needs Review
    min_confidence: float = 0.60              # Thấp hơn → Needs Review


@dataclass
class Order:
    """Đơn hàng — chỉ là nhóm hộp, không có kết quả đạt/không đạt riêng (D-022)."""

    order_code:        str
    product:           Product
    supplier:          str
    total_boxes:       int
    expected_quantity: Optional[int]
    created_at:        datetime = field(default_factory=datetime.now)
    lot_id: Optional[int] = None
    lot_code: Optional[str] = None
    lot_outcome: Optional[str] = None
    decision_version: Optional[int] = None
    sampling_recommendation: Optional[str] = None
    override_reason: Optional[str] = None
    signed_attempts: tuple[str, ...] = ()
    sampled_boxes: Optional[tuple[int, ...]] = None


# ---------------------------------------------------------------------------
# Box code (D-019)
# ---------------------------------------------------------------------------


_BOX_CODE_PATTERN = re.compile(
    r"^AGS:(?P<order>[A-Z0-9][A-Z0-9_:-]*)-(?P<box>\d{1,4})/(?P<total>\d{1,4})$"
)


@dataclass(frozen=True)
class BoxCode:
    """Mã QR nội bộ của một hộp: ``AGS:<order_code>-<box_no>/<total>``."""

    order_code:  str
    box_number:  int
    total_boxes: int

    @classmethod
    def parse(cls, text: str) -> "BoxCode":
        """Phân tích chuỗi quét được thành BoxCode.

        Raises:
            ValueError: Nếu chuỗi sai định dạng hoặc số hộp không hợp lệ.
        """
        match = _BOX_CODE_PATTERN.match(text.strip().upper())
        if not match:
            raise ValueError(
                "Invalid box code format. Expected AGS:<ORDER>-<BOX>/<TOTAL>, "
                "e.g. AGS:DH00123-03/10."
            )
        box   = int(match.group("box"))
        total = int(match.group("total"))
        if total < 1 or not 1 <= box <= total:
            raise ValueError(f"Box number {box} is out of range 1–{total}.")
        return cls(match.group("order"), box, total)

    @property
    def text(self) -> str:
        """Chuỗi chuẩn hóa, dùng để in QR và hiển thị."""
        width = max(2, len(str(self.total_boxes)))
        return (
            f"AGS:{self.order_code}-"
            f"{self.box_number:0{width}d}/{self.total_boxes:0{width}d}"
        )

    def __str__(self) -> str:
        return self.text


# ---------------------------------------------------------------------------
# Inspection session
# ---------------------------------------------------------------------------


@dataclass
class InspectionSession:
    """Một lần kiểm tra của một hộp (bước 3 → 6)."""

    session_id: str
    box_code:   BoxCode
    order:      Order
    inspector:  str                 # username của inspector đang đăng nhập
    station:    str
    status:     SessionStatus = SessionStatus.IN_PROGRESS
    notes:      str = ""
    started_at: datetime = field(default_factory=datetime.now)

    @property
    def product(self) -> Product:
        return self.order.product


@dataclass(frozen=True)
class DetectedUnit:
    x: int
    y: int
    width: int
    height: int
    label: str
    confidence: float


@dataclass
class EvidenceImage:
    """Ảnh tĩnh làm bằng chứng gốc (D-026, 3.3.5.6).

    ``sha256`` và ``relative_path`` để trống cho tới khi có tầng lưu trữ SMB.
    Mỗi ảnh thuộc một ``batch_no`` (mặc định 1); mỗi batch có tối đa một ảnh đếm
    chính thức ``is_count_image = True`` để tránh đếm trùng vật thể giữa các góc chụp.
    """

    captured_at:     datetime = field(default_factory=datetime.now)
    is_auto_capture: bool = False
    relative_path:   str = ""
    sha256:          str = ""
    width_px: int = 0
    height_px: int = 0
    source_kind: str = "camera"
    demo_image: bool = False
    model_file: str = ""
    units: list[DetectedUnit] = field(default_factory=list)
    zone: Optional[BoxZone] = None
    batch_no: int = 1
    is_count_image: bool = False
    coverage_note: str = ""
    fallback_detection: Optional["DetectionResult"] = None
    defect_classification_available: bool = True
    annotated_key: str = ""
    storage_backend: str = "local_smb"
    minio_version_id: str = ""


@dataclass(frozen=True)
class BoxCoverageStatus:
    """Trạng thái độ phủ toàn bộ hộp (Whole-Box Coverage, 3.4.5.1)."""

    required_zones: tuple[BoxZone, ...]
    captured_zones: frozenset[BoxZone]
    total_images:   int

    @property
    def covered_required(self) -> int:
        return sum(1 for z in self.required_zones if z in self.captured_zones)

    @property
    def missing_zones(self) -> list[BoxZone]:
        return [z for z in self.required_zones if z not in self.captured_zones]

    @property
    def percentage(self) -> float:
        if not self.required_zones:
            return 100.0
        return round((self.covered_required / len(self.required_zones)) * 100.0, 1)

    @property
    def is_complete(self) -> bool:
        return len(self.missing_zones) == 0


def compute_box_coverage(
    evidence: list[EvidenceImage],
    required_zones: tuple[BoxZone, ...] = REQUIRED_COVERAGE_ZONES,
) -> BoxCoverageStatus:
    """Tính độ phủ bề mặt hộp từ danh sách ảnh bằng chứng đã chụp."""
    captured = frozenset(
        ev.zone if isinstance(ev.zone, BoxZone) else BoxZone(str(ev.zone).lower())
        for ev in evidence if ev.zone is not None
    )
    return BoxCoverageStatus(
        required_zones=required_zones,
        captured_zones=captured,
        total_images=len(evidence),
    )


@dataclass
class DetectionResult:
    """Kết quả YOLO tính trên ảnh tĩnh — nguồn số liệu chính thức (D-026).

    Trong giai đoạn UI shell, ``is_simulated`` luôn là ``True``.
    """

    total_objects:   int
    class_counts:    dict[str, int]   # Ví dụ: {"fresh": 21, "bruised": 3}
    mean_confidence: float            # 0.0 – 1.0
    is_simulated:    bool = True
    defect_classification_available: bool = True

    def ratio(self, defect_class: str) -> float:
        """Tỷ lệ của một lớp trên tổng số quả phát hiện được."""
        if self.total_objects == 0:
            return 0.0
        return self.class_counts.get(defect_class, 0) / self.total_objects


@dataclass(frozen=True)
class BatchCountSummary:
    """Tổng hợp số lượng vật thể theo từng batch vật lý trong phiên kiểm tra (3.3.5.6)."""

    batch_no: int
    total_images: int
    has_count_image: bool
    count_image_index: Optional[int]
    total_objects: int
    class_counts: dict[str, int]
    mean_confidence: float
    coverage_note: str = ""
    is_simulated: bool = True
    defect_classification_available: bool = True


def resolve_batch_count_image(batch_items: list[tuple[int, EvidenceImage]]) -> Optional[tuple[int, EvidenceImage]]:
    """Chọn ảnh đếm đại diện của một batch.

    Ưu tiên ảnh được đánh dấu rõ ``is_count_image=True`` (lấy ảnh mới nhất nếu có nhiều);
    nếu chưa đánh dấu rõ thì lùi về ảnh cuối cùng có kết quả phát hiện hoặc ảnh cuối của batch.
    """
    if not batch_items:
        return None
    explicit = [(idx, ev) for idx, ev in batch_items if ev.is_count_image]
    if explicit:
        return explicit[-1]
    with_det = [(idx, ev) for idx, ev in batch_items if ev.units or ev.fallback_detection is not None]
    if with_det:
        return with_det[-1]
    return batch_items[-1]


def summarize_batches(
    evidence: list[EvidenceImage],
    total_batches: int = 1,
    batch_notes: Optional[dict[int, str]] = None,
) -> list[BatchCountSummary]:
    """Tổng hợp danh sách ``BatchCountSummary`` cho các batch ``1..N`` của hộp."""
    grouped: dict[int, list[tuple[int, EvidenceImage]]] = {}
    max_batch = max(1, int(total_batches))
    for idx, ev in enumerate(evidence):
        b_no = max(1, int(ev.batch_no or 1))
        max_batch = max(max_batch, b_no)
        grouped.setdefault(b_no, []).append((idx, ev))

    notes_map = batch_notes or {}
    summaries: list[BatchCountSummary] = []
    for b_no in range(1, max_batch + 1):
        items = grouped.get(b_no, [])
        chosen = resolve_batch_count_image(items)
        note = notes_map.get(b_no, "")
        if not note:
            for _, ev in reversed(items):
                if ev.coverage_note:
                    note = ev.coverage_note
                    break
        if chosen is None:
            summaries.append(
                BatchCountSummary(
                    batch_no=b_no,
                    total_images=0,
                    has_count_image=False,
                    count_image_index=None,
                    total_objects=0,
                    class_counts={},
                    mean_confidence=0.0,
                    coverage_note=note,
                    is_simulated=True,
                )
            )
            continue

        c_idx, c_ev = chosen
        if c_ev.units:
            counts: dict[str, int] = {}
            for u in c_ev.units:
                counts[u.label] = counts.get(u.label, 0) + 1
            total_obj = len(c_ev.units)
            mean_conf = sum(u.confidence for u in c_ev.units) / total_obj
            sim_flag = not bool(c_ev.model_file)
            defect_avail = bool(c_ev.defect_classification_available)
        elif c_ev.fallback_detection is not None:
            counts = dict(c_ev.fallback_detection.class_counts)
            total_obj = c_ev.fallback_detection.total_objects
            mean_conf = c_ev.fallback_detection.mean_confidence
            sim_flag = c_ev.fallback_detection.is_simulated
            defect_avail = bool(c_ev.fallback_detection.defect_classification_available)
        else:
            counts = {}
            total_obj = 0
            mean_conf = 0.0
            sim_flag = bool(c_ev.demo_image or not c_ev.model_file)
            defect_avail = bool(c_ev.defect_classification_available)

        has_explicit = any(ev.is_count_image for _, ev in items) or total_obj > 0
        summaries.append(
            BatchCountSummary(
                batch_no=b_no,
                total_images=len(items),
                has_count_image=has_explicit,
                count_image_index=c_idx,
                total_objects=total_obj,
                class_counts=counts,
                mean_confidence=mean_conf,
                coverage_note=note,
                is_simulated=sim_flag,
                defect_classification_available=defect_avail,
            )
        )
    return summaries


def aggregate_batch_detections(
    evidence: list[EvidenceImage],
    total_batches: int = 1,
) -> DetectionResult:
    """Cộng dồn kết quả đếm từ ảnh đếm đại diện của tất cả các batch trong hộp (3.3.5.6)."""
    summaries = summarize_batches(evidence, total_batches=total_batches)
    merged_counts: dict[str, int] = {}
    total_objects = 0
    weighted_conf = 0.0
    any_simulated = False
    any_counted = False
    all_defect_available = True

    for s in summaries:
        if s.total_images == 0:
            continue
        any_counted = True
        any_simulated = any_simulated or s.is_simulated
        all_defect_available = all_defect_available and s.defect_classification_available
        total_objects += s.total_objects
        weighted_conf += s.mean_confidence * s.total_objects
        for cls, cnt in s.class_counts.items():
            merged_counts[cls] = merged_counts.get(cls, 0) + cnt

    mean_conf = (weighted_conf / total_objects) if total_objects > 0 else 0.0
    return DetectionResult(
        total_objects=total_objects,
        class_counts=merged_counts,
        mean_confidence=round(mean_conf, 4),
        is_simulated=(any_simulated or not any_counted),
        defect_classification_available=all_defect_available,
    )


@dataclass
class QualityAssessmentResult:
    """Kết quả đánh giá của Python rule engine (D-023, bước 6)."""

    recommendation: AiRecommendation
    reasons:        list[str]
    defect_ratios:  dict[str, float]
    is_simulated:   bool = True


@dataclass
class ReviewRecord:
    """Xác nhận của reviewer (bước 7)."""

    decision:    ReviewerDecision
    reviewer:    str
    notes:       str = ""
    reviewed_at: datetime = field(default_factory=datetime.now)


@dataclass
class AttributedNote:
    """Ghi chú định danh gắn tác giả, vai trò và dấu thời gian (3.4.5.9)."""

    author:     str
    role:       str
    text:       str
    created_at: datetime = field(default_factory=datetime.now)
    note_id:    str = ""


@dataclass
class AuditEvent:
    """One chronological event in the inspection or lot Audit Trail (3.4.5.7, 3.4.5.9)."""

    action:      str
    actor:       str
    role:        str
    timestamp:   datetime = field(default_factory=datetime.now)
    details:     str = ""
    target_type: str = ""
    target_key:  str = ""
    lot_code:    str = ""
    order_code:  str = ""
    outcome:     str = ""
    event_id:    str = ""


@dataclass
class InspectionRecord:
    """Toàn bộ kết quả của một phiên, từ lúc gửi duyệt đến khi reviewer xác nhận."""

    session:          InspectionSession
    evidence:         list[EvidenceImage]
    detection:        DetectionResult
    assessment:       QualityAssessmentResult
    deep_analysis:    Optional[VlmAnalysis] = None   # Kết quả Qwen-VL schema 1.0 (nếu có)
    review:           Optional[ReviewRecord] = None
    attributed_notes: list[AttributedNote] = field(default_factory=list)
    audit_trail:      list[AuditEvent] = field(default_factory=list)
    version:          int = 1
    whole_box_confirmed: bool = False
    manual_fallback_reason: str = ""
    retryable_error: Optional[str] = None
    previous_session_id: Optional[str] = None

    @property
    def session_id(self) -> str:
        return self.session.session_id

    @property
    def status(self) -> SessionStatus:
        return self.session.status

    @property
    def coverage(self) -> BoxCoverageStatus:
        return compute_box_coverage(self.evidence)

    @property
    def batches(self) -> list[BatchCountSummary]:
        return summarize_batches(self.evidence)


@dataclass
class OrderSummary:
    """Tổng hợp cấp đơn hàng / lô theo mẫu từ kết quả từng hộp (D-022, 3.4.5.2)."""

    order:      Order
    passed:     int = 0
    failed:     int = 0
    pending:    int = 0   # Pending Review hoặc Re-inspect
    remaining:  int = 0   # Chưa kiểm tra
    reinspect:  int = 0   # Số hộp được yêu cầu kiểm tra lại (tách riêng cho Dashboard)

    required_boxes: Optional[int] = None
    in_progress:    int = 0

    @property
    def sample_size(self) -> int:
        return self.order.total_boxes if self.required_boxes is None else self.required_boxes

    @property
    def completion_rate(self) -> float:
        if self.sample_size <= 0:
            return 0.0
        return round(((self.passed + self.failed) / self.sample_size) * 100.0, 1)

    @property
    def text(self) -> str:
        """Human-readable summary reflecting AQL sample slots when configured (DB v1.2)."""
        if self.required_boxes is not None:
            if self.required_boxes == 0:
                return f"Plan unlocked ({self.order.total_boxes} declared boxes)"
            parts = [
                f"{self.passed}/{self.sample_size} sample slots passed",
                f"{max(0, self.pending - self.reinspect)} pending",
                f"{self.failed} failed",
            ]
            if self.reinspect:
                parts.append(f"{self.reinspect} re-inspect")
            if self.in_progress:
                parts.append(f"{self.in_progress} draft")
            if self.order.lot_outcome:
                suffix = " (exception)" if self.order.override_reason else ""
                parts.append(f"Lot: {self.order.lot_outcome}{suffix}")
            return ", ".join(parts)
        return (
            f"{self.passed}/{self.order.total_boxes} boxes passed, "
            f"{self.pending} pending, {self.failed} failed"
        )


@dataclass
class DatabaseReportSnapshot:
    """Structured Database Design v1.2 snapshot for Reports UI, PDF, and Excel exports."""

    backend_mode: str = "PostgreSQL v1.2"
    schema_name: str = "agroscan"
    table_counts: list[tuple[str, str, int, str]] = field(default_factory=list)
    lot_rows: list[dict[str, object]] = field(default_factory=list)
    selection_rows: list[dict[str, object]] = field(default_factory=list)
    attempt_rows: list[dict[str, object]] = field(default_factory=list)
    evidence_rows: list[dict[str, object]] = field(default_factory=list)
    catalog_rule_rows: list[dict[str, object]] = field(default_factory=list)
    sampling_rule_rows: list[dict[str, object]] = field(default_factory=list)
    decision_rows: list[dict[str, object]] = field(default_factory=list)
    user_rows: list[dict[str, object]] = field(default_factory=list)
    audit_rows: list[dict[str, object]] = field(default_factory=list)


@dataclass
class LotDecisionRecord:
    """Signed final lot decision (Database Design v1.2 ``lot_decisions``, US21/US23/US31)."""

    decision_id: int
    order_code: str
    lot_code: str
    version: int
    signer: str
    outcome: str                    # 'approve' | 'reject'
    recommendation: str             # 'approve' | 'reject'
    reason: str
    override_reason: str = ""
    lot_id: Optional[int] = None
    product_code: str = ""
    product_name: str = ""
    supplier: str = ""
    declared_boxes: int = 0
    plan_version: int = 1
    sample_n: int = 0
    defective_d: int = 0
    ac: int = 0
    re: int = 1
    box_ids: list[str] = field(default_factory=list)
    manifest_bytes: bytes = b""
    manifest_sha256: str = ""
    signature: bytes = b""
    signature_sha256: str = ""
    certificate_der: bytes = b""
    certificate_fingerprint: str = ""
    signed_at: datetime = field(default_factory=datetime.now)
    verified: bool = False
    verification_detail: str = ""
    is_test_certificate: bool = True
    demo_provenance: bool = False
    manifest_dict: dict[str, object] = field(default_factory=dict)


@dataclass
class ExportAuditEntry:
    """Structured export audit log record (US31/US32, 3.5.5.4/3.5.5.5)."""

    exported_at: datetime
    fmt: str
    file_path: str
    filter_summary: str
    exporter: str = "system"
    version: str = "v1.2"
    file_sha256: str = ""
    lot_code: str = ""
    status: str = "success"
    error: str = ""
