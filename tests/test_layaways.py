from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4
from unittest.mock import patch

import requests

from millstores_epos.api import LayawayRejected, LookupError
from millstores_epos.layaways import (
    active_reference, list_layaways, parse_layaway, pending_action, perform_action, quote_changes, validate_state,
)
from millstores_epos.sales import SaleStore, SaleStoreError, parse_receipt, pending_sale, quote_data

from test_api import Response
from test_sales import cash_quote, completed_sale


def layaway_data(quote=None, *, status="held", claim_id=None, recalled_quote=None, id=1):
    data = {
        "id": id, "number": f"H5-{id:08d}", "store_id": 5, "status": status,
        "transaction_type": "sale", "created_at": "2026-11-24T08:30:00+00:00",
        "created_till": "Till 1", "claim_id": claim_id,
        "snapshot": {"store": {"id": 5, "name": "Test Store"}, "quote": quote_data(quote or cash_quote())},
        "slip_text": f"Test Store\nLAYAWAY - NOT A SALE\nH5-{id:08d}\nProduct\nNo payment taken.\n",
    }
    if recalled_quote is not None:
        data["recalled_quote"] = quote_data(recalled_quote)
    return data


class LayawayTests(unittest.TestCase):
    def setUp(self):
        self.empty = validate_state(None)
        self.pending = pending_action("https://store.example", "till.token", "hold", quote=cash_quote())

    @patch("millstores_epos.api.requests.post")
    def test_action_recovery_keeps_request_id_and_only_matching_rejection_is_definitive(self, post):
        post.side_effect = requests.exceptions.Timeout("private")
        with self.assertRaisesRegex(LookupError, "Cannot connect"):
            perform_action("https://store.example", "till.token", self.pending)
        post.side_effect = None
        rejection = {
            "layaway_status": "rejected", "request_id": self.pending["payload"]["request_id"],
            "error": "layaway_unavailable", "message": "Layaway is already recalled.",
        }
        post.return_value = Response(409, json.dumps(rejection).encode())
        with self.assertRaises(LayawayRejected):
            perform_action("https://store.example", "till.token", self.pending)
        self.assertEqual(post.call_args.kwargs["json"], self.pending["payload"])
        rejection["request_id"] = str(uuid4())
        post.return_value = Response(409, json.dumps(rejection).encode())
        with self.assertRaises(LookupError) as caught:
            perform_action("https://store.example", "till.token", self.pending)
        self.assertNotIsInstance(caught.exception, LayawayRejected)
        with self.assertRaisesRegex(LookupError, "original"):
            perform_action("https://other.example", "till.token", self.pending)

    @patch("millstores_epos.api.requests.post")
    def test_mismatched_acknowledgements_never_clear_the_original_basket(self, post):
        original = {
            "layaway_status": "accepted", "request_id": self.pending["payload"]["request_id"],
            "action": "hold", "layaway": layaway_data(),
        }
        post.return_value = Response(content=json.dumps(original).encode())
        self.assertEqual(perform_action("https://store.example", "till.token", self.pending).number, "H5-00000001")
        for changes in (
            {"request_id": str(uuid4())}, {"action": "cancel"},
            {"layaway": {**layaway_data(), "slip_text": "Injected\x1b@"}},
            {"layaway": layaway_data(status="active", claim_id=str(uuid4()))},
            {"layaway": {**layaway_data(), "snapshot": {
                "store": {"id": 5, "name": "Test Store"},
                "quote": {**quote_data(cash_quote()), "items": []},
            }}},
        ):
            with self.subTest(changes=changes):
                post.return_value = Response(content=json.dumps({**original, **changes}).encode())
                with self.assertRaises(LookupError):
                    perform_action("https://store.example", "till.token", self.pending)

    def test_pending_and_edited_recalled_basket_survive_restart_and_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SaleStore(Path(directory))
            pending_state = {**self.empty, "pending": self.pending}
            store.save_layaways(pending_state, expected=self.empty)
            self.assertEqual(validate_state(SaleStore(Path(directory)).load_layaways()), pending_state)
            with self.assertRaisesRegex(SaleStoreError, "Another EPOS"):
                store.save_layaways(self.empty, expected=self.empty)
            held = layaway_data(status="active", claim_id=str(uuid4()))
            active = {
                "store_url": "https://store.example", "till_key": "till",
                "layaway": held, "quote": quote_data(cash_quote()),
            }
            active_state = {**self.empty, "active": active, "last": held}
            store.save_layaways(validate_state(active_state), expected=pending_state)
            updated = deepcopy(active_state)
            updated["active"]["quote"]["items"][0]["quantity"] = 2
            updated["active"]["quote"]["items"][0]["line_total"] = "25.00"
            updated["active"]["quote"]["subtotal"] = updated["active"]["quote"]["total"] = "25.00"
            store.save_layaways(validate_state(updated), expected=active_state)
            self.assertEqual(validate_state(SaleStore(Path(directory)).load_layaways()), updated)
            self.assertNotIn(b"till.token", (Path(directory) / "sales-recovery.sqlite3").read_bytes())
            with self.assertRaises(SaleStoreError):
                validate_state({**updated, "active": {**updated["active"], "quote": "broken"}})

    def test_cash_completion_clears_claim_and_pending_payment_in_one_local_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SaleStore(Path(directory))
            held = layaway_data(status="active", claim_id=str(uuid4()))
            active = {
                "store_url": "https://store.example", "till_key": "till",
                "layaway": held, "quote": quote_data(cash_quote()),
            }
            state = {**self.empty, "active": active, "last": held}
            store.save_layaways(validate_state(state), expected=self.empty)
            pending = pending_sale("https://store.example", "till.token", cash_quote(), ["15.00"], False)
            pending["payload"]["layaway"] = active_reference(active)
            store.save_pending(pending)
            result = completed_sale(pending)
            result["store"]["layaway_number"] = held["number"]
            receipt = parse_receipt(result, pending["payload"])
            store.complete(receipt, pending["payload"])
            restarted = SaleStore(Path(directory))
            self.assertIsNone(restarted.load_pending())
            self.assertIsNone(validate_state(restarted.load_layaways())["active"])
            self.assertEqual(restarted.load_receipt().request_id, pending["payload"]["request_id"])
            self.assertEqual(restarted.load_layaways()["last"], held)

    @patch("millstores_epos.api.requests.get")
    def test_paginated_list_preserves_availability_and_rejects_inconsistent_flags(self, get):
        row = {
            "id": 1, "number": "H5-00000001", "status": "held", "transaction_type": "sale",
            "created_at": "2026-11-24T08:30:00+00:00", "till": "Till 1", "claimed_till": "",
            "total": "12.50", "quantity": 1, "can_recall": True, "can_cancel": True,
        }
        data = {"store_id": 5, "page": 2, "has_more": True, "layaways": [row]}
        get.return_value = Response(content=json.dumps(data).encode())
        self.assertEqual(list_layaways("https://store.example", "till.token", 2), data)
        self.assertEqual(get.call_args.kwargs["params"], {"page": 2, "number": ""})
        row["status"] = "active"
        get.return_value = Response(content=json.dumps(data).encode())
        with self.assertRaises(LookupError):
            list_layaways("https://store.example", "till.token", 2)

    def test_recall_reports_individual_price_changes_even_if_total_is_unchanged(self):
        from decimal import Decimal
        from millstores_epos.api import BasketLine, BasketQuote

        original = BasketQuote([
            BasketLine("1", 1, "First", Decimal("12.50"), Decimal("12.50"), "Brand", False),
            BasketLine("2", 1, "Second", Decimal("12.50"), Decimal("12.50"), "Brand", False),
        ], Decimal("25.00"), Decimal("25.00"), [])
        updated = BasketQuote([
            BasketLine("1", 1, "First", Decimal("11.50"), Decimal("11.50"), "Brand", False),
            BasketLine("2", 1, "Second", Decimal("13.50"), Decimal("13.50"), "Brand", False),
        ], Decimal("25.00"), Decimal("25.00"), [])
        changes = quote_changes(original, updated)
        self.assertEqual(len(changes), 2)
        self.assertIn("£12.50 -> £11.50", changes[0])
        self.assertIn("£12.50 -> £13.50", changes[1])
