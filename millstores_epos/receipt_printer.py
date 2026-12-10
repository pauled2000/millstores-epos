import base64
import binascii
import sys

from PySide6.QtGui import QImage, qRgb


class ReceiptPrintError(Exception):
    pass


def logo_bitmap(logo: object) -> tuple[int, int, bytes] | None:
    if logo is None:
        return None
    try:
        if not isinstance(logo, dict) or set(logo) != {"width", "height", "bitmap_base64"}:
            raise ValueError
        width, height, encoded = logo["width"], logo["height"], logo["bitmap_base64"]
        if (
            type(width) is not int or not 8 <= width <= 576 or width % 8
            or type(height) is not int or not 1 <= height <= 256
            or not isinstance(encoded, str) or len(encoded) > 24576
        ):
            raise ValueError
        bitmap = base64.b64decode(encoded, validate=True)
        if len(bitmap) != width // 8 * height:
            raise ValueError
    except (ValueError, binascii.Error) as exc:
        raise ReceiptPrintError("The saved receipt logo is invalid. Contact admin.") from exc
    return width, height, bitmap


def logo_image(logo: object) -> QImage | None:
    decoded = logo_bitmap(logo)
    if decoded is None:
        return None
    width, height, bitmap = decoded
    image = QImage(bitmap, width, height, width // 8, QImage.Format.Format_Mono).copy()
    image.setColorTable([qRgb(255, 255, 255), qRgb(0, 0, 0)])
    return image


def receipt_bytes(text: str, *, reprint=False, open_drawer=False, logo=None) -> tuple[bytes, bool]:
    if not text or any(ord(char) < 32 and char != "\n" or ord(char) == 127 for char in text):
        raise ReceiptPrintError("The receipt contains invalid printer text.")
    body = ("REPRINT\n" if reprint else "") + text
    encoded = body.encode("cp437", errors="replace")
    substituted = encoded.decode("cp437") != body
    header = b"\x1b@\x1bt\x00"
    if open_drawer and not reprint:
        header += b"\x1bp\x00\x19\xfa"
    decoded = logo_bitmap(logo)
    if decoded is not None:
        width, height, bitmap = decoded
        header += (
            b"\x1ba\x01\x1dv0\x00" + (width // 8).to_bytes(2, "little")
            + height.to_bytes(2, "little") + bitmap + b"\n\x1ba\x00"
        )
    return header + encoded + b"\n\n\n\n\n\n\n\x1dV\x00", substituted


def print_receipt(text: str, receipt_number: str, *, reprint=False, open_drawer=False, logo=None) -> bool:
    if sys.platform != "win32":
        raise ReceiptPrintError("Thermal receipt printing requires Windows.")
    try:
        import pywintypes
        import win32print
    except ImportError as exc:
        raise ReceiptPrintError("Windows receipt printing is not installed. Install the EPOS dependencies.") from exc
    data, substituted = receipt_bytes(text, reprint=reprint, open_drawer=open_drawer, logo=logo)
    handle = None
    document_started = False
    try:
        handle = win32print.OpenPrinter(win32print.GetDefaultPrinter())
        win32print.StartDocPrinter(handle, 1, (f"Receipt {receipt_number}", None, "RAW"))
        document_started = True
        win32print.StartPagePrinter(handle)
        if win32print.WritePrinter(handle, data) != len(data):
            raise ReceiptPrintError("Only part of the receipt was sent to the printer. Reprint after checking it.")
        win32print.EndPagePrinter(handle)
        win32print.EndDocPrinter(handle)
        document_started = False
    except (OSError, pywintypes.error) as exc:
        raise ReceiptPrintError("Cannot send the receipt to the Windows default printer. Check the printer and reprint.") from exc
    finally:
        if handle is not None:
            try:
                try:
                    if document_started:
                        win32print.AbortPrinter(handle)
                finally:
                    win32print.ClosePrinter(handle)
            except (OSError, pywintypes.error) as exc:
                raise ReceiptPrintError("Windows printer cleanup failed; the receipt may already have been sent.") from exc
    return substituted
