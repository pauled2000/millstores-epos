from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import textwrap
import re
from uuid import UUID

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
    QScroller, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout,
)

from .api import LookupError, request_store
from .receipt_printer import ReceiptPrintError, print_receipt
from .sales import MAX_MONEY, SaleReceipt, parse_receipt
from .touch import action_row, edit_with_keyboard, screen_header, screen_panel, set_button_colour


@dataclass(frozen=True)
class HourTotal:
    transactions: int
    sales: Decimal


@dataclass(frozen=True)
class TillTotal:
    name: str
    transactions: int
    items: int
    sales: Decimal
    cash_received: Decimal
    change: Decimal
    hourly: list[HourTotal]


@dataclass(frozen=True)
class TotalsReport:
    business_date: str
    timezone: str
    as_of: str
    scope: str
    tills: list[TillTotal]
    opening_hours: list | None = None


def report_money(value):
    if not isinstance(value, str):
        raise ValueError
    amount = Decimal(value)
    if not amount.is_finite() or not 0 <= amount <= MAX_MONEY or amount != amount.quantize(Decimal("0.01")):
        raise ValueError
    return amount


def report_count(value):
    if type(value) is not int or not 0 <= value <= 2_147_483_647:
        raise ValueError
    return value


def parse_totals(data, scope):
    try:
        if not isinstance(data, dict) or data["scope"] != scope:
            raise ValueError
        business_date = data["business_date"]
        zone = data["timezone"]
        as_of = data["as_of"]
        if (
            not isinstance(business_date, str) or date.fromisoformat(business_date).isoformat() != business_date
            or not isinstance(zone, str) or not zone or len(zone) > 100
            or not isinstance(as_of, str) or datetime.fromisoformat(as_of).utcoffset() is None
            or not isinstance(data["tills"], list) or not 1 <= len(data["tills"]) <= 500
            or (scope == "till" and len(data["tills"]) != 1)
        ):
            raise ValueError
        opening_hours = data.get("opening_hours")
        if opening_hours is not None:
            if not isinstance(opening_hours, list) or len(opening_hours) != 7:
                raise ValueError
            for day in opening_hours:
                if day is not None and (
                    not isinstance(day, list) or len(day) != 2
                    or any(not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value)
                           for value in day)
                    or day[0] >= day[1]
                ):
                    raise ValueError
        tills = []
        seen = set()
        for row in data["tills"]:
            identifier = UUID(row["id"])
            name = row["name"]
            if (
                identifier in seen or not isinstance(name, str) or not name or len(name) > 100
                or any(ord(char) < 32 or ord(char) == 127 for char in name)
                or not isinstance(row["hourly"], list) or len(row["hourly"]) != 24
            ):
                raise ValueError
            seen.add(identifier)
            transactions = report_count(row["transactions"])
            items = report_count(row["items"])
            sales = report_money(row["sales"])
            received = report_money(row["cash_received"])
            change = report_money(row["change"])
            hourly = []
            for index, hour in enumerate(row["hourly"]):
                if type(hour["hour"]) is not int or hour["hour"] != index:
                    raise ValueError
                hourly.append(HourTotal(report_count(hour["transactions"]), report_money(hour["sales"])))
            if (
                received - change != sales
                or sum(hour.transactions for hour in hourly) != transactions
                or sum((hour.sales for hour in hourly), Decimal("0.00")) != sales
            ):
                raise ValueError
            tills.append(TillTotal(name, transactions, items, sales, received, change, hourly))
        return TotalsReport(business_date, zone, as_of, scope, tills, opening_hours)
    except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as exc:
        raise LookupError("The store returned invalid totals. Contact admin.") from exc


def fetch_totals(base_url, token, session, scope):
    data = request_store(
        base_url, token, "/api/v1/till/reports/totals/", params={"scope": scope}, staff_session=session,
    )
    return parse_totals(data, scope)


def fetch_invoice(base_url, token, session, action, number):
    data = request_store(
        base_url, token, "/api/v1/till/reports/invoice/",
        params={"action": action, "number": number}, staff_session=session,
    )
    try:
        quote = data["quote"]
        payload = {
            "request_id": data["request_id"],
            "items": [{"barcode": line["barcode"], "quantity": line["quantity"]} for line in quote["items"]],
            "expected_total": quote["total"],
            "cash_payments": data["cash_payments"],
        }
        if quote.get("till_discount") is not None:
            payload["discount"] = quote["till_discount"]["mode"]
        receipt = parse_receipt(data, payload)
        if action == "search" and receipt.receipt_number != number:
            raise ValueError
        return receipt
    except (KeyError, TypeError, ValueError, AttributeError, LookupError) as exc:
        raise LookupError("The store returned an invalid invoice. Contact admin.") from exc


class ReportWorker(QThread):
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, action, parent=None):
        super().__init__(parent)
        self.action = action

    def run(self):
        try:
            self.succeeded.emit(self.action())
        except (LookupError, ReceiptPrintError) as exc:
            self.failed.emit(str(exc))


class ReportDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.worker: ReportWorker | None = None
        self.waiting = ""
        self.resize(960, 680)
        self.root_layout = QVBoxLayout(self)
        self.root_layout.setContentsMargins(8, 8, 8, 8)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)

    def start_work(self, action, callback, message):
        if self.worker is not None:
            return
        self.waiting = message
        self.status.setText(message)
        self.worker = ReportWorker(action, self)
        self.worker.succeeded.connect(callback)
        self.worker.failed.connect(self.status.setText)
        self.worker.finished.connect(self.finished_work)
        self.update_buttons()
        self.worker.start()

    def finished_work(self):
        if self.worker is None:
            self.status.setText("The report worker was lost unexpectedly. Contact admin.")
            return
        if self.status.text() == self.waiting:
            self.status.setText("The operation failed unexpectedly. Contact admin.")
        self.worker.deleteLater()
        self.worker = None
        self.update_buttons()

    def update_buttons(self):
        raise NotImplementedError

    def reject(self):
        if self.worker is not None:
            self.status.setText("Wait for the current operation to finish before closing.")
            return
        super().reject()

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
            return
        super().closeEvent(event)


class InvoiceDialog(ReportDialog):
    def __init__(self, base_url, token, session, parent=None):
        super().__init__(parent)
        self.base_url, self.token, self.session = base_url, token, session
        self.receipt: SaleReceipt | None = None
        self.setWindowTitle("Invoice Enquiry")
        self.root_layout.addWidget(screen_header(self.windowTitle())[0])
        self.content_layout = screen_panel(self.root_layout)
        filters = QHBoxLayout()
        self.number = QLineEdit()
        self.number.setMaxLength(40)
        self.number.setPlaceholderText("Receipt number, e.g. 5-00000001")
        keyboard = QPushButton("ENTER NUMBER")
        keyboard.clicked.connect(lambda: edit_with_keyboard(self.number, self, title="Invoice number"))
        self.search = QPushButton("SEARCH")
        self.search.clicked.connect(lambda: self.load("search"))
        self.number.returnPressed.connect(lambda: self.load("search"))
        filters.addWidget(self.number, 1)
        filters.addWidget(keyboard)
        filters.addWidget(self.search)
        self.content_layout.addLayout(filters)
        note = QLabel("Completed cash sales from this store only; legacy invoices are not available.")
        note.setWordWrap(True)
        self.content_layout.addWidget(note)
        self.text = QTextEdit()
        self.text.setReadOnly(True)
        self.text.setFont(QFont("Courier New", 11))
        self.content_layout.addWidget(self.text, 1)
        self.content_layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.previous = QPushButton("PREVIOUS")
        self.next = QPushButton("NEXT")
        self.print_button = QPushButton("PRINT")
        back = QPushButton("EXIT")
        for button, colour in (
            (self.previous, "#add8e6"), (self.next, "#add8e6"), (self.search, "#90ee90"),
            (self.print_button, "#ffff00"), (back, "#ff0000"),
        ):
            set_button_colour(button, colour)
        self.previous.clicked.connect(lambda: self.load("previous"))
        self.next.clicked.connect(lambda: self.load("next"))
        self.print_button.clicked.connect(self.print_invoice)
        back.clicked.connect(self.reject)
        action_row(actions, (self.previous, self.next, self.print_button, back))
        self.content_layout.addLayout(actions)
        self.update_buttons()
        self.status.setText("Search by receipt number, or use PREVIOUS for the latest invoice on this till.")

    def load(self, action):
        number = self.number.text().strip() if action == "search" else (
            self.receipt.receipt_number if self.receipt is not None else ""
        )
        if action == "search" and not number:
            self.status.setText("Enter a receipt number.")
            return
        self.start_work(
            lambda: fetch_invoice(self.base_url, self.token, self.session, action, number),
            self.show_invoice, "Loading invoice...",
        )

    def show_invoice(self, receipt):
        self.receipt = receipt
        self.number.setText(receipt.receipt_number)
        self.text.setPlainText(receipt.text)
        self.status.setText(f"Invoice {receipt.receipt_number}. Printed copies are marked REPRINT.")

    def print_invoice(self):
        if self.receipt is None:
            return
        receipt = self.receipt
        self.start_work(
            lambda: print_receipt(
                receipt.text, receipt.receipt_number, reprint=True,
                logo=receipt.data["store"].get("receipt_logo"),
            ),
            self.printed, "Printing invoice...",
        )

    def printed(self, substituted):
        self.status.setText(
            "Invoice sent to the printer."
            + (" Unsupported printer characters were replaced with '?'." if substituted else "")
        )

    def update_buttons(self):
        idle = self.worker is None
        for button in (self.search, self.previous, self.next):
            button.setEnabled(idle)
        self.print_button.setEnabled(idle and self.receipt is not None)


class TotalsDialog(ReportDialog):
    def __init__(self, base_url, token, session, scope, parent=None):
        super().__init__(parent)
        self.base_url, self.token, self.session, self.scope = base_url, token, session, scope
        self.report: TotalsReport | None = None
        self.setWindowTitle("Till Totals" if scope == "till" else "Grand Totals")
        self.root_layout.addWidget(screen_header(self.windowTitle())[0])
        self.content_layout = screen_panel(self.root_layout)
        self.heading = QLabel()
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        self.content_layout.addWidget(self.heading)
        note = QLabel("Completed cash sales only. Card, refunds, legacy sales and other tenders are unavailable.")
        note.setWordWrap(True)
        self.content_layout.addWidget(note)
        self.table = QTableWidget()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.setMaximumHeight(240)
        QScroller.grabGesture(self.table.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        self.content_layout.addWidget(self.table, 1)
        self.content_layout.addWidget(QLabel("Hourly totals" + (" - all tills" if scope == "store" else "")))
        self.hourly_table = QTableWidget()
        self.hourly_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.hourly_table.verticalHeader().setVisible(False)
        self.hourly_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        QScroller.grabGesture(self.hourly_table.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        self.content_layout.addWidget(self.hourly_table, 1)
        self.content_layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.refresh = QPushButton("REFRESH")
        self.print_button = QPushButton("PRINT")
        back = QPushButton("EXIT")
        for button, colour in ((self.refresh, "#add8e6"), (self.print_button, "#ffff00"), (back, "#ff0000")):
            set_button_colour(button, colour)
        self.refresh.clicked.connect(self.load)
        self.print_button.clicked.connect(self.print_totals)
        back.clicked.connect(self.reject)
        action_row(actions, (self.refresh, self.print_button, back))
        self.content_layout.addLayout(actions)
        self.update_buttons()
        self.load()

    def load(self):
        if self.worker is not None:
            return
        self.report = None
        self.heading.clear()
        self.table.clear()
        self.table.setRowCount(0)
        self.table.setColumnCount(0)
        self.hourly_table.setRowCount(0)
        self.hourly_table.setColumnCount(0)
        self.start_work(
            lambda: fetch_totals(self.base_url, self.token, self.session, self.scope),
            self.show_totals, "Loading totals...",
        )

    def show_totals(self, report):
        self.report = report
        self.heading.setText(f"{report.business_date} ({report.timezone}) - as at {report.as_of}")
        tills = report.tills
        aggregate = self.scope == "store"
        self.table.setColumnCount(1 + len(tills) + int(aggregate))
        self.table.setHorizontalHeaderLabels(["Metric", *[till.name for till in tills], *(["Total"] if aggregate else [])])
        rows = [
            ("Transactions", [till.transactions for till in tills], False),
            ("Items", [till.items for till in tills], False),
            ("Cash sales", [till.sales for till in tills], True),
            ("Cash received", [till.cash_received for till in tills], True),
            ("Change given", [till.change for till in tills], True),
        ]
        self.table.setRowCount(len(rows))
        for index, (label, values, money) in enumerate(rows):
            self.table.setItem(index, 0, QTableWidgetItem(label))
            for col, value in enumerate([*values, *([sum(values)] if aggregate else [])], 1):
                self.table.setItem(index, col, QTableWidgetItem(f"£{value:.2f}" if money else str(value)))
        self.hourly_table.setColumnCount(2 + len(tills) + int(aggregate))
        self.hourly_table.setHorizontalHeaderLabels(
            ["Time", "Invoices", *([till.name for till in tills] if aggregate else ["Cash sales"]),
             *(["Total"] if aggregate else [])]
        )
        day = None if report.opening_hours is None else report.opening_hours[date.fromisoformat(report.business_date).weekday()]
        if report.opening_hours is None:
            open_hours = set(range(24))
        elif day is None:
            open_hours = set()
        else:
            start = int(day[0][:2]) * 60 + int(day[0][3:])
            end = int(day[1][:2]) * 60 + int(day[1][3:])
            open_hours = {hour for hour in range(24) if hour * 60 < end and (hour + 1) * 60 > start}
        shown_hours = [hour for hour in range(24) if hour in open_hours
                       or any(till.hourly[hour].transactions for till in tills)]
        self.hourly_table.setRowCount(len(shown_hours))
        for row, hour in enumerate(shown_hours):
            invoices = sum(till.hourly[hour].transactions for till in tills)
            sales = [till.hourly[hour].sales for till in tills]
            values = (
                f"{hour:02d}:00 - {(hour + 1) % 24:02d}:00" + (" *" if hour not in open_hours else ""), str(invoices),
                *(f"£{amount:.2f}" for amount in sales),
                *([f"£{sum(sales, Decimal('0.00')):.2f}"] if aggregate else []),
            )
            for col, value in enumerate(values):
                self.hourly_table.setItem(row, col, QTableWidgetItem(value))
        message = "Totals include only completed cash sales recorded by this store."
        if any(hour not in open_hours for hour in shown_hours):
            message += " * Activity outside opening hours."
        elif report.opening_hours is None:
            message += " Opening hours are not configured."
        self.status.setText(message)

    def print_totals(self):
        if self.report is None:
            return
        report = self.report
        lines = [
            "TILL TOTALS" if report.scope == "till" else "GRAND TOTALS",
            report.business_date, f"As at {report.as_of}", "Completed cash sales only", "-" * 48,
        ]
        for till in report.tills:
            lines.extend(textwrap.wrap(till.name, 48) or ["Till"])
            for label, value in (
                ("Transactions", str(till.transactions)), ("Items", str(till.items)),
                ("Cash sales", f"£{till.sales:.2f}"), ("Cash received", f"£{till.cash_received:.2f}"),
                ("Change given", f"£{till.change:.2f}"),
            ):
                lines.append(f"{label:<24}{value:>24}")
            for hour, total in enumerate(till.hourly):
                if total.transactions:
                    lines.append(f"{hour:02d}:00-{hour:02d}:59" + f"£{total.sales:.2f}".rjust(37))
            lines.append("-" * 48)
        if report.scope == "store":
            lines.append("ALL TILLS")
            for label, value in (
                ("Transactions", str(sum(till.transactions for till in report.tills))),
                ("Items", str(sum(till.items for till in report.tills))),
                ("Cash sales", f"£{sum(till.sales for till in report.tills):.2f}"),
                ("Cash received", f"£{sum(till.cash_received for till in report.tills):.2f}"),
                ("Change given", f"£{sum(till.change for till in report.tills):.2f}"),
            ):
                lines.append(f"{label:<24}{value:>24}")
            for hour in range(24):
                if sum(till.hourly[hour].transactions for till in report.tills):
                    total = sum(till.hourly[hour].sales for till in report.tills)
                    lines.append(f"{hour:02d}:00-{hour:02d}:59" + f"£{total:.2f}".rjust(37))
            lines.append("-" * 48)
        lines.extend(textwrap.wrap("Card, refunds, legacy sales and other tenders unavailable.", 48))
        text = "\n".join(lines)
        self.start_work(
            lambda: print_receipt(text, "Totals", open_drawer=False),
            self.printed, "Printing totals...",
        )

    def printed(self, substituted):
        self.status.setText(
            "Totals sent to the printer."
            + (" Unsupported printer characters were replaced with '?'." if substituted else "")
        )

    def update_buttons(self):
        idle = self.worker is None
        self.refresh.setEnabled(idle)
        self.print_button.setEnabled(idle and self.report is not None)
