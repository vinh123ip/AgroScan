# Hành Trình Phát Triển — AgroScan Desktop Workstation

Tài liệu tái dựng chính xác các chặng tiến hóa kỹ thuật của repo **AgroScan** dựa trên lịch sử `git log`, kiến trúc mã nguồn `src/agroscan/`, bộ đặc tả trong `Prompt, Mindset, Rule/` và các bộ kiểm thử trong `tests/`.

---

## 1. Khởi nguồn & Triết lý Cốt lõi

- **Bài toán gốc:** Nhân viên kiểm tra nông sản & thủy sản tại cửa khẩu cần công cụ sàng lọc ban đầu nhanh hơn trên máy trạm có GPU tầm trung, hỗ trợ đếm quả theo lô/hộp, ghi nhận bằng chứng ảnh và trình người kiểm duyệt xem xét.
- **Nguyên tắc an toàn ngay từ đầu (`Prompt, Mindset, Rule/AGENTS.md` & `Prompt, Mindset, Rule/RULES.md`):**
  1. AI **không bao giờ** tự đưa ra quyết định thông quan hoặc khẳng định an toàn thực phẩm; các trường hợp thiếu dữ liệu, model chỉ đếm hoặc sản phẩm ngoài phạm vi phải đi qua `NEEDS_REVIEW` và bước duyệt độc lập (`Maker-Checker`).
  2. Tách biệt tuyệt đối **số lượng đếm của YOLO (`total_objects`)** với **cỡ lô khai báo (`expected_quantity` / `N`)**, không tự ý ghi đè hai đại lượng.
  3. Toàn bộ ảnh gốc phải được băm **SHA-256** trước khi vẽ bounding box để bảo toàn tính nguyên vẹn bằng chứng.

---

## 2. Phiên bản Sơ khai & Các Giới hạn Thực tế Va Phải

- **Prototype ban đầu (`v0.1`):** Ứng dụng PySide6 chỉ dùng bộ nhớ RAM (`src/agroscan/services/mock_repository.py`, `src/agroscan/services/mock_ai.py`) để dựng luồng 12 bước kiểm tra và thiết kế giao diện QSS (`src/agroscan/ui/styles/dark_theme.qss`, `src/agroscan/ui/styles/light_theme.qss`).
- **Những nút thắt bộc lộ khi tích hợp thật:**
  - Giao thức HTTP gửi tới LM Studio / `llama.cpp` có nguy cơ rò rỉ ra mạng ngoài qua proxy hệ thống, thiếu giới hạn payload/timeout và hay bị cắt ngắn JSON hoặc lặp lại ngữ cảnh prompt thành nhãn OCR giả.
  - GPU 8 GB VRAM dễ quá tải nếu đẩy ảnh độ phân giải gốc (`4000x3000`) sang local VLM mà không co kích thước cạnh tối đa (`<= 1280px`).
  - Thiếu cơ chế điều phối có thể phục hồi giữa chừng (`checkpoint`), thiếu tóm tắt báo cáo đa phiên có hậu kiểm số học, và chưa có công cụ sao lưu/khôi phục cô lập để diễn tập phòng rủi ro mất dữ liệu.

---

## 3. Biên Niên Sử Các Chặng Tiến Hóa

### Chặng 1 (`5542793` → `fc216b0`): Khởi tạo UI Workstation & Hợp đồng VLM Schema 1.0
- **Mục tiêu:** Hình thành kiến trúc tách lớp `models/` — `services/` — `ui/` và chuẩn hóa hợp đồng JSON giao tiếp VLM.
- **Thay đổi cốt lõi:** Thiết lập `src/agroscan/models/inspection_models.py`, `src/agroscan/models/vlm_models.py`, `docs/api/vlm_analysis.schema.json`, màn hình quản lý danh mục tiêu chí (`src/agroscan/ui/pages/catalog_page.py`), hộp thoại đăng nhập (`src/agroscan/ui/pages/login_dialog.py`) và panel hiển thị VLM (`src/agroscan/ui/components/vlm_result_panel.py`).

### Chặng 2 (`d131064` → `178f2e9`): Thị giác ONNX Nền, Mã QR & Bằng chứng SHA-256
- **Mục tiêu:** Chạy YOLOv8 ONNX bất đồng bộ trên CPU/GPU mà không treo giao diện và khép kín quy trình lưu bằng chứng.
- **Thay đổi cốt lõi:** Bổ sung `src/agroscan/services/yolo_engine.py` (`YoloInferenceThread`, `CentroidTracker`), `src/agroscan/services/qr_encoder.py`, `src/agroscan/services/evidence_service.py` (SHA-256 ảnh gốc trước khi chú thích), và `src/agroscan/services/rule_engine.py` (deterministic assessment). Đạt nền test tuần 1–2 (`tests/test_week1_evidence_and_yolo.py`, `tests/test_week2_rule_engine_and_review_flow.py`).

### Chặng 3 (`74c39a2` → `46bef18`): PostgreSQL Design v1.2, Sprint 3.4 Song ngữ & Toàn vẹn Độ phủ
- **Mục tiêu:** Chuyển từ dữ liệu RAM sang lưu trữ PostgreSQL bền vững với ràng buộc kiểm toán cấp database.
- **Thay đổi cốt lõi:** Áp dụng `scripts/db_v1_2/01_schema.sql` & `scripts/db_v1_2/02_seed.sql` (15 bảng, 19 khóa ngoại, 3 views, 5 seed `DEMO-V12-*`, trigger bất biến `lot_decisions` / `audit_logs`, chữ ký RSA-PSS), `src/agroscan/services/postgres_repository.py`, `src/agroscan/services/postgres_auth.py`, hệ thống dịch động EN/VI (`src/agroscan/services/i18n.py`) và báo cáo PDF/Excel (`src/agroscan/services/pdf_report_service.py`). Hợp nhất thành công toàn bộ nhánh cũ (`docs/BRANCH_TRELLO_AUDIT.md`).

### Chặng 4 (`1c2fefd` → `8df6e98`): Bộ Trọng số ONNX V2 Đa Sản phẩm & Rào chắn VLM Cục bộ
- **Mục tiêu:** Hỗ trợ đồng thời Táo (2 preset `open_box` & `tray`), Cam, Chuối kèm mô hình phân loại 4 lớp và siết an ninh cầu nối VLM.
- **Thay đổi cốt lõi:** Xây dựng `src/agroscan/services/khang_ai_adapter.py` và `src/agroscan/services/container_classifier.py` kiểm SHA-256 từ `models/weights/khang_ai_manifest.json`; nâng cấp `server/qwen_service.py` & `src/agroscan/services/vlm_client.py` khóa loopback-only mặc định, tắt proxy (`ProxyHandler({})`), chặn redirect, giới hạn payload 20 MiB (`413`), transcode BMP → PNG và co ảnh VLM `<= 1280px` trước khi gọi inference.

### Chặng 5 (`feat/khang-v2-langgraph-ops` — Hiện tại): LangGraph Orchestration, Verified Trend Summary, Isolated Backup & Cross-Audit Red → Green
- **Trạng thái đạt được:**
  - **Chuẩn hóa OCR & token VLM:** Nâng `DEFAULT_LM_STUDIO_MAX_TOKENS = 900` và ánh xạ `'box_code'` / `'supplier'` tại `server/qwen_service.py` (`tests/test_vlm_lm_studio_normalization.py`: `11/11` tests).
  - **Đồ thị LangGraph 5 nút (`BL-03`):** `src/agroscan/services/inspection_graph.py` triển khai `StateGraph`, fallback `_SequentialFallbackGraph` tách biệt Qt Widgets, resume checkpoint kiểm chặt danh tính `operation_id`/`attempt_no`/`frame_sha256`, auto-reload detector kể cả khi `preset=None`, và `AsyncReviewHandoffCoordinator` khóa theo khóa từng hộp (`tests/test_langgraph_inspection_flow.py`: `16/16` tests).
  - **English Trend Summary hậu kiểm (`3.5.5.3`):** `src/agroscan/services/trend_summary_service.py`, `src/agroscan/ui/pages/reports_page.py` (5 trạng thái UI + `QThread` cleanup an toàn kể cả khi timeout), và `src/agroscan/services/pdf_report_service.py` (Excel 4 sheet, vô hiệu hóa Formula Injection) (`tests/test_trend_summary_3_5_5_3.py`: `8/8` tests).
  - **Sao lưu & Phục hồi Cô lập (`3.6.5.4`):** `src/agroscan/services/backup_restore_service.py` & `scripts/venue_backup_restore.py` đồng bộ MVCC `pg_export_snapshot()` + `pg_dump --snapshot`, swap bundle có rollback, giới hạn tên DB `<= 63` byte PostgreSQL, chặn path traversal/symlink, và kiểm RFC 8017 RSA-PSS SHA-256 (`tests/test_backup_restore_3_6_5_4.py`: `6/6` tests).
- **Chuẩn kiểm chứng cuối (`Test All` sau vòng đối kháng Codex):**
  - Toàn bộ **11 điểm Codex nêu** đã được phân xử thực nghiệm (**10 CONFIRMED vá sạch `Red -> Green`**, **1 NIT/DEFER** giữ nguyên quy tắc lọc prompt-echo hợp đồng Phase 1).
  - `run_tests.py` + PostgreSQL 18 đạt **`131/131 Passed`** (`0` skip/fail/error), `tests/e2e_walkthrough.py` đạt **`7/7`**, `tests/autorun.py --headless-check` **PASS**, và `tests/test_khang_ai_integration.py` **39/39 OK**.

---

## 4. Quyết định Kiến trúc & Phương án Đã Loại bỏ (`DEC-*` vs `REJ-*`)

| Quyết định | Hướng ĐÃ CHỌN (`DEC-*`) | Hướng ĐÃ LOẠI BỎ (`REJ-*`) | Lý do Kỹ thuật Thực tế |
|---|---|---|---|
| **Runtime VLM nội bộ** | Giữ local loopback (`server/qwen_service.py` ↔ LM Studio / `llama.cpp`) | Đẩy ảnh lên API cloud ngoài mặc định hoặc phụ thuộc Ollama bắt buộc | Bảo mật dữ liệu cửa khẩu, chạy offline không phụ thuộc Internet |
| **Điều phối Pipeline** | `langgraph` `StateGraph` thuần Python + `_SequentialFallbackGraph` tương đương 100% | Nhúng logic đồ thị trực tiếp vào Qt UI hoặc không có nhánh dự phòng | Tách biệt lớp nghiệp vụ khỏi `PySide6.QtWidgets`, dễ kiểm thử & khôi phục |
| **Tóm tắt AI Báo cáo** | Optional English LLM loopback + hậu kiểm số học/metric-binding + deterministic fallback | Tin trực tiếp chuỗi LLM trả về và ghi thẳng vào PDF/Excel | Ngăn hallucination con số, giữ nguyên báo cáo PDF/Excel khi local LLM tắt, chặn Excel Formula Injection |
| **Sao lưu/Khôi phục** | `pg_dump --snapshot` đồng nhất + staging rollback + cấm tên DB bảo vệ/quá 63 byte | Khôi phục đè trực tiếp DB đang chạy hoặc thay từng file đơn lẻ không rollback | Ngăn ghi đè môi trường sản xuất do truncation 63-byte của PostgreSQL và hỏng backup khi lỗi I/O |
| **Prompt-Echo OCR** | Lọc khớp chính xác prompt context để tránh `readable=True` giả khi ảnh không chữ | Giữ nguyên mọi câu prompt do LM Studio lặp lại | Giữ vững hành vi đã khóa qua `tests/test_vlm_lm_studio_normalization.py`; các chữ lệch đơn hàng vẫn hiện `VlmMismatch` |

---

## 5. Chân trời Tiếp theo (`Next Horizon`)

Các hướng mở rộng chưa đưa vào phiên bản hiện tại (chờ dữ liệu và môi trường triển khai mới):
- Thu thập ảnh chụp thực địa mới dưới camera top-down và mở rộng bộ trọng số nhóm thủy sản (`shrimp`, `squid`).
- Kiểm chứng cài đặt sạch, PostgreSQL 18, GPU passthrough và toàn bộ suite trên hệ điều hành Ubuntu/Linux đích.
- Đối chiếu và hợp nhất chéo với nhánh nhập đơn của đồng đội khi mở Release Candidate chính thức.
