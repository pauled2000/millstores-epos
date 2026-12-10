import json
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import sqlite3
from uuid import UUID, uuid4

from .api import (
    BasketQuote, LookupError, parse_basket_quote, request_store, store_url,
    validate_layaway_reference, validate_token,
)


MAX_MONEY = Decimal("99999999999999.99")


def cash_amount(text: str) -> Decimal:
    text = text.strip()
    if not re.fullmatch(r"(?:\d+(?:\.\d{1,2})?|\.\d{1,2})", text):
        raise LookupError("Enter a positive cash amount in pounds, with at most two decimal places.")
    amount = Decimal(text)
    if not 0 < amount <= MAX_MONEY:
        raise LookupError("The cash amount is outside the permitted range.")
    return amount


def quote_data(quote: BasketQuote) -> dict:
    data = {
        "items": [
            {"barcode": line.barcode, "quantity": line.quantity, "description": line.description,
             "unit_price": f"{line.unit_price:.2f}", "line_total": f"{line.line_total:.2f}",
             "concession_name": line.concession_name, "age_restricted": line.age_restricted,
             **({"minimum_age": line.minimum_age} if line.minimum_age is not None else {})}
            for line in quote.items
        ],
        "subtotal": f"{quote.subtotal:.2f}", "total": f"{quote.total:.2f}",
        "promotions": [{"name": promo.name, "discount": f"{promo.discount:.2f}"} for promo in quote.promotions],
    }
    if quote.till_discount is not None:
        discount = quote.till_discount
        data["till_discount"] = {
            "mode": discount.mode, "name": discount.name, "discount": f"{discount.discount:.2f}",
            "items": [{"barcode": item.barcode, "quantity": item.quantity,
                       "percent": f"{item.percent:.2f}", "discount": f"{item.discount:.2f}"}
                      for item in discount.items],
        }
    return data


def pending_sale(base_url: str, token: str, quote: BasketQuote, payments: list[str], age_verified: bool) -> dict:
    payload = {
        "request_id": str(uuid4()),
        "items": [{"barcode": item.barcode, "quantity": item.quantity} for item in quote.items],
        "expected_total": f"{quote.total:.2f}", "cash_payments": payments,
        "age_verified": age_verified,
    }
    if quote.till_discount is not None:
        payload["discount"] = quote.till_discount.mode
    expected_ages = {item.barcode: item.minimum_age for item in quote.items if item.minimum_age is not None}
    if expected_ages:
        payload["expected_minimum_ages"] = expected_ages
    return {
        "store_url": store_url(base_url), "till_key": validate_token(token).split(".", 1)[0],
        "payload": payload, "quote": quote_data(quote),
    }


@dataclass(frozen=True)
class SaleReceipt:
    request_id: str
    receipt_number: str
    quote: BasketQuote
    cash_received: Decimal
    change: Decimal
    text: str
    data: dict


def parse_receipt(data: object, payload: dict) -> SaleReceipt:
    if not isinstance(data, dict):
        raise LookupError("The store returned an invalid sale receipt; recover the sale before continuing.")
    try:
        if (
            data.get("sale_status") != "completed" or data.get("request_id") != payload["request_id"]
            or not isinstance(data.get("receipt_number"), str)
            or not re.fullmatch(r"\d+-\d{8,}", data["receipt_number"])
            or not isinstance(data.get("receipt_text"), str) or not data["receipt_text"]
            or len(data["receipt_text"]) > 128 * 1024
            or any(ord(char) < 32 and char != "\n" or ord(char) == 127 for char in data["receipt_text"])
            or data.get("cash_payments") != payload["cash_payments"]
            or not isinstance(data.get("cash_received"), str)
            or not isinstance(data.get("change"), str)
            or not isinstance(data.get("created_at"), str)
            or datetime.fromisoformat(data["created_at"]).utcoffset() is None
            or not isinstance(data.get("store"), dict)
            or type(data["store"].get("id")) is not int or data["store"]["id"] <= 0
            or not isinstance(data["store"].get("name"), str)
            or not isinstance(data.get("till_name"), str)
        ):
            raise ValueError
        quote = parse_basket_quote(data.get("quote"), payload["items"], discount=payload.get("discount"))
        if "layaway" in payload:
            reference = validate_layaway_reference(payload["layaway"])
            if data["store"].get("layaway_number") != f"H{data['store']['id']}-{reference['id']:08d}":
                raise ValueError
        received = Decimal(data["cash_received"])
        change = Decimal(data["change"])
        amounts = [cash_amount(payment) for payment in payload["cash_payments"]]
        if (
            quote.total != Decimal(payload["expected_total"])
            or not received.is_finite() or not change.is_finite()
            or received != sum(amounts, Decimal("0.00")) or received > MAX_MONEY
            or change != received - quote.total or change < 0
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
        raise LookupError("The store returned an invalid sale receipt; recover the sale before continuing.") from exc
    return SaleReceipt(data["request_id"], data["receipt_number"], quote, received, change, data["receipt_text"], data)


def validate_pending(data: object) -> dict:
    try:
        if (
            not isinstance(data, dict) or set(data) != {"store_url", "till_key", "payload", "quote"}
            or not isinstance(data["store_url"], str) or store_url(data["store_url"]) != data["store_url"]
            or not isinstance(data["till_key"], str) or not data["till_key"]
            or not isinstance(data["payload"], dict)
        ):
            raise ValueError
        payload = data["payload"]
        required = {"request_id", "items", "expected_total", "cash_payments", "age_verified"}
        if (
            not required <= set(payload) or set(payload) - required - {"discount", "layaway", "expected_minimum_ages"}
            or not isinstance(payload["request_id"], str)
            or not isinstance(payload["expected_total"], str)
        ):
            raise ValueError
        UUID(payload["request_id"])
        if "layaway" in payload:
            validate_layaway_reference(payload["layaway"])
        quote = parse_basket_quote(data["quote"], payload["items"], discount=payload.get("discount"))
        expected_ages = {item.barcode: item.minimum_age for item in quote.items if item.minimum_age is not None}
        if payload.get("expected_minimum_ages", {}) != expected_ages:
            raise ValueError
        if (
            not quote.items or type(payload["age_verified"]) is not bool
            or not isinstance(payload["cash_payments"], list) or len(payload["cash_payments"]) > 100
            or Decimal(payload["expected_total"]) != quote.total
        ):
            raise ValueError
        amounts = [cash_amount(payment) for payment in payload["cash_payments"]]
        if not quote.total <= sum(amounts, Decimal("0.00")) <= MAX_MONEY:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation, LookupError) as exc:
        raise SaleStoreError("Saved cash sale data is invalid. Do not take payment again; contact admin.") from exc
    return data


def record_sale(base_url: str, token: str, pending: dict) -> SaleReceipt:
    validate_pending(pending)
    if (
        store_url(base_url) != pending["store_url"]
        or validate_token(token).split(".", 1)[0] != pending["till_key"]
    ):
        raise LookupError("Restore the original store address and till credential to recover this cash sale.")
    payload = pending["payload"]
    data = request_store(
        base_url, token, "/api/v1/till/sales/", payload=payload, sale_request_id=payload["request_id"],
    )
    return parse_receipt(data, payload)


class SaleStoreError(Exception):
    pass


class SaleStore:
    def __init__(self, directory: Path | None = None):
        self.directory = directory if directory is not None else Path.home() / ".millstores-epos"

    def _connect(self):
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.directory / "sales-recovery.sqlite3")
            try:
                connection.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            except sqlite3.Error:
                connection.close()
                raise
            return connection
        except (OSError, sqlite3.Error) as exc:
            raise SaleStoreError("Cannot open cash sale recovery data. Do not take payment again; contact admin.") from exc

    def _read(self, key: str):
        try:
            with closing(self._connect()) as connection:
                row = connection.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
            return json.loads(row[0]) if row else None
        except sqlite3.Error as exc:
            raise SaleStoreError("Cannot read saved cash sale data. Contact admin.") from exc
        except ValueError as exc:
            raise SaleStoreError("Saved sale data is damaged. Do not take payment again; contact admin.") from exc

    def load_pending(self):
        data = self._read("pending")
        return validate_pending(data) if data is not None else None

    def save_pending(self, pending: dict):
        validate_pending(pending)
        try:
            with closing(self._connect()) as connection, connection:
                row = connection.execute("SELECT value FROM state WHERE key = 'pending'").fetchone()
                if row is not None:
                    if json.loads(row[0]) != pending:
                        raise SaleStoreError("Another cash sale needs recovery. Do not start another sale.")
                    return
                connection.execute("INSERT INTO state VALUES ('pending', ?)", (json.dumps(pending),))
        except (sqlite3.Error, ValueError) as exc:
            raise SaleStoreError("Cannot save cash sale recovery data. Do not start another sale; contact admin.") from exc

    def clear_pending(self, request_id: str):
        try:
            with closing(self._connect()) as connection, connection:
                row = connection.execute("SELECT value FROM state WHERE key = 'pending'").fetchone()
                if row is not None:
                    if json.loads(row[0])["payload"]["request_id"] != request_id:
                        raise SaleStoreError("Another cash sale is pending. Contact admin.")
                    connection.execute("DELETE FROM state WHERE key = 'pending'")
        except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            raise SaleStoreError("Cannot clear cash sale recovery data. Contact admin.") from exc

    def complete(self, receipt: SaleReceipt, payload: dict):
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT value FROM state WHERE key = 'pending'").fetchone()
                if row is not None and json.loads(row[0])["payload"]["request_id"] != receipt.request_id:
                    raise SaleStoreError("Another cash sale is pending. Contact admin.")
                data = json.dumps({"result": receipt.data, "payload": payload})
                if "layaway" in payload:
                    row = connection.execute("SELECT value FROM state WHERE key = 'layaways'").fetchone()
                    if row is None:
                        raise SaleStoreError("Recalled layaway recovery data is missing. Contact admin.")
                    state = json.loads(row[0])
                    active = state["active"]
                    if state["pending"] is not None or (
                        active is not None and
                        {"id": active["layaway"]["id"], "claim_id": active["layaway"]["claim_id"]} != payload["layaway"]
                    ):
                        raise SaleStoreError("Another layaway needs recovery. Contact admin.")
                    state["active"] = None
                    connection.execute("UPDATE state SET value = ? WHERE key = 'layaways'", (json.dumps(state),))
                connection.execute("INSERT OR REPLACE INTO state VALUES ('receipt', ?)", (data,))
                connection.execute("DELETE FROM state WHERE key = 'pending'")
        except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            raise SaleStoreError("Cannot save the completed sale receipt. Recover before starting another sale.") from exc

    def load_receipt(self):
        data = self._read("receipt")
        if data is None:
            return None
        try:
            return parse_receipt(data["result"], data["payload"])
        except (LookupError, KeyError, TypeError) as exc:
            raise SaleStoreError("Saved receipt data is damaged. Contact admin.") from exc

    def load_layaways(self):
        return self._read("layaways")

    def save_layaways(self, state: dict, *, expected: dict):
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT value FROM state WHERE key = 'layaways'").fetchone()
                existing = json.loads(row[0]) if row else {"pending": None, "active": None, "last": None}
                if existing != expected and existing != state:
                    raise SaleStoreError("Another EPOS session changed the layaway recovery data. Contact admin.")
                connection.execute("INSERT OR REPLACE INTO state VALUES ('layaways', ?)", (json.dumps(state),))
        except (sqlite3.Error, ValueError, TypeError) as exc:
            raise SaleStoreError("Cannot save layaway recovery data. Recover before continuing; contact admin.") from exc
