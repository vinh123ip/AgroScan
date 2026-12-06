"""Decode QR codes from images (camera frames or image files) with OpenCV.

Used by the Box Intake "QR Scan" dialog. The decoder only turns pixels into text;
whether that text is a valid box label is decided by the intake page.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterator, Optional

import cv2
import numpy as np
from PySide6.QtGui import QColor, QImage, QPainter

_DETECTOR = None


def _detector() -> "cv2.QRCodeDetector":
    global _DETECTOR
    if _DETECTOR is None:
        _DETECTOR = cv2.QRCodeDetector()
    return _DETECTOR


def qimage_to_gray(image: QImage) -> Optional[np.ndarray]:
    """Return a contiguous 8-bit grayscale copy of ``image`` (None when the image is empty)."""
    if image is None or image.isNull():
        return None
    if image.hasAlphaChannel():
        # Transparent PNGs (common for QR codes downloaded from the web): flatten onto white,
        # otherwise the transparent area turns black and hides the symbol.
        flat = QImage(image.size(), QImage.Format.Format_RGB32)
        flat.fill(QColor("white"))
        painter = QPainter(flat)
        painter.drawImage(0, 0, image)
        painter.end()
        image = flat
    gray = image.convertToFormat(QImage.Format.Format_Grayscale8)
    width, height, stride = gray.width(), gray.height(), gray.bytesPerLine()
    buffer = np.frombuffer(gray.constBits(), dtype=np.uint8, count=stride * height)
    return np.ascontiguousarray(buffer.reshape(height, stride)[:, :width]).copy()


def _variants(gray: np.ndarray) -> Iterator[np.ndarray]:
    """Yield progressively more forgiving versions of the image (cheap ones first)."""
    yield gray
    # Labels cropped tight to the symbol have no quiet zone; add one.
    yield cv2.copyMakeBorder(gray, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)
    if max(gray.shape) < 900:
        yield cv2.resize(gray, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    yield binary
    # Light symbol on a dark background (inverted colours).
    yield cv2.copyMakeBorder(255 - gray, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)


def decode_qr_gray(gray: np.ndarray) -> Optional[str]:
    """Decode the first QR symbol found in a grayscale array; ``None`` when there is none."""
    detector = _detector()
    for candidate in _variants(gray):
        try:
            text, _points, _straight = detector.detectAndDecode(candidate)
        except cv2.error:
            continue
        text = (text or "").strip()
        if text:
            return text
    return None


def decode_qr_from_qimage(image: QImage) -> Optional[str]:
    """Decode a QR code from a ``QImage`` (e.g. a camera frame)."""
    gray = qimage_to_gray(image)
    if gray is None:
        return None
    return decode_qr_gray(gray)


def decode_qr_from_file(path: str | Path) -> Optional[str]:
    """Decode a QR code from an image file.

    Raises ``ValueError`` when the file is not a readable image; returns ``None`` when the
    image is readable but contains no QR code.
    """
    image = QImage(str(path))
    if image.isNull():
        raise ValueError(f"Cannot open image: {path}")
    return decode_qr_from_qimage(image)
