# Hướng dẫn Cài đặt & Kiểm thử Thủ công MinIO trên 1 Laptop (Không cần Docker)

Tài liệu này hướng dẫn từng bước để bạn **tự chạy và kiểm thử thủ công đầy đủ luồng MinIO Object Storage ngay trên laptop cá nhân** (một máy duy nhất, dùng `127.0.0.1`), trước khi đẩy code lên GitHub cho thành viên setup lên PC Case Server.

---

## 1. Giải thích trạng thái hiện tại trên màn hình Settings (Admin)

Nếu bạn mở **Settings → Infrastructure & Server Connections** và thấy:
- **PostgreSQL:** `Port 5432 on localhost is reachable (... fe_sendauth: no password supplied)` → PostgreSQL đang chạy, nhưng thông tin User/Password trong `.env` (hoặc ô User trên UI) chưa khớp hoặc thiếu mật khẩu.
- **AI Service (Qwen-VL):** `✓ Service responded (HTTP 200)` → Đã kết nối OK.
- **Image Storage (MinIO S3 / SMB Share):** `✗ MinIO credentials missing. Set AGROSCAN_MINIO_ACCESS_KEY and AGROSCAN_MINIO_SECRET_KEY in .env.` → Giao diện MinIO đã hoạt động đúng thiết kế bảo mật (không lưu secret trong `AgroScan.ini`), chỉ đang chờ bạn khai báo tài khoản MinIO trong `.env` và bật `minio.exe`.

---

## 2. Tải `minio.exe` (Không cần cài Docker Desktop)

1. Tải file thực thi chính thức cho Windows 64-bit tại:
   `https://dl.min.io/server/minio/release/windows-amd64/minio.exe`
2. Tạo thư mục và đặt file vào **một trong các vị trí** mà script `scripts/run_minio_local.ps1` tự động nhận diện:
   - Khuyến nghị (nằm ngoài repo Git): `e:\AgroScan_Project\04_minio_local\minio.exe`
   - Hoặc: `C:\minio\minio.exe`

*(Lưu ý: Nếu bạn thích dùng Docker Desktop thì chỉ cần chạy `docker compose up -d --build` sau bước 3, không cần tải `minio.exe`.)*

---

## 3. Cấu hình file `.env` trên Laptop

Mở file `e:\AgroScan_Project\AgroScan\.env` (nếu chưa có thì copy từ `.env.example`), kiểm tra và bổ sung các biến sau (thay mật khẩu cho khớp máy bạn):

```ini
# --- PostgreSQL (khớp với DB agroscan_dev bạn đang chạy) ---
AGROSCAN_DB_HOST=127.0.0.1
AGROSCAN_DB_PORT=5432
AGROSCAN_DB_NAME=agroscan_dev
AGROSCAN_DB_USER=agro_user
AGROSCAN_DB_PASSWORD=<mat_khau_db_cua_ban>

# --- MinIO S3 (chạy 1 máy trên laptop) ---
AGROSCAN_STORAGE_BACKEND=minio
AGROSCAN_MINIO_ENDPOINT=127.0.0.1:9000
AGROSCAN_MINIO_BUCKET=agroscan-evidence
AGROSCAN_MINIO_SECURE=false
AGROSCAN_MINIO_REGION=us-east-1
AGROSCAN_MINIO_OBJECT_LOCK=false

# Đặt tài khoản MinIO (Secret tối thiểu 8 ký tự!)
AGROSCAN_MINIO_ACCESS_KEY=agroscan_minio
AGROSCAN_MINIO_SECRET_KEY=AgroScanMinIO123!

# Bind localhost khi test 1 máy
AGROSCAN_BIND_ADDR=127.0.0.1
```

> **Quan trọng:** `AGROSCAN_MINIO_SECRET_KEY` phải dài **từ 8 ký tự trở lên**, nếu ngắn hơn MinIO server sẽ từ chối khởi động. Không bao giờ commit file `.env` lên Git.

---

## 4. Khởi động MinIO Server & Kiểm tra Bucket

Mở **PowerShell** tại thư mục `e:\AgroScan_Project\AgroScan`:

```powershell
.\scripts\run_minio_local.ps1
```

Script này sẽ tự động:
1. Đọc cấu hình từ `.env`.
2. Khởi chạy `minio.exe` lưu dữ liệu vào `e:\AgroScan_Project\agroscan_minio_data\` (API `:9000`, Console `:9001`).
3. Chờ `/minio/health/live` trả `200 OK`.
4. Tự động tạo bucket `agroscan-evidence` và bật **Object Versioning**.

Kiểm tra nhanh trên trình duyệt:
- Mở `http://127.0.0.1:9001`, đăng nhập bằng `AGROSCAN_MINIO_ACCESS_KEY` / `AGROSCAN_MINIO_SECRET_KEY` → kiểm tra thấy bucket **`agroscan-evidence`** (Versioning: `Enabled`).

*(Tùy chọn)* Nếu muốn test luôn **FastAPI Health API (`/health`)**, mở thêm 1 terminal chạy:
```powershell
.\.venv\Scripts\uvicorn.exe server.health_api:app --host 127.0.0.1 --port 8001
```
Sau đó mở trình duyệt vào `http://127.0.0.1:8001/health` để xem JSON kiểm tra đồng thời PostgreSQL + MinIO + VLM.

---

## 5. Kịch bản Kiểm thử Thủ công trên App (Từ Settings → Live Inspection → Integrity)

### Bước 1: Kiểm tra trang Settings của Admin
1. Chạy ứng dụng:
   ```powershell
   .\.venv\Scripts\python.exe run.py
   ```
   *(Nếu chạy chế độ có DB thật, bỏ `--demo`; nếu chạy `run.py --demo` vẫn test được nút `Test Access` của MinIO trong Settings như bình thường).*
2. Đăng nhập quyền **Admin** → vào **Settings**.
3. Cuộn xuống thẻ **IMAGE STORAGE (MINIO S3 / SMB SHARE)**:
   - Kiểm tra `Credentials (.env)` đã đổi sang trạng thái **`Configured via .env`** (thay vì `Missing...`).
   - Chọn **Storage Backend**: `MinIO S3 (LAN / Local)`.
   - **MinIO Endpoint**: `127.0.0.1:9000`.
   - **Evidence Bucket**: `agroscan-evidence`.
   - Bấm **Test Access** → kết quả phải hiện dấu tích **xanh**: `MinIO bucket 'agroscan-evidence' at 127.0.0.1:9000 is reachable (... ms).`
   - Bấm **Save Settings** ở góc dưới nếu bạn có thay đổi từ `Local / SMB Share` sang `MinIO S3`.
4. **Test tình huống lỗi (âm tính):** Thử đổi port thành `127.0.0.1:9999` rồi bấm **Test Access** → app phải báo lỗi đỏ gọn gàng sau ~3 giây, **không bị đơ/treo giao diện**, sau đó sửa lại `127.0.0.1:9000` và bấm **Save**.

### Bước 2: Chạy Live Smoke Test tự động vào MinIO thật
Mở PowerShell tại `e:\AgroScan_Project\AgroScan` và chạy:
```powershell
$env:AGROSCAN_LIVE_MINIO="1"; .\.venv\Scripts\python.exe -B -m unittest tests.test_minio_storage_integration -v
```
Kiểm tra dòng `test_live_minio_probe_upload_conflict_and_verify` báo **`ok`** (cùng 12 test mock khác, tổng **13/13 ok**).

### Bước 3: Kiểm tra Chụp ảnh gốc + Ảnh chú thích + Fail-Closed trên UI
1. Đăng nhập tài khoản **Inspector** (hoặc Admin ở chế độ thường, **không** dùng `--demo` nếu muốn ghi vào PostgreSQL thật).
2. Vào **Box Intake** → chọn/quét 1 hộp hàng → bắt đầu phiên kiểm tra (**Live Inspection**).
3. Chụp hoặc import 1 ảnh trái cây → chạy nhận diện YOLO:
   - Mở MinIO Console `http://127.0.0.1:9001` → vào bucket `agroscan-evidence`:
     - Thư mục `originals/operational/...` chứa **ảnh gốc sạch** (không dính bounding box).
     - Thư mục `annotated/operational/...` chứa **ảnh đã vẽ bounding box** (`_annot.png`).
   - Bấm mở ảnh trong **Evidence Viewer** trên app → kiểm tra nút chuyển đổi **Original / Annotated** hoạt động bình thường và nhãn toàn vẹn hiển thị **Verified (SHA-256 Match)**.
4. **Test Fail-Closed (bắt buộc theo `TC-S3-FC07-06`):**
   - Đóng cửa sổ `minio.exe` đang chạy để giả lập mất kết nối server.
   - Quay lại app bấm chụp/import ảnh mới → app phải **chặn không cho lưu bằng chứng** và hiện thông báo lỗi kết nối MinIO (không âm thầm lưu thiếu ảnh).
   - Bật lại `.\scripts\run_minio_local.ps1` rồi chụp lại bình thường.

---

## 6. Cách hoạt động tóm tắt (Để đối chiếu khi bảo vệ đồ án)

1. **Tách bạch Secret:** `AgroScan.ini` chỉ lưu `storage_backend`, `endpoint`, `bucket`, `use_tls`. Access Key / Secret Key luôn đọc từ biến môi trường hoặc `.env` để không lộ khi chia sẻ cấu hình.
2. **Bất biến ảnh gốc (`3.4.5.4`):** Khi chụp/import, app băm **SHA-256 trên byte PNG gốc** trước khi vẽ bounding box, upload lên `originals/...` kèm metadata `x-amz-meta-sha256`, rồi mới vẽ bbox và upload ảnh dẫn xuất sang `annotated/...`. Cả `object_key` và `annotated_key` được chèn cùng lúc vào `agroscan.inspection_images` trước khi trigger `retain_images` khóa dòng bất biến.
3. **Chống cache giả (`3.4.5.6`):** Khi xác minh toàn vẹn (`verify_evidence_status`), app tải stream trực tiếp từ MinIO để băm lại SHA-256 (bỏ qua cache đĩa cục bộ), nên nếu file trên MinIO bị sửa 1 byte hoặc bị xóa sẽ phát hiện ngay (`mismatch` / `missing`).
