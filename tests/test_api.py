import base64
import json
import unittest
from unittest.mock import patch

import requests

from millstores_epos.api import (
    LookupError, login_badge, lookup_barcode, quote_basket, search_concessions, search_products,
    update_staff_session,
)


PRODUCT = {
    "id": 20,
    "barcode": "000123",
    "description": "Product",
    "selling_price": "12.50",
    "reference": "REF",
    "age_restricted": False,
    "concession_id": 10,
    "concession_name": "Brand",
}


class Response:
    def __init__(self, status=200, content=None):
        self.status_code = status
        self.content = content if content is not None else json.dumps(PRODUCT).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        yield self.content


class LookupTests(unittest.TestCase):
    def lookup(self):
        return lookup_barcode("https://store.example", "till.token", "000123")

    @patch("millstores_epos.api.requests.get")
    def test_lookup_preserves_and_validates_minimum_age(self, get):
        get.return_value = Response(content=json.dumps({**PRODUCT, "age_restricted": True, "minimum_age": 16}).encode())
        self.assertEqual(self.lookup().minimum_age, 16)
        for value in (True, 0, "18", 121):
            get.return_value = Response(content=json.dumps({**PRODUCT, "age_restricted": True, "minimum_age": value}).encode())
            with self.subTest(value=value), self.assertRaises(LookupError):
                self.lookup()

    @patch("millstores_epos.api.requests.post")
    def test_badge_login_posts_to_store_and_validates_staff_response(self, post):
        data = {"id": 42, "employee_number": "0001", "first_name": "Alex", "last_name": "Smith", "user_level": 3}
        post.return_value = Response(content=json.dumps(data).encode())
        user = login_badge("https://store.example", "till.token", "000023")
        self.assertEqual((user.id, user.first_name, user.employee_number), (42, "Alex", "0001"))
        self.assertEqual(post.call_args.args[0], "https://store.example/api/v1/till/login/")
        self.assertEqual(post.call_args.kwargs["json"], {"barcode": "000023"})
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        for change in ({"id": True}, {"user_level": 4}, {"first_name": ""}, {"employee_number": 12}):
            post.return_value = Response(content=json.dumps({**data, **change}).encode())
            with self.subTest(change=change), self.assertRaisesRegex(LookupError, "invalid staff"):
                login_badge("https://store.example", "till.token", "000023")
        for status, text in ((422, "Badge not recognised"), (404, "Deploy the updated store API")):
            post.return_value = Response(status)
            with self.subTest(status=status), self.assertRaisesRegex(LookupError, text):
                login_badge("https://store.example", "till.token", "000023")
        post.reset_mock()
        with self.assertRaisesRegex(LookupError, "valid staff badge"):
            login_badge("https://store.example", "till.token", "x" * 51)
        post.assert_not_called()

    @patch("millstores_epos.api.requests.post")
    def test_staff_session_is_validated_and_sent_only_as_a_header(self, post):
        session = "6182ee47-a45b-472f-a32c-dcb479090339.secret"
        data = {
            "id": 42, "employee_number": "0001", "first_name": "Alex", "last_name": "Smith",
            "user_level": 3, "staff_session": session,
        }
        post.return_value = Response(content=json.dumps(data).encode())
        user = login_badge("https://store.example", "till.token", "badge")
        self.assertEqual(user.staff_session, session)
        self.assertNotIn(session, repr(user))
        post.return_value = Response(content=b'{"status":"active"}')
        update_staff_session("https://store.example", "till.token", session)
        self.assertEqual(post.call_args.kwargs["headers"]["X-Staff-Session"], session)
        self.assertNotIn(session, str(post.call_args.kwargs["json"]))
        post.return_value = Response(content=b'{"status":"logged_out"}')
        update_staff_session("https://store.example", "till.token", session, logout=True)
        self.assertTrue(post.call_args.args[0].endswith("/session/logout/"))
        for invalid in ("not-a-session", "6182ee47-a45b-472f-a32c-dcb479090339.", session + "\n"):
            post.return_value = Response(content=json.dumps({**data, "staff_session": invalid}).encode())
            with self.subTest(invalid=invalid), self.assertRaisesRegex(LookupError, "invalid staff session"):
                login_badge("https://store.example", "till.token", "badge")

    @patch("millstores_epos.api.requests.get")
    def test_plu_search_parses_results_and_uses_existing_https_authentication(self, get):
        data = {"page": 1, "has_more": False, "products": [
            {"id": 20, "barcode": "000123", "description": "Blue Product", "selling_price": "12.50",
             "concession_id": 10, "concession_name": "Brand", "reference": "REF"},
        ]}
        get.return_value = Response(content=json.dumps(data).encode())
        page = search_products("https://store.example", "till.token", "blue", 10, 1)
        self.assertEqual(page.items[0].barcode, "000123")
        self.assertEqual(page.items[0].id, 20)
        self.assertEqual(page.items[0].reference, "REF")
        self.assertEqual(str(page.items[0].selling_price), "12.50")
        self.assertEqual(get.call_args.kwargs["params"], {"q": "blue", "concession": 10, "page": 1})
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        get.return_value = Response(content=json.dumps({
            "page": 2, "has_more": False, "concessions": [{"id": 10, "name": "Brand"}],
        }).encode())
        self.assertEqual(search_concessions("https://store.example", "till.token", 2).items[0].name, "Brand")
        get.return_value = Response(status=404)
        with self.assertRaisesRegex(LookupError, "Deploy the updated store API"):
            search_products("https://store.example", "till.token", "x", None, 1)

    @patch("millstores_epos.api.requests.get")
    def test_concession_search_parses_and_validates_optional_logos(self, get):
        row = {"id": 10, "name": "Brand", "logo_thumbnail": base64.b64encode(b"image").decode(), "logo_error": False}
        def result(item):
            return Response(content=json.dumps({"page": 1, "has_more": False, "concessions": [item]}).encode())
        get.return_value = result(row)
        self.assertEqual(search_concessions("https://store.example", "till.token", 1).items[0].logo, b"image")
        for value in ("bad!", "", base64.b64encode(b"x" * 1537).decode()):
            get.return_value = result({**row, "logo_thumbnail": value})
            with self.subTest(value=value[:20]), self.assertRaisesRegex(LookupError, "invalid concession logo"):
                search_concessions("https://store.example", "till.token", 1)

    @patch("millstores_epos.api.requests.get")
    def test_plu_search_rejects_malformed_and_mismatched_results(self, get):
        row = {"id": 20, "barcode": "000123", "description": "Product", "selling_price": "12.50",
               "concession_id": 10, "concession_name": "Brand"}
        valid = {"page": 1, "has_more": False, "products": [row]}
        for data in (
            {**valid, "page": 2}, {**valid, "has_more": True}, {**valid, "has_more": "false"},
            {**valid, "products": [{**row, "id": True}]},
            {**valid, "products": [{**row, "barcode": "999123"}]},
            {**valid, "products": [{**row, "selling_price": "NaN"}]},
        ):
            get.return_value = Response(content=json.dumps(data).encode())
            with self.subTest(data=data), self.assertRaisesRegex(LookupError, "invalid PLU"):
                search_products("https://store.example", "till.token", "p", None, 1)

    @patch("millstores_epos.api.requests.get")
    def test_lookup_preserves_barcode_and_sends_credential_over_https(self, get):
        get.return_value = Response()
        product = self.lookup()
        self.assertEqual(product.barcode, "000123")
        self.assertEqual(str(product.selling_price), "12.50")
        self.assertEqual(product.concession_name, "Brand")
        self.assertEqual(get.call_args.args[0], "https://store.example/api/v1/till/barcode/")
        self.assertEqual(get.call_args.kwargs["params"], {"barcode": "000123"})
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer till.token")
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertEqual(get.call_args.kwargs["timeout"], (5, 15))

    @patch("millstores_epos.api.requests.get")
    def test_untrusted_url_and_bad_token_never_send_credentials(self, get):
        for url in (
            "http://store.example", "https://user:pass@store.example",
            "https://store.example/path", "https://store.example?x=1",
            "https://store.example:bad",
        ):
            with self.subTest(url=url), self.assertRaises(LookupError):
                lookup_barcode(url, "till.token", "123")
        for token in ("", "bad\nheader", "non-ascii-é"):
            with self.subTest(token=token), self.assertRaises(LookupError):
                lookup_barcode("https://store.example", token, "123")
        get.assert_not_called()

    @patch("millstores_epos.api.requests.get")
    def test_server_failures_are_explicit(self, get):
        for status, expected in (
            (401, "credential"), (403, "denied"), (404, "not found"),
            (409, "multiple concessions"), (503, "not ready"), (302, "HTTP 302"),
        ):
            get.return_value = Response(status)
            with self.subTest(status=status), self.assertRaisesRegex(LookupError, expected):
                self.lookup()

    @patch("millstores_epos.api.requests.get")
    def test_network_and_certificate_errors_do_not_expose_secrets(self, get):
        for error, expected in (
            (requests.exceptions.SSLError("secret"), "certificate"),
            (requests.exceptions.Timeout("secret"), "connect"),
        ):
            get.side_effect = error
            with self.subTest(error=error), self.assertRaises(LookupError) as caught:
                self.lookup()
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn("secret", str(caught.exception))

    @patch("millstores_epos.api.requests.get")
    def test_malformed_product_and_oversize_response_are_rejected(self, get):
        for changes in (
            {"barcode": "123"},
            {"selling_price": "NaN"},
            {"selling_price": "-1.00"},
            {"selling_price": "1.001"},
            {"age_restricted": "false"},
        ):
            get.return_value = Response(content=json.dumps({**PRODUCT, **changes}).encode())
            with self.subTest(changes=changes), self.assertRaises(LookupError):
                self.lookup()
        for content in (b"not json", b"x" * (64 * 1024 + 1)):
            get.return_value = Response(content=content)
            with self.subTest(size=len(content)), self.assertRaises(LookupError):
                self.lookup()

    @patch("millstores_epos.api.requests.post")
    def test_basket_quote_uses_store_response_and_never_sends_prices(self, post):
        items = [{"barcode": "000123", "quantity": 2}]
        response = {
            "items": [{"barcode": "000123", "quantity": 2, "description": "Product",
                       "unit_price": "12.50", "line_total": "25.00",
                       "concession_name": "Brand", "age_restricted": False}],
            "subtotal": "25.00", "promotions": [{"name": "Offer", "discount": "2.50"}],
            "total": "22.50",
        }
        post.return_value = Response(content=json.dumps(response).encode())
        quote = quote_basket("https://store.example", "till.token", items)
        self.assertEqual(str(quote.total), "22.50")
        self.assertEqual(str(quote.subtotal), "25.00")
        self.assertEqual(quote.promotions[0].name, "Offer")
        self.assertEqual(quote.items[0].barcode, "000123")
        self.assertEqual(post.call_args.kwargs["json"], {"items": items})
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    @patch("millstores_epos.api.requests.post")
    def test_basket_quote_rejects_mismatched_response(self, post):
        line = {"barcode": "000123", "quantity": 2, "description": "Product",
                "unit_price": "12.50", "line_total": "25.00",
                "concession_name": "Brand", "age_restricted": False}
        items = [{"barcode": "000123", "quantity": 2}]
        for changes in (
            {"items": []},
            {"items": [{**line, "barcode": "123"}]},
            {"items": [{**line, "quantity": True}]},
            {"items": [{**line, "line_total": "24.99"}]},
            {"total": "24.99"},
            {"promotions": [{"name": "Offer", "discount": "NaN"}]},
            {"promotions": [{"name": "Offer", "discount": "-1.00"}]},
            {"subtotal": "25.01"},
            {"promotions": [{"name": "Offer", "discount": "26.00"}], "total": "-1.00"},
        ):
            data = {"items": [line], "subtotal": "25.00", "promotions": [], "total": "25.00", **changes}
            post.return_value = Response(content=json.dumps(data).encode())
            with self.subTest(data=data), self.assertRaisesRegex(LookupError, "invalid basket"):
                quote_basket("https://store.example", "till.token", items)
        post.return_value = Response(content=json.dumps({"items": [line], "total": "25.00"}).encode())
        with self.assertRaisesRegex(LookupError, "invalid basket"):
            quote_basket("https://store.example", "till.token", items)

    @patch("millstores_epos.api.requests.post")
    def test_till_discount_response_validation_and_mode_only_request(self, post):
        items = [{"barcode": "000123", "quantity": 2}]
        line = {"barcode": "000123", "quantity": 2, "description": "Product",
                "unit_price": "12.50", "line_total": "25.00",
                "concession_name": "Brand", "age_restricted": False}
        discount_line = {"barcode": "000123", "quantity": 1, "percent": "10.00", "discount": "1.25"}
        discount = {"mode": "pic", "name": "NHS/PIC", "items": [discount_line], "discount": "1.25"}
        response = {"items": [line], "subtotal": "25.00", "promotions": [],
                    "total": "23.75", "till_discount": discount}
        post.return_value = Response(content=json.dumps(response).encode())
        quote = quote_basket("https://store.example", "till.token", items, discount="pic")
        self.assertEqual(quote.total, quote.subtotal - quote.till_discount.discount)
        self.assertEqual(quote.till_discount.items[0].quantity, 1)
        self.assertEqual(post.call_args.kwargs["json"], {"items": items, "discount": "pic"})
        for change in (
            {"mode": "coach_party"},
            {"name": "Wrong"},
            {"discount": "NaN"},
            {"items": [{**discount_line, "quantity": True}]},
            {"items": [{**discount_line, "quantity": 3}]},
            {"items": [{**discount_line, "percent": "101"}]},
            {"items": [{**discount_line, "percent": "NaN"}]},
            {"items": [{**discount_line, "discount": "1.26"}]},
            {"items": [discount_line, discount_line]},
            {"items": [{**discount_line, "barcode": "unknown"}]},
        ):
            data = {**response, "till_discount": {**discount, **change}}
            post.return_value = Response(content=json.dumps(data).encode())
            with self.subTest(change=change), self.assertRaisesRegex(LookupError, "invalid basket"):
                quote_basket("https://store.example", "till.token", items, discount="pic")
        post.return_value = Response(content=json.dumps({**response, "till_discount": None}).encode())
        with self.assertRaisesRegex(LookupError, "invalid basket"):
            quote_basket("https://store.example", "till.token", items, discount="pic")
        post.return_value = Response(content=json.dumps(response).encode())
        with self.assertRaisesRegex(LookupError, "invalid basket"):
            quote_basket("https://store.example", "till.token", items)

    @patch("millstores_epos.api.requests.post")
    def test_till_discount_zero_and_rounding(self, post):
        items = [{"barcode": "000123", "quantity": 1}]
        line = {"barcode": "000123", "quantity": 1, "description": "Product",
                "unit_price": "0.05", "line_total": "0.05",
                "concession_name": "Brand", "age_restricted": False}
        data = {"items": [line], "subtotal": "0.05", "promotions": [], "total": "0.04",
                "till_discount": {"mode": "pic", "name": "NHS/PIC", "discount": "0.01",
                                  "items": [{"barcode": "000123", "quantity": 1,
                                             "percent": "10.00", "discount": "0.01"}]}}
        post.return_value = Response(content=json.dumps(data).encode())
        self.assertEqual(str(quote_basket("https://store.example", "till.token", items, discount="pic").total), "0.04")
        data["total"] = "0.05"
        data["till_discount"] = {"mode": "pic", "name": "NHS/PIC", "discount": "0.00", "items": []}
        post.return_value = Response(content=json.dumps(data).encode())
        self.assertEqual(quote_basket("https://store.example", "till.token", items, discount="pic").till_discount.items, [])


if __name__ == "__main__":
    unittest.main()
