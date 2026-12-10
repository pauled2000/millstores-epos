import base64
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

import requests

from millstores_epos.api import BasketLine, BasketQuote, LookupError, SaleRejected
from millstores_epos.receipt_printer import ReceiptPrintError, logo_image, print_receipt, receipt_bytes
from millstores_epos.sales import SaleStore, SaleStoreError, cash_amount, parse_receipt, pending_sale, record_sale

from test_api import Response


def cash_quote():
    return BasketQuote(
        [BasketLine("000123", 1, "Product", Decimal("12.50"), Decimal("12.50"), "Brand", False)],
        Decimal("12.50"), Decimal("12.50"), [],
    )


def completed_sale(pending):
    return {
        "sale_status": "completed", "request_id": pending["payload"]["request_id"],
        "receipt_number": "5-00000001", "created_at": "2026-11-24T08:30:00+00:00",
        "store": {"id": 5, "name": "Test Store"}, "till_name": "Till 1",
        "quote": pending["quote"], "cash_payments": pending["payload"]["cash_payments"],
        "cash_received": "15.00", "change": "2.50",
        "receipt_text": "Test Store\nTOTAL                              \u00a312.50\nChange                              \u00a32.50\n",
    }


class CashSaleTests(unittest.TestCase):
    def setUp(self):
        self.pending = pending_sale("https://store.example", "till.token", cash_quote(), ["10.00", "5.00"], False)
        self.result = completed_sale(self.pending)

    def test_pending_sale_preserves_minimum_age(self):
        line = BasketLine("000123", 1, "Product", Decimal("12.50"), Decimal("12.50"), "Brand", True, 18)
        quote = BasketQuote([line], Decimal("12.50"), Decimal("12.50"), [])
        pending = pending_sale("https://store.example", "till.token", quote, ["15.00"], True)
        self.assertEqual(pending["payload"]["expected_minimum_ages"], {"000123": 18})
        self.assertEqual(pending["quote"]["items"][0]["minimum_age"], 18)
        with tempfile.TemporaryDirectory() as directory:
            store = SaleStore(Path(directory))
            store.save_pending(pending)
            self.assertEqual(store.load_pending(), pending)

    @patch("millstores_epos.api.requests.post")
    def test_cash_sale_sends_amounts_not_client_prices_and_validates_change(self, post):
        post.return_value = Response(content=json.dumps(self.result).encode())
        receipt = record_sale("https://store.example", "till.token", self.pending)
        self.assertEqual(receipt.change, Decimal("2.50"))
        self.assertEqual(post.call_args.kwargs["json"], self.pending["payload"])
        self.assertNotIn("unit_price", post.call_args.kwargs["json"])
        for changes in (
            {"request_id": "wrong"}, {"cash_received": "16.00"}, {"change": "3.00"},
            {"cash_payments": ["15.00"]}, {"created_at": "2026-01-01"},
            {"receipt_text": "Injected\x1b@"}, {"sale_status": "pending"},
        ):
            with self.subTest(changes=changes), self.assertRaises(LookupError):
                parse_receipt({**self.result, **changes}, self.pending["payload"])

    @patch("millstores_epos.api.requests.post")
    def test_network_failure_remains_unknown_and_definitive_rejection_matches_request_id(self, post):
        post.side_effect = requests.exceptions.Timeout("secret")
        with self.assertRaisesRegex(LookupError, "Cannot connect"):
            record_sale("https://store.example", "till.token", self.pending)
        post.side_effect = None
        rejection = {
            "sale_status": "rejected", "error": "price_changed",
            "request_id": self.pending["payload"]["request_id"],
        }
        post.return_value = Response(409, json.dumps(rejection).encode())
        with self.assertRaises(SaleRejected):
            record_sale("https://store.example", "till.token", self.pending)
        rejection["request_id"] = "another"
        post.return_value = Response(409, json.dumps(rejection).encode())
        with self.assertRaises(LookupError) as caught:
            record_sale("https://store.example", "till.token", self.pending)
        self.assertNotIsInstance(caught.exception, SaleRejected)

    @patch("millstores_epos.api.requests.post")
    def test_recovery_cannot_send_credentials_to_a_different_store_or_till(self, post):
        for url, token in (("https://other.example", "till.token"), ("https://store.example", "other.token")):
            with self.subTest(url=url, token=token), self.assertRaisesRegex(LookupError, "original"):
                record_sale(url, token, self.pending)
        post.assert_not_called()

    def test_cash_amount_validation_uses_decimal_pounds(self):
        self.assertEqual(cash_amount(".50"), Decimal("0.50"))
        self.assertEqual(cash_amount("10"), Decimal("10.00"))
        for value in ("", "NaN", "-1", "0", "10.001", "1e3", "999999999999999.00"):
            with self.subTest(value=value), self.assertRaises(LookupError):
                cash_amount(value)

    def test_pending_sale_survives_restart_and_completion_is_atomic(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SaleStore(Path(directory))
            store.save_pending(self.pending)
            restarted = SaleStore(Path(directory))
            self.assertEqual(restarted.load_pending(), self.pending)
            receipt = parse_receipt(self.result, self.pending["payload"])
            restarted.complete(receipt, self.pending["payload"])
            self.assertIsNone(store.load_pending())
            self.assertEqual(store.load_receipt(), receipt)
            raw = (Path(directory) / "sales-recovery.sqlite3").read_bytes()
            self.assertNotIn(b"till.token", raw)

    def test_pending_sale_cannot_be_overwritten_and_corruption_blocks_sales(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SaleStore(Path(directory))
            store.save_pending(self.pending)
            another = pending_sale("https://store.example", "till.token", cash_quote(), ["15.00"], False)
            with self.assertRaisesRegex(SaleStoreError, "Another"):
                store.save_pending(another)
            self.assertEqual(store.load_pending(), self.pending)
            with self.assertRaises(SaleStoreError):
                store.clear_pending(another["payload"]["request_id"])
            with closing(sqlite3.connect(Path(directory) / "sales-recovery.sqlite3")) as connection, connection:
                connection.execute("UPDATE state SET value = 'broken' WHERE key = 'pending'")
            with self.assertRaisesRegex(SaleStoreError, "damaged"):
                store.load_pending()

    def test_receipt_bytes_support_pounds_cutting_and_no_drawer_on_reprints(self):
        data, substituted = receipt_bytes(self.result["receipt_text"], open_drawer=True)
        self.assertIn(b"\x1bp\x00\x19\xfa", data)
        self.assertIn(b"\x9c12.50", data)
        self.assertTrue(data.endswith(b"\x1dV\x00"))
        self.assertFalse(substituted)
        reprint, _ = receipt_bytes(self.result["receipt_text"], reprint=True, open_drawer=True)
        self.assertIn(b"REPRINT", reprint)
        self.assertNotIn(b"\x1bp", reprint)
        _, substituted = receipt_bytes("Product \u2603\n")
        self.assertTrue(substituted)
        with self.assertRaises(ReceiptPrintError):
            receipt_bytes("Bad\x1b@\n")

    def test_receipts_and_reports_feed_three_extra_lines_before_cutting(self):
        for text, reprint in (("Receipt\n", False), ("Receipt\n", True), ("Totals", False)):
            with self.subTest(text=text, reprint=reprint):
                data, _ = receipt_bytes(text, reprint=reprint)
                self.assertTrue(data.endswith(text.encode("cp437") + b"\n" * 7 + b"\x1dV\x00"))

    def test_logo_raster_precedes_text_and_is_preserved_for_offline_reprints(self):
        logo = {"width": 8, "height": 2, "bitmap_base64": base64.b64encode(b"\x80\x01").decode()}
        self.result["store"]["receipt_logo"] = logo
        with tempfile.TemporaryDirectory() as directory:
            store = SaleStore(Path(directory))
            store.save_pending(self.pending)
            store.complete(parse_receipt(self.result, self.pending["payload"]), self.pending["payload"])
            receipt = SaleStore(Path(directory)).load_receipt()
        data, _ = receipt_bytes(receipt.text, logo=receipt.data["store"]["receipt_logo"], open_drawer=True)
        raster = b"\x1ba\x01\x1dv0\x00\x01\x00\x02\x00\x80\x01\n\x1ba\x00"
        self.assertIn(raster, data)
        self.assertLess(data.index(raster), data.index(b"Test Store"))
        reprint, _ = receipt_bytes(receipt.text, logo=logo, open_drawer=True, reprint=True)
        self.assertIn(raster + b"REPRINT\n", reprint)
        self.assertNotIn(b"\x1bp", reprint)
        image = logo_image(logo)
        self.assertEqual((image.width(), image.height()), (8, 2))
        self.assertEqual(image.pixelColor(0, 0).name(), "#000000")
        self.assertEqual(image.pixelColor(1, 0).name(), "#ffffff")
        self.assertEqual(image.pixelColor(7, 1).name(), "#000000")

    def test_malformed_logo_is_rejected_before_printer_commands_are_built(self):
        valid = {"width": 8, "height": 1, "bitmap_base64": "gA=="}
        for changes in (
            {"width": True}, {"width": 7}, {"width": 584}, {"height": 257},
            {"bitmap_base64": "\x1bp"}, {"bitmap_base64": "gAA="}, {"bitmap_base64": "gA==\n"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ReceiptPrintError):
                receipt_bytes("Receipt\n", logo={**valid, **changes})

    @unittest.skipUnless(sys.platform == "win32", "Windows printer API")
    @patch("win32print.ClosePrinter")
    @patch("win32print.AbortPrinter")
    @patch("win32print.EndDocPrinter")
    @patch("win32print.EndPagePrinter")
    @patch("win32print.WritePrinter")
    @patch("win32print.StartPagePrinter")
    @patch("win32print.StartDocPrinter")
    @patch("win32print.OpenPrinter")
    @patch("win32print.GetDefaultPrinter")
    def test_print_spools_raw_receipt_and_failures_abort_without_recording_a_sale(
        self, default, open_printer, start_doc, start_page, write, end_page, end_doc, abort, close,
    ):
        default.return_value = "Test printer"
        open_printer.return_value = "handle"
        write.side_effect = lambda handle, data: len(data)
        print_receipt(self.result["receipt_text"], "5-00000001", open_drawer=True)
        start_doc.assert_called_once_with("handle", 1, ("Receipt 5-00000001", None, "RAW"))
        self.assertIn(b"\x1bp", write.call_args.args[1])
        end_doc.assert_called_once()
        close.assert_called_once_with("handle")
        abort.assert_not_called()
        write.side_effect = OSError("offline")
        with self.assertRaisesRegex(ReceiptPrintError, "Cannot send"):
            print_receipt(self.result["receipt_text"], "5-00000001", reprint=True)
        abort.assert_called_once_with("handle")
