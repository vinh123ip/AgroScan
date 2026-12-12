"""Bilingual Internationalization (i18n) Service — English & Vietnamese (3.4.5.2).

Provides instant, zero-restart EN <-> VI switching across all AgroScan desktop screens
via a central ``LanguageManager`` Qt signal (``language_changed``).
Defaults to English (``"en"``) to preserve backward compatibility with all existing specs.
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QObject, Signal

SUPPORTED_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("en", "English (EN)"),
    ("vi", "Tiếng Việt (VI)"),
)

_TRANSLATIONS: dict[str, dict[str, str]] = {
    # Navigation & Sections
    "nav.section.OPERATIONS": {"en": "OPERATIONS", "vi": "VẬN HÀNH"},
    "nav.section.RECORDS": {"en": "RECORDS", "vi": "HỒ SƠ & BÁO CÁO"},
    "nav.section.ADMINISTRATION": {"en": "ADMINISTRATION", "vi": "QUẢN TRỊ"},
    "nav.page.dashboard": {"en": "Dashboard", "vi": "Tổng quan"},
    "nav.page.box_intake": {"en": "Box Intake", "vi": "Tiếp nhận hộp"},
    "nav.page.review_queue": {"en": "Review Queue", "vi": "Hàng đợi duyệt"},
    "nav.page.inspection_history": {"en": "Inspection History", "vi": "Lịch sử kiểm định"},
    "nav.page.reports": {"en": "Reports", "vi": "Báo cáo"},
    "nav.page.data_import": {"en": "Data Import", "vi": "Nhập dữ liệu"},
    "nav.page.catalog": {"en": "Catalog & Criteria", "vi": "Danh mục & Tiêu chí"},
    "nav.page.users": {"en": "Users", "vi": "Người dùng"},
    "nav.page.settings": {"en": "Settings", "vi": "Cài đặt"},
    "nav.page.live_inspection": {"en": "Live Inspection", "vi": "Kiểm định trực tiếp"},
    "nav.page.assessment_result": {"en": "Assessment Result", "vi": "Kết quả đánh giá"},

    # Header & Global
    "header.brand_subtitle": {"en": "INSPECTION WORKSTATION", "vi": "TRẠM KIỂM ĐỊNH NÔNG SẢN"},
    "header.session_active": {"en": "●  SESSION ACTIVE", "vi": "●  PHIÊN HOẠT ĐỘNG"},
    "header.session_expired": {"en": "✖  SESSION EXPIRED", "vi": "✖  PHIÊN HẾT HẠN"},
    "header.logout": {"en": "Logout", "vi": "Đăng xuất"},
    "header.notifications_tooltip": {"en": "Notifications", "vi": "Thông báo"},
    "header.language_tooltip": {"en": "Switch display language (English / Vietnamese)", "vi": "Chuyển ngôn ngữ hiển thị (Tiếng Anh / Tiếng Việt)"},
    "header.breadcrumb_home_tooltip": {"en": "Go to Dashboard (Home)", "vi": "Về trang Tổng quan (Trang chủ)"},
    "header.breadcrumb_nav_tooltip": {"en": "Go to {page}", "vi": "Đi tới {page}"},
    "header.loading_page": {"en": "Loading {page}…", "vi": "Đang tải {page}…"},
    "sidebar.account": {"en": "Account", "vi": "Tài khoản"},
    "sidebar.account_tooltip": {"en": "Account options", "vi": "Tùy chọn tài khoản"},

    # Domain Enum Labels
    "status.In Progress": {"en": "In Progress", "vi": "Đang kiểm định"},
    "status.Pending Review": {"en": "Pending Review", "vi": "Chờ phê duyệt"},
    "status.Completed": {"en": "Completed", "vi": "Hoàn tất"},
    "decision.Pass": {"en": "Pass", "vi": "Đạt chuẩn"},
    "decision.Fail": {"en": "Fail", "vi": "Không đạt"},
    "decision.Re-inspect": {"en": "Re-inspect", "vi": "Kiểm tra lại"},
    "rec.Pass": {"en": "Pass", "vi": "Đạt"},
    "rec.Fail": {"en": "Fail", "vi": "Lỗi"},
    "rec.Needs Review": {"en": "Needs Review", "vi": "Cần kiểm duyệt"},
    "role.Admin": {"en": "Admin", "vi": "Quản trị viên"},
    "role.Inspector": {"en": "Inspector", "vi": "Kiểm định viên"},
    "role.Reviewer": {"en": "Reviewer", "vi": "Người phê duyệt"},

    # Box Zones (Whole-Box Coverage)
    "zone.top": {"en": "Top Surface", "vi": "Mặt trên"},
    "zone.left": {"en": "Left Side", "vi": "Mặt trái"},
    "zone.right": {"en": "Right Side", "vi": "Mặt phải"},
    "zone.bottom": {"en": "Bottom", "vi": "Mặt đáy"},
    "zone.inner": {"en": "Inner Layer", "vi": "Lớp trong"},
    "zone.short.top": {"en": "Top", "vi": "Trên"},
    "zone.short.left": {"en": "Left", "vi": "Trái"},
    "zone.short.right": {"en": "Right", "vi": "Phải"},
    "zone.short.bottom": {"en": "Bottom", "vi": "Đáy"},
    "zone.short.inner": {"en": "Inner", "vi": "Trong"},

    # Dashboard (3.4.5.2)
    "dashboard.title": {"en": "Dashboard", "vi": "Tổng quan"},
    "dashboard.subtitle": {"en": "", "vi": ""},
    "dashboard.kpi.today": {"en": "INSPECTED TODAY", "vi": "KIỂM ĐỊNH HÔM NAY"},
    "dashboard.kpi.today_note": {"en": "{total} total", "vi": "Tổng cộng {total} phiên"},
    "dashboard.kpi.pending": {"en": "PENDING REVIEW", "vi": "CHỜ PHÊ DUYỆT"},
    "dashboard.kpi.pending_note": {"en": "{reinspect} re-inspect", "vi": "{reinspect} kiểm tra lại"},
    "dashboard.kpi.passed": {"en": "PASSED", "vi": "ĐẠT CHUẨN"},
    "dashboard.kpi.failed": {"en": "FAILED", "vi": "KHÔNG ĐẠT"},
    "dashboard.kpi.confirmed": {"en": "Confirmed", "vi": "Đã xác nhận"},
    "dashboard.review_status_section": {"en": "Review Status Breakdown", "vi": "Phân bổ Trạng thái Kiểm duyệt"},
    "dashboard.review_status.pending": {"en": "Pending First Review: {n}", "vi": "Chờ duyệt lần đầu: {n}"},
    "dashboard.review_status.reinspect": {"en": "Re-inspect: {n}", "vi": "Kiểm tra lại: {n}"},
    "dashboard.review_status.passed": {"en": "Approved (Pass): {n}", "vi": "Đã duyệt (Đạt): {n}"},
    "dashboard.review_status.failed": {"en": "Rejected (Fail): {n}", "vi": "Từ chối (Lỗi): {n}"},
    "dashboard.order_progress_section": {"en": "Order Progress & Review Status", "vi": "Tiến độ Đơn hàng & Trạng thái Duyệt"},
    "dashboard.recent_section": {"en": "Recent Activity", "vi": "Hoạt động Gần đây"},
    "dashboard.col.order": {"en": "Order", "vi": "Mã đơn"},
    "dashboard.col.product": {"en": "Product", "vi": "Sản phẩm"},
    "dashboard.col.supplier": {"en": "Supplier", "vi": "Nhà cung cấp"},
    "dashboard.col.progress": {"en": "Progress", "vi": "Tiến độ"},
    "dashboard.col.passed": {"en": "Passed", "vi": "Đạt"},
    "dashboard.col.failed": {"en": "Failed", "vi": "Lỗi"},
    "dashboard.col.pending": {"en": "Pending", "vi": "Chờ duyệt"},
    "dashboard.col.reinspect": {"en": "Re-inspect", "vi": "Kiểm tra lại"},
    "dashboard.col.remaining": {"en": "Remaining", "vi": "Chưa kiểm"},
    "dashboard.col.completion": {"en": "Completion", "vi": "Hoàn thành"},
    "dashboard.col.session": {"en": "Session", "vi": "Mã phiên"},
    "dashboard.col.box": {"en": "Box", "vi": "Mã hộp"},
    "dashboard.col.status": {"en": "Status", "vi": "Trạng thái"},
    "dashboard.col.result": {"en": "Result", "vi": "Kết quả"},
    "dashboard.col.started": {"en": "Started", "vi": "Bắt đầu"},

    # Live Inspection & Whole-Box Coverage (3.4.5.1)
    "live.title": {"en": "Live Inspection", "vi": "Kiểm định trực tiếp"},
    "live.coverage.title": {"en": "Whole-Box Coverage", "vi": "Độ phủ toàn bộ hộp"},
    "live.coverage.active_side": {"en": "Capture Side:", "vi": "Góc chụp:"},
    "live.coverage.auto_advance": {"en": "Auto-advance side", "vi": "Tự chuyển góc tiếp"},
    "detail.audit_filter": {"en": "Filter timeline by actor, action or date", "vi": "Lọc nhật ký theo người, hành động hoặc ngày"},
    "dashboard.lot_decision": {"en": "Lot Decision", "vi": "Kết luận lô"},
    "dashboard.exception": {"en": "Exception", "vi": "Ngoại lệ"},
    "live.import": {"en": "Import", "vi": "Nhập ảnh"},
    "live.import_preview.title": {"en": "Preview Imported Image", "vi": "Xem trước ảnh nhập"},
    "live.import_preview.hint": {
        "en": "Confirm OK to display this image on the inspection feed.",
        "vi": "Bấm OK để hiển thị ảnh này lên khung hình kiểm định chính.",
    },
    "common.ok": {"en": "OK", "vi": "OK"},
    "common.save": {"en": "Save", "vi": "Lưu"},
    "capture.save_title": {"en": "Save Captured Image", "vi": "Lưu ảnh đã chụp"},
    "capture.save_hint": {
        "en": "Choose the box side this image belongs to, then press Save.",
        "vi": "Chọn mặt hộp tương ứng với ảnh này rồi bấm Lưu.",
    },
    "common.cancel": {"en": "Cancel", "vi": "Hủy"},
    "common.close": {"en": "Close", "vi": "Đóng"},
    "main.action_exit": {"en": "Exit", "vi": "Thoát ứng dụng"},
    "main.action_logout": {"en": "Log Out", "vi": "Đăng xuất"},
    "main.discard_on_action": {
        "en": "Session {session} for box {box} has not been submitted and will be discarded. {action} anyway?",
        "vi": "Phiên {session} của thùng {box} chưa được gửi duyệt và sẽ bị hủy. Bạn vẫn muốn {action}?",
    },
    "evidence.details_btn": {"en": "Details", "vi": "Chi tiết"},
    "evidence.click_to_close": {"en": "Click anywhere to close", "vi": "Bấm vào bất kỳ đâu để đóng"},
    "evidence.integrity_verified": {"en": "✓ Verified (SHA-256 matches)", "vi": "✓ Đã xác minh (SHA-256 khớp)"},
    "evidence.integrity_mismatch": {"en": "⚠ Hash mismatch", "vi": "⚠ Hash không khớp"},
    "evidence.integrity_missing": {"en": "⚠ File missing", "vi": "⚠ Không tìm thấy tệp"},
    "evidence.integrity_unreachable": {"en": "⚠ Storage unreachable", "vi": "⚠ Không kết nối được kho ảnh"},
    "evidence.integrity_unsaved": {"en": "Not saved to disk", "vi": "Chưa lưu vào đĩa"},
    "evidence.view_original": {"en": "Original (SHA-256)", "vi": "Ảnh gốc (SHA-256)"},
    "evidence.view_annotated": {"en": "Annotated (AI Boxes)", "vi": "Ảnh có khung AI"},
    "evidence.more_tile": {"en": "+{n} more", "vi": "+{n} ảnh"},
    "evidence.more_tile_hint": {"en": "Show all {total}", "vi": "Xem cả {total} ảnh"},
    "evidence.show_fewer": {"en": "Show fewer images", "vi": "Thu gọn ảnh"},
    "evidence.click_to_view": {"en": "EVIDENCE IMAGES · CLICK TO VIEW", "vi": "ẢNH BẰNG CHỨNG · BẤM ĐỂ XEM"},
    "detail.more_details": {"en": "More details →", "vi": "Xem chi tiết →"},
    "detail.fewer_details": {"en": "Fewer details ↑", "vi": "Thu gọn ↑"},
    "detail.tab_evidence": {"en": "Evidence", "vi": "Bằng chứng"},
    "detail.tab_audit": {"en": "Audit & notes", "vi": "Nhật ký & ghi chú"},
    "detail.objects_summary": {"en": "{n} objects · {clear} clear", "vi": "{n} vật thể · {clear} đạt"},
    "detail.objects_summary_issues": {"en": "{n} objects · {clear} clear · {issues}", "vi": "{n} vật thể · {clear} đạt · {issues}"},
    "review.lot_open_btn": {"en": "Open lot signing →", "vi": "Mở ký lô →"},
    "review.lot_card_hint": {"en": "{lot} · {done}/{total}", "vi": "{lot} · {done}/{total}"},
    "review.lot_dialog_title": {"en": "Lot finalization and digital signature", "vi": "Chốt lô và ký số"},
    "review.reason_placeholder": {"en": "Reason (required if overriding AI or re-inspect)...", "vi": "Lý do (bắt buộc nếu khác AI hoặc kiểm lại)..."},
    "review.col_box": {"en": "Box", "vi": "Hộp"},
    "review.col_product": {"en": "Product", "vi": "Sản phẩm"},
    "review.col_ai": {"en": "AI", "vi": "AI"},
    "review.lot_mini_title": {"en": "Lot signing", "vi": "Ký lô"},
    "review.lot_unsigned_short": {"en": "Unsigned", "vi": "Chưa ký"},
    "evidence.details_title": {"en": "Evidence Details by Side", "vi": "Chi tiết ảnh bằng chứng theo góc chụp"},
    "evidence.no_zone_image": {
        "en": "No evidence image captured for {zone} yet.",
        "vi": "Chưa có ảnh bằng chứng nào cho góc {zone}.",
    },

    # Order Intake / Box Intake (Order-first workflow)
    "intake.title": {"en": "Order Intake", "vi": "Tiếp nhận theo đơn hàng"},
    "intake.order_code_label": {"en": "Order code", "vi": "Mã đơn hàng"},
    "intake.order_placeholder": {
        "en": "Type order prefix (e.g. DH1) or scan a box QR…",
        "vi": "Nhập đầu mã đơn (VD: DH1) hoặc quét nhanh QR thùng…",
    },
    "intake.find_order_btn": {"en": "Find order", "vi": "Tìm đơn"},
    "intake.qr_scan_btn": {"en": "QR Scan", "vi": "Quét QR"},
    "intake.qr_demo_btn": {"en": "QR Demo", "vi": "QR Demo"},
    "intake.head_smart_header": {
        "en": "Matching orders",
        "vi": "Đơn hàng phù hợp",
    },
    "intake.quick_qr.title": {"en": "Quick Box QR Scan", "vi": "Quét nhanh QR thùng hàng"},
    "intake.quick_qr.subtitle": {
        "en": "Scan any crate QR label to auto-fill its Order Code, display the Order, and highlight that box.",
        "vi": "Quét mã QR trên một thùng hàng bất kỳ để tự động điền Mã đơn hàng, hiển thị đơn và chọn sẵn thùng đó.",
    },
    "intake.quick_qr.placeholder": {
        "en": "Scan or paste box QR (e.g. AGS:DH00121-01/10)…",
        "vi": "Quét hoặc dán mã QR thùng (VD: AGS:DH00121-01/10)…",
    },
    "intake.quick_qr.confirm": {"en": "Load Order", "vi": "Tải đơn hàng"},
    "intake.quick_qr.cancel": {"en": "Cancel", "vi": "Hủy"},
    "intake.quick_qr.open_demo": {"en": "QR / Barcode Demo…", "vi": "QR / Barcode Demo…"},
    "intake.qr_cam.title": {"en": "Scan box QR", "vi": "Quét QR thùng hàng"},
    "intake.qr_cam.subtitle": {"en": "Point the camera at the QR label on the crate. The order that contains this box opens automatically.", "vi": "Đưa nhãn QR trên thùng vào camera. Đơn hàng chứa thùng này sẽ tự động mở."},
    "intake.qr_cam.hint_scanning": {"en": "Looking for a QR code…", "vi": "Đang tìm mã QR…"},
    "intake.qr_cam.starting": {"en": "Starting camera…", "vi": "Đang bật camera…"},
    "intake.qr_cam.no_camera": {"en": "No camera detected.", "vi": "Không tìm thấy camera."},
    "intake.qr_cam.no_camera_hint": {"en": "You can import a QR image from a file instead.", "vi": "Bạn có thể nhập ảnh QR từ tệp thay thế."},
    "intake.qr_cam.camera_error": {"en": "Camera unavailable ({msg}).", "vi": "Không dùng được camera ({msg})."},
    "intake.qr_cam.import_btn": {"en": "Import QR from file…", "vi": "Nhập ảnh QR từ tệp…"},
    "intake.qr_cam.file_title": {"en": "Choose a QR image", "vi": "Chọn ảnh chứa mã QR"},
    "intake.qr_cam.err_open": {"en": "Couldn't open this image.", "vi": "Không mở được ảnh này."},
    "intake.qr_cam.err_none": {"en": "No QR code found in this image.", "vi": "Không tìm thấy mã QR trong ảnh này."},
    "intake.qr_cam.err_not_box": {"en": "This QR isn't an AgroScan box label.", "vi": "Mã QR này không phải nhãn thùng AgroScan."},
    "intake.working_on": {"en": "Working on: {order}", "vi": "Đang thực hiện: {order}"},
    "intake.scan_cam_tip": {"en": "Scan with camera", "vi": "Quét bằng camera"},
    "intake.switch_order.title": {"en": "Different order", "vi": "Đơn hàng khác"},
    "intake.switch_order.text": {"en": "This box belongs to order {new}. You are working on order {current}.", "vi": "Thùng này thuộc đơn {new}. Bạn đang thực hiện đơn {current}."},
    "intake.switch_order.switch": {"en": "Switch to {new}", "vi": "Chuyển sang {new}"},
    "intake.switch_order.stay": {"en": "Stay on {current}", "vi": "Ở lại {current}"},
    "intake.scanned_tag": {"en": "QR Scanned", "vi": "Đã quét QR"},
    "intake.order_heading": {"en": "Order {code}", "vi": "Đơn hàng {code}"},
    "intake.lot_boxes_and_qty": {
        "en": "{boxes} boxes · {qty} declared units",
        "vi": "{boxes} thùng · {qty} quả khai báo",
    },
    "intake.lot_boxes_only": {"en": "{boxes} boxes", "vi": "{boxes} thùng"},
    "intake.order_details_expand": {"en": "Order details  ⌄", "vi": "Chi tiết đơn  ⌄"},
    "intake.order_details_collapse": {"en": "Order details  ⌃", "vi": "Chi tiết đơn  ⌃"},
    "intake.scan_box_label": {"en": "Scan box QR", "vi": "Quét QR thùng"},
    "intake.scan_box_placeholder": {
        "en": "Scan box QR...",
        "vi": "Quét mã QR thùng...",
    },
    "intake.col.box_code": {"en": "Box code", "vi": "Mã thùng"},
    "intake.col.status": {"en": "Status", "vi": "Trạng thái"},
    "intake.col.action": {"en": "Action", "vi": "Thao tác"},
    "intake.box_status.in_progress": {"en": "●  In progress", "vi": "●  Đang kiểm định"},
    "intake.box_status.draft_locked": {"en": "■  Draft (locked)", "vi": "■  Nháp đang khóa"},
    "intake.box_status.uninspected": {"en": "●  Not inspected", "vi": "●  Chưa kiểm định"},
    "intake.box_status.pending": {"en": "●  Pending review", "vi": "●  Chờ phê duyệt"},
    "intake.box_status.reinspect": {"en": "↺  Re-inspect", "vi": "↺  Cần kiểm lại"},
    "intake.box_status.passed": {"en": "✓  Completed · Pass", "vi": "✓  Đã hoàn tất · Đạt"},
    "intake.box_status.failed": {"en": "×  Completed · Fail", "vi": "×  Đã hoàn tất · Lỗi"},
    "intake.box_status.not_sampled": {"en": "—  Not in sample", "vi": "—  Ngoài mẫu"},
    "intake.resume_btn": {"en": "Resume inspection  →", "vi": "Tiếp tục kiểm định  →"},
    "intake.start_btn": {"en": "Start inspection  →", "vi": "Bắt đầu kiểm định  →"},
    "intake.unfinished_session_hint": {
        "en": "●  Unfinished session  ·  {box}",
        "vi": "●  Hiện có phiên chưa hoàn thành  ·  {box}",
    },
    "intake.continue_inspecting_btn": {
        "en": "●  Continue Inspecting  →",
        "vi": "●  Tiếp tục kiểm định  →",
    },
    "intake.continue_inspecting_tooltip": {
        "en": "Return directly to active session {session} ({box} · {product})",
        "vi": "Quay lại trực tiếp phiên đang làm việc {session} ({box} · {product})",
    },
    "intake.dialog.switch_title": {
        "en": "Unfinished Session",
        "vi": "Phiên chưa hoàn thành",
    },
    "intake.dialog.switch_body": {
        "en": "Not finished ({box}).\nUnsubmitted captures will be lost.\nOpen the new box?",
        "vi": "Phiên chưa hoàn thành ({box}).\nẢnh chưa nộp sẽ bị mất.\nBạn có muốn mở thùng mới?",
    },
    "intake.dialog.resume_title": {
        "en": "Continue Session",
        "vi": "Tiếp tục phiên",
    },
    "intake.dialog.resume_body": {
        "en": "Do you want to continue the current session ({box})?",
        "vi": "Bạn muốn tiếp tục phiên ({box})?",
    },
    "intake.detail.category": {"en": "Category", "vi": "Danh mục"},
    "intake.detail.product": {"en": "Product", "vi": "Sản phẩm"},
    "intake.detail.progress": {"en": "Lot Progress", "vi": "Tiến độ lô"},
    "intake.detail.sample_boxes": {"en": "Sample Boxes", "vi": "Thùng lấy mẫu"},
    "intake.current_session": {"en": "Current session", "vi": "Phiên hiện tại"},
    "intake.draft_locked_key": {"en": "Stored draft", "vi": "Bản nháp đã lưu"},
    "intake.draft_locked_hint": {
        "en": "{session}  ·  cannot be opened here",
        "vi": "{session}  ·  không mở được trên trạm này",
    },
    "intake.latest_session": {"en": "Latest session", "vi": "Phiên gần nhất"},
    "intake.box_qr_label": {"en": "Box QR", "vi": "Mã QR thùng"},
    "intake.view_history": {"en": "View history", "vi": "Xem lịch sử"},
    "intake.show_more_boxes": {
        "en": "Show {n} remaining boxes  ⌄",
        "vi": "Xem {n} thùng còn lại  ⌄",
    },
    "intake.show_less_boxes": {
        "en": "Collapse list  ⌃",
        "vi": "Thu gọn danh sách  ⌃",
    },
    "intake.err_empty_order": {
        "en": "Please enter an order code to search.",
        "vi": "Vui lòng nhập mã đơn hàng cần tìm.",
    },
    "intake.err_order_not_found": {
        "en": "Order '{code}' was not found. Available: {avail}",
        "vi": "Không tìm thấy đơn hàng '{code}'. Đơn hiện có: {avail}",
    },
    "intake.err_wrong_order": {
        "en": "Box {box} belongs to order {other}, not open order {current}.",
        "vi": "Mã thùng {box} thuộc đơn {other}, không khớp đơn {current} đang mở.",
    },
    "live.coverage.complete": {"en": "✓  {covered}/{total} suggested views tagged", "vi": "✓  Đã gắn nhãn {covered}/{total} góc gợi ý"},
    "live.coverage.incomplete": {"en": "{covered}/{total} suggested views tagged · Remaining: {missing}", "vi": "Đã gắn nhãn {covered}/{total} góc gợi ý · Còn lại: {missing}"},
    "live.capture_btn": {"en": "●  Capture Evidence (F5)", "vi": "●  Chụp bằng chứng (F5)"},
    "live.deep_btn": {"en": "Deep Analysis (Qwen-VL)", "vi": "Phân tích sâu (Qwen-VL)"},
    "live.finish_btn": {"en": "Finish Inspection  →", "vi": "Hoàn tất kiểm định  →"},
    "live.discard_btn": {"en": "Discard Session", "vi": "Hủy phiên"},
    "live.incomplete_dialog.title": {"en": "Incomplete Box Coverage", "vi": "Chưa chụp đủ các mặt của hộp"},
    "live.incomplete_dialog.body": {
        "en": "Whole-box coverage is {pct}% ({covered}/{total} required surfaces).\nMissing side(s): {missing}.\n\nContinue and finish inspection anyway?",
        "vi": "Độ phủ toàn hộp hiện đạt {pct}% ({covered}/{total} mặt bắt buộc).\nCòn thiếu mặt: {missing}.\n\nBạn vẫn muốn tiếp tục hoàn tất phiên kiểm định?",
    },
    "live.overlay_toggle": {"en": "Live Overlays", "vi": "Lớp phủ trực tiếp"},
    "live.overlay_toggle_short": {"en": "Overlays", "vi": "Lớp phủ"},
    "live.batch.title": {"en": "Sub-Batches & Count Control", "vi": "Phân lô vật lý (Batch) & Ảnh đếm"},
    "live.batch.active": {"en": "Batch", "vi": "Batch"},
    "live.batch.add_btn": {"en": "+ New Batch", "vi": "+ Thêm Batch"},
    "live.batch.remove_btn": {"en": "× Remove Empty", "vi": "× Xóa Batch trống"},
    "live.batch.mark_count": {"en": "Count image", "vi": "Ảnh đếm chính"},
    "live.batch.note_placeholder": {
        "en": "Batch note (optional)...",
        "vi": "Ghi chú batch (tùy chọn)...",
    },
    "live.batch.summary": {
        "en": "{counted}/{batches} counted · Box total: {total} items",
        "vi": "Đã đếm {counted}/{batches} · Tổng toàn hộp: {total} vật thể",
    },
    "live.realtime.cumulative_key": {"en": "OFFICIAL BOX TOTAL", "vi": "TỔNG ĐẾM TOÀN HỘP"},

    # Review Queue (3.4.4.2 / 3.4.6.2)
    "review.title": {"en": "Review Queue", "vi": "Hàng đợi phê duyệt"},
    "review.subtitle": {"en": "", "vi": ""},
    "review.pending_count": {"en": "{n} PENDING", "vi": "{n} CHỜ DUYỆT"},
    "review.empty": {"en": "Select a session from the queue to review it.", "vi": "Chọn một phiên trong danh sách để kiểm duyệt."},
    "review.decision_card": {"en": "Your Decision", "vi": "Quyết định phê duyệt"},
    "review.notes_placeholder": {"en": "Optional notes about your decision…", "vi": "Ghi chú thêm về quyết định phê duyệt…"},

    # History Explorer, Versioned History, Audit Detail & Attributed Notes (3.4.5.9)
    "history.title": {"en": "Inspection History", "vi": "Lịch sử kiểm định"},
    "history.subtitle": {"en": "", "vi": ""},
    "history.filter_card": {"en": "Search & Filter", "vi": "Tìm kiếm & Bộ lọc"},
    "history.search_placeholder": {
        "en": "Search Box Code or Session ID...",
        "vi": "Tìm theo Mã hộp hoặc Mã phiên...",
    },
    "history.all_products": {"en": "All Products", "vi": "Tất cả sản phẩm"},
    "history.all_statuses": {"en": "All Statuses", "vi": "Tất cả trạng thái"},
    "history.all_outcomes": {"en": "All Outcomes", "vi": "Tất cả kết quả"},
    "history.view.all": {"en": "All Versions", "vi": "Mọi phiên bản"},
    "history.view.grouped": {"en": "Latest per Box", "vi": "Nhóm theo Hộp"},
    "history.date_filter": {"en": "Date range", "vi": "Lọc ngày"},
    "history.reset": {"en": "Reset", "vi": "Đặt lại"},
    "history.export_cert": {"en": "Export Certificate PDF", "vi": "Xuất biên bản PDF"},
    "history.count_found": {"en": "{n} SESSIONS ({boxes} BOXES)", "vi": "{n} PHIÊN ({boxes} HỘP)"},
    "history.scroll_hint": {"en": "", "vi": ""},
    "history.empty": {"en": "Select an inspection session from the table to view full details.", "vi": "Chọn một phiên kiểm định trong bảng để xem chi tiết."},
    "history.col.ver": {"en": "Ver", "vi": "Phiên bản"},
    "history.col.session": {"en": "Session ID", "vi": "Mã phiên"},
    "history.col.box": {"en": "Box Code", "vi": "Mã hộp"},
    "history.col.product": {"en": "Product", "vi": "Sản phẩm"},
    "history.col.status": {"en": "Status", "vi": "Trạng thái"},
    "history.col.outcome": {"en": "Outcome", "vi": "Kết quả"},
    "history.col.started": {"en": "Started", "vi": "Thời gian"},
    "history.audit.title": {"en": "Audit Log Explorer", "vi": "Tra cứu Nhật ký Kiểm toán (Audit Log)"},
    "history.audit.actor_placeholder": {"en": "Filter by actor (e.g. reviewer)…", "vi": "Lọc theo tác nhân (VD: reviewer)…"},
    "history.audit.lot_placeholder": {"en": "Filter by lot / order…", "vi": "Lọc theo mã lô / đơn hàng…"},
    "history.audit.action_placeholder": {"en": "Filter by action (e.g. review_note_added)…", "vi": "Lọc theo hành động (VD: review_note_added)…"},
    "history.audit.date_filter": {"en": "Date range", "vi": "Lọc thời gian"},
    "history.audit.count": {"en": "{n} AUDIT EVENTS FOUND", "vi": "TÌM THẤY {n} SỰ KIỆN KIỂM TOÁN"},
    "history.audit.col.time": {"en": "Timestamp", "vi": "Thời gian"},
    "history.audit.col.actor": {"en": "Actor", "vi": "Tác nhân"},
    "history.audit.col.role": {"en": "Role", "vi": "Vai trò"},
    "history.audit.col.lot": {"en": "Lot / Order", "vi": "Lô / Đơn"},
    "history.audit.col.action": {"en": "Action", "vi": "Hành động"},
    "history.audit.col.target": {"en": "Target", "vi": "Đối tượng"},
    "history.audit.col.outcome": {"en": "Outcome", "vi": "Kết quả"},
    "history.audit.col.details": {"en": "Details", "vi": "Chi tiết"},

    # Record Detail (Versions, Audit, Attributed Notes)
    "detail.session": {"en": "Session", "vi": "Thông tin phiên"},
    "detail.versions": {"en": "Box Version History", "vi": "Lịch sử phiên bản của hộp"},
    "detail.versions_diff": {"en": "Comparison vs previous version ({prev} → {curr}): {diff}", "vi": "So sánh với phiên bản trước ({prev} → {curr}): {diff}"},
    "detail.ai_rec": {"en": "AI Recommendation", "vi": "Đề xuất của AI"},
    "detail.detection": {"en": "Detection on Evidence Image", "vi": "Nhận diện trên ảnh bằng chứng"},
    "detail.deep_analysis": {"en": "Deep Analysis (Qwen-VL)", "vi": "Phân tích chuyên sâu (Qwen-VL)"},
    "detail.evidence": {"en": "Evidence Images", "vi": "Ảnh tĩnh bằng chứng"},
    "detail.review": {"en": "Reviewer Decision", "vi": "Quyết định kiểm duyệt"},
    "detail.audit": {"en": "Audit Detail (Event Timeline)", "vi": "Nhật ký kiểm toán (Audit Trail)"},
    "detail.notes": {"en": "Attributed Notes", "vi": "Ghi chú định danh (Attributed Notes)"},
    "detail.notes_placeholder": {"en": "Add an attributed note to this session…", "vi": "Thêm ghi chú mới gắn tên bạn vào phiên này…"},
    "detail.notes_add": {"en": "+  Add Note", "vi": "+  Thêm ghi chú"},
    "detail.notes_empty": {"en": "No attributed notes recorded yet.", "vi": "Chưa có ghi chú nào cho phiên này."},

    # Settings
    "settings.title": {"en": "Settings", "vi": "Cài đặt"},
    "settings.subtitle": {"en": "", "vi": ""},
    "settings.language_label": {"en": "Language", "vi": "Ngôn ngữ"},
    "settings.workstation_section": {"en": "Workstation & Display", "vi": "Trạm làm việc & Hiển thị"},
    "settings.theme_label": {"en": "Appearance Theme", "vi": "Giao diện"},
    "settings.theme.light": {"en": "Light Mode", "vi": "Giao diện sáng"},
    "settings.theme.dark": {"en": "Dark Mode", "vi": "Giao diện tối"},
    "settings.health_section": {"en": "Service Health", "vi": "Trạng thái dịch vụ"},
    "settings.advanced_title": {
        "en": "Infrastructure & Server Connections (Advanced)",
        "vi": "Kết nối Hạ tầng & Máy chủ (Nâng cao)",
    },
    "settings.env_badge": {"en": "Managed via .env", "vi": "Cấu hình qua .env"},
    "settings.expand_edit": {"en": "Expand to edit", "vi": "Mở rộng chỉnh sửa"},
    "settings.collapse_edit": {"en": "Collapse", "vi": "Thu gọn"},
    "settings.save": {"en": "Save Settings", "vi": "Lưu cài đặt"},
    "settings.revert": {"en": "Revert", "vi": "Hoàn tác"},
    "settings.test_all": {"en": "Test All", "vi": "Kiểm tra tất cả"},
    "settings.storage_backend": {"en": "Storage Backend", "vi": "Nền tảng lưu ảnh"},
    "settings.storage_backend.local_smb": {"en": "Local / SMB Share", "vi": "Thư mục cục bộ / SMB Share"},
    "settings.storage_backend.minio": {"en": "MinIO S3 (LAN / Local)", "vi": "MinIO S3 (LAN / Cục bộ)"},
    "settings.minio_endpoint": {"en": "MinIO Endpoint", "vi": "Địa chỉ MinIO"},
    "settings.minio_bucket": {"en": "Evidence Bucket", "vi": "Bucket lưu ảnh"},
    "settings.minio_tls": {"en": "Use TLS (HTTPS)", "vi": "Dùng TLS (HTTPS)"},
    "settings.minio_creds": {"en": "Credentials (.env)", "vi": "Khóa truy cập (.env)"},
    "settings.minio_creds_ok": {"en": "Configured via .env / environment", "vi": "Đã nạp từ .env / biến môi trường"},
    "settings.minio_creds_missing": {"en": "Missing AGROSCAN_MINIO_ACCESS_KEY / SECRET_KEY in .env", "vi": "Thiếu AGROSCAN_MINIO_ACCESS_KEY / SECRET_KEY trong .env"},

    # Trends, Progress & Quality Charts (3.5.5.2)
    "dashboard.trend_chart_section": {
        "en": "7-Day Inspection Trends",
        "vi": "Xu hướng Kiểm định 7 Ngày Gần đây",
    },
    "dashboard.progress_chart_section": {
        "en": "Order Sampling Progress",
        "vi": "Tiến độ Lấy mẫu theo Đơn hàng",
    },
    "chart.legend.passed": {"en": "Passed", "vi": "Đạt"},
    "chart.legend.failed": {"en": "Failed", "vi": "Lỗi"},
    "chart.legend.pending": {"en": "Pending", "vi": "Chờ duyệt"},
    "chart.legend.reinspect": {"en": "Re-inspect", "vi": "Kiểm lại"},
    "chart.legend.draft": {"en": "Draft", "vi": "Đang kiểm"},
    "chart.legend.remaining": {"en": "Remaining", "vi": "Chưa kiểm"},
    "chart.legend.total": {"en": "3D Avg", "vi": "TB 3 ngày"},
    "chart.tooltip.total": {"en": "Total", "vi": "Tổng"},
    "chart.empty.trends": {
        "en": "No inspection sessions recorded in this period.",
        "vi": "Chưa có phiên kiểm định nào trong giai đoạn này.",
    },
    "chart.empty.progress": {
        "en": "No orders or lots match the current filter.",
        "vi": "Không có đơn hàng hoặc lô nào khớp bộ lọc.",
    },
    "chart.empty.quality": {
        "en": "No inspection data available for this selection.",
        "vi": "Chưa có dữ liệu chất lượng cho bộ lọc hiện tại.",
    },
    "chart.trend.summary": {
        "en": "{total} sessions · {days} active day(s)",
        "vi": "{total} phiên · {days} ngày phát sinh",
    },
    "chart.progress.summary": {
        "en": "{done}/{total} slots ({pct}%)",
        "vi": "{done}/{total} mẫu ({pct}%)",
    },
    "chart.progress.unlocked": {"en": "Unlocked (N={n})", "vi": "Chưa khóa (N={n})"},
    "chart.progress.more": {
        "en": "Showing top {shown} of {total} — see table below for full list",
        "vi": "Hiển thị {shown}/{total} lô tiêu biểu — xem đầy đủ ở bảng bên dưới",
    },
    "chart.quality.pass_rate": {"en": "PASS RATE", "vi": "TỶ LỆ ĐẠT"},
    "chart.quality.units": {"en": "UNITS", "vi": "VẬT THỂ"},
    "chart.quality.slots": {"en": "SLOTS", "vi": "MẪU LÔ"},
    "chart.quality.mode_outcomes": {"en": "Outcomes", "vi": "Kết quả duyệt"},
    "chart.quality.mode_defects": {"en": "Unit Defects", "vi": "Phân lớp quả"},
    "chart.quality.other": {"en": "Other", "vi": "Khác"},
    "chart.tooltip.date": {"en": "Date", "vi": "Ngày"},
    "chart.tooltip.pass_rate": {"en": "Pass rate", "vi": "Tỷ lệ đạt"},
    "chart.tooltip.supplier": {"en": "Supplier", "vi": "Nhà cung cấp"},
    "chart.tooltip.sample_plan": {"en": "Sample / Declared", "vi": "Mẫu / Khai báo"},
    "chart.tooltip.completion": {"en": "Completion", "vi": "Hoàn thành"},
    "chart.tooltip.signed_decision": {"en": "Signed decision", "vi": "Kết luận ký số"},
    "chart.tooltip.share": {"en": "Share", "vi": "Tỷ trọng"},
    "chart.class.fresh": {"en": "Fresh", "vi": "Tươi đạt"},
    "chart.class.clear": {"en": "Clear", "vi": "Đạt chuẩn"},
    "chart.class.bruised": {"en": "Bruised", "vi": "Dập xước"},
    "chart.class.rotten": {"en": "Rotten", "vi": "Thối hỏng"},
    "chart.class.damaged": {"en": "Damaged", "vi": "Hư hại"},
    "chart.class.visible_damage": {"en": "Visible Damage", "vi": "Lỗi bề mặt"},
    "chart.class.uncertain": {"en": "Uncertain", "vi": "Chưa rõ"},
    "chart.class.foreign_material": {"en": "Foreign Material", "vi": "Tạp chất"},

    # Reports & Analytics Page
    "reports.title": {"en": "Reports & Analytics", "vi": "Báo cáo & Phân tích"},
    "reports.subtitle": {"en": "", "vi": ""},
    "reports.filter_card": {"en": "Filter & Export", "vi": "Bộ lọc & Xuất báo cáo"},
    "reports.product_label": {"en": "Product", "vi": "Sản phẩm"},
    "reports.from_label": {"en": "From", "vi": "Từ"},
    "reports.to_label": {"en": "To", "vi": "Đến"},
    "reports.all_products": {"en": "All Products", "vi": "Tất cả sản phẩm"},
    "reports.apply_filter": {"en": "Apply Filter", "vi": "Áp dụng lọc"},
    "reports.export_excel": {"en": "Export Excel", "vi": "Xuất Excel"},
    "reports.export_pdf": {"en": "Export PDF", "vi": "Xuất PDF"},
    "reports.scope_summary": {
        "en": "Excel (.xlsx) & PDF summary exports apply the active product and date range.",
        "vi": "Báo cáo Excel (.xlsx) & PDF tổng hợp áp dụng theo bộ lọc sản phẩm và ngày hiện tại.",
    },
    "reports.kpi.lots": {"en": "LOTS & ORDERS", "vi": "LÔ & ĐƠN HÀNG"},
    "reports.kpi.lots_sub": {
        "en": "{locked} locked · {signed} signed",
        "vi": "{locked} đã khóa · {signed} đã ký",
    },
    "reports.kpi.slots": {"en": "ACTIVE SAMPLE SLOTS", "vi": "MẪU KIỂM ĐỊNH HIỆU LỰC"},
    "reports.kpi.slots_sub": {
        "en": "{passed} passed · {failed} failed · {pending} pending",
        "vi": "{passed} đạt · {failed} lỗi · {pending} chờ duyệt",
    },
    "reports.kpi.attempts": {"en": "INSPECTION ATTEMPTS", "vi": "LƯỢT KIỂM ĐỊNH"},
    "reports.kpi.attempts_sub": {
        "en": "{reviewed} reviewed · {reinspect} re-inspect",
        "vi": "{reviewed} đã duyệt · {reinspect} kiểm lại",
    },
    "reports.kpi.pass_rate": {"en": "SAMPLE PASS RATE", "vi": "TỶ LỆ MẪU ĐẠT"},
    "reports.kpi.pass_rate_sub": {
        "en": "{passed} passed of {reviewed} reviewed",
        "vi": "{passed} đạt trên {reviewed} mẫu đã duyệt",
    },
    "reports.trend_chart_section": {
        "en": "Daily Inspection Outcome Trends",
        "vi": "Xu hướng Kết quả Kiểm định theo Ngày",
    },
    "reports.quality_chart_section": {
        "en": "Quality & Defect Distribution",
        "vi": "Phân bố Chất lượng & Lỗi",
    },
    "reports.progress_chart_section": {
        "en": "Lot & Order Sampling Progress (n / N)",
        "vi": "Tiến độ Lấy mẫu Lô & Đơn hàng (n / N)",
    },
    "reports.lot_summary_section": {
        "en": "Lot & Order Sampling Summary",
        "vi": "Tổng hợp Lấy mẫu Lô & Đơn hàng",
    },
    "reports.schema_section": {
        "en": "System Record Inventory (Diagnostics)",
        "vi": "Kiểm kê Bản ghi Hệ thống (Chẩn đoán)",
    },
    "reports.daily_section": {
        "en": "Daily Inspection Outcomes",
        "vi": "Kết quả Kiểm định theo Ngày",
    },
    "reports.history_section": {"en": "Export History", "vi": "Lịch sử Xuất Báo cáo"},
    "reports.signed_lot_label": {"en": "Signed Lot", "vi": "Lô đã ký"},
    "reports.export_signed_pdf": {
        "en": "Export Signed-Lot PDF (EN)",
        "vi": "Xuất PDF Lô đã ký (EN)",
    },
    "reports.include_trend": {
        "en": "Daily trend summary",
        "vi": "Kèm xu hướng theo ngày",
    },
    "reports.demo_dataset": {"en": "● Demo Dataset", "vi": "● Dữ liệu Demo"},
    "reports.live_dataset": {"en": "● Live Database", "vi": "● Cơ sở dữ liệu thực"},

    # Contextual Quick Help & UI Zoom (Topbar ? / F1)
    "header.help_tooltip": {
        "en": "Quick Help & Keyboard Shortcuts (F1)",
        "vi": "Hướng dẫn nhanh & Phím tắt (F1)",
    },
    "header.theme_to_dark": {"en": "Switch to Dark Mode", "vi": "Chuyển sang giao diện tối"},
    "header.theme_to_light": {"en": "Switch to Light Mode", "vi": "Chuyển sang giao diện sáng"},
    "help.dialog_title": {"en": "Quick Help & Shortcuts", "vi": "Trợ giúp nhanh & Phím tắt"},
    "help.global_shortcuts_title": {"en": "GLOBAL SHORTCUTS", "vi": "PHÍM TẮT TOÀN CỤC"},
    "help.page_guide_title": {"en": "CURRENT PAGE GUIDE", "vi": "HƯỚNG DẪN TRANG HIỆN TẠI"},
    "detail.session_summary": {"en": "Session Summary", "vi": "Thông tin phiên"},
    "detail.more_fields": {"en": "More details ({n}) ⌄", "vi": "Chi tiết khác ({n}) ⌄"},
    "detail.fewer_fields": {"en": "Hide extra details ⌃", "vi": "Ẩn chi tiết phụ ⌃"},
    "detail.pending_signoff": {"en": "Pending final reviewer sign-off", "vi": "Chờ người phê duyệt xác nhận cuối"},
    "detail.inspect_evidence": {"en": "Inspect Evidence", "vi": "Xem ảnh bằng chứng"},
    "reports.no_signed_lots": {
        "en": "No signed lots available",
        "vi": "Chưa có lô nào được ký",
    },

    # Independent Review, Attempt Selection & Lot Digital Signature (3.4.5.8)
    "review.reason_required": {
        "en": "Reason is required when overriding AI recommendation or requesting re-inspection.",
        "vi": "Bắt buộc nhập lý do khi quyết khác khuyến nghị AI hoặc yêu cầu kiểm lại.",
    },
    "review.attempt_card": {
        "en": "Authoritative Attempt Selection",
        "vi": "Chọn Lượt Kiểm Định Chính Thức",
    },
    "review.attempt_reason_placeholder": {
        "en": "Mandatory reason for choosing this authoritative attempt…",
        "vi": "Lý do bắt buộc khi chọn lượt kiểm định chính thức…",
    },
    "review.attempt_apply_btn": {
        "en": "Set Authoritative Attempt",
        "vi": "Chốt lượt chính thức",
    },
    "review.lot_sign_card": {
        "en": "Lot Finalization & Digital Signature (RSA-PSS/SHA-256)",
        "vi": "Chốt Lô & Ký Số Quyết Định (RSA-PSS/SHA-256)",
    },
    "review.lot_select_label": {"en": "Target Lot:", "vi": "Lô cần ký:"},
    "review.lot_outcome_label": {"en": "Final Decision:", "vi": "Quyết định cuối:"},
    "review.lot_outcome_approve": {"en": "Approve Lot", "vi": "Duyệt Lô (Approve)"},
    "review.lot_outcome_reject": {"en": "Reject Lot", "vi": "Từ chối Lô (Reject)"},
    "review.lot_cert_label": {"en": "Certificate:", "vi": "Chứng chỉ ký:"},
    "review.lot_cert_valid": {
        "en": "Local Individual Test Key (Valid)",
        "vi": "Khóa thử nghiệm cục bộ (Hợp lệ)",
    },
    "review.lot_cert_invalid": {
        "en": "Simulate Invalid / Mismatched Certificate",
        "vi": "Thử nghiệm chứng chỉ lỗi / không khớp",
    },
    "review.lot_reason_placeholder": {
        "en": "Mandatory finalization / exception override reason…",
        "vi": "Lý do chốt lô / ghi đè khuyến nghị bắt buộc…",
    },
    "review.lot_sign_btn": {
        "en": "🔏  Sign & Verify Lot Decision",
        "vi": "🔏  Ký & Xác minh Quyết định Lô",
    },
    "review.cert_test_badge": {
        "en": "Test certificate — demonstration only",
        "vi": "Test certificate — demonstration only",
    },
    "review.verify_verified": {
        "en": "Signature: VERIFIED (RSA-PSS/SHA-256)",
        "vi": "Chữ ký: ĐÃ XÁC MINH (RSA-PSS/SHA-256)",
    },
    "review.verify_failed": {
        "en": "Signature: VERIFICATION FAILED",
        "vi": "Chữ ký: XÁC MINH THẤT BẠI",
    },
    "review.verify_unsigned": {
        "en": "Signature: UNSIGNED (Pending Finalization)",
        "vi": "Chữ ký: CHƯA KÝ (Chờ chốt lô)",
    },

    # Retryable Error & Manual Fallback Handoff (3.3.5.7)
    "handoff.error_banner_title": {
        "en": "Recoverable Error / Manual Fallback",
        "vi": "Lỗi có thể thử lại / Chuyển kiểm thủ công",
    },
    "handoff.retry_btn": {"en": "↺  Retry AI Step", "vi": "↺  Thử lại bước AI"},
    "handoff.manual_reason_label": {
        "en": "Manual fallback reason:",
        "vi": "Lý do chuyển kiểm thủ công:",
    },
    "handoff.manual_reason_placeholder": {
        "en": "Record why manual visual fallback was used (e.g. VLM timeout, count-only model)…",
        "vi": "Ghi rõ lý do chuyển sang đánh giá thủ công (VD: VLM timeout, model chỉ đếm)…",
    },
    "handoff.back_retry_btn": {
        "en": "↺  Retry in Live Inspection",
        "vi": "↺  Quay lại thử lại AI",
    },
    "detail.manual_fallback": {
        "en": "Manual fallback reason",
        "vi": "Lý do chuyển thủ công",
    },
}


class LanguageManager(QObject):
    """Observable singleton managing active UI language (``'en'`` or ``'vi'``)."""

    language_changed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._lang: str = "en"

    @property
    def language(self) -> str:
        return self._lang

    def set_language(self, lang: str) -> str:
        normalized = "vi" if str(lang).strip().lower().startswith("vi") else "en"
        if normalized != self._lang:
            self._lang = normalized
            self.language_changed.emit(self._lang)
        return self._lang

    def toggle_language(self) -> str:
        return self.set_language("vi" if self._lang == "en" else "en")


_MANAGER: Optional[LanguageManager] = None


def language_manager() -> LanguageManager:
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = LanguageManager()
    return _MANAGER


def get_language() -> str:
    return language_manager().language


def set_language(lang: str) -> str:
    return language_manager().set_language(lang)


def tr(key: str, lang: Optional[str] = None, **kwargs: object) -> str:
    """Translate ``key`` into the active language (or explicit ``lang``)."""
    active = lang or get_language()
    entry = _TRANSLATIONS.get(key)
    if entry is None:
        return key
    if active in entry:
        template = entry[active]
    elif "en" in entry:
        template = entry["en"]
    else:
        template = key
    if kwargs and template:
        try:
            return template.format(**kwargs)
        except Exception:
            return template
    return template


def translate_enum_value(prefix: str, value: str, lang: Optional[str] = None) -> str:
    key = f"{prefix}.{value}"
    translated = tr(key, lang=lang)
    return value if translated == key else translated
