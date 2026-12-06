"""Box Intake QR scan: decoding, camera/file dialog, and "stay in the current order" behaviour.

Scanning a crate QR only identifies the box and opens its order; it never starts an inspection.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from agroscan.models.inspection_models import BoxCode  # noqa: E402
from agroscan.services.i18n import get_language, set_language, tr  # noqa: E402
from agroscan.services.mock_repository import MockRepository  # noqa: E402
from agroscan.services.qr_decode import decode_qr_from_file, decode_qr_from_qimage  # noqa: E402
from agroscan.ui.components.qr_label_dialog import QrCodeWidget  # noqa: E402
from agroscan.ui.components.qr_scan_dialog import QrScanDialog  # noqa: E402
from agroscan.ui.pages.box_intake_page import BoxIntakePage  # noqa: E402
from agroscan.ui.theme import apply_theme  # noqa: E402
from tests.test_mvp_signing_reports_and_handoff import _make_complete_two_box_lot  # noqa: E402


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        apply_theme(app)
    return app  # type: ignore[return-value]


def _qr_image(payload: str) -> QImage:
    return QrCodeWidget(payload, 220).to_image(8)


class TestQrDecode(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_decodes_box_labels_from_images_and_files(self) -> None:
        for payload in ("AGS:DH00123-03/10", "AGS:DEMO-F-04-02/03"):
            self.assertEqual(decode_qr_from_qimage(_qr_image(payload)), payload)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "label.png"
            self.assertTrue(_qr_image("AGS:DH00121-01/10").save(str(path)))
            self.assertEqual(decode_qr_from_file(path), "AGS:DH00121-01/10")

    def test_decodes_transparent_png_and_inverted_colours(self) -> None:
        payload = "AGS:DH00123-03/10"
        source = _qr_image(payload).convertToFormat(QImage.Format.Format_ARGB32)
        for dark in (QColor(0, 0, 0, 255), QColor(20, 40, 160, 255)):
            transparent = source.copy()
            for y in range(transparent.height()):
                for x in range(transparent.width()):
                    is_light = transparent.pixelColor(x, y).red() > 128
                    transparent.setPixelColor(x, y, QColor(0, 0, 0, 0) if is_light else dark)
            self.assertEqual(decode_qr_from_qimage(transparent), payload)
        inverted = _qr_image(payload)
        inverted.invertPixels()
        self.assertEqual(decode_qr_from_qimage(inverted), payload)

    def test_image_without_qr_returns_none_and_unreadable_file_raises(self) -> None:
        blank = QImage(300, 300, QImage.Format.Format_RGB32)
        blank.fill(QColor("white"))
        self.assertIsNone(decode_qr_from_qimage(blank))
        with self.assertRaises(ValueError):
            decode_qr_from_file(Path(tempfile.gettempdir()) / "definitely_missing_qr_image.png")


class TestQrScanDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()
        cls.repo = MockRepository()

    def _dialog(self) -> QrScanDialog:
        page = BoxIntakePage(self.repo)
        self.addCleanup(page.deleteLater)
        # Same filter the Box Intake page hands to the dialog. No real camera in tests:
        # frames / files are fed to the dialog directly.
        return QrScanDialog(payload_filter=page._is_box_payload, use_camera=False)

    def test_valid_box_qr_is_accepted_once(self) -> None:
        dialog = self._dialog()
        self.assertTrue(dialog.handle_image(_qr_image("AGS:DH00121-01/10")))
        self.assertEqual(dialog.payload, "AGS:DH00121-01/10")
        dialog.deleteLater()

    def test_qr_that_is_not_a_box_label_keeps_dialog_open(self) -> None:
        dialog = self._dialog()
        self.assertFalse(dialog.handle_image(_qr_image("https://example.com/x")))
        self.assertEqual(dialog.payload, "")
        self.assertIn(tr("intake.qr_cam.err_not_box"), dialog.status_label.text())
        dialog.deleteLater()

    def test_import_from_file_success_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.png"
            _qr_image("AGS:DH00122-02/06").save(str(good))
            empty = Path(tmp) / "empty.png"
            blank = QImage(200, 200, QImage.Format.Format_RGB32)
            blank.fill(QColor("white"))
            blank.save(str(empty))
            broken = Path(tmp) / "broken.png"
            broken.write_bytes(b"not an image")

            dialog = self._dialog()
            self.assertFalse(dialog.import_image_file(str(empty)))
            self.assertIn(tr("intake.qr_cam.err_none"), dialog.status_label.text())
            self.assertFalse(dialog.import_image_file(str(broken)))
            self.assertIn(tr("intake.qr_cam.err_open"), dialog.status_label.text())
            self.assertEqual(dialog.payload, "")
            self.assertTrue(dialog.import_image_file(str(good)))
            self.assertEqual(dialog.payload, "AGS:DH00122-02/06")
            dialog.deleteLater()


class TestIntakeStaysInCurrentOrder(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def setUp(self) -> None:
        self.repo = MockRepository()
        self.page = BoxIntakePage(self.repo)
        self.confirm_calls: list[tuple[str, str]] = []
        self.confirm_answer = False

        def fake_confirm(current: str, new: str) -> bool:
            self.confirm_calls.append((current, new))
            return self.confirm_answer

        self.page._confirm_switch_order = fake_confirm  # type: ignore[method-assign]

    def tearDown(self) -> None:
        set_language("en")
        self.page.deleteLater()

    def test_scanning_never_starts_an_inspection(self) -> None:
        started: list[object] = []
        self.page.session_requested.connect(lambda *a: started.append(a))
        self.assertTrue(self.page.load_code("AGS:DH00121-03/10"))
        self.assertEqual(self.page.current_order.order_code, "DH00121")
        self.assertEqual(self.page.current_box_code.box_number, 3)
        self.assertEqual(started, [])

    def test_next_box_of_same_order_is_selected_without_asking(self) -> None:
        self.page.load_code("AGS:DH00121-03/10")
        self.assertTrue(self.page.scan_in_current_order("AGS:DH00121-07/10"))
        self.assertEqual(self.page.current_order.order_code, "DH00121")
        self.assertEqual(self.page.current_box_code.box_number, 7)
        # ... and again: scanning can continue box after box.
        self.assertTrue(self.page.scan_in_current_order("AGS:DH00121-02/10"))
        self.assertEqual(self.page.current_box_code.box_number, 2)
        self.assertEqual(self.confirm_calls, [])

    def test_box_of_other_order_asks_and_stay_keeps_current_order(self) -> None:
        self.page.load_code("AGS:DH00121-03/10")
        self.confirm_answer = False
        self.assertFalse(self.page.scan_in_current_order("AGS:DH00122-02/06"))
        self.assertEqual(self.confirm_calls, [("DH00121", "DH00122")])
        self.assertEqual(self.page.current_order.order_code, "DH00121")
        self.assertEqual(self.page.current_box_code.box_number, 3)

    def test_box_of_other_order_switches_when_confirmed(self) -> None:
        self.page.load_code("AGS:DH00121-03/10")
        self.confirm_answer = True
        self.assertTrue(self.page.scan_in_current_order("AGS:DH00122-02/06"))
        self.assertEqual(self.page.current_order.order_code, "DH00122")
        self.assertEqual(self.page.current_box_code.box_number, 2)

    def test_hardware_scanner_field_uses_the_same_guard(self) -> None:
        self.page.load_code("AGS:DH00121-03/10")
        self.page.scan_field.setText("AGS:DH00122-02/06")
        self.page._on_box_qr_scanned()
        self.assertEqual(self.confirm_calls, [("DH00121", "DH00122")])
        self.assertEqual(self.page.current_order.order_code, "DH00121")

    def test_unreadable_code_still_shows_the_usual_scan_error(self) -> None:
        self.page.load_code("AGS:DH00121-03/10")
        self.assertFalse(self.page.scan_in_current_order("AGS:NOPE-01/02"))
        self.assertEqual(self.confirm_calls, [])
        self.assertEqual(self.page.current_order.order_code, "DH00121")

    def test_order_with_every_sampled_box_inspected_switches_without_asking(self) -> None:
        order = _make_complete_two_box_lot(self.repo, "MVP-DONE-01")
        order.sampled_boxes = (1, 2)
        self.page.load_code(BoxCode("MVP-DONE-01", 1, 2).text)
        self.assertTrue(self.page._current_order_complete())
        self.assertTrue(self.page.scan_in_current_order("AGS:DH00121-03/10"))
        self.assertEqual(self.confirm_calls, [])
        self.assertEqual(self.page.current_order.order_code, "DH00121")

    def test_order_with_uninspected_sampled_box_is_not_complete(self) -> None:
        order = _make_complete_two_box_lot(self.repo, "MVP-OPEN-01")
        order.sampled_boxes = (1, 2)
        order.total_boxes = 3
        self.page.load_code(BoxCode("MVP-OPEN-01", 1, 3).text)
        order.sampled_boxes = (1, 2, 3)          # box 3 was never inspected
        self.assertFalse(self.page._current_order_complete())

    def test_top_qr_scan_button_switches_order_freely(self) -> None:
        self.page.load_code("AGS:DH00121-03/10")
        self.page._run_scan_dialog = lambda: "AGS:DH00124-05/08"  # type: ignore[method-assign]
        self.page._on_open_quick_qr_scan()
        self.assertEqual(self.page.current_order.order_code, "DH00124")
        self.assertEqual(self.page.current_box_code.box_number, 5)
        self.assertEqual(self.confirm_calls, [])

    def test_camera_button_in_card_is_guarded(self) -> None:
        self.page.load_code("AGS:DH00121-03/10")
        self.page._run_scan_dialog = lambda: "AGS:DH00122-02/06"  # type: ignore[method-assign]
        self.page._on_scan_cam_clicked()
        self.assertEqual(self.confirm_calls, [("DH00121", "DH00122")])
        self.assertEqual(self.page.current_order.order_code, "DH00121")

    def test_working_on_label_text(self) -> None:
        self.page.load_code("AGS:DH00121-03/10")
        self.assertEqual(self.page.working_on_label.text(), "Working on: DH00121")
        set_language("vi")
        self.page.retranslate_ui()
        self.assertEqual(self.page.working_on_label.text(), "Đang thực hiện: DH00121")
        self.assertEqual(get_language(), "vi")


if __name__ == "__main__":
    unittest.main()
