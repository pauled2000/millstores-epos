import base64
import binascii
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from urllib.parse import urlsplit
from uuid import UUID

import requests


MAX_RESPONSE_BYTES = 64 * 1024
TILL_DISCOUNTS = {"pic": "NHS/PIC", "coach_party": "Coach Party"}
CARRIER_BAG_BARCODE = "5024842200850"


class LookupError(Exception):
    """A safe, user-facing lookup failure."""


class SaleRejected(LookupError):
    def __init__(self, code: str, request_id: str):
        messages = {
            "price_changed": "Prices changed. Return any received cash and review checkout again.",
            "insufficient_cash": "Cash received is less than the sale total.",
            "age_verification_required": "The store requires an age check for this basket.",
            "age_restriction_changed": "Age restrictions changed. Return any received cash and review checkout again.",
        }
        super().__init__(messages.get(code, f"The store rejected the cash sale ({code}). Contact admin."))
        self.code = code
        self.request_id = request_id


class LayawayRejected(LookupError):
    def __init__(self, code: str, request_id: str, message: str):
        super().__init__(message)
        self.code = code
        self.request_id = request_id


def validate_layaway_reference(data: object) -> dict:
    try:
        if (
            not isinstance(data, dict) or set(data) != {"id", "claim_id"}
            or type(data["id"]) is not int or data["id"] <= 0
            or not isinstance(data["claim_id"], str)
        ):
            raise ValueError
        UUID(data["claim_id"])
    except (ValueError, TypeError, KeyError) as exc:
        raise LookupError("Invalid recalled layaway reference. Contact admin.") from exc
    return data


@dataclass(frozen=True)
class Product:
    barcode: str
    description: str
    selling_price: Decimal
    reference: str
    age_restricted: bool
    concession_name: str
    minimum_age: int | None = None


@dataclass(frozen=True)
class SearchProduct:
    id: int
    barcode: str
    description: str
    selling_price: Decimal
    concession_id: int
    concession_name: str
    reference: str | None = None


@dataclass(frozen=True)
class SearchConcession:
    id: int
    name: str
    logo: bytes | None = None
    logo_error: bool = False


@dataclass(frozen=True)
class SearchPage:
    page: int
    has_more: bool
    items: list[SearchProduct | SearchConcession]


@dataclass(frozen=True)
class StaffUser:
    id: int
    employee_number: str
    first_name: str
    last_name: str
    user_level: int
    staff_session: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class BasketLine:
    barcode: str
    quantity: int
    description: str
    unit_price: Decimal
    line_total: Decimal
    concession_name: str
    age_restricted: bool
    minimum_age: int | None = None


@dataclass(frozen=True)
class AppliedPromotion:
    name: str
    discount: Decimal


@dataclass(frozen=True)
class TillDiscountLine:
    barcode: str
    quantity: int
    percent: Decimal
    discount: Decimal


@dataclass(frozen=True)
class TillDiscount:
    mode: str
    name: str
    items: list[TillDiscountLine]
    discount: Decimal


@dataclass(frozen=True)
class BasketQuote:
    items: list[BasketLine]
    total: Decimal
    subtotal: Decimal
    promotions: list[AppliedPromotion]
    till_discount: TillDiscount | None = None


def store_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise LookupError("Enter a valid HTTPS store address.") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise LookupError("Enter an HTTPS store address without a path, username or password.")
    return value.strip().rstrip("/")


def validate_token(token: str) -> str:
    if not token or not token.isascii() or any(char.isspace() for char in token):
        raise LookupError("Enter a valid till credential.")
    return token


def valid_minimum_age(data: dict) -> bool:
    age = data.get("minimum_age")
    return age is None or (
        type(age) is int and 1 <= age <= 120 and data.get("age_restricted") is True
    )


def parse_product(data: object, barcode: str) -> Product:
    if not isinstance(data, dict):
        raise LookupError("The store returned an invalid product.")
    for field in ("barcode", "description", "selling_price", "reference", "concession_name"):
        if not isinstance(data.get(field), str):
            raise LookupError("The store returned an invalid product.")
    if data["barcode"] != barcode or type(data.get("age_restricted")) is not bool or not valid_minimum_age(data):
        raise LookupError("The store returned an invalid product.")
    try:
        price = Decimal(data["selling_price"])
        if not price.is_finite() or price < 0 or price != price.quantize(Decimal("0.01")):
            raise ValueError
    except (InvalidOperation, ValueError) as exc:
        raise LookupError("The store returned an invalid price.") from exc
    return Product(
        barcode=data["barcode"],
        description=data["description"],
        selling_price=price,
        reference=data["reference"],
        age_restricted=data["age_restricted"],
        concession_name=data["concession_name"],
        minimum_age=data.get("minimum_age"),
    )


def request_store(
    base_url: str, token: str, endpoint: str, *, params=None, payload=None,
    sale_request_id=None, layaway_request_id=None, staff_session=None,
):
    base_url = store_url(base_url)
    validate_token(token)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if staff_session is not None:
        validate_staff_session(staff_session)
        headers["X-Staff-Session"] = staff_session
    try:
        request = requests.get if payload is None else requests.post
        arguments = {"params": params} if payload is None else {"json": payload}
        with request(
            base_url + endpoint,
            **arguments,
            headers=headers,
            timeout=(5, 15),
            allow_redirects=False,
            stream=True,
        ) as response:
            if response.status_code != 200 and sale_request_id is None and layaway_request_id is None:
                messages = {
                    400: "The store rejected the request. Check the basket.",
                    401: "Till credential rejected. Check or replace the credential.",
                    403: "Store access denied. Check HTTPS and store status.",
                    404: ("Badge login is not available on this store. Deploy the updated store API."
                          if endpoint == "/api/v1/till/login/" else
                          "PLU search is not available on this store. Deploy the updated store API."
                          if endpoint in ("/api/v1/till/concessions/", "/api/v1/till/products/search/")
                          else "Barcode not found or no longer available."),
                    409: ("Barcode is assigned to multiple concessions. Contact admin."
                          if payload is None else
                          "The store could not price the basket: a barcode may be duplicated, "
                          "a selected product may have changed, or promotions may be unavailable. "
                          "Search again or contact admin."),
                    503: "Store catalogue is not ready.",
                }
                if endpoint == "/api/v1/till/login/" and response.status_code == 422:
                    raise LookupError("Badge not recognised. Contact admin if the problem persists.")
                if endpoint == "/api/v1/till/login/" and response.status_code == 429:
                    raise LookupError("Too many badge attempts. Wait five minutes or contact admin.")
                if staff_session is not None:
                    if response.status_code == 400:
                        raise LookupError(
                            "Enter a valid receipt number." if endpoint == "/api/v1/till/reports/invoice/"
                            else "The store rejected the report request. Contact admin."
                        )
                    if response.status_code == 401:
                        raise LookupError("Till credential or staff session rejected. Scan your badge again.")
                    if response.status_code == 403:
                        raise LookupError("Manager permission or store access denied. Contact admin.")
                    if response.status_code == 404 and endpoint == "/api/v1/till/reports/invoice/":
                        raise LookupError("No matching invoice was found for this till.")
                    if response.status_code == 404:
                        raise LookupError("Staff reports are not available. Deploy the updated store API.")
                raise LookupError(messages.get(
                    response.status_code,
                    f"Store returned HTTP {response.status_code}. Contact admin.",
                ))
            if endpoint == "/api/v1/till/reports/totals/":
                limit = 1024 * 1024
            elif layaway_request_id is not None:
                limit = 512 * 1024
            elif sale_request_id is not None or endpoint == "/api/v1/till/reports/invoice/":
                limit = 256 * 1024
            else:
                limit = MAX_RESPONSE_BYTES
            content = bytearray()
            for chunk in response.iter_content(8192):
                content.extend(chunk)
                if len(content) > limit:
                    raise LookupError("The store response is too large.")
            try:
                data = json.loads(content)
            except (ValueError, UnicodeDecodeError) as exc:
                raise LookupError("The store returned invalid JSON.") from exc
            if response.status_code != 200:
                if (
                    layaway_request_id is not None and isinstance(data, dict)
                    and data.get("layaway_status") == "rejected"
                    and data.get("request_id") == layaway_request_id
                    and isinstance(data.get("error"), str)
                    and data["error"].replace("_", "").isalpha()
                    and isinstance(data.get("message"), str) and 0 < len(data["message"]) <= 1000
                    and 400 <= response.status_code < 600
                ):
                    raise LayawayRejected(data["error"], layaway_request_id, data["message"])
                if (
                    isinstance(data, dict) and data.get("sale_status") == "rejected"
                    and data.get("request_id") == sale_request_id
                    and isinstance(data.get("error"), str)
                    and data["error"].replace("_", "").isalpha()
                    and 400 <= response.status_code < 600
                ):
                    raise SaleRejected(data["error"], sale_request_id)
                raise LookupError(
                    f"Store returned HTTP {response.status_code}. "
                    f"{'Layaway' if layaway_request_id is not None else 'Sale'} status is unknown; retry recovery."
                )
    except requests.exceptions.SSLError as exc:
        raise LookupError("Cannot verify the store's HTTPS certificate. Contact admin.") from exc
    except requests.RequestException as exc:
        raise LookupError("Cannot connect to the store. Check the network and try again.") from exc
    return data


def validate_staff_session(token: str) -> str:
    try:
        if not isinstance(token, str) or len(token) > 128:
            raise ValueError
        identifier, secret = token.split(".", 1)
        UUID(identifier)
        if not secret or not secret.isascii() or any(char.isspace() for char in secret):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise LookupError("The store returned an invalid staff session. Contact admin.") from exc
    return token


def login_badge(base_url: str, token: str, barcode: str) -> StaffUser:
    if not isinstance(barcode, str) or not barcode.strip() or len(barcode) > 50:
        raise LookupError("Scan a valid staff badge.")
    data = request_store(base_url, token, "/api/v1/till/login/", payload={"barcode": barcode})
    if (
        not isinstance(data, dict) or type(data.get("id")) is not int or data["id"] <= 0
        or type(data.get("user_level")) is not int or data["user_level"] not in range(4)
        or any(not isinstance(data.get(field), str) or not data[field].strip() or len(data[field]) > limit
               for field, limit in (("employee_number", 50), ("first_name", 100), ("last_name", 100)))
    ):
        raise LookupError("The store returned invalid staff details. Contact admin.")
    session = validate_staff_session(data["staff_session"]) if "staff_session" in data else None
    return StaffUser(
        data["id"], data["employee_number"], data["first_name"], data["last_name"], data["user_level"], session,
    )


def update_staff_session(base_url: str, token: str, staff_session: str, *, logout=False):
    endpoint = "/api/v1/till/session/logout/" if logout else "/api/v1/till/session/refresh/"
    data = request_store(base_url, token, endpoint, payload={}, staff_session=staff_session)
    expected = "logged_out" if logout else "active"
    if not isinstance(data, dict) or data.get("status") != expected:
        raise LookupError("The store returned an invalid staff session response. Contact admin.")


def lookup_barcode(base_url: str, token: str, barcode: str) -> Product:
    if not barcode or len(barcode) > 50:
        raise LookupError("Enter a barcode of up to 50 characters.")
    data = request_store(base_url, token, "/api/v1/till/barcode/", params={"barcode": barcode})
    return parse_product(data, barcode)


def parse_search_page(data: object, page: int, *, products: bool) -> SearchPage:
    key = "products" if products else "concessions"
    if (
        not isinstance(data, dict) or type(data.get("page")) is not int or data["page"] != page
        or type(data.get("has_more")) is not bool or not isinstance(data.get(key), list)
        or len(data[key]) > 20 or (data["has_more"] and len(data[key]) != 20)
    ):
        raise LookupError("The store returned invalid PLU search results.")
    items: list[SearchProduct | SearchConcession] = []
    for row in data[key]:
        if (
            not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0
        ):
            raise LookupError("The store returned invalid PLU search results.")
        if not products:
            if not isinstance(row.get("name"), str) or not row["name"] or len(row["name"]) > 50:
                raise LookupError("The store returned invalid PLU search results.")
            encoded = row.get("logo_thumbnail")
            logo_error = row.get("logo_error", False)
            if type(logo_error) is not bool or (
                encoded is not None and (not isinstance(encoded, str) or len(encoded) > 2048)
            ):
                raise LookupError("The store returned an invalid concession logo.")
            try:
                logo = base64.b64decode(encoded, validate=True) if encoded is not None else None
            except (ValueError, binascii.Error) as exc:
                raise LookupError("The store returned an invalid concession logo.") from exc
            if logo is not None and not 0 < len(logo) <= 1536:
                raise LookupError("The store returned an invalid concession logo.")
            items.append(SearchConcession(row["id"], row["name"], logo, logo_error))
            continue
        if (
            not isinstance(row.get("barcode"), str) or not 1 <= len(row["barcode"]) <= 50
            or row["barcode"].startswith("999")
            or not isinstance(row.get("description"), str) or len(row["description"]) > 120
            or type(row.get("concession_id")) is not int or row["concession_id"] <= 0
            or not isinstance(row.get("concession_name"), str) or not row["concession_name"]
            or len(row["concession_name"]) > 50 or not isinstance(row.get("selling_price"), str)
            or ("reference" in row and (
                not isinstance(row["reference"], str) or len(row["reference"]) > 50
            ))
        ):
            raise LookupError("The store returned invalid PLU search results.")
        try:
            price = Decimal(row["selling_price"])
            if not price.is_finite() or price < 0 or price != price.quantize(Decimal("0.01")):
                raise ValueError
        except (InvalidOperation, ValueError) as exc:
            raise LookupError("The store returned invalid PLU search results.") from exc
        items.append(SearchProduct(
            row["id"], row["barcode"], row["description"], price,
            row["concession_id"], row["concession_name"], row.get("reference"),
        ))
    return SearchPage(page, data["has_more"], items)


def search_concessions(base_url: str, token: str, page: int) -> SearchPage:
    data = request_store(base_url, token, "/api/v1/till/concessions/", params={"page": page})
    return parse_search_page(data, page, products=False)


def search_products(base_url: str, token: str, query: str, concession_id: int | None, page: int) -> SearchPage:
    params = {"q": query, "page": page}
    if concession_id is not None:
        params["concession"] = concession_id
    data = request_store(base_url, token, "/api/v1/till/products/search/", params=params)
    return parse_search_page(data, page, products=True)


def quote_basket(base_url: str, token: str, items: list[dict], *, discount: str | None = None) -> BasketQuote:
    if discount is not None and discount not in TILL_DISCOUNTS:
        raise LookupError("Select PIC or Coach Party discount.")
    payload: dict = {"items": items}
    if discount is not None:
        payload["discount"] = discount
    data = request_store(
        base_url, token, "/api/v1/till/basket/quote/", payload=payload,
    )
    return parse_basket_quote(data, items, discount=discount)


def parse_basket_quote(data: object, items: list[dict], *, discount: str | None = None) -> BasketQuote:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise LookupError("The store returned an invalid basket quote.")
    lines = []
    try:
        if (
            len(data["items"]) != len(items)
            or not isinstance(data.get("total"), str)
            or not isinstance(data.get("subtotal"), str)
            or not isinstance(data.get("promotions"), list)
        ):
            raise ValueError
        for expected, line in zip(items, data["items"]):
            if (
                not isinstance(line, dict)
                or line.get("barcode") != expected["barcode"]
                or type(line.get("quantity")) is not int
                or line["quantity"] != expected["quantity"]
                or not all(isinstance(line.get(field), str) for field in (
                    "description", "concession_name", "unit_price", "line_total",
                ))
                or type(line.get("age_restricted")) is not bool
                or not valid_minimum_age(line)
            ):
                raise ValueError
            price = Decimal(line["unit_price"])
            line_total = Decimal(line["line_total"])
            if (
                not price.is_finite() or not line_total.is_finite()
                or price < 0 or price != price.quantize(Decimal("0.01"))
                or line_total != price * line["quantity"]
            ):
                raise ValueError
            lines.append(BasketLine(
                line["barcode"], line["quantity"], line["description"], price,
                line_total, line["concession_name"], line["age_restricted"], line.get("minimum_age"),
            ))
        subtotal = Decimal(data["subtotal"])
        total = Decimal(data["total"])
        promotions = []
        for promotion in data["promotions"]:
            if (
                not isinstance(promotion, dict)
                or not isinstance(promotion.get("name"), str)
                or not promotion["name"]
                or not isinstance(promotion.get("discount"), str)
            ):
                raise ValueError
            amount = Decimal(promotion["discount"])
            if not amount.is_finite() or amount <= 0 or amount != amount.quantize(Decimal("0.01")):
                raise ValueError
            promotions.append(AppliedPromotion(promotion["name"], amount))
        till_discount = parse_till_discount(data.get("till_discount"), discount, lines)
        till_savings = till_discount.discount if till_discount is not None else Decimal("0.00")
        if (
            not subtotal.is_finite() or not total.is_finite() or total < 0
            or subtotal != sum((line.line_total for line in lines), Decimal("0.00"))
            or total != subtotal - sum((p.discount for p in promotions), Decimal("0.00")) - till_savings
        ):
            raise ValueError
    except (ValueError, KeyError, InvalidOperation) as exc:
        raise LookupError("The store returned an invalid basket quote.") from exc
    return BasketQuote(lines, total, subtotal, promotions, till_discount)


def parse_till_discount(data: object, mode: str | None, lines: list[BasketLine]) -> TillDiscount | None:
    if mode is None:
        if data is not None:
            raise ValueError
        return None
    if (
        not isinstance(data, dict) or data.get("mode") != mode
        or data.get("name") != TILL_DISCOUNTS[mode]
        or not isinstance(data.get("items"), list)
        or not isinstance(data.get("discount"), str)
    ):
        raise ValueError
    by_barcode = {line.barcode: line for line in lines}
    seen = set()
    result = []
    for item in data["items"]:
        if (
            not isinstance(item, dict) or not isinstance(item.get("barcode"), str)
            or item["barcode"] not in by_barcode or item["barcode"] in seen
            or item["barcode"] == CARRIER_BAG_BARCODE
            or type(item.get("quantity")) is not int
            or not 1 <= item["quantity"] <= by_barcode[item["barcode"]].quantity
            or not isinstance(item.get("percent"), str)
            or not isinstance(item.get("discount"), str)
        ):
            raise ValueError
        percent = Decimal(item["percent"])
        amount = Decimal(item["discount"])
        if (
            not percent.is_finite() or not 0 < percent <= 100
            or percent != percent.quantize(Decimal("0.01"))
            or not amount.is_finite() or amount <= 0
        ):
            raise ValueError
        expected = (by_barcode[item["barcode"]].unit_price * item["quantity"] * percent / 100).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP,
        )
        if amount != expected:
            raise ValueError
        seen.add(item["barcode"])
        result.append(TillDiscountLine(item["barcode"], item["quantity"], percent, amount))
    total = Decimal(data["discount"])
    if not total.is_finite() or total != sum((item.discount for item in result), Decimal("0.00")):
        raise ValueError
    return TillDiscount(mode, data["name"], result, total)
