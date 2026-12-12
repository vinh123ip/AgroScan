# Project Catalog — AgroScan Desktop Workstation

## 0. Đồng bộ & Phạm vi (`Sync Metadata`)
- **Last Synced Commit:** `9915728f01f0` *(nền `main`/`develop` mới nhất của nhóm + tích hợp gói V3 trên nhánh thẳng `feat/khang-v3-on-9915728`)*
- **Last Synced Date:** `2026-12-06`
- **Working Tree at Sync:** `clean` *(đồng bộ chuẩn hóa VLM đa phần cứng `vlm_config.py`, xóa tài khoản, tách module report 4-sheet & sửa UI inspection của `9915728` với gói ONNX V3 `YOLO11s`, VLM `llama_br14_v3`, LangGraph, Trend Summary & Backup/Restore)*
- **Catalog Scope:** `src/agroscan/`, `server/`, `scripts/`, `tests/`, `docs/`, `models/weights/khang_ai_manifest.json` *(bỏ qua `.venv/`, `captures/`, file `.onnx` nhị phân, `.env`)*

---

## 1. Bản đồ Kiến trúc & Luồng dữ liệu

```mermaid
flowchart LR
    Entry["run.py / src/agroscan/main.py"] --> UI["src/agroscan/ui/main_window.py"]
    UI --> Pages["ui/pages/* & ui/components/*"]
    Pages --> Graph["services/inspection_graph.py"]
    Pages --> Repo["postgres_repository.py / mock_repository.py"]
    Pages --> Reports["services/trend_summary_service.py + pdf_report_service.py"]
    Graph --> Vision["khang_ai_adapter.py + yolo_engine.py + rule_engine.py"]
    Graph --> VlmClient["services/vlm_client.py"]
    VlmClient --> Bridge["server/qwen_service.py (Loopback 127.0.0.1:8000)"]
    Repo --> DB["scripts/db_v1_2/01_schema.sql (PostgreSQL v1.2)"]
    Ops["scripts/venue_backup_restore.py"] --> Backup["services/backup_restore_service.py"]
```

### Điểm khởi chạy chính (`Entrypoints`)
| Thành phần | Đường dẫn | Vai trò khởi chạy |
| :--- | :--- | :--- |
| Desktop Launcher | `run.py` | Tự chọn `.venv`, bật VLM bridge nội bộ (nếu `ai_url` là `127.0.0.1:8000`), gọi `agroscan.main.main` |
| App Core Entry | `src/agroscan/main.py` | Parse `--demo` / `--create-admin`, cấu hình repository, khởi chạy `MainWindow` & `LoginDialog` |
| VLM HTTP Bridge | `server/qwen_service.py` | Server HTTP loopback REST (`127.0.0.1:8000`) chuyển tiếp LM Studio / `llama.cpp` |
| Venue Backup CLI | `scripts/venue_backup_restore.py` | CLI thực thi `backup`, `restore`, `verify` và ký kiểm thử RSA-PSS |
| Integrated Test Runner | `run_tests.py` | Chạy toàn bộ bộ test trong `tests/` với `QT_QPA_PLATFORM=offscreen` |

---

## 2. Danh mục Module & Bản đồ Ảnh hưởng (`Blast-Radius Inventory`)

> Kiểm tra bảng này trước khi đổi chữ ký hàm, schema DB/JSON hay state dùng chung.

| Đường dẫn File / Module | Trách nhiệm cốt lõi (1 dòng) | Symbols / Exports chính | Phụ thuộc vào (`Imports`) | Được gọi bởi (`Callers`) | File Test tương ứng |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `src/agroscan/models/inspection_models.py` | Mô hình miền kiểm định, lô, hộp QR & phiên | `BoxCode`, `Product`, `Order`, `InspectionSession`, `InspectionRecord`, `AiRecommendation` | stdlib | Toàn bộ `services/` & `ui/` | `tests/test_sprint2_checklist.py` |
| `src/agroscan/models/user_models.py` | Mô hình người dùng, vai trò RBAC & session token | `Role`, `User`, `AuthSession` | stdlib | `mock_auth.py`, `postgres_auth.py`, `main_window.py` | `tests/test_task_3_2_5_7.py` |
| `src/agroscan/models/vlm_models.py` | Parser & validate chặt Schema VLM JSON 1.0 | `SCHEMA_VERSION`, `VlmAnalysis`, `VlmErrorCode`, `parse_vlm_response` | stdlib | `vlm_client.py`, `inspection_graph.py`, `vlm_result_panel.py` | `tests/test_vlm_lm_studio_normalization.py` |
| `src/agroscan/services/khang_ai_adapter.py` | Nạp manifest gói ONNX V3 (`schema/2`) đa quả & kiểm SHA-256 | `KhangAiAdapter`, `load_khang_manifest`, `load_product_detector_preset` | `yolo_engine.py`, `container_classifier.py` | `live_inspection_page.py`, `inspection_graph.py` | `tests/test_khang_ai_integration.py` |
| `src/agroscan/services/yolo_engine.py` | Suy luận ONNX Runtime, NMS & thread nền preview | `YoloEngine`, `YoloInferenceThread`, `BoundingBox`, `draw_detections_on_qimage` | `numpy`, `onnxruntime`, `PySide6` | `khang_ai_adapter.py`, `live_inspection_page.py`, `inspection_graph.py` | `tests/test_week1_evidence_and_yolo.py` |
| `src/agroscan/services/container_classifier.py` | Kiểm tra trước 4 lớp ResNet18 dạng advisory | `ContainerCheckResult`, `ContainerClassifier` | `onnxruntime`, `Pillow`, `numpy` | `khang_ai_adapter.py`, `live_inspection_page.py` | `tests/test_khang_ai_integration.py` |
| `src/agroscan/services/rule_engine.py` | Đánh giá tiêu chí chất lượng deterministic & Needs Review | `assess_inspection`, `count_only_assessment` | `inspection_models.py` | `live_inspection_page.py`, `inspection_graph.py` | `tests/test_week2_rule_engine_and_review_flow.py` |
| `src/agroscan/services/evidence_service.py` | Lưu byte ảnh gốc bất biến (`originals/`), ảnh dẫn xuất (`annotated/`) & băm SHA-256 | `capture_and_save_evidence`, `save_annotated_derivative`, `verify_evidence_status`, `resolve_evidence_path` | `app_settings.py`, `minio_storage_service.py`, `storage_service.py`, `PySide6` | `live_inspection_page.py`, `evidence_viewer_dialog.py`, `pdf_report_service.py` | `tests/test_week1_evidence_and_yolo.py`, `tests/test_minio_storage_integration.py` |
| `src/agroscan/services/minio_storage_service.py` | Client MinIO S3 nội bộ LAN, kiểm soát bất biến, re-hash & CLI `--init-bucket` | `MinioConfig`, `MinioEvidenceClient`, `resolve_minio_config`, `validate_minio_endpoint` | `minio`, `urllib3`, `app_settings.py`, `database.py` | `storage_service.py`, `evidence_service.py`, `backup_restore_service.py`, `server/health_api.py` | `tests/test_minio_storage_integration.py` |
| `src/agroscan/services/storage_service.py` | Bộ định tuyến kho ảnh thống nhất giữa `local_smb` và `minio` kèm cache đọc | `StorageService`, `StorageProbeResult`, `probe_storage_access`, `probe_minio_access` | `app_settings.py`, `minio_storage_service.py` | `connection_checker.py`, `evidence_service.py` | `tests/test_minio_storage_integration.py` |
| `server/health_api.py` | FastAPI `/health` kiểm tra đồng bộ PostgreSQL, MinIO và VLM Bridge (không lộ secret) | `app`, `collect_health_status`, `health` | `fastapi`, `database.py`, `minio_storage_service.py` | `docker-compose.yml` (`health-api`), `uvicorn` | `tests/test_minio_storage_integration.py` |
| `src/agroscan/services/vlm_config.py` | Cấu hình VLM đa phần cứng (`os.environ` > `.env` > `AgroScan.ini` > `auto`) & discovery `/v1/models` bỏ embed/rerank | `VlmRuntimeConfig`, `resolve_vlm_config`, `pick_lm_studio_vision_model`, `discover_lm_studio_model`, `resolve_effective_lm_studio_model` | `app_settings.py`, `database.py`, `urllib` | `vlm_client.py`, `server/qwen_service.py` | `tests/test_qwen_deep_analysis.py`, `tests/test_vlm_v3_9915728_coexistence.py` |
| `src/agroscan/services/vlm_client.py` | Client loopback POST VLM + nén RAM JPEG theo `vlm_config` + `QThread` an toàn UTF-8 | `request_deep_analysis`, `VlmAnalysisThread`, `_validate_local_endpoint_url`, `_encode_image_for_vlm` | `vlm_models.py`, `vlm_config.py`, `mock_ai.py`, `urllib` | `live_inspection_page.py`, `inspection_graph.py` | `tests/test_khang_ai_integration.py`, `tests/test_qwen_deep_analysis.py`, `tests/test_vlm_v3_9915728_coexistence.py` |
| `server/qwen_service.py` | Bridge HTTP loopback, `lm_studio` (`auto` + khóa VRAM) & `llama_br14_v3` đa quả (`APPLE`/`ORANGE`/`BANANA`) | `build_vlm_response`, `create_server`, `_call_lm_studio`, `_call_llama_br14_v3`, `map_br14_v3_to_vlm_findings`, `_normalize_lm_studio_findings` | `vlm_config.py`, `vlm_models.py`, `Pillow`, `urllib`, `http.server` | `run.py`, `vlm_client.py` (qua HTTP) | `tests/test_vlm_br14_v3_multiproduct.py`, `tests/test_vlm_lm_studio_normalization.py`, `tests/test_qwen_deep_analysis.py` |
| `src/agroscan/services/inspection_graph.py` | Đồ thị LangGraph 5 nút, fallback, resume & handoff lock | `run_inspection_graph`, `build_inspection_graph`, `AsyncReviewHandoffCoordinator` | `langgraph`, `khang_ai_adapter.py`, `rule_engine.py`, `vlm_client.py` | Pipeline & service orchestration | `tests/test_langgraph_inspection_flow.py` |
| `src/agroscan/services/trend_summary_service.py` | Tóm tắt xu hướng tiếng Anh + hậu kiểm số & mệnh đề | `build_trend_aggregate_payload`, `verify_summary_numbers_match_payload`, `generate_english_trend_summary` | `inspection_models.py`, `urllib` | `reports_page.py`, `pdf_report_service.py` | `tests/test_trend_summary_3_5_5_3.py` |
| `src/agroscan/services/pdf_report_service.py` | Điểm vào xuất chứng nhận PDF, PDF tổng hợp (`summary_pdf`) & Excel (`excel_report`) | `export_inspection_record_pdf`, `export_summary_report_pdf`, `export_report_excel` | `reportlab`, `summary_pdf.py`, `excel_report.py`, `trend_summary_service.py` | `reports_page.py`, `assessment_result_page.py` | `tests/test_trend_summary_3_5_5_3.py`, `tests/test_ui_layout_and_reports_v12.py` |
| `src/agroscan/services/summary_pdf.py` | Trình dựng báo cáo PDF tổng hợp (`reportlab`, biểu đồ & `Optional Local English Trend Summary`) | `write_summary_pdf`, `page_decorator` | `reportlab`, `report_common.py`, `evidence_service.py` | `pdf_report_service.py` | `tests/test_ui_layout_and_reports_v12.py`, `tests/test_trend_summary_3_5_5_3.py` |
| `src/agroscan/services/excel_report.py` | Trình dựng Excel 4 sheet (`Dashboard`, `Inspections`, `Lots`, `Evidence`) + sheet `AI Trend Summary` tùy chọn & chống formula injection | `write_excel_report`, `_sanitize_excel_cell` | `openpyxl`, `report_common.py` | `pdf_report_service.py` | `tests/test_ui_layout_and_reports_v12.py`, `tests/test_trend_summary_3_5_5_3.py`, `tests/test_vlm_v3_9915728_coexistence.py` |
| `src/agroscan/services/report_common.py` | Theme đỏ và tổng hợp thống kê dùng chung cho PDF & Excel | `ReportStats`, `build_stats`, `OUTCOME_COLORS` | `inspection_models.py` | `summary_pdf.py`, `excel_report.py` | `tests/test_ui_layout_and_reports_v12.py` |
| `src/agroscan/services/sampling.py` | Chọn mẫu AQL xác định và kiểm tra biên `n` cho lô | `sample_positions`, `demo_rule_for` | stdlib | `postgres_repository.py`, `mock_repository.py` | `tests/test_sampling.py` |
| `src/agroscan/services/demo_reset.py` | Reset sạch dữ liệu DB demo cục bộ an toàn (từ chối DB ngoài `agroscan_dev`) | `reset_demo_database` | `database.py`, `psycopg2` | `src/agroscan/main.py` | `tests/test_sampling.py` |
| `src/agroscan/services/order_import/parser.py` | Đọc CSV/XLSX import đơn hàng nhiều batch và kiểm tra header | `parse_order_file` | `openpyxl`, `csv` | `data_import_page.py`, `order_import/validator.py` | `tests/test_parser.py`, `tests/test_order_import.py` |
| `src/agroscan/services/order_import/normalizer.py` | Chuẩn hóa tên cột tiếng Việt/Anh và giá trị ô import | `normalize_header`, `normalize_cell`, `parse_int` | stdlib | `order_import/parser.py`, `order_import/validator.py` | `tests/test_normalizer.py` |
| `src/agroscan/services/order_import/validator.py` | Kiểm tra hợp lệ dữ liệu import đơn/lô đa batch | `validate_order_rows` | `order_import/normalizer.py` | `data_import_page.py` | `tests/test_order_import.py` |
| `src/agroscan/services/backup_restore_service.py` | Sao lưu MVCC `--snapshot` + MinIO, phục hồi `<= 63B`/bucket cô lập & RSA-PSS | `create_venue_backup`, `restore_to_isolated_target`, `verify_restored_environment`, `verify_rsa_pss_sha256` | `psycopg2`, `database.py`, `khang_ai_adapter.py`, `minio_storage_service.py` | `scripts/venue_backup_restore.py` | `tests/test_backup_restore_3_6_5_4.py`, `tests/test_minio_storage_integration.py` |
| `src/agroscan/services/postgres_repository.py` | Lưu trữ nghiệp vụ & đọc/ghi trên PostgreSQL v1.2 | `PostgresRepository` | `database.py`, `inspection_models.py`, `storage_service.py` | `src/agroscan/main.py`, các trang trong `src/agroscan/ui/pages/` | `tests/test_postgres_repository.py` |
| `src/agroscan/services/database.py` | Đọc `.env`, phân giải `DbConfig` & mở kết nối DB | `DbConfig`, `parse_env_file`, `resolve_db_config`, `get_connection` | `psycopg2` | `postgres_repository.py`, `backup_restore_service.py` | `tests/test_postgres_repository.py` |
| `src/agroscan/ui/main_window.py` | Cửa sổ chính, điều hướng RBAC 11 màn hình & session timer | `MainWindow` | `navigation.py`, `ui/pages/*`, `i18n.py` | `src/agroscan/main.py`, `tests/autorun.py`, `tests/e2e_walkthrough.py` | `tests/test_sprint34_integration.py` |
| `src/agroscan/ui/pages/live_inspection_page.py` | Chụp/nhập ảnh, chạy ONNX nền, đếm toàn hộp & gọi VLM | `LiveInspectionPage`, `_PreviewLifetime` | `khang_ai_adapter.py`, `yolo_engine.py`, `vlm_client.py` | `main_window.py` | `tests/test_khang_ai_integration.py` |
| `src/agroscan/ui/pages/reports_page.py` | Bảng KPI, khối `AI Trend Summary` 5 trạng thái & xuất báo cáo | `ReportsPage`, `_TrendSummaryWorker` | `trend_summary_service.py`, `pdf_report_service.py` | `main_window.py` | `tests/test_trend_summary_3_5_5_3.py` |

---

## 3. Hợp đồng Dữ liệu, API & Biến Môi trường

### 3.1. Shared Schemas & Models
| Hợp đồng / Schema | Nguồn chân lý | Các nơi tiêu thụ bắt buộc đồng bộ |
| :--- | :--- | :--- |
| VLM JSON Schema 1.0 | `docs/api/vlm_analysis.schema.json` | `src/agroscan/models/vlm_models.py`, `server/qwen_service.py`, `src/agroscan/services/vlm_client.py` |
| PostgreSQL Design v1.2 | `scripts/db_v1_2/01_schema.sql` & `scripts/db_v1_2/02_seed.sql` | `src/agroscan/services/postgres_repository.py`, `src/agroscan/services/backup_restore_service.py` |
| ONNX Bundle Manifest (`schema/2`, gói V3 + `br14-v3`) | `models/weights/khang_ai_manifest.json` | `src/agroscan/services/khang_ai_adapter.py`, `src/agroscan/services/inspection_graph.py` |
| LangGraph Checkpoint Schema | `CHECKPOINT_KEYS` trong `src/agroscan/services/inspection_graph.py` | `run_inspection_graph`, `AsyncReviewHandoffCoordinator`, `tests/test_langgraph_inspection_flow.py` |
| Backup Manifest Schema | `BACKUP_MANIFEST_SCHEMA` (`agroscan.backup.v1`) trong `src/agroscan/services/backup_restore_service.py` | `scripts/venue_backup_restore.py`, `tests/test_backup_restore_3_6_5_4.py` |

### 3.2. HTTP Endpoints & CLI Commands
| Method / Lệnh | Đường dẫn / Cú pháp | Đầu vào chính | Đầu ra / Tác dụng |
| :--- | :--- | :--- | :--- |
| `GET /health`, `GET /api/v1/health` | `http://127.0.0.1:8001` (`server/health_api.py`) & `:8000` (`server/qwen_service.py`) | *(không)* | JSON trạng thái PostgreSQL, MinIO S3 & VLM Bridge (200 OK / 503 Degraded) |
| `POST /api/v1/vlm/analyze` | `http://127.0.0.1:8000` | JSON `{box_code, product_code, image_base64, context}` (`<= 20 MiB`) | JSON theo `docs/api/vlm_analysis.schema.json` |
| `POST /v1/chat/completions` | `http://127.0.0.1:1234` hoặc `:18080` | Messages OpenAI-compatible (+ ảnh base64 hoặc JSON KPI) | JSON phản hồi VLM hoặc tóm tắt tiếng Anh |
| `python run.py` | `[--demo]` / `[--create-admin <user>]` | Cấu hình `.env` & `settings.ini` | Chạy AgroScan Workstation (kèm hoặc không DB) |
| `python scripts/venue_backup_restore.py` | `backup \| restore \| verify` | `--db-name`, `--storage-root`, `--backup-dir`, `--target-db`, `--target-storage-root` | JSON báo cáo sao lưu/khôi phục/kiểm RSA-PSS |

### 3.3. Biến Môi trường (Chỉ ghi tên biến & mặc định — CẤM ghi giá trị secret)
| Tên biến | Mặc định | Mục đích |
| :--- | :--- | :--- |
| `AGROSCAN_DB_HOST`, `AGROSCAN_DB_PORT`, `AGROSCAN_DB_NAME`, `AGROSCAN_DB_USER`, `AGROSCAN_DB_PASSWORD` | `127.0.0.1` / `5432` / `agroscan` / `postgres` / *(trống)* | Cấu hình kết nối PostgreSQL v1.2 (`.env` nạp không ghi đè env) |
| `PGUSER_ADMIN`, `PGPASSWORD_ADMIN`, `PGPASSWORD`, `PGHOST`, `PGPORT`, `PGDATABASE` | *(nạp từ môi trường hoặc file cấu hình admin DB cục bộ)* | Truyền thông tin kết nối cho tiến trình con `pg_dump` / `pg_restore` qua env |
| `AGROSCAN_STORAGE_PATH` | *(cài đặt `storage_path`)* | Ghi đè thư mục lưu ảnh bằng chứng gốc |
| `AGROSCAN_STORAGE_BACKEND`, `AGROSCAN_MINIO_ENDPOINT`, `AGROSCAN_MINIO_BUCKET`, `AGROSCAN_MINIO_SECURE`, `AGROSCAN_MINIO_REGION`, `AGROSCAN_MINIO_OBJECT_LOCK` | `local_smb` / `127.0.0.1:9000` / `agroscan-evidence` / `false` / `us-east-1` / `false` | Chọn backend (`local_smb` hoặc `minio`) và cấu hình MinIO nội bộ LAN |
| `AGROSCAN_MINIO_ACCESS_KEY`, `AGROSCAN_MINIO_SECRET_KEY`, `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD` | `agroscan_minio` / *(trống)* | Khóa truy cập MinIO (chỉ đọc từ env/`.env`, cấm lưu vào `AgroScan.ini`) |
| `AGROSCAN_BIND_ADDR`, `AGROSCAN_HEALTH_PORT` | `127.0.0.1` / `8001` | Địa chỉ bind LAN (`0.0.0.0` cho PC Server) và cổng FastAPI `/health` |
| `AGROSCAN_VLM_HOST`, `AGROSCAN_VLM_PORT`, `AGROSCAN_VLM_BACKEND` | `127.0.0.1` / `8000` / `lm_studio` | Địa chỉ lắng nghe và backend VLM (`lm_studio`, `llama_br14`, `llama_br14_v3`) cho `server/qwen_service.py` |
| `AGROSCAN_LM_STUDIO_URL`, `AGROSCAN_LLAMA_URL`, `AGROSCAN_TREND_LLM_URL` | `127.0.0.1:1234` / `127.0.0.1:18080` | URL upstream nội bộ OpenAI-compatible (chặn non-loopback mặc định) |
| `AGROSCAN_VLM_MODEL`, `AGROSCAN_LLAMA_MODEL`, `AGROSCAN_TREND_LLM_MODEL` | `auto` / `Qwen3-VL-4B-Instruct-Q4_K_M` / `qwen2.5-vl` | Tự nhận diện vision model qua `/v1/models` (`auto`) hoặc chỉ định model cụ thể |
| `AGROSCAN_VLM_MAX_IMAGE_DIM`, `AGROSCAN_VLM_JPEG_QUALITY`, `AGROSCAN_VLM_MAX_TOKENS`, `AGROSCAN_VLM_UPSTREAM_TIMEOUT_S` | `512` (8GB: `768`) / `82` (`85`) / `450` (`600`) / `120.0` (`90`) | Profile đa phần cứng (`4 GB` mặc định hoặc `8–16 GB+` trong `.env` cục bộ) |
| `AGROSCAN_LM_STUDIO_MAX_TOKENS`, `AGROSCAN_VLM_MAX_IMAGE_EDGE` | `900` / `1280` | Giới hạn fallback cho bridge `server/qwen_service.py` (`llama_br14*` / resize Pillow) |
| `AGROSCAN_VLM_API_KEY`, `AGROSCAN_LLAMA_KEY_FILE`, `AGROSCAN_ALLOW_LAN_VLM` | *(trống)* / *(trống)* / `0` | Nạp Bearer key local nếu cần và khóa chế độ chỉ loopback (`0`) |

---

## 4. Bản đồ Vận hành & Kiểm thử (`Runbook & Test Map`)
| Tầng kiểm tra / Vận hành | Lệnh chuẩn thực tế | Phạm vi bảo vệ |
| :--- | :--- | :--- |
| Targeted Modules | `python -B -m unittest tests.test_langgraph_inspection_flow tests.test_trend_summary_3_5_5_3 tests.test_backup_restore_3_6_5_4 tests.test_vlm_lm_studio_normalization tests.test_vlm_br14_v3_multiproduct` | LangGraph parity/resume/concurrency, Trend Summary + Excel formula guard, Backup MVCC + RSA-PSS, VLM OCR & `llama_br14_v3` đa quả |
| Full Suite + PostgreSQL 18 | `python -X faulthandler -B run_tests.py` | Toàn bộ `171+` tests xuyên suốt DB v1.2, ONNX V3, VLM `br14-v3`, UI và bảo mật |
| E2E Walkthrough & Auto-Run | `python -B tests/e2e_walkthrough.py` & `python -B tests/autorun.py --headless-check` | Luồng đăng nhập → Catalog → Intake → Inspection → Expiry & duyệt giao diện offscreen |
| Packaging & Manifest | `pyproject.toml`, `requirements.txt`, `scripts/build_exe.bat` | Khai báo dependency đồng nhất và script đóng gói Windows |

---

## 5. Bất biến Kiến trúc, Giới hạn Tài nguyên & Ranh giới Bảo mật
- **Invariants (Cấm phá vỡ):** Giữ nguyên 19 khóa `CHECKPOINT_KEYS` trong `src/agroscan/services/inspection_graph.py`; băm SHA-256 ảnh gốc trước chú thích; tách riêng `total_objects` và `expected_quantity` (`N`); không chuyển `defect_classification_available=False` sang `PASS`.
- **Resource Constraints:** GPU phát triển 8 GB VRAM — ảnh gửi VLM tự thu gọn cạnh dài tối đa `1280px`; mọi `QThread` nền (`_TrendSummaryWorker`, `_PreviewLifetime`, `VlmAnalysisThread`) đều phải `wait()` / cleanup an toàn tránh crash `deleteLater` khi thoát.
- **Security Boundaries:** Chặn SSRF non-loopback (`ProxyHandler({})`, `_NoRedirectHandler`); `src/agroscan/services/pdf_report_service.py` escape ký tự mở đầu công thức Excel; `src/agroscan/services/backup_restore_service.py` cấm ghi đè DB nguồn/hệ thống, giới hạn identifier PostgreSQL `<= 63` byte, chặn path traversal/symlink và không truyền mật khẩu DB qua CLI arguments.

---

## 6. Lịch sử Đồng bộ Gần nhất
| Ngày | Commit / Mốc | Tóm tắt cập nhật vào Catalog |
| :--- | :--- | :--- |
| `2026-11-28` | `a6c0a7765fa0` | Khởi tạo catalog toàn dự án sau khi hoàn tất LangGraph, Trend Summary, Backup/Restore & 10 bản vá đối kháng Codex (`init`). |
| `2026-12-05` | `e2f9f59` (`BL-08` V3) | Đồng bộ gói model ONNX V3, backend VLM đa sản phẩm `llama_br14_v3` (`br14-v3`) và `tests/test_vlm_br14_v3_multiproduct.py`. |
| `2026-12-06` | `feat/khang-v3-on-9915728` | Đặt nhánh thẳng 1 commit trên nền `9915728` (giữ nguyên 100% UI `9915728`, tích hợp ONNX V3 + `llama_br14_v3` + LangGraph + Trend Summary + Backup/Restore + test 4-quadrant). |
| `2026-12-12` | `develop` (MinIO S3 + Branch Sync) | Hợp nhất `Ninh---Bản-sửa-11/12` & `feat/3.4.5.7-versioned-history-audit-filters`; triển khai MinIO S3 fail-closed, `annotated_key`, FastAPI `/health`, Docker Compose + Windows LAN scripts và backup/restore đồng bộ DB+MinIO. |
