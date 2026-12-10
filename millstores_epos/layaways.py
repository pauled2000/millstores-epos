from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from uuid import UUID, uuid4

from .api import (
    BasketQuote, LookupError, parse_basket_quote, request_store, store_url,
    validate_layaway_reference, validate_token,
)
from .sales import SaleStoreError, quote_data


@dataclass(frozen=True)
class Layaway:
    id: int
    number: str
    status: str
    quote: BasketQuote
    text: str
    data: dict


def saved_quote(data: object) -> BasketQuote:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list) or len(data["items"]) > 100:
        raise LookupError("Invalid saved layaway quote. Contact admin.")
    try:
        items = []
        for item in data["items"]:
            if (
                not isinstance(item, dict) or not isinstance(item.get("barcode"), str)
                or not 1 <= len(item["barcode"]) <= 50 or type(item.get("quantity")) is not int
                or not 1 <= item["quantity"] <= 999
                or any(previous["barcode"] == item["barcode"] for previous in items)
            ):
                raise ValueError
            items.append({"barcode": item["barcode"], "quantity": item["quantity"]})
        discount = data.get("till_discount")
        mode = discount["mode"] if discount is not None else None
        return parse_basket_quote(data, items, discount=mode)
    except (ValueError, TypeError, KeyError, InvalidOperation) as exc:
        raise LookupError("Invalid saved layaway quote. Contact admin.") from exc


def parse_layaway(data: object) -> Layaway:
    try:
        if (
            not isinstance(data, dict) or type(data.get("id")) is not int or data["id"] <= 0
            or type(data.get("store_id")) is not int or data["store_id"] <= 0
            or data.get("number") != f"H{data['store_id']}-{data['id']:08d}"
            or data.get("status") not in ("held", "active", "completed", "cancelled")
            or data.get("transaction_type") != "sale"
            or not isinstance(data.get("created_at"), str)
            or datetime.fromisoformat(data["created_at"]).utcoffset() is None
            or not isinstance(data.get("snapshot"), dict)
            or not isinstance(data["snapshot"].get("store"), dict)
            or data["snapshot"]["store"].get("id") != data["store_id"]
            or not isinstance(data["snapshot"]["store"].get("name"), str)
            or not isinstance(data.get("slip_text"), str) or not data["slip_text"]
            or len(data["slip_text"]) > 128 * 1024
            or any(ord(char) < 32 and char != "\n" or ord(char) == 127 for char in data["slip_text"])
        ):
            raise ValueError
        if data["claim_id"] is not None:
            validate_layaway_reference({"id": data["id"], "claim_id": data["claim_id"]})
        elif data["status"] == "active":
            raise ValueError
        quote = saved_quote(data["snapshot"]["quote"])
        if not quote.items:
            raise ValueError
    except (ValueError, KeyError, TypeError) as exc:
        raise LookupError("The store returned an invalid layaway. Recover before continuing.") from exc
    return Layaway(data["id"], data["number"], data["status"], quote, data["slip_text"], data)


def check_connection(base_url: str, token: str, context: dict):
    if (
        store_url(base_url) != context["store_url"]
        or validate_token(token).split(".", 1)[0] != context["till_key"]
    ):
        raise LookupError("Restore the original store address and till credential for this layaway.")


def active_reference(active: dict) -> dict:
    return validate_layaway_reference(
        {"id": active["layaway"]["id"], "claim_id": active["layaway"]["claim_id"]},
    )


def pending_action(
    base_url: str, token: str, action: str, *, quote: BasketQuote | None = None,
    layaway_id: int | None = None, active: dict | None = None,
) -> dict:
    payload: dict = {"request_id": str(uuid4()), "action": action}
    quote_snapshot = None
    if active is not None:
        check_connection(base_url, token, active)
    if action == "hold":
        if quote is None or not quote.items:
            raise LookupError("Add goods before holding the transaction.")
        quote_snapshot = quote_data(quote)
        payload.update({
            "items": [{"barcode": item.barcode, "quantity": item.quantity} for item in quote.items],
            "transaction_type": "sale",
        })
        if quote.till_discount is not None:
            payload["discount"] = quote.till_discount.mode
        if active is not None:
            payload["source_layaway"] = active_reference(active)
    elif action in ("recall", "cancel"):
        if type(layaway_id) is not int or layaway_id <= 0 or (action == "recall" and active is not None):
            raise LookupError("Select an available layaway with an empty basket.")
        payload["id"] = layaway_id
    else:
        raise LookupError("Select a valid layaway action.")
    return {
        "store_url": store_url(base_url), "till_key": validate_token(token).split(".", 1)[0],
        "payload": payload, "quote": quote_snapshot,
    }


def validate_state(data: object) -> dict:
    if data is None:
        return {"pending": None, "active": None, "last": None}
    try:
        if not isinstance(data, dict) or set(data) != {"pending", "active", "last"}:
            raise ValueError
        if data["last"] is not None:
            parse_layaway(data["last"])
        active = data["active"]
        if active is not None:
            if not isinstance(active, dict) or set(active) != {"store_url", "till_key", "layaway", "quote"}:
                raise ValueError
            held = parse_layaway(active["layaway"])
            if held.status != "active":
                raise ValueError
            active_reference(active)
            saved_quote(active["quote"])
        for context in (active, data["pending"]):
            if context is not None and (
                not isinstance(context, dict) or not isinstance(context.get("store_url"), str)
                or store_url(context["store_url"]) != context["store_url"]
                or not isinstance(context.get("till_key"), str) or not context["till_key"]
            ):
                raise ValueError
        pending = data["pending"]
        if pending is not None:
            if set(pending) != {"store_url", "till_key", "payload", "quote"} or not isinstance(pending["payload"], dict):
                raise ValueError
            payload = pending["payload"]
            UUID(payload["request_id"])
            action = payload["action"]
            if action == "hold":
                required = {"request_id", "action", "items", "transaction_type"}
                if (
                    not required <= set(payload) or set(payload) - required - {"discount", "source_layaway"}
                    or payload["transaction_type"] != "sale"
                    or not isinstance(payload["items"], list)
                ):
                    raise ValueError
                saved_quote(pending["quote"])
                quote = parse_basket_quote(pending["quote"], payload["items"], discount=payload.get("discount"))
                if not quote.items:
                    raise ValueError
                if (active_reference(active) if active is not None else None) != payload.get("source_layaway"):
                    raise ValueError
            elif action in ("recall", "cancel"):
                if (
                    set(payload) != {"request_id", "action", "id"} or type(payload["id"]) is not int
                    or payload["id"] <= 0 or pending["quote"] is not None
                    or action == "recall" and active is not None
                ):
                    raise ValueError
            else:
                raise ValueError
            if active is not None and (
                pending["store_url"] != active["store_url"] or pending["till_key"] != active["till_key"]
            ):
                raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, LookupError) as exc:
        raise SaleStoreError("Saved layaway data is invalid. Do not abandon or sell it again; contact admin.") from exc
    return data


def perform_action(base_url: str, token: str, pending: dict) -> Layaway:
    check_connection(base_url, token, pending)
    payload = pending["payload"]
    result = request_store(
        base_url, token, "/api/v1/till/layaways/actions/", payload=payload,
        layaway_request_id=payload["request_id"],
    )
    if (
        not isinstance(result, dict) or result.get("request_id") != payload["request_id"]
        or result.get("layaway_status") != "accepted" or result.get("action") != payload["action"]
    ):
        raise LookupError("Layaway outcome is not confirmed. Recover before continuing.")
    held = parse_layaway(result.get("layaway"))
    expected_status = {"hold": "held", "recall": "active", "cancel": "cancelled"}[payload["action"]]
    if held.status != expected_status or payload["action"] != "hold" and held.id != payload["id"]:
        raise LookupError("The store returned a different layaway. Recover before continuing.")
    if payload["action"] == "hold":
        parse_basket_quote(held.data["snapshot"]["quote"], payload["items"], discount=payload.get("discount"))
    elif payload["action"] == "recall":
        if held.data["claim_id"] != payload["request_id"]:
            raise LookupError("The store returned a different recall. Recover before continuing.")
        discount = held.quote.till_discount.mode if held.quote.till_discount is not None else None
        parse_basket_quote(
            held.data.get("recalled_quote"),
            [{"barcode": item.barcode, "quantity": item.quantity} for item in held.quote.items], discount=discount,
        )
    return held


def list_layaways(base_url: str, token: str, page: int = 1, number: str = "") -> dict:
    data = request_store(
        base_url, token, "/api/v1/till/layaways/", params={"page": page, "number": number},
    )
    try:
        if (
            not isinstance(data, dict) or data.get("page") != page or type(data.get("has_more")) is not bool
            or type(data.get("store_id")) is not int or data["store_id"] <= 0
            or not isinstance(data.get("layaways"), list) or len(data["layaways"]) > 50
        ):
            raise ValueError
        for row in data["layaways"]:
            if (
                not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0
                or row.get("number") != f"H{data['store_id']}-{row['id']:08d}"
                or row.get("status") not in ("held", "active") or row.get("transaction_type") != "sale"
                or not all(isinstance(row.get(key), str) for key in ("created_at", "till", "claimed_till", "total"))
                or type(row.get("quantity")) is not int or row["quantity"] <= 0
                or type(row.get("can_recall")) is not bool or type(row.get("can_cancel")) is not bool
                or row["can_recall"] != (row["status"] == "held")
                or not re.fullmatch(r"\d+\.\d{2}", row["total"])
                or not Decimal(row["total"]).is_finite()
            ):
                raise ValueError
    except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
        raise LookupError("The store returned an invalid layaway list. Contact admin.") from exc
    return data


def quote_changes(previous: BasketQuote, current: BasketQuote) -> list[str]:
    changes = []
    for old, new in zip(previous.items, current.items):
        label = f"{new.barcode} {new.description}"
        if old.unit_price != new.unit_price:
            changes.append(f"{label}: £{old.unit_price:.2f} -> £{new.unit_price:.2f} each")
        if (old.description, old.concession_name, old.age_restricted, old.minimum_age) != (
            new.description, new.concession_name, new.age_restricted, new.minimum_age,
        ):
            changes.append(f"{label}: product details/age-check requirement changed")
    if previous.promotions != current.promotions:
        describe = lambda promotions: ", ".join(f"{promo.name}: -£{promo.discount:.2f}" for promo in promotions) or "none"
        changes.append(f"Promotions: {describe(previous.promotions)} -> {describe(current.promotions)}")
    if previous.till_discount != current.till_discount:
        changes.append("Till discount rates/amounts changed; check the basket discount column.")
    return changes
