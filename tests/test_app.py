import base64
import os
import threading
import unittest
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray, QBuffer, QCoreApplication, QEvent, QEventLoop, QIODevice, QPoint, QRect, QSize, QTimer, Qt
from PySide6.QtGui import QCloseEvent, QColor, QFontDatabase, QFontMetricsF, QImage, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QWidget

from millstores_epos.api import (
    AppliedPromotion, BasketLine, BasketQuote, CARRIER_BAG_BARCODE, LayawayRejected, LookupError, SaleRejected,
    SearchConcession, SearchPage, SearchProduct, StaffUser, TillDiscount, TillDiscountLine,
)
from millstores_epos.app import CashDialog, LayawayDialog, MainWindow, main
from millstores_epos.connection_store import ConnectionStoreError
from millstores_epos.receipt_printer import ReceiptPrintError
from millstores_epos.reports import InvoiceDialog, TotalsDialog, fetch_invoice, parse_totals
from millstores_epos.sales import SaleStoreError, parse_receipt, pending_sale

from test_sales import cash_quote, completed_sale
from test_layaways import layaway_data
from millstores_epos.layaways import active_reference, parse_layaway
from millstores_epos.touch import TouchKeyboard, edit_with_keyboard
from millstores_epos.plu import PluDialog


def quote(items, discount=None):
    lines = [
        BasketLine(
            item["barcode"], item["quantity"], "Product", Decimal("12.50"),
            Decimal("12.50") * item["quantity"], "Brand", True,
        )
        for item in items
    ]
    subtotal = sum((line.line_total for line in lines), Decimal("0.00"))
    applied = None
    total = subtotal
    if discount is not None:
        discounts = [
            TillDiscountLine(line.barcode, line.quantity, Decimal("10"), line.line_total / 10)
            for line in lines if line.barcode != CARRIER_BAG_BARCODE
        ]
        savings = sum((item.discount for item in discounts), Decimal("0.00"))
        applied = TillDiscount(discount, "NHS/PIC" if discount == "pic" else "Coach Party", discounts, savings)
        total -= savings
    return BasketQuote(lines, total, subtotal, [], applied)


def totals_data():
    hourly = [
        {"hour": hour, "transactions": 1 if hour == 8 else 0, "sales": "12.50" if hour == 8 else "0.00"}
        for hour in range(24)
    ]
    return {
        "business_date": "2026-11-24", "timezone": "Europe/London",
        "as_of": "2026-11-24T08:30:00+00:00", "scope": "store",
        "tills": [
            {"id": "6182ee47-a45b-472f-a32c-dcb479090339", "name": "Till 1", "transactions": 1,
             "items": 1, "sales": "12.50", "cash_received": "15.00", "change": "2.50", "hourly": hourly},
            {"id": "96ce2a35-57cb-49a4-89ba-296fa82c0c39", "name": "Till 2", "transactions": 1,
             "items": 1, "sales": "12.50", "cash_received": "15.00", "change": "2.50",
             "hourly": [dict(row) for row in hourly]},
        ],
    }


class LaunchTests(unittest.TestCase):
    @patch("millstores_epos.app.MainWindow")
    @patch("millstores_epos.app.QApplication")
    def test_windowed_option_preserves_fullscreen_default_and_qt_arguments(self, application, window):
        for args, windowed in ((["epos"], False), (["epos", "--windowed", "-platform", "offscreen"], True)):
            with self.subTest(args=args), patch("sys.argv", args):
                application.reset_mock()
                window.reset_mock()
                main()
                application.assert_called_once_with(["epos", *args[2:]] if windowed else ["epos"])
                if windowed:
                    window.return_value.show.assert_called_once_with()
                    window.return_value.showFullScreen.assert_not_called()
                else:
                    window.return_value.showFullScreen.assert_called_once_with()
                    window.return_value.show.assert_not_called()

    @patch("millstores_epos.app.MainWindow")
    @patch("millstores_epos.app.QApplication")
    def test_setup_command_opens_setup_without_showing_till(self, application, window):
        with patch("sys.argv", ["epos", "--setup", "--windowed"]):
            self.assertEqual(main(), 0)
        application.assert_called_once_with(["epos"])
        window.return_value.login_setup.assert_called_once_with()
        window.return_value.show.assert_not_called()
        window.return_value.showFullScreen.assert_not_called()


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        patcher = patch("millstores_epos.app.ConnectionStore")
        self.addCleanup(patcher.stop)
        self.store = patcher.start().return_value
        self.store.load.return_value = None
        sales_patcher = patch("millstores_epos.app.SaleStore")
        self.addCleanup(sales_patcher.stop)
        self.sales_store = sales_patcher.start().return_value
        self.sales_store.load_pending.return_value = None
        self.sales_store.load_receipt.return_value = None
        self.sales_store.load_layaways.return_value = None
        self.window = MainWindow()
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)
        self.window.url.setText("https://store.example")
        self.window.token.setText("till.token")
        self.window.login_result = StaffUser(42, "0001", "Alex", "Smith", 1)
        self.window.finish_login()
        self.window.open_till()
        self.window.manager_button.click()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def wait_for_quote(self):
        loop = QEventLoop()
        self.window.worker.finished.connect(loop.quit)
        timeout = QTimer(loop)
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        timeout.start(5000)
        loop.exec()
        timeout.stop()
        self.app.processEvents()
        self.assertIsNone(self.window.worker, "Quote did not finish")

    def wait_for_sale_and_print(self):
        loop = QEventLoop()
        timer = QTimer()

        def check_finished():
            if self.window.worker is None:
                loop.quit()

        timer.timeout.connect(check_finished)
        timer.start(5)
        timeout = QTimer(loop)
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        timeout.start(5000)
        loop.exec()
        timeout.stop()
        timer.stop()
        timer.timeout.disconnect(check_finished)
        self.app.processEvents()
        self.assertIsNone(self.window.worker, "Sale/receipt work did not finish")

    def return_receipt(self, url, token, pending):
        self.sales_store.save_pending.assert_called_with(pending)
        return parse_receipt(completed_sale(pending), pending["payload"])

    @patch("millstores_epos.app.login_badge")
    def test_login_starts_locked_checks_badge_and_logout_returns_to_login(self, login):
        self.window.logout()
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)
        self.assertIsNone(self.window.operator)
        login.return_value = StaffUser(42, "0001", "Alex", "Smith", 1)
        self.window.show()
        self.app.processEvents()
        self.assertIs(self.app.focusWidget(), self.window.login_input)
        QTest.keyClicks(self.app.focusWidget(), "000023")
        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Return)
        self.assertTrue(self.window.login_worker.wait(5000))
        self.app.processEvents()
        login.assert_called_once_with("https://store.example", "till.token", "000023")
        self.assertIs(self.window.screen.currentWidget(), self.window.menu_page)
        self.assertEqual(self.window.menu_operator_label.text(), "Alex")
        self.assertEqual(self.window.operator_label.text(), "Alex")
        self.assertEqual(self.window.menu_operator_label.toolTip(), "Alex")
        self.assertEqual(self.window.operator_label.toolTip(), "Alex")
        self.assertEqual(self.window.login_input.text(), "")
        self.window.menu_logout_button.click()
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)
        self.assertEqual(self.window.operator_label.text(), "")

    def test_login_hides_badge_and_connection_controls(self):
        self.window.logout()
        self.window.show()
        self.app.processEvents()
        self.assertEqual(self.window.login_input.size(), QSize(1, 1))
        buttons = [button.text() for button in self.window.login_page.findChildren(QPushButton)]
        self.assertEqual(buttons, ["Shutdown"])
        for width, height in ((1024, 768), (1920, 1080)):
            self.window.resize(width, height)
            self.app.processEvents()
            shutdown = next(button for button in self.window.login_page.findChildren(QPushButton)
                            if button.text() == "Shutdown")
            bounds = QRect(shutdown.mapTo(self.window, QPoint()), shutdown.size())
            self.assertTrue(self.window.rect().contains(bounds))
            self.assertEqual(shutdown.size(), QSize(200, 72))
            self.assertEqual(shutdown.palette().color(QPalette.ColorRole.Button).name(), "#ff0000")
        self.assertFalse(self.window.url.isVisible())
        self.assertFalse(self.window.token.isVisible())
        self.window.finish_login()
        self.window.login_result = StaffUser(42, "0001", "Alex", "Smith", 1)
        self.window.finish_login()
        self.window.open_till()
        self.window.pages.setCurrentIndex(1)
        self.app.processEvents()
        self.assertFalse(self.window.url.isVisible())
        self.assertFalse(self.window.token.isVisible())
        visible = [button.text() for button in self.window.till_page.findChildren(QPushButton) if button.isVisible()]
        self.assertNotIn("Save connection", visible)
        self.assertNotIn("Forget saved connection", visible)

    @patch("millstores_epos.app.login_badge")
    def test_rejected_login_stays_locked_and_logout_cannot_abandon_basket(self, login):
        self.window.show_quote(quote([{"barcode": "000123", "quantity": 1}]))
        self.window.logout()
        self.assertIsNotNone(self.window.operator)
        self.assertIn("Complete, void or hold", self.window.status.text())
        self.window.items.clear()
        self.window.logout()
        self.window.show()
        self.app.processEvents()
        login.side_effect = LookupError("Badge not recognised.")
        self.window.login_input.setText("bad")
        self.window.start_login()
        self.assertTrue(self.window.login_worker.wait(5000))
        self.app.processEvents()
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)
        self.assertIsNone(self.window.operator)
        self.assertIn("Badge not recognised", self.window.login_status.text())
        self.assertTrue(self.window.login_status.isVisible())
        self.assertGreaterEqual(self.window.login_status.height(), 48)
        self.assertEqual(self.window.login_input.text(), "")

    @patch("millstores_epos.app.login_badge")
    def test_scan_during_login_is_consumed_before_opening_till(self, login):
        release = threading.Event()
        self.addCleanup(release.set)
        login.side_effect = lambda *args: (
            release.wait(5), StaffUser(42, "0001", "Alex", "Smith", 1)
        )[1]
        self.window.logout()
        self.window.show()
        self.window.login_input.setText("000023")
        self.window.start_login()
        QTest.keyClicks(self.window.login_input, "000")
        release.set()
        self.assertTrue(self.window.login_worker.wait(5000))
        self.app.processEvents()
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)
        QTest.keyClicks(self.window.login_input, "123")
        QTest.keyClick(self.window.login_input, Qt.Key.Key_Return)
        self.assertIs(self.window.screen.currentWidget(), self.window.menu_page)
        self.assertEqual(self.window.barcode.text(), "")

    def test_menu_opens_till_and_keeps_unfinished_basket_when_returning(self):
        self.window.show()
        self.window.show_quote(quote([{"barcode": "000123", "quantity": 1}]))
        self.window.menu_button.click()
        self.assertIs(self.window.screen.currentWidget(), self.window.menu_page)
        self.assertEqual([button.text() for button in self.window.menu_future_buttons],
                         ["Invoices", "Totals", "Grand Totals"])
        self.assertTrue(all(not button.isEnabled() for button in self.window.menu_future_buttons))
        self.window.menu_logout_button.click()
        self.assertIsNotNone(self.window.operator)
        self.assertIn("Complete, void or hold", self.window.menu_status.text())
        self.window.menu_till_button.click()
        self.assertIs(self.window.screen.currentWidget(), self.window.till_page)
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 1}])
        self.app.processEvents()
        self.assertIs(self.app.focusWidget(), self.window.barcode)

    def test_till_selection_sale_void_and_menu_navigation(self):
        self.window.show_menu()
        self.window.open_till()
        self.assertEqual(self.window.till_mode, "choose")
        self.assertEqual([button.text() for button in self.window.action_buttons],
                         ["SALE", "REFUND", "", "", "VOID", "", "", ""])
        self.assertTrue(self.window.manager_button.isEnabled())
        self.assertFalse(self.window.plu_button.isEnabled())
        self.assertFalse(self.window.quantity_button.isEnabled())
        self.assertTrue(self.window.barcode.blocked)
        self.assertIn("refunds are not available", self.window.status.text())
        QTest.keyClicks(self.window.barcode, "123")
        QTest.keyClick(self.window.barcode, Qt.Key.Key_Return)
        self.assertEqual(self.window.barcode.text(), "")
        self.window.manager_button.click()
        self.assertEqual(self.window.till_mode, "sale")
        self.assertFalse(self.window.barcode.blocked)
        self.window.barcode.setText("partial")
        self.window.clear_button.click()
        self.assertEqual(self.window.till_mode, "choose")
        self.assertEqual(self.window.barcode.text(), "")
        self.window.clear_button.click()
        self.assertIs(self.window.screen.currentWidget(), self.window.menu_page)
        self.window.menu_till_button.click()
        self.assertEqual(self.window.till_mode, "choose")

    @patch("millstores_epos.app.QMessageBox.question")
    def test_void_only_returns_to_selection_after_basket_discard_confirmed(self, question):
        self.window.show_quote(quote([{"barcode": "000123", "quantity": 1}]))
        question.return_value = QMessageBox.StandardButton.Cancel
        self.window.clear_button.click()
        self.assertEqual(self.window.till_mode, "sale")
        self.assertTrue(self.window.items)
        question.return_value = QMessageBox.StandardButton.Yes
        self.window.clear_button.click()
        self.assertEqual(self.window.till_mode, "choose")
        self.assertEqual(self.window.items, [])

    def test_menu_stays_accessible_at_till_resolution(self):
        if not QFontDatabase.families():
            for name in ("GOTHIC.TTF", "GOTHICB.TTF", "segoeui.ttf"):
                path = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", name)
                if os.path.isfile(path):
                    font_id = QFontDatabase.addApplicationFont(path)
                    if font_id >= 0:
                        self.addCleanup(QFontDatabase.removeApplicationFont, font_id)
        if not QFontDatabase.families():
            self.skipTest("Accurate layout validation requires a real font on the offscreen platform.")
        self.window.show_menu()
        self.window.show()
        self.app.processEvents()
        self.assertEqual(self.window.size(), QSize(1024, 768))
        for button in (self.window.menu_till_button, *self.window.menu_future_buttons,
                       self.window.menu_stock_button, self.window.menu_logout_button):
            rect = QRect(button.mapTo(self.window, QPoint()), button.size())
            self.assertTrue(self.window.rect().contains(rect), f"{button.text()} outside menu: {rect}")
            self.assertLess(button.fontMetrics().horizontalAdvance(button.text()), button.width() - 12, button.text())
        for button in (self.window.menu_till_button, *self.window.menu_future_buttons, self.window.menu_stock_button):
            self.assertGreaterEqual(button.width(), 250)
            self.assertGreaterEqual(button.height(), 250)
        self.window.items = [{"barcode": "000123", "quantity": 1}]
        self.window.show_menu()
        self.app.processEvents()
        self.assertEqual(self.window.size(), QSize(1024, 768))
        logout_rect = QRect(self.window.menu_logout_button.mapTo(self.window, QPoint()), self.window.menu_logout_button.size())
        self.assertTrue(self.window.rect().contains(logout_rect))
        self.window.items.clear()
        QTest.keyClicks(self.window.menu_page, "000123")
        QTest.keyClick(self.window.menu_page, Qt.Key.Key_Return)
        self.assertIs(self.window.screen.currentWidget(), self.window.menu_page)
        self.assertEqual(self.window.items, [])

    def test_return_to_menu_does_not_abandon_partial_scan(self):
        self.window.barcode.setText("000")
        self.window.menu_button.click()
        self.assertIs(self.window.screen.currentWidget(), self.window.till_page)
        self.assertEqual(self.window.barcode.text(), "000")
        self.assertIn("Complete or clear", self.window.status.text())
        self.window.barcode.clear()
        self.window.menu_button.click()
        self.assertIs(self.window.screen.currentWidget(), self.window.menu_page)

    def test_stock_enquiry_is_read_only_and_preserves_basket(self):
        self.window.items = [{"barcode": "000123", "quantity": 1}]
        self.window.show_menu()
        found = []

        def close_stock():
            dialog = self.window.idle_dialog
            found.append(isinstance(dialog, PluDialog) and dialog.read_only)
            dialog.reject()

        QTimer.singleShot(0, close_stock)
        self.window.menu_stock_button.click()
        self.assertEqual(found, [True])
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 1}])
        self.assertIs(self.window.screen.currentWidget(), self.window.menu_page)

    def test_stock_search_does_not_accept_product_into_basket(self):
        dialog = PluDialog("https://store.example", "till.token", self.window, read_only=True)
        dialog.show_results(SearchPage(1, False, [
            SearchProduct(20, "000123", "Product", Decimal("12.50"), 10, "Brand", "REF"),
        ]))
        dialog.table.selectRow(0)
        self.assertEqual(dialog.table.item(0, 4).text(), "REF")
        self.assertFalse(dialog.accept_button.isEnabled())
        dialog.choose()
        self.assertIsNone(dialog.chosen)
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        dialog.mode = "concessions"
        dialog.clear_results()
        dialog.show_results(SearchPage(1, False, [SearchConcession(10, "Brand")]))
        dialog.concession_grid.setCurrentRow(0)
        self.assertTrue(dialog.accept_button.isEnabled())
        dialog.choose()
        self.assertEqual(dialog.concession.name, "Brand")
        dialog.close()

    def test_concession_grid_displays_logos_and_selects_the_correct_brand(self):
        image = QImage(20, 20, QImage.Format.Format_RGB32)
        image.fill(QColor("red"))
        raw = QByteArray()
        buffer = QBuffer(raw)
        self.assertTrue(buffer.open(QIODevice.OpenModeFlag.WriteOnly))
        self.assertTrue(image.save(buffer, "JPEG"))
        buffer.close()
        dialog = PluDialog("https://store.example", "till.token", self.window, read_only=True)
        dialog.mode = "concessions"
        dialog.show_results(SearchPage(1, True, [
            SearchConcession(12, "Apple", bytes(raw)), SearchConcession(10, "Brand", logo_error=True),
        ]))
        dialog.update_buttons()
        self.assertIs(dialog.results.currentWidget(), dialog.concession_grid)
        self.assertEqual(dialog.concession_grid.count(), 2)
        self.assertEqual(dialog.concession_grid.item(0).text(), "Apple")
        rendered = dialog.concession_grid.item(0).icon().pixmap(20, 20).toImage().pixelColor(10, 10)
        self.assertGreater(rendered.red(), 200)
        self.assertLess(rendered.green(), 40)
        self.assertIn("logos are unavailable", dialog.status.text())
        self.assertTrue(dialog.next.isEnabled())
        dialog.concession_grid.setCurrentRow(1)
        self.assertTrue(dialog.accept_button.isEnabled())
        dialog.accept_button.click()
        self.assertEqual(dialog.concession.id, 10)
        self.assertIs(dialog.results.currentWidget(), dialog.table)
        dialog.close()

    def test_staff_report_buttons_require_session_and_manager_level(self):
        session = "6182ee47-a45b-472f-a32c-dcb479090339.secret"
        self.window.operator = StaffUser(42, "0001", "Alex", "Smith", 1, session)
        self.window.session_origin = ("https://store.example", "till.token")
        self.window.show_menu()
        self.assertTrue(self.window.menu_invoice_button.isEnabled())
        self.assertFalse(self.window.menu_totals_button.isEnabled())
        self.window.operator = StaffUser(42, "0001", "Alex", "Smith", 3, session)
        self.window.show_menu()
        self.assertTrue(self.window.menu_totals_button.isEnabled())
        self.assertTrue(self.window.menu_grand_totals_button.isEnabled())
        self.window.url.setText("https://other.example")
        self.assertFalse(self.window.menu_invoice_button.isEnabled())
        self.assertFalse(self.window.menu_totals_button.isEnabled())
        self.window.url.setText("https://store.example")
        self.assertTrue(self.window.menu_totals_button.isEnabled())

    @patch("millstores_epos.app.update_staff_session")
    def test_staff_session_refresh_preserves_idle_basket_and_logout_revokes(self, update):
        session = "6182ee47-a45b-472f-a32c-dcb479090339.secret"
        self.window.operator = StaffUser(42, "0001", "Alex", "Smith", 3, session)
        self.window.session_origin = ("https://store.example", "till.token")
        self.window.items = [{"barcode": "000123", "quantity": 1}]
        self.window.last_activity = 0
        with patch("millstores_epos.app.time.monotonic", return_value=301):
            self.window.check_idle()
        self.assertIsNotNone(self.window.operator)
        self.window.refresh_staff_session()
        worker = next(iter(self.window.staff_workers))
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        update.assert_called_with("https://store.example", "till.token", session, logout=False)
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 1}])
        self.window.items.clear()
        self.window.logout()
        worker = next(iter(self.window.staff_workers))
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        update.assert_called_with("https://store.example", "till.token", session, logout=True)
        self.assertIsNone(self.window.operator)

    @patch("millstores_epos.app.update_staff_session", side_effect=LookupError("Cannot connect to the store."))
    def test_failed_logout_reports_that_server_revocation_was_not_confirmed(self, update):
        session = "6182ee47-a45b-472f-a32c-dcb479090339.secret"
        self.window.operator = StaffUser(42, "0001", "Alex", "Smith", 3, session)
        self.window.session_origin = ("https://store.example", "till.token")
        self.window.logout()
        worker = next(iter(self.window.staff_workers))
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        self.assertIn("could not confirm logout", self.window.login_status.text())
        self.assertIn("expires automatically", self.window.login_status.text())

    def test_idle_logout_closes_read_only_stock_dialog(self):
        dialog = PluDialog("https://store.example", "till.token", self.window, read_only=True)
        self.window.idle_dialog = dialog
        self.window.last_activity = 0
        safety = QTimer(dialog)
        safety.setSingleShot(True)
        safety.timeout.connect(dialog.reject)
        with patch("millstores_epos.app.time.monotonic", return_value=301):
            QTimer.singleShot(0, self.window.check_idle)
            safety.start(1000)
            dialog.exec()
        safety.stop()
        self.assertIsNone(self.window.operator)
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)
        self.window.idle_dialog = None

    def test_idle_logout_closes_nested_enquiry_keyboard(self):
        dialog = InvoiceDialog("https://store.example", "till.token", "session", self.window)
        self.window.idle_dialog = dialog
        self.window.last_activity = 0
        safety = QTimer(dialog)
        safety.setSingleShot(True)

        def stop_dialogs():
            active = self.app.activeModalWidget()
            if active is not None:
                active.reject()
            QTimer.singleShot(0, dialog.reject)

        safety.timeout.connect(stop_dialogs)

        def edit():
            QTimer.singleShot(0, self.window.check_idle)
            edit_with_keyboard(dialog.number, dialog)
            QTimer.singleShot(0, self.window.check_idle)

        with patch("millstores_epos.app.time.monotonic", return_value=301):
            QTimer.singleShot(0, edit)
            safety.start(1000)
            dialog.exec()
        safety.stop()
        self.assertIsNone(self.window.operator)
        self.assertEqual(dialog.number.text(), "")
        self.window.idle_dialog = None

    @patch("millstores_epos.reports.print_receipt", return_value=False)
    @patch("millstores_epos.reports.fetch_totals")
    def test_grand_totals_shows_and_prints_till_columns_and_aggregate(self, fetch, printer):
        fetch.return_value = parse_totals(totals_data(), "store")
        dialog = TotalsDialog("https://store.example", "till.token", "session", "store", self.window)
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertEqual(dialog.table.columnCount(), 4)
        self.assertEqual(dialog.table.item(2, 1).text(), "£12.50")
        self.assertEqual(dialog.table.item(2, 3).text(), "£25.00")
        self.assertEqual(dialog.hourly_table.rowCount(), 24)
        self.assertEqual([dialog.hourly_table.item(8, col).text() for col in range(5)],
                         ["08:00 - 09:00", "2", "£12.50", "£12.50", "£25.00"])
        self.assertEqual([dialog.hourly_table.item(23, col).text() for col in range(5)],
                         ["23:00 - 00:00", "0", "£0.00", "£0.00", "£0.00"])
        dialog.print_button.click()
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        printed = printer.call_args.args[0]
        self.assertIn("ALL TILLS", printed)
        self.assertIn("£25.00", printed)
        self.assertTrue(all(len(line) <= 48 for line in printed.splitlines()))
        self.assertFalse(printer.call_args.kwargs["open_drawer"])
        dialog.close()

    @patch("millstores_epos.reports.fetch_totals")
    def test_till_totals_hourly_summary_uses_only_this_till(self, fetch):
        data = totals_data()
        data["scope"] = "till"
        data["tills"] = data["tills"][:1]
        fetch.return_value = parse_totals(data, "till")
        dialog = TotalsDialog("https://store.example", "till.token", "session", "till", self.window)
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertEqual(dialog.hourly_table.columnCount(), 3)
        self.assertEqual([dialog.hourly_table.item(8, col).text() for col in range(3)],
                         ["08:00 - 09:00", "1", "£12.50"])
        dialog.close()

    @patch("millstores_epos.reports.fetch_totals")
    def test_hourly_report_shows_open_hours_and_out_of_hours_sales(self, fetch):
        data = totals_data()
        data["opening_hours"] = [None, ["10:30", "16:30"], None, None, None, None, None]
        fetch.return_value = parse_totals(data, "store")
        dialog = TotalsDialog("https://store.example", "till.token", "session", "store", self.window)
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertEqual(dialog.hourly_table.rowCount(), 8)
        self.assertEqual(dialog.hourly_table.item(0, 0).text(), "08:00 - 09:00 *")
        self.assertEqual(dialog.hourly_table.item(1, 0).text(), "10:00 - 11:00")
        self.assertEqual(dialog.hourly_table.item(7, 0).text(), "16:00 - 17:00")
        self.assertIn("outside opening hours", dialog.status.text())
        dialog.close()

        data["scope"] = "till"
        data["tills"] = data["tills"][:1]
        fetch.return_value = parse_totals(data, "till")
        dialog = TotalsDialog("https://store.example", "till.token", "session", "till", self.window)
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertEqual(dialog.hourly_table.rowCount(), 8)
        self.assertEqual(dialog.hourly_table.item(0, 0).text(), "08:00 - 09:00 *")
        self.assertEqual(dialog.table.item(2, 1).text(), "£12.50")
        dialog.close()

        data["scope"] = "store"
        data["opening_hours"][1] = None
        fetch.return_value = parse_totals(data, "store")
        dialog = TotalsDialog("https://store.example", "till.token", "session", "store", self.window)
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertEqual(dialog.hourly_table.rowCount(), 1)
        self.assertEqual(dialog.hourly_table.item(0, 0).text(), "08:00 - 09:00 *")
        dialog.close()
        data["opening_hours"] = [["17:00", "10:00"]] * 7
        with self.assertRaisesRegex(LookupError, "invalid totals"):
            parse_totals(data, "store")

    @patch("millstores_epos.reports.fetch_totals")
    def test_failed_totals_refresh_does_not_leave_stale_report_printable(self, fetch):
        fetch.return_value = parse_totals(totals_data(), "store")
        dialog = TotalsDialog("https://store.example", "till.token", "session", "store", self.window)
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertTrue(dialog.print_button.isEnabled())
        fetch.side_effect = LookupError("Cannot connect to the store.")
        dialog.refresh.click()
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertIn("Cannot connect", dialog.status.text())
        self.assertFalse(dialog.print_button.isEnabled())
        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertEqual(dialog.hourly_table.rowCount(), 0)
        dialog.close()

    @patch("millstores_epos.reports.fetch_totals")
    def test_menu_enquiries_fill_and_follow_window_size(self, fetch):
        def report(base_url, token, session, scope):
            data = totals_data()
            if scope == "till":
                data["scope"] = "till"
                data["tills"] = data["tills"][:1]
            return parse_totals(data, scope)

        fetch.side_effect = report
        self.window.operator = StaffUser(42, "0001", "Alex", "Smith", 3, "session")
        self.window.session_origin = ("https://store.example", "till.token")
        self.window.show_menu()
        self.window.show()
        self.app.processEvents()
        for button, expected in (
            (self.window.menu_stock_button, PluDialog),
            (self.window.menu_invoice_button, InvoiceDialog),
            (self.window.menu_totals_button, TotalsDialog),
            (self.window.menu_grand_totals_button, TotalsDialog),
        ):
            with self.subTest(button=button.text()):
                self.window.resize(1024, 768)
                self.app.processEvents()
                observed = []

                def inspect_page():
                    dialog = self.window.idle_dialog
                    if dialog.worker is not None:
                        dialog.worker.wait(5000)
                        self.app.processEvents()
                    observed.append((
                        isinstance(dialog, expected),
                        self.window.screen.currentWidget() is dialog,
                        dialog.geometry() == self.window.screen.rect(),
                        not self.window.menu_page.isVisible(),
                    ))
                    self.window.resize(940, 720)
                    self.app.processEvents()
                    observed.append(dialog.geometry() == self.window.screen.rect())
                    dialog.reject()

                QTimer.singleShot(0, inspect_page)
                button.click()
                self.assertEqual(observed, [(True, True, True, True), True])
                self.assertIs(self.window.screen.currentWidget(), self.window.menu_page)

    def test_idle_logout_closes_embedded_menu_enquiry(self):
        self.window.show_menu()
        self.window.last_activity = 0
        with patch("millstores_epos.app.time.monotonic", return_value=301):
            QTimer.singleShot(0, self.window.check_idle)
            self.window.menu_stock_button.click()
        self.assertIsNone(self.window.operator)
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)

    def test_till_action_colours_follow_the_manual_in_each_mode(self):
        self.window.show()
        self.window.show_menu()
        self.window.open_till()
        self.app.processEvents()

        def colour(button):
            return button.palette().color(QPalette.ColorRole.Button).name()

        self.assertEqual(colour(self.window.manager_button), "#9acd32")
        self.assertEqual(colour(self.window.plu_button), "#add8e6")
        self.assertEqual(colour(self.window.clear_button), "#ff0000")
        self.window.manager_button.click()
        self.assertEqual(
            self.window.manager_button.palette().color(
                QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText,
            ).name(), "#000000",
        )
        self.assertEqual(colour(self.window.plu_button), "#ffff00")
        self.assertEqual(colour(self.window.cash_button), "#90ee90")
        self.assertEqual(colour(self.window.clear_button), "#ff0000")
        self.window.set_till_mode("payment")
        self.assertEqual(colour(self.window.carrier_bag_button), "#90ee90")
        self.assertEqual(colour(self.window.clear_button), "#ff0000")

    def test_main_screens_fit_both_till_resolutions(self):
        self.window.show()
        basket_widths = []
        menu_button_sizes = []
        till_button_sizes = []
        keypad_sizes = []
        for width, height in ((1024, 768), (1920, 1080)):
            with self.subTest(resolution=(width, height)):
                self.window.resize(width, height)
                self.window.show_menu()
                self.app.processEvents()
                self.assertEqual(self.window.size(), QSize(width, height))
                menu_button_sizes.append(self.window.menu_till_button.size())
                for button in (
                    self.window.menu_till_button, self.window.menu_invoice_button,
                    self.window.menu_totals_button, self.window.menu_grand_totals_button,
                    self.window.menu_stock_button, self.window.menu_logout_button,
                ):
                    rect = QRect(button.mapTo(self.window, QPoint()), button.size())
                    self.assertTrue(self.window.rect().contains(rect), button.text())
                self.window.open_till()
                self.window.manager_button.click()
                self.app.processEvents()
                basket_widths.append(self.window.table.width())
                till_button_sizes.append(self.window.action_buttons[0].size())
                keypad_sizes.append(self.window.keypad.keys["1"].size())
                for button in (*self.window.action_buttons, *self.window.keypad.keys.values()):
                    rect = QRect(button.mapTo(self.window, QPoint()), button.size())
                    self.assertTrue(self.window.rect().contains(rect), button.text())
        self.assertEqual(menu_button_sizes[0], menu_button_sizes[1])
        self.assertEqual(menu_button_sizes[0], QSize(256, 256))
        self.assertEqual(self.window.menu_logout_button.size(), QSize(200, 72))
        self.assertEqual(till_button_sizes[0], till_button_sizes[1])
        self.assertEqual(keypad_sizes[0], keypad_sizes[1])
        self.assertEqual(till_button_sizes[0].height(), 72)
        self.assertGreater(basket_widths[1], basket_widths[0])

    @patch("millstores_epos.app.list_layaways", return_value={"layaways": [], "has_more": False})
    @patch("millstores_epos.reports.fetch_totals")
    def test_enquiry_and_payment_controls_share_framed_layout_and_action_sizes(self, fetch, list_layaways):
        fetch.return_value = parse_totals(totals_data(), "store")
        totals = TotalsDialog("https://store.example", "till.token", "session", "store", self.window)
        layaways = LayawayDialog("https://store.example", "till.token", self.window)
        for dialog in (totals, layaways):
            self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        invoice = InvoiceDialog("https://store.example", "till.token", "session", self.window)
        stock = PluDialog("https://store.example", "till.token", self.window, read_only=True)
        cash = CashDialog(Decimal("12.50"), self.window)
        keyboard = TouchKeyboard(self.window.token, self.window)
        groups = (
            (totals, (totals.refresh, totals.print_button)),
            (invoice, (invoice.previous, invoice.next, invoice.print_button)),
            (stock, (stock.search, stock.previous, stock.next, stock.accept_button, stock.back)),
            (layaways, (layaways.previous, layaways.next, layaways.recall, layaways.cancel_hold)),
            (cash, (cash.buttons.button(QDialogButtonBox.StandardButton.Ok),
                    cash.buttons.button(QDialogButtonBox.StandardButton.Cancel))),
            (keyboard, (keyboard.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok),
                        keyboard.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel))),
        )
        for dialog, buttons in groups:
            dialog.show()
            for size in (QSize(1024, 768), QSize(1920, 1080)):
                dialog.resize(size)
                self.app.processEvents()
                with self.subTest(screen=dialog.windowTitle(), size=size):
                    self.assertEqual(dialog.size(), size)
                    header = dialog.findChild(QWidget, "screenHeader")
                    panel = dialog.findChild(QWidget, "screenPanel")
                    self.assertIsNotNone(header)
                    self.assertIsNotNone(panel)
                    self.assertEqual(header.findChild(QLabel).font().pointSize(), 18)
                    for button in buttons:
                        self.assertEqual(button.height(), 72)
                        self.assertLessEqual(button.width(), 200)
                        for line in button.text().splitlines():
                            self.assertGreaterEqual(button.width() - 12, button.fontMetrics().horizontalAdvance(line))
                        self.assertTrue(dialog.rect().contains(QRect(button.mapTo(dialog, QPoint()), button.size())))
                    for button in dialog.findChildren(QPushButton):
                        if button.isVisible() and button.text():
                            for line in button.text().splitlines():
                                self.assertGreaterEqual(button.width() - 12, button.fontMetrics().horizontalAdvance(line),
                                                        f"{dialog.windowTitle()}: {button.text()}")
            dialog.close()

    @patch("millstores_epos.reports.fetch_totals")
    def test_report_and_enquiry_action_colours(self, fetch):
        fetch.return_value = parse_totals(totals_data(), "store")
        totals = TotalsDialog("https://store.example", "till.token", "session", "store", self.window)
        self.assertTrue(totals.worker.wait(5000))
        self.app.processEvents()
        invoice = InvoiceDialog("https://store.example", "till.token", "session", self.window)
        stock = PluDialog("https://store.example", "till.token", self.window, read_only=True)
        for dialog in (totals, invoice, stock):
            dialog.show()
        self.app.processEvents()

        def colour(button):
            return button.palette().color(QPalette.ColorRole.Button).name()

        self.assertEqual(colour(totals.print_button), "#ffff00")
        self.assertEqual(colour(next(button for button in totals.findChildren(QPushButton)
                                     if button.text() == "EXIT")), "#ff0000")
        self.assertEqual(colour(invoice.previous), "#add8e6")
        self.assertEqual(colour(invoice.next), "#add8e6")
        self.assertEqual(colour(invoice.search), "#90ee90")
        self.assertEqual(colour(invoice.print_button), "#ffff00")
        self.assertEqual(colour(stock.back), "#ffff00")
        stock.mode = "concessions"
        stock.update_buttons()
        self.assertEqual(colour(stock.back), "#ffc0cb")
        for dialog in (totals, invoice, stock):
            dialog.close()

    @patch("millstores_epos.reports.fetch_totals")
    def test_larger_totals_screen_shows_more_hourly_content(self, fetch):
        fetch.return_value = parse_totals(totals_data(), "store")
        self.window.operator = StaffUser(42, "0001", "Alex", "Smith", 3, "session")
        self.window.session_origin = ("https://store.example", "till.token")
        self.window.show_menu()
        self.window.show()
        heights = []
        for size in (QSize(1024, 768), QSize(1920, 1080)):
            self.window.resize(size)
            self.app.processEvents()

            def inspect_page():
                dialog = self.window.idle_dialog
                if dialog.worker is not None:
                    dialog.worker.wait(5000)
                    self.app.processEvents()
                heights.append((dialog.geometry() == self.window.screen.rect(), dialog.hourly_table.height()))
                dialog.reject()

            QTimer.singleShot(0, inspect_page)
            self.window.menu_grand_totals_button.click()
        self.assertTrue(all(fills_window for fills_window, height in heights))
        self.assertGreater(heights[1][1], heights[0][1])

    def test_idle_logout_closes_keyboard_in_embedded_enquiry(self):
        self.window.show_menu()
        self.window.last_activity = 0

        def edit():
            dialog = self.window.idle_dialog
            QTimer.singleShot(0, self.window.check_idle)
            edit_with_keyboard(dialog.query, dialog)
            QTimer.singleShot(0, self.window.check_idle)

        with patch("millstores_epos.app.time.monotonic", return_value=301):
            QTimer.singleShot(0, edit)
            self.window.menu_stock_button.click()
        self.assertIsNone(self.window.operator)
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)

    @patch("millstores_epos.reports.fetch_totals")
    def test_window_close_waits_for_embedded_report_worker(self, fetch):
        release = threading.Event()
        self.addCleanup(release.set)
        fetch.side_effect = lambda *args: (release.wait(5), parse_totals(totals_data(), "store"))[1]
        self.window.operator = StaffUser(42, "0001", "Alex", "Smith", 3, "session")
        self.window.session_origin = ("https://store.example", "till.token")
        self.window.show_menu()
        self.window.show()
        observed = []

        def attempt_close():
            dialog = self.window.idle_dialog
            observed.append(self.window.close())
            observed.append(dialog.status.text())
            release.set()
            dialog.worker.wait(5000)
            self.app.processEvents()
            dialog.reject()

        QTimer.singleShot(0, attempt_close)
        self.window.menu_grand_totals_button.click()
        self.assertFalse(observed[0])
        self.assertIn("Wait for the current operation", observed[1])
        self.assertIs(self.window.screen.currentWidget(), self.window.menu_page)

    @patch("millstores_epos.reports.fetch_totals")
    def test_report_dialogs_fit_till_resolution(self, fetch):
        fetch.return_value = parse_totals(totals_data(), "store")
        totals = TotalsDialog("https://store.example", "till.token", "session", "store", self.window)
        self.assertTrue(totals.worker.wait(5000))
        self.app.processEvents()
        invoice = InvoiceDialog("https://store.example", "till.token", "session", self.window)
        for dialog, controls in (
            (totals, (totals.table, totals.refresh, totals.print_button)),
            (invoice, (invoice.number, invoice.text, invoice.search, invoice.previous, invoice.next, invoice.print_button)),
        ):
            dialog.show()
            self.app.processEvents()
            self.assertLessEqual(dialog.width(), 1024)
            self.assertLessEqual(dialog.height(), 768)
            for control in controls:
                rect = QRect(control.mapTo(dialog, QPoint()), control.size())
                self.assertTrue(dialog.rect().contains(rect), f"{control} outside report dialog: {rect}")
            dialog.close()

    @patch("millstores_epos.reports.print_receipt", return_value=False)
    @patch("millstores_epos.reports.fetch_invoice")
    def test_invoice_search_and_reprint_do_not_open_drawer(self, fetch, printer):
        pending = pending_sale("https://store.example", "till.token", cash_quote(), ["10.00", "5.00"], False)
        fetch.return_value = parse_receipt(completed_sale(pending), pending["payload"])
        dialog = InvoiceDialog("https://store.example", "till.token", "session", self.window)
        dialog.number.setText("5-00000001")
        dialog.search.click()
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertIn("TOTAL", dialog.text.toPlainText())
        dialog.print_button.click()
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertTrue(printer.call_args.kwargs["reprint"])
        self.assertFalse(printer.call_args.kwargs.get("open_drawer", False))
        dialog.close()

    def test_totals_response_rejects_inconsistent_cash_and_hours(self):
        valid = totals_data()
        self.assertEqual(parse_totals(valid, "store").tills[0].sales, Decimal("12.50"))
        for field in ("cash_received", "hourly"):
            invalid = totals_data()
            if field == "cash_received":
                invalid["tills"][0]["cash_received"] = "16.00"
            else:
                invalid["tills"][0]["hourly"][8]["sales"] = "0.00"
            with self.subTest(field=field), self.assertRaisesRegex(LookupError, "invalid totals"):
                parse_totals(invalid, "store")

    @patch("millstores_epos.reports.request_store")
    def test_invoice_response_validates_receipt_and_staff_session(self, request):
        pending = pending_sale("https://store.example", "till.token", cash_quote(), ["10.00", "5.00"], False)
        request.return_value = completed_sale(pending)
        receipt = fetch_invoice("https://store.example", "till.token", "session", "search", "5-00000001")
        self.assertEqual(receipt.receipt_number, "5-00000001")
        self.assertEqual(request.call_args.kwargs["staff_session"], "session")
        request.return_value["receipt_text"] = "Bad\x1b@"
        with self.assertRaisesRegex(LookupError, "invalid invoice"):
            fetch_invoice("https://store.example", "till.token", "session", "search", "5-00000001")

    def test_logout_preserves_pending_recovery(self):
        self.window.pending_cash_sale = {"request_id": "pending"}
        self.window.logout()
        self.assertIsNotNone(self.window.operator)
        self.assertIn("resolve any recovery", self.window.status.text())
        self.assertEqual(self.window.pending_cash_sale["request_id"], "pending")

    def test_idle_logout_and_activity_reset(self):
        self.window.show_menu()
        self.window.last_activity = 0
        with patch("millstores_epos.app.time.monotonic", return_value=299):
            self.window.check_idle()
            self.assertIsNotNone(self.window.operator)
        with patch("millstores_epos.app.time.monotonic", return_value=299):
            QTest.keyClick(self.window.menu_page, Qt.Key.Key_Shift)
        with patch("millstores_epos.app.time.monotonic", return_value=300):
            self.window.check_idle()
            self.assertIsNotNone(self.window.operator)
        with patch("millstores_epos.app.time.monotonic", return_value=599):
            self.window.check_idle()
        self.assertIsNone(self.window.operator)
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)
        self.assertIn("inactivity", self.window.login_status.text())

    def test_idle_logout_waits_for_basket_recovery_and_partial_scan(self):
        self.window.last_activity = 0
        with patch("millstores_epos.app.time.monotonic", return_value=301):
            self.window.items = [{"barcode": "000123", "quantity": 1}]
            self.window.check_idle()
            self.assertIsNotNone(self.window.operator)
            self.window.items.clear()
            self.window.pending_cash_sale = {"request_id": "pending"}
            self.window.check_idle()
            self.assertIsNotNone(self.window.operator)
            self.window.pending_cash_sale = None
            self.window.layaway_state["pending"] = {"request_id": "pending"}
            self.window.check_idle()
            self.assertIsNotNone(self.window.operator)
            self.window.layaway_state["pending"] = None
            self.window.sales_state_error = True
            self.window.check_idle()
            self.assertIsNotNone(self.window.operator)
            self.window.sales_state_error = False
            self.window.barcode.setText("000")
            self.window.check_idle()
            self.assertIsNotNone(self.window.operator)
            self.window.barcode.clear()
            self.window.check_idle()
            self.assertIsNone(self.window.operator)

    def test_connection_can_be_configured_before_login(self):
        self.window.logout()

        def configure():
            dialog = self.app.activeModalWidget()
            fields = dialog.findChildren(QLineEdit)
            fields[0].setText("https://new-store.example")
            fields[1].setText("new.token")
            dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()

        QTimer.singleShot(0, configure)
        self.window.login_setup()
        self.store.save.assert_called_once_with("https://new-store.example", "new.token")
        self.assertEqual(self.window.url.text(), "https://new-store.example")
        self.assertEqual(self.window.token.text(), "new.token")
        self.assertIs(self.window.screen.currentWidget(), self.window.login_page)

    def test_long_operator_name_does_not_expand_till_window(self):
        self.window.login_result = StaffUser(42, "0001", "A" * 100, "B" * 100, 1)
        self.window.finish_login()
        self.window.show()
        self.app.processEvents()
        self.assertEqual(self.window.size(), QSize(1024, 768))
        self.assertEqual(self.window.operator_label.toolTip(), "A" * 100)

    @patch("millstores_epos.plu.search_products")
    @patch("millstores_epos.plu.search_concessions")
    def test_plu_chooses_concession_searches_and_selects_product(self, concessions, products):
        selected = SearchProduct(20, "000123", "Blue product", Decimal("12.50"), 10, "Brand")
        concessions.return_value = SearchPage(1, False, [SearchConcession(10, "Brand")])
        products.return_value = SearchPage(1, False, [selected])
        dialog = PluDialog("https://store.example", "till.token", self.window)
        dialog.show()
        dialog.choose_concession.click()
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        dialog.concession_grid.setCurrentRow(0)
        dialog.accept_button.click()
        self.assertEqual(dialog.concession.name, "Brand")
        dialog.query.setText("blue")
        dialog.search.click()
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        products.assert_called_once_with("https://store.example", "till.token", "blue", 10, 1)
        self.assertEqual(dialog.table.item(0, 0).text(), "000123")
        dialog.table.selectRow(0)
        dialog.accept_button.click()
        self.assertEqual(dialog.chosen, selected)
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        dialog.deleteLater()

    @patch("millstores_epos.plu.search_products")
    def test_plu_failed_search_and_query_edits_cannot_accept_stale_results(self, products):
        row = SearchProduct(20, "000123", "Product", Decimal("12.50"), 10, "Brand")
        products.return_value = SearchPage(1, False, [row])
        dialog = PluDialog("https://store.example", "till.token", self.window)
        dialog.query.setText("p")
        dialog.search.click()
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        dialog.table.selectRow(0)
        self.assertTrue(dialog.accept_button.isEnabled())
        dialog.query.setText("different")
        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertFalse(dialog.accept_button.isEnabled())
        products.side_effect = LookupError("Cannot connect to the store.")
        dialog.search.click()
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertIn("Cannot connect", dialog.status.text())
        self.assertFalse(dialog.accept_button.isEnabled())
        dialog.reject()
        dialog.deleteLater()

    @patch("millstores_epos.app.quote_basket")
    @patch("millstores_epos.app.PluDialog")
    def test_plu_accept_uses_selected_identity_and_normal_quote_recovery(self, dialog, remote):
        remote.side_effect = lambda url, token, items, discount=None: quote(items, discount)
        dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
        dialog.return_value.chosen = SearchProduct(20, "000123", "Product", Decimal("12.50"), 10, "Brand")
        self.window.quantity.setText("3")
        self.window.plu_button.click()
        self.wait_for_quote()
        self.assertEqual(remote.call_args.args[2], [{"barcode": "000123", "quantity": 3, "expected_product_id": 20}])
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 3}])
        self.assertEqual(self.window.quantity.text(), "1")
        self.window.pending_cash_sale = pending_sale(
            "https://store.example", "till.token", cash_quote(), ["15.00"], False,
        )
        self.window.set_busy(False)
        self.assertFalse(self.window.plu_button.isEnabled())
        self.window.open_plu()
        self.assertEqual(dialog.call_count, 1)

    @patch("millstores_epos.app.quote_basket")
    @patch("millstores_epos.app.PluDialog")
    def test_plu_quote_failure_keeps_original_basket_and_quantity(self, dialog, remote):
        self.window.show_quote(cash_quote())
        dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
        dialog.return_value.chosen = SearchProduct(21, "000456", "Product", Decimal("9"), 10, "Brand")
        self.window.quantity.setText("2")
        remote.side_effect = LookupError("Selected product changed. Search again.")
        self.window.open_plu()
        self.wait_for_quote()
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 1}])
        self.assertEqual(self.window.quantity.text(), "2")
        self.assertIn("Search again", self.window.status.text())

    @patch("millstores_epos.app.quote_basket")
    def test_touch_quantity_applies_to_next_scan_and_resets_only_after_success(self, remote):
        remote.side_effect = lambda url, token, items, discount=None: quote(items, discount)
        self.window.show()
        QTest.mouseClick(self.window.quantity_button, Qt.MouseButton.LeftButton)
        QTest.mouseClick(self.window.keypad.keys["3"], Qt.MouseButton.LeftButton)
        QTest.mouseClick(self.window.keypad.keys["ENTER"], Qt.MouseButton.LeftButton)
        self.assertEqual(self.window.quantity.text(), "3")
        self.assertIs(self.window.keypad.target, self.window.barcode)
        for key in ("0", "00", "1", "2", "3"):
            QTest.mouseClick(self.window.keypad.keys[key], Qt.MouseButton.LeftButton)
        self.assertEqual(self.window.barcode.text(), "000123")
        QTest.mouseClick(self.window.keypad.keys["ENTER"], Qt.MouseButton.LeftButton)
        self.wait_for_quote()
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 3}])
        self.assertEqual(self.window.quantity.text(), "1")
        self.assertEqual(self.window.total_items.text(), "Items: 3")
        QTest.mouseClick(
            self.window.table.viewport(), Qt.MouseButton.LeftButton,
            pos=self.window.table.visualItemRect(self.window.table.item(0, 1)).center(),
        )
        self.assertEqual(self.window.table.currentRow(), 0)
        self.assertIs(self.app.focusWidget(), self.window.barcode)
        remote.side_effect = LookupError("Store unavailable.")
        self.window.quantity_button.click()
        self.window.keypad.keys["5"].click()
        self.window.keypad.keys["ENTER"].click()
        self.window.barcode.setText("000456")
        self.window.add_barcode()
        self.wait_for_quote()
        self.assertEqual(self.window.quantity.text(), "5")
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 3}])

    @patch("millstores_epos.app.quote_basket")
    def test_badges_invalid_quantity_and_quantity_limit_do_not_submit_quotes(self, remote):
        self.window.enter_quantity()
        QTest.keyClicks(self.window.quantity, "5024842200850")
        QTest.keyClick(self.window.quantity, Qt.Key.Key_Return)
        self.assertEqual(self.window.quantity.text(), "1")
        remote.assert_not_called()
        self.window.barcode.setText("EM12345")
        self.window.add_barcode()
        remote.assert_not_called()
        self.assertIn("Employee badge not accepted here", self.window.scan_notice.text())
        self.window.barcode.setText("000123")
        self.window.quantity.setText("0")
        self.window.add_barcode()
        remote.assert_not_called()
        self.assertIn("1 to 999", self.window.status.text())
        self.window.quantity.setText("1")
        self.window.show_quote(quote([{"barcode": "000123", "quantity": 999}]))
        self.window.barcode.setText("000123")
        self.window.add_barcode()
        remote.assert_not_called()
        self.assertEqual(self.window.items[0]["quantity"], 999)
        self.assertIn("cannot exceed 999", self.window.status.text())

    @patch("millstores_epos.app.quote_basket")
    def test_rejected_scan_is_consumed_even_if_pricing_finishes_mid_scan(self, remote):
        remote.side_effect = lambda url, token, items, discount=None: quote(items, discount)
        self.window.show()
        self.window.set_busy(True)
        self.window.barcode.setFocus()
        QTest.keyClicks(self.window.barcode, "000")
        self.window.set_busy(False)
        QTest.keyClicks(self.window.barcode, "123")
        QTest.keyClick(self.window.barcode, Qt.Key.Key_Return)
        remote.assert_not_called()
        self.assertEqual(self.window.barcode.text(), "")
        self.assertTrue(self.window.scan_notice.isVisible())
        QTest.keyClicks(self.window.barcode, "000123")
        QTest.keyClick(self.window.barcode, Qt.Key.Key_Return)
        self.wait_for_quote()
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 1}])
        self.assertFalse(self.window.scan_notice.isVisible())
        remote.reset_mock()
        self.window.pending_cash_sale = pending_sale(
            "https://store.example", "till.token", cash_quote(), ["15.00"], False,
        )
        self.window.set_busy(False)
        QTest.keyClicks(self.window.barcode, "000456")
        QTest.keyClick(self.window.barcode, Qt.Key.Key_Return)
        remote.assert_not_called()
        self.assertFalse(self.window.quantity_button.isEnabled())
        self.assertFalse(self.window.keypad.isEnabled())
        self.assertTrue(self.window.recover_sale_button.isEnabled())

    def test_payment_button_grid_changes_and_reject_retains_basket_and_discount(self):
        basket = quote([{"barcode": "000123", "quantity": 2}], "pic")
        self.window.show_quote(basket)
        self.window.cash_button.click()
        self.assertEqual(self.window.program_label.text(), "Till - PAYMENT")
        self.assertEqual(self.window.manager_button.text(), "CARD")
        self.assertFalse(self.window.manager_button.isEnabled())
        self.assertEqual(self.window.carrier_bag_button.text(), "CASH")
        self.assertFalse(self.window.pic_button.isEnabled())
        with patch.object(self.window, "begin_cash_payment") as cash:
            self.window.carrier_bag_button.click()
            cash.assert_called_once_with()
        self.window.clear_button.click()
        self.assertEqual(self.window.program_label.text(), "Till - SALE")
        self.assertEqual(self.window.carrier_bag_button.text(), "BAG +1")
        self.assertTrue(self.window.pic_button.isChecked())
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 2}])
        self.sales_store.save_pending.assert_not_called()

    @patch("millstores_epos.app.QMessageBox.question")
    def test_touch_void_requires_confirmation(self, question):
        self.window.show_quote(cash_quote())
        question.return_value = QMessageBox.StandardButton.Cancel
        self.window.clear_button.click()
        self.assertEqual(len(self.window.items), 1)
        self.assertEqual(question.call_args.args[4], QMessageBox.StandardButton.Cancel)
        question.return_value = QMessageBox.StandardButton.Yes
        self.window.clear_button.click()
        self.assertEqual(self.window.items, [])
        self.assertEqual(self.window.quantity.text(), "1")

    def test_touch_cash_keypad_adds_cash_but_scanner_cannot_enter_payment(self):
        dialog = CashDialog(Decimal("12.50"), self.window)
        dialog.show()
        for key in ("1", "5", "ENTER"):
            QTest.mouseClick(dialog.keypad.keys[key], Qt.MouseButton.LeftButton)
        self.assertEqual(dialog.payments, ["15.00"])
        self.assertIn("Estimated change: £2.50", dialog.summary.text())
        self.assertTrue(dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled())
        self.assertTrue(dialog.isVisible(), "Keypad ENTER must add cash, not record a sale")
        QTest.keyClicks(dialog.amount, "5024842200850")
        QTest.keyClick(dialog.amount, Qt.Key.Key_Return)
        self.assertEqual(dialog.payments, ["15.00"])
        self.assertEqual(dialog.amount.text(), "")
        self.assertIn("Scan not accepted as cash", dialog.error.text())
        dialog.done(0)
        dialog.deleteLater()

    def test_touch_layouts_fit_1024_by_768_with_real_fonts_and_recovery_warning(self):
        if not QFontDatabase.families():
            for name in ("GOTHIC.TTF", "GOTHICB.TTF", "segoeui.ttf"):
                path = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", name)
                if os.path.isfile(path):
                    font_id = QFontDatabase.addApplicationFont(path)
                    if font_id >= 0:
                        self.addCleanup(QFontDatabase.removeApplicationFont, font_id)
        if not QFontDatabase.families():
            self.skipTest("Accurate layout validation requires a real font on the offscreen platform.")
        self.window.show_quote(cash_quote())
        self.window.show()
        self.window.scan_rejected()
        self.window.status.setText(
            "Sale outcome is unknown. Restore the original store connection and recover the original request. " * 8,
        )
        self.app.processEvents()
        self.assertEqual(self.window.size(), QSize(1024, 768))
        self.assertLessEqual(self.window.minimumSizeHint().width(), 1024)
        self.assertLessEqual(self.window.minimumSizeHint().height(), 768)
        for widget in (
            *self.window.action_buttons, *self.window.keypad.keys.values(),
            self.window.barcode, self.window.quantity, self.window.total,
        ):
            rect = QRect(widget.mapTo(self.window, QPoint()), widget.size())
            self.assertTrue(self.window.rect().contains(rect), f"{widget} outside till screen: {rect}")
        for button in (*self.window.action_buttons, *self.window.keypad.keys.values()):
            self.assertGreaterEqual(button.height(), 48)
            self.assertGreaterEqual(button.width(), 72)
        cash = CashDialog(Decimal("12.50"), self.window)
        keyboard = TouchKeyboard(self.window.token, self.window)
        plu = PluDialog("https://store.example", "till.token", self.window)
        self.assertEqual(keyboard.value.echoMode(), QLineEdit.EchoMode.Password)
        with patch("millstores_epos.app.list_layaways", return_value={"layaways": [], "has_more": False}):
            layaways = LayawayDialog("https://store.example", "till.token", self.window)
            self.assertTrue(layaways.worker.wait(5000))
            self.app.processEvents()
        self.assertIsNone(layaways.worker)
        for dialog in (cash, keyboard, layaways, plu):
            dialog.show()
            self.app.processEvents()
            self.assertLessEqual(dialog.width(), 1024)
            self.assertLessEqual(dialog.height(), 720)
            for button in dialog.findChildren(QPushButton):
                self.assertGreaterEqual(button.width(), 72)
                self.assertGreaterEqual(button.height(), 48)
            dialog.done(0)
            dialog.deleteLater()

    @patch("millstores_epos.app.print_receipt", return_value=False)
    @patch("millstores_epos.app.perform_action")
    def test_hold_unknown_outcome_retains_basket_and_recovery_prints_without_drawer(self, remote, printer):
        self.window.show_quote(cash_quote())
        remote.side_effect = LookupError("Network unavailable.")
        self.window.hold_transaction()
        self.wait_for_sale_and_print()
        pending = self.window.layaway_state["pending"]
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 1}])
        self.assertFalse(self.window.cash_button.isEnabled())
        self.assertFalse(self.window.hold_button.isEnabled())
        self.assertTrue(self.window.recover_layaway_button.isEnabled())
        printer.assert_not_called()
        remote.side_effect = None
        remote.return_value = parse_layaway(layaway_data())
        self.window.recover_layaway()
        self.wait_for_sale_and_print()
        self.assertEqual(remote.call_args.args[2], pending)
        self.assertIsNone(self.window.layaway_state["pending"])
        self.assertEqual(self.window.items, [])
        self.assertFalse(printer.call_args.kwargs["open_drawer"])
        self.sales_store.complete.assert_not_called()
        self.window.print_layaway(reprint=True)
        self.wait_for_sale_and_print()
        self.assertTrue(printer.call_args.kwargs["reprint"])
        self.assertFalse(printer.call_args.kwargs["open_drawer"])

    @patch("millstores_epos.app.perform_action")
    def test_hold_is_not_sent_if_local_recovery_cannot_be_saved(self, remote):
        self.window.show_quote(cash_quote())
        self.sales_store.save_layaways.side_effect = SaleStoreError("Disk unavailable.")
        self.window.hold_transaction()
        remote.assert_not_called()
        self.assertIsNone(self.window.layaway_state["pending"])
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 1}])
        self.assertIn("not sent", self.window.status.text())
        self.assertFalse(self.window.cash_button.isEnabled())
        self.assertTrue(self.window.recover_layaway_button.isEnabled())

    @patch("millstores_epos.app.perform_action")
    def test_only_rejected_layaway_action_can_be_discarded_without_losing_basket(self, remote):
        self.window.show_quote(cash_quote())

        def reject(url, token, pending):
            raise LayawayRejected("not_found", pending["payload"]["request_id"], "Goods no longer available.")

        remote.side_effect = reject
        self.window.hold_transaction()
        self.wait_for_sale_and_print()
        self.assertTrue(self.window.discard_layaway_button.isEnabled())
        self.window.discard_layaway_action()
        self.assertIsNone(self.window.layaway_state["pending"])
        self.assertEqual(len(self.window.items), 1)
        self.assertTrue(self.window.cash_button.isEnabled())

    def test_unsaved_recalled_edits_block_payment_and_closing_until_recovery_is_saved(self):
        held = layaway_data(status="active", claim_id="c6832a11-b9ab-4797-88cf-e5b4f967abcb")
        self.window.layaway_state["active"] = {
            "store_url": "https://store.example", "till_key": "till",
            "layaway": held, "quote": held["snapshot"]["quote"],
        }
        self.window.show_quote(cash_quote())
        self.sales_store.save_layaways.side_effect = SaleStoreError("Disk unavailable.")
        self.window.show_quote(quote([{"barcode": "000123", "quantity": 2}]))
        self.assertFalse(self.window.cash_button.isEnabled())
        event = QCloseEvent()
        self.window.closeEvent(event)
        self.assertFalse(event.isAccepted())
        self.sales_store.save_layaways.side_effect = None
        self.window.recover_layaway()
        self.assertFalse(self.window.layaway_state_error)
        saved = self.sales_store.save_layaways.call_args.args[0]
        self.assertEqual(saved["active"]["quote"]["items"][0]["quantity"], 2)

    @patch("millstores_epos.app.print_receipt", return_value=False)
    @patch("millstores_epos.app.perform_action")
    def test_confirmed_hold_is_not_cleared_or_printed_until_local_ack_is_durable(self, remote, printer):
        self.window.show_quote(cash_quote())
        remote.return_value = parse_layaway(layaway_data())
        self.sales_store.save_layaways.side_effect = [None, None, SaleStoreError("Disk unavailable.")]
        self.window.hold_transaction()
        self.wait_for_sale_and_print()
        pending = self.window.layaway_state["pending"]
        self.assertEqual(len(self.window.items), 1)
        printer.assert_not_called()
        self.sales_store.save_layaways.side_effect = None
        self.window.recover_layaway()
        self.wait_for_sale_and_print()
        self.assertEqual(remote.call_args.args[2], pending)
        self.assertEqual(self.window.items, [])
        self.assertFalse(printer.call_args.kwargs["open_drawer"])

    @patch("millstores_epos.app.QMessageBox.information")
    @patch("millstores_epos.app.perform_action")
    def test_recall_checks_prices_restores_and_persists_edits_for_restart(self, remote, information):
        current = BasketQuote(
            [BasketLine("000123", 1, "Product", Decimal("10.00"), Decimal("10.00"), "Brand", False)],
            Decimal("10.00"), Decimal("10.00"), [],
        )
        remote.side_effect = lambda url, token, pending: parse_layaway(layaway_data(
            status="active", claim_id=pending["payload"]["request_id"], recalled_quote=current,
        ))
        self.window.begin_layaway("recall", layaway_id=1)
        self.wait_for_sale_and_print()
        self.assertEqual(self.window.last_quote.total, Decimal("10.00"))
        self.assertIsNotNone(self.window.layaway_state["active"])
        self.assertIn("£12.50 -> £10.00", information.call_args.args[2])
        edited = quote([{"barcode": "000123", "quantity": 2}])
        self.window.show_quote(edited)
        state = self.sales_store.save_layaways.call_args.args[0]
        self.assertEqual(state["active"]["quote"]["items"][0]["quantity"], 2)
        self.sales_store.load_layaways.return_value = state
        restarted = MainWindow()
        try:
            self.assertEqual(restarted.items, [{"barcode": "000123", "quantity": 2}])
            self.assertEqual(restarted.last_quote.total, Decimal("25.00"))
            self.assertEqual(active_reference(restarted.layaway_state["active"])["id"], 1)
        finally:
            restarted.close()
            restarted.deleteLater()

    @patch("millstores_epos.app.perform_action")
    def test_recall_cannot_replace_occupied_basket_and_cash_recovery_blocks_holding(self, remote):
        self.window.show_quote(cash_quote())
        self.window.begin_layaway("recall", layaway_id=1)
        remote.assert_not_called()
        self.assertIn("current basket", self.window.status.text())
        self.window.pending_cash_sale = pending_sale(
            "https://store.example", "till.token", cash_quote(), ["15.00"], False,
        )
        self.window.hold_transaction()
        remote.assert_not_called()
        self.assertEqual(len(self.window.items), 1)

    @patch("millstores_epos.app.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes)
    @patch("millstores_epos.app.perform_action")
    def test_clear_recalled_transaction_cancels_on_server_before_clearing(self, remote, question):
        held = layaway_data(status="active", claim_id="c6832a11-b9ab-4797-88cf-e5b4f967abcb")
        self.window.layaway_state["active"] = {
            "store_url": "https://store.example", "till_key": "till",
            "layaway": held, "quote": held["snapshot"]["quote"],
        }
        self.window.show_quote(cash_quote())
        remote.return_value = parse_layaway({**held, "status": "cancelled"})
        self.window.clear_basket()
        self.assertEqual(len(self.window.items), 1)
        self.wait_for_sale_and_print()
        self.assertEqual(remote.call_args.args[2]["payload"]["action"], "cancel")
        self.assertIsNone(self.window.layaway_state["active"])
        self.assertEqual(self.window.items, [])
        self.sales_store.complete.assert_not_called()

    @patch("millstores_epos.app.print_receipt", return_value=False)
    @patch("millstores_epos.app.record_sale")
    @patch("millstores_epos.app.CashDialog")
    @patch("millstores_epos.app.quote_basket")
    def test_recalled_cash_sale_links_claim_and_clears_active_state_after_recording(
        self, remote_quote, dialog, remote_sale, printer,
    ):
        held = layaway_data(status="active", claim_id="c6832a11-b9ab-4797-88cf-e5b4f967abcb")
        active = {
            "store_url": "https://store.example", "till_key": "till",
            "layaway": held, "quote": held["snapshot"]["quote"],
        }
        self.window.layaway_state["active"] = active
        self.window.show_quote(cash_quote())
        remote_quote.return_value = cash_quote()
        dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
        dialog.return_value.payments = ["15.00"]

        def completed(url, token, pending):
            self.assertEqual(pending["payload"]["layaway"], active_reference(active))
            result = completed_sale(pending)
            result["store"]["layaway_number"] = held["number"]
            return parse_receipt(result, pending["payload"])

        remote_sale.side_effect = completed
        self.window.begin_cash_payment()
        self.wait_for_sale_and_print()
        self.assertIsNone(self.window.layaway_state["active"])
        self.assertEqual(self.window.items, [])
        self.sales_store.complete.assert_called_once()
        self.assertTrue(printer.call_args.kwargs["open_drawer"])

    @patch("millstores_epos.app.print_receipt", return_value=False)
    @patch("millstores_epos.app.record_sale")
    @patch("millstores_epos.app.CashDialog")
    @patch("millstores_epos.app.quote_basket")
    def test_cash_sale_requotes_persists_records_then_prints_and_reprints_without_drawer(
        self, remote_quote, cash_dialog, remote_sale, printer,
    ):
        basket = cash_quote()
        self.window.show_quote(basket)
        remote_quote.return_value = basket
        cash_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
        cash_dialog.return_value.payments = ["10.00", "5.00"]
        remote_sale.side_effect = self.return_receipt
        self.window.begin_cash_payment()
        self.wait_for_sale_and_print()
        remote_quote.assert_called_once()
        self.sales_store.complete.assert_called_once()
        self.assertIsNone(self.window.pending_cash_sale)
        self.assertEqual(self.window.items, [])
        self.assertEqual(self.window.last_receipt.change, Decimal("2.50"))
        self.assertIn("recorded", self.window.status.text())
        self.assertIn("Change: £2.50", self.window.status.text())
        self.assertTrue(printer.call_args.kwargs["open_drawer"])
        self.window.reprint_receipt()
        self.wait_for_sale_and_print()
        self.assertFalse(printer.call_args.kwargs["open_drawer"])
        self.assertTrue(printer.call_args.kwargs["reprint"])
        remote_sale.assert_called_once()

    @patch("millstores_epos.app.print_receipt", return_value=False)
    def test_saved_logo_is_passed_to_printer_shown_in_preview_and_errors_are_visible(self, printer):
        pending = pending_sale("https://store.example", "till.token", cash_quote(), ["15.00"], False)
        result = completed_sale(pending)
        logo = {"width": 8, "height": 1, "bitmap_base64": base64.b64encode(b"\x80").decode()}
        result["store"]["receipt_logo"] = logo
        self.window.last_receipt = parse_receipt(result, pending["payload"])
        self.window.reprint_receipt()
        self.wait_for_sale_and_print()
        self.assertEqual(printer.call_args.kwargs["logo"], logo)
        self.window.view_last_receipt()
        dialog = self.window.findChild(QDialog)
        self.assertTrue(any(not label.pixmap().isNull() for label in dialog.findChildren(QLabel)))
        dialog.close()
        result["store"]["receipt_logo"] = None
        result["store"]["receipt_logo_error"] = "Store logo could not be prepared. Contact admin."
        self.window.receipt_sent(False)
        self.assertIn("Contact admin", self.window.status.text())

    def test_receipt_preview_remains_white_paper_with_black_text_under_dark_theme(self):
        original = self.app.palette()
        self.addCleanup(self.app.setPalette, original)
        dark = QPalette(original)
        dark.setColor(QPalette.ColorRole.Window, QColor("#202020"))
        dark.setColor(QPalette.ColorRole.Base, QColor("#2b2b2b"))
        dark.setColor(QPalette.ColorRole.Text, QColor("white"))
        dark.setColor(QPalette.ColorRole.WindowText, QColor("white"))
        self.app.setPalette(dark)
        pending = pending_sale("https://store.example", "till.token", cash_quote(), ["15.00"], False)
        result = completed_sale(pending)
        result["store"]["receipt_logo"] = {"width": 8, "height": 1, "bitmap_base64": "gA=="}
        self.window.last_receipt = parse_receipt(result, pending["payload"])
        self.window.view_last_receipt()
        self.app.processEvents()
        dialog = self.window.findChild(QDialog)
        paper = dialog.findChild(QWidget, "receiptPaper")
        self.assertEqual(paper.grab().toImage().pixelColor(2, 2).name(), "#ffffff")
        text = paper.findChild(QLabel, "receiptText")
        rendered = text.grab().toImage()
        self.assertEqual(rendered.pixelColor(rendered.width() - 5, rendered.height() - 5).name(), "#ffffff")
        self.assertEqual(text.palette().color(QPalette.ColorRole.WindowText).name(), "#000000")
        self.assertEqual(text.text(), result["receipt_text"])
        dialog.close()

    def test_till_messages_remain_readable_under_dark_palette(self):
        original = self.app.palette()
        self.addCleanup(self.app.setPalette, original)
        dark = QPalette(original)
        dark.setColor(QPalette.ColorRole.Window, QColor("#202020"))
        dark.setColor(QPalette.ColorRole.Base, QColor("#202020"))
        self.app.setPalette(dark)
        self.window.show()
        self.app.processEvents()

        for label in (self.window.promotions, self.window.status):
            image = label.grab().toImage()
            self.assertEqual(image.pixelColor(image.width() - 5, image.height() - 5).name(), "#ffffff")
            self.assertEqual(label.palette().color(QPalette.ColorRole.WindowText).name(), "#000000")

    @patch("millstores_epos.reports.fetch_totals")
    def test_totals_table_header_background_remains_light_under_dark_palette(self, fetch):
        original = self.app.palette()
        self.addCleanup(self.app.setPalette, original)
        dark = QPalette(original)
        dark.setColor(QPalette.ColorRole.Window, QColor("#202020"))
        dark.setColor(QPalette.ColorRole.Base, QColor("#202020"))
        dark.setColor(QPalette.ColorRole.Button, QColor("#202020"))
        self.app.setPalette(dark)
        for scope in ("till", "store"):
            data = totals_data()
            data["scope"] = scope
            if scope == "till":
                data["tills"] = data["tills"][:1]
            fetch.return_value = parse_totals(data, scope)
            dialog = TotalsDialog("https://store.example", "till.token", "session", scope, self.window)
            self.assertTrue(dialog.worker.wait(5000))
            self.app.processEvents()
            dialog.resize(1024, 768)
            dialog.show()
            self.app.processEvents()
            for table in (dialog.table, dialog.hourly_table):
                image = table.horizontalHeader().viewport().grab().toImage()
                self.assertEqual(image.pixelColor(image.width() - 5, image.height() // 2).name(), "#eeeeee")
            dialog.close()
            dialog.deleteLater()

    def test_cash_and_invoice_controls_remain_readable_under_dark_palette(self):
        original = self.app.palette()
        self.addCleanup(self.app.setPalette, original)
        dark = QPalette(original)
        dark.setColor(QPalette.ColorRole.Window, QColor("black"))
        dark.setColor(QPalette.ColorRole.Base, QColor("black"))
        dark.setColor(QPalette.ColorRole.Text, QColor("white"))
        dark.setColor(QPalette.ColorRole.WindowText, QColor("white"))
        self.app.setPalette(dark)
        cash = CashDialog(Decimal("10.00"), self.window)
        invoice = InvoiceDialog("https://store.example", "till.token", "session", self.window)
        cash.show()
        invoice.show()
        self.app.processEvents()
        for control in (cash.entries, invoice.text):
            self.assertEqual(control.palette().color(QPalette.ColorRole.Base).name(), "#ffffff")
            self.assertEqual(control.palette().color(QPalette.ColorRole.Text).name(), "#000000")
        self.assertEqual(self.window.program_label.palette().color(QPalette.ColorRole.WindowText).name(), "#000000")
        self.assertEqual(self.window.pages.tabBar().palette().color(QPalette.ColorRole.ButtonText).name(), "#000000")
        self.assertEqual(self.window.table.horizontalHeader().palette().color(QPalette.ColorRole.ButtonText).name(), "#000000")
        cash.close()
        invoice.close()

    def test_receipt_paper_and_logo_keep_80mm_proportions_when_window_is_resized(self):
        pending = pending_sale("https://store.example", "till.token", cash_quote(), ["15.00"], False)
        result = completed_sale(pending)
        result["store"]["receipt_logo"] = {
            "width": 576, "height": 96,
            "bitmap_base64": base64.b64encode(b"\xff" * (576 // 8 * 96)).decode(),
        }
        result["receipt_text"] = "-" * 48 + "\n" + "Receipt line\n" * 120
        self.window.last_receipt = parse_receipt(result, pending["payload"])
        self.window.view_last_receipt()
        self.app.processEvents()
        dialog = self.window.findChild(QDialog)
        paper = dialog.findChild(QWidget, "receiptPaper")
        paper_width = round(80 * dialog.logicalDpiX() / 25.4)
        self.assertEqual(paper.width(), paper_width)
        logo = next(label for label in paper.findChildren(QLabel) if not label.pixmap().isNull())
        logo_width = logo.pixmap().width()
        self.assertEqual(logo_width, round(paper_width * 72 / 80))
        self.assertAlmostEqual(logo.pixmap().width() / logo.pixmap().height(), 576 / 96, delta=0.1)
        text = paper.findChild(QLabel, "receiptText")
        self.assertLessEqual(QFontMetricsF(text.font(), text).horizontalAdvance("-" * 48), text.width())
        self.assertAlmostEqual(text.geometry().center().x(), (paper.width() - 1) / 2, delta=1)
        scroll = dialog.findChild(QScrollArea)
        self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
        before_logo = logo.mapToGlobal(QPoint()).y()
        before_text = text.mapToGlobal(QPoint()).y()
        QTest.wheelEvent(dialog.windowHandle(), text.mapTo(dialog, QPoint(20, 20)), QPoint(0, -120))
        self.app.processEvents()
        self.assertGreater(scroll.verticalScrollBar().value(), 0)
        self.assertLess(logo.mapToGlobal(QPoint()).y(), before_logo)
        self.assertEqual(
            logo.mapToGlobal(QPoint()).y() - before_logo, text.mapToGlobal(QPoint()).y() - before_text,
        )
        dialog.resize(850, 900)
        self.app.processEvents()
        self.assertEqual(paper.width(), paper_width)
        self.assertEqual(logo.pixmap().width(), logo_width)
        self.assertAlmostEqual(text.geometry().center().x(), (paper.width() - 1) / 2, delta=1)
        self.assertEqual(text.text(), result["receipt_text"])
        dialog.close()

    @patch("millstores_epos.app.print_receipt", return_value=False)
    @patch("millstores_epos.app.record_sale")
    @patch("millstores_epos.app.CashDialog")
    def test_unknown_sale_failure_blocks_new_basket_and_recovery_reuses_original_id(
        self, cash_dialog, remote, printer,
    ):
        self.window.show_quote(cash_quote())
        self.window.checkout_quote = self.window.last_quote
        cash_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
        cash_dialog.return_value.payments = ["15.00"]
        remote.side_effect = LookupError("Cannot connect.")
        self.window.show_cash_dialog()
        self.wait_for_sale_and_print()
        pending = self.window.pending_cash_sale
        original_id = pending["payload"]["request_id"]
        self.assertFalse(self.window.cash_button.isEnabled())
        self.assertFalse(self.window.clear_button.isEnabled())
        self.assertFalse(self.window.discard_sale_button.isEnabled())
        self.assertIn("do not take cash again", self.window.status.text())
        printer.assert_not_called()
        self.window.clear_basket()
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 1}])
        self.sales_store.load_pending.return_value = pending
        self.window.load_sales_state()
        self.window.set_busy(False)
        self.assertIn("needs recovery", self.window.status.text())
        remote.side_effect = self.return_receipt
        self.window.recover_cash_sale()
        self.wait_for_sale_and_print()
        self.assertEqual(remote.call_args.args[2]["payload"]["request_id"], original_id)
        self.assertIsNone(self.window.pending_cash_sale)

    @patch("millstores_epos.app.print_receipt", side_effect=ReceiptPrintError("Printer offline."))
    @patch("millstores_epos.app.record_sale")
    @patch("millstores_epos.app.CashDialog")
    def test_printer_failure_does_not_undo_or_repeat_recorded_sale(self, cash_dialog, remote, printer):
        self.window.show_quote(cash_quote())
        self.window.checkout_quote = self.window.last_quote
        cash_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
        cash_dialog.return_value.payments = ["15.00"]
        remote.side_effect = self.return_receipt
        self.window.show_cash_dialog()
        self.wait_for_sale_and_print()
        self.assertIsNone(self.window.pending_cash_sale)
        self.assertIsNotNone(self.window.last_receipt)
        self.assertIn("Sale is recorded", self.window.status.text())
        self.assertIn("Printer offline", self.window.status.text())
        self.assertTrue(self.window.reprint_button.isEnabled())
        printer.side_effect = None
        printer.return_value = False
        self.window.reprint_receipt()
        self.wait_for_sale_and_print()
        remote.assert_called_once()
        self.assertFalse(printer.call_args.kwargs["open_drawer"])

    @patch("millstores_epos.app.QMessageBox.question")
    @patch("millstores_epos.app.record_sale")
    @patch("millstores_epos.app.CashDialog")
    def test_rejected_cash_sale_can_only_be_discarded_after_returning_cash(self, cash_dialog, remote, question):
        self.window.show_quote(cash_quote())
        self.window.checkout_quote = self.window.last_quote
        cash_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
        cash_dialog.return_value.payments = ["15.00"]

        def reject(url, token, pending):
            raise SaleRejected("price_changed", pending["payload"]["request_id"])

        remote.side_effect = reject
        self.window.show_cash_dialog()
        self.wait_for_sale_and_print()
        request_id = self.window.pending_cash_sale["payload"]["request_id"]
        self.assertTrue(self.window.discard_sale_button.isEnabled())
        question.return_value = QMessageBox.StandardButton.Cancel
        self.window.discard_rejected_sale()
        self.assertIsNotNone(self.window.pending_cash_sale)
        question.return_value = QMessageBox.StandardButton.Yes
        self.window.discard_rejected_sale()
        self.sales_store.clear_pending.assert_called_once_with(request_id)
        self.assertIsNone(self.window.pending_cash_sale)
        self.assertEqual(self.window.items, [])

    @patch("millstores_epos.app.record_sale")
    @patch("millstores_epos.app.CashDialog")
    def test_cash_sale_is_not_sent_when_recovery_cannot_be_saved(self, cash_dialog, remote):
        self.window.show_quote(cash_quote())
        self.window.checkout_quote = self.window.last_quote
        cash_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
        cash_dialog.return_value.payments = ["15.00"]
        self.sales_store.save_pending.side_effect = SaleStoreError("Disk unavailable.")
        self.window.show_cash_dialog()
        remote.assert_not_called()
        self.assertIsNotNone(self.window.pending_cash_sale)
        self.assertFalse(self.window.cash_button.isEnabled())
        self.assertIn("Sale request not sent", self.window.status.text())

    @patch("millstores_epos.app.CashDialog")
    @patch("millstores_epos.app.QMessageBox.question", return_value=QMessageBox.StandardButton.Cancel)
    def test_age_check_cancellation_prevents_cash_collection(self, question, cash_dialog):
        self.window.show_quote(quote([{"barcode": "000123", "quantity": 1}]))
        self.window.checkout_quote = self.window.last_quote
        self.window.show_cash_dialog()
        cash_dialog.assert_not_called()
        self.assertIn("age check not confirmed", self.window.status.text())

    def test_cash_dialog_allows_multiple_entries_but_not_underpayment(self):
        dialog = CashDialog(Decimal("12.50"), self.window)
        dialog.amount.setText("10.00")
        dialog.add_cash()
        complete = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.assertFalse(complete.isEnabled())
        dialog.amount.setText("5")
        dialog.add_cash()
        self.assertTrue(complete.isEnabled())
        self.assertEqual(dialog.payments, ["10.00", "5.00"])
        self.assertIn("Estimated change: £2.50", dialog.summary.text())
        dialog.amount.setText("1.00")
        self.assertFalse(complete.isEnabled())
        dialog.accept()
        self.assertIn("Add the entered cash amount", dialog.error.text())
        dialog.amount.clear()
        dialog.entries.setCurrentRow(1)
        dialog.remove_cash()
        self.assertFalse(complete.isEnabled())
        dialog.amount.setText("NaN")
        dialog.add_cash()
        self.assertIn("positive cash amount", dialog.error.text())
        self.assertEqual(dialog.payments, ["10.00"])
        dialog.amount.setText("15")
        dialog.show()
        dialog.amount.setFocus()
        QTest.keyClick(dialog.amount, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertEqual(dialog.payments, ["10.00", "15.00"])
        self.assertTrue(dialog.isVisible(), "Enter must add cash, not record the sale")
        dialog.done(0)
        dialog.deleteLater()

    @patch("millstores_epos.app.quote_basket")
    def test_add_repeat_remove_refresh_and_clear(self, remote):
        remote.side_effect = lambda url, token, items, discount=None: quote(items, discount)
        self.window.barcode.setText("000123")
        self.window.add_barcode()
        self.wait_for_quote()
        self.assertEqual(self.window.total.text(), "Total: £12.50")
        self.assertEqual(self.window.table.item(0, 6).text(), "Yes")
        self.window.barcode.setText("000123")
        self.window.add_barcode()
        self.wait_for_quote()
        self.assertEqual(self.window.table.item(0, 3).text(), "2")
        self.assertEqual(self.window.total.text(), "Total: £25.00")
        self.window.barcode.setText("000456")
        self.window.add_barcode()
        self.wait_for_quote()
        self.assertEqual(self.window.table.rowCount(), 2)
        self.window.table.selectRow(0)
        self.window.remove_selected()
        self.wait_for_quote()
        self.assertEqual(self.window.table.item(0, 3).text(), "1")
        self.assertEqual(self.window.total.text(), "Total: £25.00")
        self.window.table.selectRow(0)
        self.window.remove_selected()
        self.wait_for_quote()
        self.assertEqual(self.window.table.item(0, 0).text(), "000456")
        self.window.url.setText("https://another-store.example")
        self.assertIn("Refresh basket prices", self.window.status.text())
        self.window.refresh_prices()
        self.wait_for_quote()
        self.assertEqual(remote.call_args.args[2], [{"barcode": "000456", "quantity": 1}])
        self.window.clear_basket()
        self.assertEqual(self.window.total.text(), "Total: £0.00")
        self.assertEqual(self.window.table.rowCount(), 0)

    @patch("millstores_epos.app.quote_basket")
    def test_failed_add_keeps_previous_basket_and_marks_it_stale(self, remote):
        remote.side_effect = lambda url, token, items, discount=None: quote(items, discount)
        self.window.barcode.setText("000123")
        self.window.add_barcode()
        self.wait_for_quote()
        remote.side_effect = LookupError("Barcode not found.")
        self.window.barcode.setText("missing")
        self.window.add_barcode()
        self.wait_for_quote()
        self.assertIn("Barcode not found.", self.window.status.text())
        self.assertIn("out of date", self.window.status.text())
        self.assertEqual(self.window.items, [{"barcode": "000123", "quantity": 1}])
        self.assertEqual(self.window.total.text(), "Total: £12.50")
        self.assertTrue(self.window.button.isEnabled())
        self.assertEqual(self.window.barcode.text(), "missing")

    def test_promotion_display_and_clear(self):
        basket = quote([{"barcode": "000123", "quantity": 1}])
        self.window.show_quote(BasketQuote(
            basket.items, Decimal("10.00"), basket.subtotal,
            [AppliedPromotion("Special", Decimal("2.50"))],
        ))
        self.assertEqual(self.window.subtotal.text(), "Subtotal: £12.50")
        self.assertEqual(self.window.promotions.text(), "Promotions: Special: -£2.50")
        self.assertEqual(self.window.total.text(), "Total: £10.00")
        self.window.clear_basket()
        self.assertEqual(self.window.promotions.text(), "Promotions: none")

    @patch("millstores_epos.app.quote_basket")
    def test_discount_toggle_switch_persistence_failure_and_clear(self, remote):
        remote.side_effect = lambda url, token, items, discount=None: quote(items, discount)
        self.window.pic_button.click()
        self.wait_for_quote()
        self.assertTrue(self.window.pic_button.isChecked())
        self.window.barcode.setText("000123")
        self.window.add_barcode()
        self.wait_for_quote()
        self.assertEqual(remote.call_args.kwargs["discount"], "pic")
        self.assertEqual(self.window.total.text(), "Total: £11.25")
        self.assertIn("10% x 1", self.window.table.item(0, 7).text())
        self.window.coach_party_button.click()
        self.wait_for_quote()
        self.assertFalse(self.window.pic_button.isChecked())
        self.assertTrue(self.window.coach_party_button.isChecked())
        remote.side_effect = LookupError("Cannot connect.")
        self.window.pic_button.click()
        self.wait_for_quote()
        self.assertEqual(self.window.discount, "coach_party")
        self.assertFalse(self.window.pic_button.isChecked())
        self.assertTrue(self.window.coach_party_button.isChecked())
        remote.side_effect = lambda url, token, items, discount=None: quote(items, discount)
        self.window.coach_party_button.click()
        self.wait_for_quote()
        self.assertIsNone(self.window.discount)
        self.assertEqual(self.window.total.text(), "Total: £12.50")
        self.window.clear_basket()
        self.assertFalse(self.window.coach_party_button.isChecked())
        self.assertEqual(self.window.till_discount_label.text(), "Till discount: none")

    @patch("millstores_epos.app.quote_basket")
    def test_carrier_bag_button_adds_barcode_without_using_input(self, remote):
        remote.side_effect = lambda url, token, items, discount=None: quote(items, discount)
        self.window.barcode.setText("unfinished scan")
        self.window.carrier_bag_button.click()
        self.wait_for_quote()
        self.assertEqual(self.window.items, [{"barcode": CARRIER_BAG_BARCODE, "quantity": 1}])
        self.window.carrier_bag_button.click()
        self.wait_for_quote()
        self.assertEqual(self.window.items[0]["quantity"], 2)

    @patch("millstores_epos.app.QMessageBox.question")
    @patch("millstores_epos.app.quote_basket")
    def test_checkout_requotes_current_basket_and_discount(self, remote, question):
        basket = quote([{"barcode": "000123", "quantity": 2}], "pic")
        self.window.show_quote(basket)
        remote.return_value = basket
        self.window.checkout_button.click()
        self.assertIsNone(self.window.checkout_quote)
        self.assertFalse(self.window.checkout_button.isEnabled())
        self.wait_for_quote()
        remote.assert_called_once_with(
            "https://store.example", "till.token",
            [{"barcode": "000123", "quantity": 2}], discount="pic",
        )
        question.assert_not_called()
        self.assertEqual(self.window.checkout_quote, basket)
        self.assertIn("Checkout reviewed at £22.50", self.window.status.text())
        self.assertIn("No sale was recorded", self.window.status.text())

    @patch("millstores_epos.app.QMessageBox.question")
    @patch("millstores_epos.app.quote_basket")
    def test_changed_checkout_totals_require_confirmation(self, remote, question):
        original = quote([{"barcode": "000123", "quantity": 1}])
        for price, answer in (
            (Decimal("14.00"), QMessageBox.StandardButton.Yes),
            (Decimal("11.00"), QMessageBox.StandardButton.Yes),
            (Decimal("14.00"), QMessageBox.StandardButton.Cancel),
        ):
            with self.subTest(price=price, answer=answer):
                self.window.show_quote(original)
                line = original.items[0]
                updated = BasketQuote(
                    [BasketLine(
                        line.barcode, 1, line.description, price, price,
                        line.concession_name, line.age_restricted,
                    )],
                    price, price, [],
                )
                remote.return_value = updated
                question.return_value = answer
                self.window.review_checkout()
                self.wait_for_quote()
                message = question.call_args.args[2]
                self.assertIn("Previous total: £12.50", message)
                self.assertIn(f"Updated total: £{price:.2f}", message)
                self.assertEqual(question.call_args.args[4], QMessageBox.StandardButton.Cancel)
                self.assertEqual(self.window.total.text(), f"Total: £{price:.2f}")
                if answer == QMessageBox.StandardButton.Yes:
                    self.assertEqual(self.window.checkout_quote, updated)
                else:
                    self.assertIsNone(self.window.checkout_quote)
                    self.assertIn("not confirmed", self.window.status.text())
        remote.return_value = self.window.last_quote
        question.reset_mock()
        question.return_value = QMessageBox.StandardButton.Cancel
        self.window.review_checkout()
        self.wait_for_quote()
        question.assert_called_once()
        self.assertIsNone(self.window.checkout_quote)
        question.return_value = QMessageBox.StandardButton.Yes
        self.window.review_checkout()
        self.wait_for_quote()
        self.assertEqual(self.window.checkout_quote, self.window.last_quote)

    @patch("millstores_epos.app.QMessageBox.question")
    @patch("millstores_epos.app.quote_basket")
    def test_failed_checkout_does_not_use_previously_reviewed_quote(self, remote, question):
        basket = quote([{"barcode": "000123", "quantity": 1}])
        self.window.show_quote(basket)
        remote.return_value = basket
        self.window.review_checkout()
        self.wait_for_quote()
        self.assertIsNotNone(self.window.checkout_quote)
        remote.side_effect = LookupError("Cannot connect to store.")
        self.window.review_checkout()
        self.wait_for_quote()
        self.assertIsNone(self.window.checkout_quote)
        self.assertEqual(self.window.last_quote, basket)
        self.assertIn("Cannot connect", self.window.status.text())
        self.assertIn("out of date", self.window.status.text())
        question.assert_not_called()

    @patch("millstores_epos.app.quote_basket")
    def test_checkout_dialog_runs_after_quote_worker_cleanup(self, remote):
        original = quote([{"barcode": "000123", "quantity": 1}])
        self.window.show_quote(original)
        remote.return_value = BasketQuote(
            original.items, Decimal("10.00"), original.subtotal,
            [AppliedPromotion("Special", Decimal("2.50"))],
        )
        real_question = QMessageBox.question
        observed = []

        def accept_dialog():
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, QMessageBox):
                observed.append((
                    self.window.worker,
                    dialog.standardButton(dialog.defaultButton()),
                    dialog.text(),
                ))
                dialog.button(QMessageBox.StandardButton.Yes).click()

        def show_dialog(*args, **kwargs):
            QTimer.singleShot(0, accept_dialog)
            return real_question(*args, **kwargs)

        with patch("millstores_epos.app.QMessageBox.question", side_effect=show_dialog):
            self.window.review_checkout()
            self.wait_for_quote()
        self.assertEqual(len(observed), 1)
        self.assertIsNone(observed[0][0])
        self.assertEqual(observed[0][1], QMessageBox.StandardButton.Cancel)
        self.assertIn("Updated total: £10.00", observed[0][2])
        self.assertEqual(self.window.checkout_quote, remote.return_value)

    @patch("millstores_epos.app.quote_basket")
    def test_checkout_review_invalidated_by_connection_refresh_and_basket_changes(self, remote):
        remote.side_effect = lambda url, token, items, discount=None: quote(items, discount)
        self.window.show_quote(quote([{"barcode": "000123", "quantity": 1}]))
        self.window.review_checkout()
        self.wait_for_quote()
        self.window.token.setText("new.token")
        self.assertIsNone(self.window.checkout_quote)
        self.window.review_checkout()
        self.wait_for_quote()
        self.window.refresh_prices()
        self.assertIsNone(self.window.checkout_quote)
        self.wait_for_quote()
        self.window.review_checkout()
        self.wait_for_quote()
        self.window.barcode.setText("000123")
        self.window.add_barcode()
        self.assertIsNone(self.window.checkout_quote)
        self.wait_for_quote()
        self.window.review_checkout()
        self.wait_for_quote()
        self.window.clear_basket()
        self.assertIsNone(self.window.checkout_quote)
        self.assertIsNone(self.window.last_quote)

    @patch("millstores_epos.app.quote_basket")
    def test_empty_basket_cannot_be_reviewed(self, remote):
        self.window.checkout_button.click()
        remote.assert_not_called()
        self.assertIsNone(self.window.checkout_quote)
        self.assertIn("Add an item", self.window.status.text())

    def test_save_reload_and_forget_connection(self):
        self.window.save_connection()
        self.store.save.assert_called_once_with("https://store.example", "till.token")
        self.assertIn("saved", self.window.status.text())
        self.store.load.return_value = ("https://new-store.example", "new.token")
        self.window.load_connection()
        self.assertEqual(self.window.url.text(), "https://new-store.example")
        self.assertEqual(self.window.token.text(), "new.token")
        self.window.forget_connection()
        self.store.forget.assert_called_once_with()
        self.assertEqual(self.window.url.text(), "")
        self.assertEqual(self.window.token.text(), "")

    def test_save_and_forget_errors_are_visible_without_erasing_fields(self):
        self.store.save.side_effect = ConnectionStoreError("Unable to save.")
        self.window.save_connection()
        self.assertEqual(self.window.status.text(), "Unable to save.")
        self.store.forget.side_effect = ConnectionStoreError("Unable to remove.")
        self.window.forget_connection()
        self.assertEqual(self.window.status.text(), "Unable to remove.")
        self.assertEqual(self.window.token.text(), "till.token")
        self.store.load.side_effect = ConnectionStoreError("Unable to load.")
        self.window.load_connection()
        self.assertEqual(self.window.status.text(), "Unable to load.")
        self.assertEqual(self.window.login_status.text(), "Unable to load.")


if __name__ == "__main__":
    unittest.main()
