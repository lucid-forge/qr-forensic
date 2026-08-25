from __future__ import annotations

from dataclasses import dataclass
import json
import re

from PIL import Image

from .imaging import matrix_image


@dataclass(frozen=True)
class DecodeResult:
    text: str
    raw_bytes: bytes = b""
    format_name: str = "QR Code"
    corrected_count: int = 0
    confidence: float = 0.5
    format_bits: int | None = None
    encoding_hint: str | None = None

    @property
    def assessment(self) -> "PayloadAssessment":
        return assess_payload(self.raw_bytes, self.text, self.encoding_hint)


@dataclass(frozen=True)
class PayloadAssessment:
    plausible: bool
    kind: str
    display_text: str
    raw_hex: str
    reason: str
    score: float


_STRUCTURED_PREFIXES = (
    "http://", "https://", "mailto:", "tel:", "sms:", "smsto:",
    "wifi:", "mecard:", "begin:vcard", "geo:", "otpauth://",
    "bitcoin:", "ethereum:",
)


def assess_payload(
    raw_bytes: bytes,
    decoder_text: str = "",
    encoding_hint: str | None = None,
) -> PayloadAssessment:
    """Classify decoded bytes without rejecting legitimate binary QR payloads."""
    raw = bytes(raw_bytes or decoder_text.encode("utf-8", errors="replace"))
    raw_hex = raw.hex(" ").upper()
    if not raw:
        return PayloadAssessment(False, "binary", "Données binaires (0 octet)", "", "charge vide", 0.0)

    try:
        utf8_text = raw.decode("utf-8")
        utf8_valid = True
    except UnicodeDecodeError:
        utf8_text = ""
        utf8_valid = False
    candidate = utf8_text if utf8_valid else decoder_text
    if encoding_hint and not utf8_valid:
        try:
            candidate = raw.decode(encoding_hint)
        except (UnicodeDecodeError, LookupError):
            pass
    printable = sum(character.isprintable() or character in "\r\n\t" for character in candidate)
    printable_ratio = printable / max(1, len(candidate))
    control_count = sum(
        (ord(character) < 32 and character not in "\r\n\t") or 0x7F <= ord(character) <= 0x9F
        for character in candidate
    )
    normalized = candidate.strip().lower()
    structured = normalized.startswith(_STRUCTURED_PREFIXES)
    if not structured and candidate.strip().startswith(("{", "[")):
        try:
            json.loads(candidate)
            structured = True
        except (json.JSONDecodeError, TypeError):
            pass
    qr_alphanumeric = bool(re.fullmatch(r"[A-Z0-9 $%*+\-./:]+", candidate.strip()))

    if structured and printable_ratio >= 0.95 and control_count == 0:
        return PayloadAssessment(True, "structured", candidate, raw_hex, "structure textuelle reconnue", 1.0)
    if encoding_hint and printable_ratio >= 0.95 and control_count == 0:
        return PayloadAssessment(True, f"eci-{encoding_hint}", candidate, raw_hex, f"texte ECI {encoding_hint}", 0.88)
    if qr_alphanumeric and printable_ratio >= 0.95 and control_count == 0:
        return PayloadAssessment(True, "alphanumeric", candidate, raw_hex, "texte QR alphanumérique", 0.84)
    if utf8_valid and printable_ratio >= 0.95 and control_count == 0:
        return PayloadAssessment(True, "utf-8", candidate, raw_hex, "texte UTF-8 imprimable", 0.9)
    ascii_printable = sum(32 <= value <= 126 or value in (9, 10, 13) for value in raw) / len(raw)
    if ascii_printable >= 0.95 and control_count == 0:
        return PayloadAssessment(True, "text", decoder_text or raw.decode("ascii", errors="replace"), raw_hex, "texte imprimable", 0.8)

    reason = "octets non UTF-8 ou caractères de contrôle"
    return PayloadAssessment(
        False,
        "binary",
        f"Données binaires ({len(raw)} octets)",
        raw_hex,
        reason,
        max(0.0, min(0.49, printable_ratio * 0.5)),
    )


def decoder_name() -> str | None:
    try:
        import zxingcpp  # noqa: F401

        return "zxing-cpp"
    except ImportError:
        pass
    try:
        import cv2  # noqa: F401

        return "OpenCV"
    except ImportError:
        return None


def decode_matrix(matrix: list[list[int]]) -> DecodeResult | None:
    image = matrix_image(matrix, module_size=8).convert("L")
    try:
        import zxingcpp

        result = zxingcpp.read_barcode(
            image,
            formats=zxingcpp.BarcodeFormat.QRCode,
            is_pure=True,
            try_rotate=False,
            try_downscale=False,
        )
        if result and result.valid and (result.text or result.bytes):
            return DecodeResult(result.text, bytes(result.bytes), "QR Code")
    except ImportError:
        pass

    try:
        import cv2
        import numpy as np

        array = np.array(image.convert("RGB"))
        text, points, _ = cv2.QRCodeDetector().detectAndDecode(array)
        if text:
            return DecodeResult(text, text.encode("utf-8"), "QR Code")
    except ImportError:
        pass
    return None
