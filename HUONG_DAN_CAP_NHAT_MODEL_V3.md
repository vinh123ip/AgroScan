# Hướng dẫn Cập nhật Gói Model AI ONNX V3 (`AgroScan`)

## 1. Thành phần gói (`188.81 MiB` ONNX + manifest)
- `models/weights/apple_detector_open_box.onnx` — `YOLO11s` (`1280px`, `conf=0.30`, `iou=0.45`, Test `mAP@0.5 = 97.70%`)
- `models/weights/apple_detector_tray.onnx` — `YOLO11s` (`960px`, `conf=0.35`, `iou=0.45`, Test `mAP@0.5 = 97.40%`)
- `models/weights/orange_detector_open_box.onnx` — `YOLO11s` (`1280px`, `conf=0.45`, `iou=0.45`, Test `mAP@0.5 = 88.21%`)
- `models/weights/banana_detector_open_box.onnx` — `YOLO11s` (`1280px`, `conf=0.40`, `iou=0.60`, Test `mAP@0.5 = 81.36%`)
- `models/weights/container_4class_resnet18.onnx` — `ResNet18` 4 lớp (`apple`/`orange`/`banana`/`other`, Test Top-1 `88.70%`, chỉ cảnh báo tư vấn)
- `models/weights/khang_ai_manifest.json` — Manifest V3 (`schema: agroscan.khang-ai-onnx-bundle/2`)

> **Tương thích phần cứng & LM Studio (`vlm_config.py`):** Cả 5 file ONNX chạy 100% trên `CPUExecutionProvider` (`0 MiB` VRAM), không chiếm VRAM của LM Studio (4 GB / 8 GB / 16 GB+ đều dùng bình thường).

## 2. Cách cài đặt 1 bước (sau khi `git pull`)
1. Giải nén file `AgroScan_ONNX_V3_Bundle_20261206.zip` trực tiếp vào **thư mục gốc repo `AgroScan`** trên máy bạn (chọn **Replace / Ghi đè** để cập nhật đúng vào `models/weights/`).
2. Không xóa 4 file baseline 3 lớp có sẵn (`apple_defect.onnx`, `banana_defect.onnx`, `fruit_defect.onnx`, `mango_defect.onnx`).
3. Kiểm tra nhanh bằng 1 lệnh PowerShell tại thư mục gốc repo:

```powershell
python -c "import sys; sys.path.insert(0, 'src'); from agroscan.services.khang_ai_adapter import KhangAiAdapter; a = KhangAiAdapter(); print('V3_READY=', a.is_available(), a.load_error)"
```

Kết quả mong đợi: `V3_READY= True None`.
