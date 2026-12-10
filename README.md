# AgroScan — Hệ thống Kiểm tra Nông sản Bán Tự Động

> Ứng dụng desktop hỗ trợ nhân viên kiểm tra nông sản tại cửa khẩu bằng **PySide6**, **YOLOv8/YOLO11 ONNX**, **Qwen-VL nội bộ**, **LangGraph** và **PostgreSQL v1.2** theo nguyên tắc bằng chứng bất biến và con người quyết định cuối cùng.

---

## 1. Bài toán & Giá trị Kỹ thuật Cốt lõi

- **Desktop Workstation song ngữ EN / VI:** Xây dựng bằng PySide6 + QSS với 11 màn hình nghiệp vụ đầy đủ và phân quyền RBAC 4 vai trò (`Admin`, `Inspector`, `Reviewer`, `Manager`).
- **Tiếp nhận & Định danh QR ISO/IEC 18004:** Hỗ trợ quét mã hộp `AGS:<Order>-<Box>/<Total>` hoặc UUID `scan_token`, phát hiện 7 loại lỗi quét và sinh/in nhãn QR.
- **Thị giác máy tính Edge & Bằng chứng SHA-256:** Chạy YOLOv8 ONNX trên `QThread` nền (`CentroidTracker`), hỗ trợ **Live Camera**, **Import Original**, **Simulation Feed** và theo dõi độ phủ toàn thùng (`BoxZone`). Ảnh gốc luôn được băm SHA-256 trước khi vẽ bounding box.
- **Phân tích sâu Qwen-VL & Rule Engine (Đa phần cứng):** Giao tiếp HTTP REST JSON Schema 1.0 tới LM Studio / `server/qwen_service.py` qua `src/agroscan/services/vlm_config.py` (`auto` model discovery, profile `.env` 4–16 GB VRAM); Python Rule Engine đánh giá deterministic theo cấu hình trong DB.
- **PostgreSQL Database Design v1.2:** Triển khai đầy đủ 15 bảng, 19 khóa ngoại, 3 views (`current_selections`, `latest_lot_decisions`, `box_rule_counts`), 5 lô seed mẫu (`DEMO-V12-01` → `DEMO-V12-05`), maker-checker độc lập và hồ sơ ký số RSA-PSS/SHA-256.
- **Báo cáo PDF & Excel:** Xuất chứng nhận PDF có ảnh & SHA-256, báo cáo PDF chi tiết có biểu đồ (`reportlab`) và Excel thống kê 4 sheet (`openpyxl`), tông đỏ, chuẩn tiếng Anh.
- **Thống nhất hợp đồng & An ninh cục bộ:** Chuẩn hóa phân tích VLM theo `docs/api/vlm_analysis.schema.json`; `src/agroscan/services/evidence_service.py` băm SHA-256 ảnh gốc trước chú thích; `src/agroscan/services/inspection_graph.py` điều phối LangGraph 5 nút kèm `AsyncReviewHandoffCoordinator`; `server/qwen_service.py`, `src/agroscan/services/vlm_client.py` và `src/agroscan/services/trend_summary_service.py` khóa loopback-only (`ProxyHandler({})`, chặn redirect); `src/agroscan/services/backup_restore_service.py` sao lưu MVCC `--snapshot` và xác minh RSA-PSS SHA-256.

---

## 2. Kiến trúc Tổng quan

```mermaid
flowchart LR
    UI["PySide6 Desktop (11 Pages, EN/VI)"] --> Graph["LangGraph 5-Node Flow + Fallback"]
    Graph --> AI["ResNet18 Pre-Check + ONNX YOLO"]
    Graph --> Rules["Python Rule Engine (Pass / Fail / Needs Review)"]
    Graph --> VLM["Loopback VLM Bridge (server/qwen_service.py)"]
    UI --> Reports["ReportsPage + Verified Trend Summary (PDF / Excel 4-Sheet)"]
    UI --> Repo["PostgresRepository (15 Tables, Maker-Checker, RSA-PSS)"]
    Repo --> Ops["Venue Backup / Isolated Restore / Tamper Verifier"]
```

---

## 3. Tính năng Hiện tại

| Phân hệ | Mô tả triển khai thực tế | Thành phần chính |
|---|---|---|
| **Desktop & RBAC** | 11 trang PySide6, song ngữ `EN` / `VI`, 4 vai trò (`Admin`, `Inspector`, `Reviewer`, `Manager`), quét QR ISO/IEC 18004 | `src/agroscan/ui/main_window.py`, `src/agroscan/services/i18n.py` |
| **ONNX Vision Engine** | Bộ V2 (`apple` open-box/tray, `orange`, `banana`, ResNet18 4-class) kiểm SHA-256 theo manifest, tự reload theo sản phẩm | `src/agroscan/services/khang_ai_adapter.py`, `src/agroscan/services/yolo_engine.py` |
| **Local VLM & OCR** | REST bridge trên `127.0.0.1:8000`, co ảnh `<= 1280px` bảo vệ 8 GB VRAM, chuẩn hóa key OCR `'box_code'` / `'supplier'`, an toàn UTF-8 | `server/qwen_service.py`, `src/agroscan/services/vlm_client.py` |
| **LangGraph & Handoff** | Thực thi 5 nút, checkpoint `agroscan.langgraph.v1`, resume kiểm `operation_id`/`attempt_no`/`frame_sha256`, per-key lock | `src/agroscan/services/inspection_graph.py` |
| **Báo cáo & Trend AI** | Xuất PDF (`reportlab`) & Excel 4 sheet (`openpyxl`) chống công thức độc hại, hậu kiểm số & ngữ nghĩa câu tóm tắt tiếng Anh | `src/agroscan/services/trend_summary_service.py`, `src/agroscan/ui/pages/reports_page.py` |
| **Sao lưu & Phục hồi** | `pg_dump --snapshot` đồng nhất, `captures/` staging rollback, khôi phục cô lập (`<= 63` byte) & kiểm RSA-PSS | `src/agroscan/services/backup_restore_service.py`, `scripts/venue_backup_restore.py` |

---

## 4. Cài đặt & Chạy nhanh

- **Yêu cầu:** Python `>= 3.10` (`PySide6 6.12`, `onnxruntime`, `langgraph >= 1.2.0`, `cryptography >= 42.0.0`, `psycopg2-binary`, `reportlab`, `openpyxl`, `Pillow`), PostgreSQL 18 (local dev), trọng số ONNX trong `models/weights/` theo `models/weights/khang_ai_manifest.json`.
- **Cài đặt & khởi chạy (dành cho thành viên mới pull từ `develop`):**

```powershell
# 1. Tạo / cập nhật virtual environment và cài đầy đủ dependency (gồm langgraph, cryptography, Pillow...)
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. Tạo file .env từ mẫu và điền thông tin PostgreSQL local
if (!(Test-Path .env)) { Copy-Item .env.example .env }
# Gợi ý trong .env:
#   AGROSCAN_DB_HOST=127.0.0.1
#   AGROSCAN_DB_PORT=5432
#   AGROSCAN_DB_NAME=agroscan_dev
#   AGROSCAN_DB_USER=<user_app>
#   AGROSCAN_DB_PASSWORD=<mat_khau>
#   (Tùy chọn - cần nếu chạy --reset-demo-db hoặc test backup/restore tạo DB tạm)
#   AGROSCAN_DB_ADMIN_USER=postgres
#   AGROSCAN_DB_ADMIN_PASSWORD=<mat_khau_postgres>

# 3. (Tùy chọn) Cài gói trọng số AI ONNX V3 vào models/weights/
# Repo mới clone chạy bình thường ở chế độ baseline/demo ngay cả khi chưa tải bundle V3.
# Nếu máy đã có bundle V2 cũ hoặc muốn bật đủ model YOLO11s V3 + ResNet18:
# giải nén AgroScan_ONNX_V3_Bundle_20261206.zip vào thư mục gốc repo (Replace/Ghi đè),
# giữ nguyên 4 file baseline (*_defect.onnx), rồi kiểm tra nhanh:
.\.venv\Scripts\python.exe -c "import sys; sys.path.insert(0, 'src'); from agroscan.services.khang_ai_adapter import KhangAiAdapter; a = KhangAiAdapter(); print('V3_READY=', a.is_available(), a.available_presets())"

# 4. Khởi tạo schema & 5 seed mẫu vào DB (nếu chạy với PostgreSQL):
# scripts/db_v1_2/01_schema.sql -> 02_seed.sql -> 03_grant_app.sql
.\.venv\Scripts\python.exe run.py --create-admin admin
.\.venv\Scripts\python.exe run.py          # Chạy với PostgreSQL v1.2 + local VLM bridge
.\.venv\Scripts\python.exe run.py --demo   # Chế độ Demo RAM (không cần PostgreSQL)
```

- **Chạy kiểm thử & công cụ vận hành:**

```powershell
# Bộ kiểm thử tổng hợp (unit + tích hợp PostgreSQL + UI headless + AI V3 + LangGraph)
.\.venv\Scripts\python.exe -X faulthandler -B run_tests.py

# Kiểm thử E2E 7 chặng & Auto-Run GUI kiểm tra offscreen
.\.venv\Scripts\python.exe -B tests/e2e_walkthrough.py
.\.venv\Scripts\python.exe -B tests/autorun.py --headless-check

# CLI sao lưu / khôi phục cô lập / xác minh chữ ký RSA-PSS
.\.venv\Scripts\python.exe scripts/venue_backup_restore.py --help
```

---

## 5. Bản đồ Tài liệu

- **[Hành trình Tiến hóa (Genesis -> Hiện tại)](docs/EVOLUTION.md)** — Các chặng kiến trúc, quyết định `DEC-*`/`REJ-*` và vòng vá đối kháng.
- **[Danh mục Module & Bản đồ Blast-Radius](docs/PROJECT_CATALOG.md)** — Bảng phụ thuộc từng file, schema, biến môi trường và bất biến bảo mật.
- **[Hướng dẫn Cài đặt, DB v1.2 & Kiểm thử](docs/HUONG_DAN_KIEM_THU.md)** — Quy trình cài đặt PostgreSQL v1.2, kịch bản kiểm thử thủ công TC01–TC12 và seed mẫu.
- **[Báo cáo Benchmark Hiệu năng](docs/benchmark_report.md)** & **[Đối chiếu Branch & Trello](docs/BRANCH_TRELLO_AUDIT.md)** — Số liệu benchmark và đối chiếu nhánh trước khi tách `feat/khang-v2-langgraph-ops`.
