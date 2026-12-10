import sys
import time
from copy import deepcopy
from decimal import Decimal

from PySide6.QtCore import QEvent, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QFont, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QMainWindow, QMessageBox,
    QPushButton, QScrollArea, QScroller, QStackedWidget, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from . import __version__
from .api import (
    BasketQuote, CARRIER_BAG_BARCODE, LayawayRejected, LookupError,
    SaleRejected, StaffUser, login_badge, parse_basket_quote, quote_basket, update_staff_session,
)
from .connection_store import ConnectionStore, ConnectionStoreError
from .touch import (
    NumericKeypad, ScanLineEdit, TouchKeyboard, action_button, action_row, edit_with_keyboard,
    screen_header, screen_panel, set_button_colour,
)
from .plu import PluDialog
from .receipt_printer import ReceiptPrintError, logo_image, print_receipt
from .reports import InvoiceDialog, TotalsDialog
from .sales import MAX_MONEY, SaleReceipt, SaleStore, SaleStoreError, cash_amount, pending_sale, record_sale
from .sales import quote_data
from .layaways import (
    Layaway, active_reference, check_connection, list_layaways, parse_layaway,
    pending_action, perform_action, quote_changes, saved_quote, validate_state,
)


class LoginWorker(QThread):
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, base_url, token, barcode, parent=None):
        super().__init__(parent)
        self.base_url, self.token, self.barcode = base_url, token, barcode

    def run(self):
        try:
            self.succeeded.emit(login_badge(self.base_url, self.token, self.barcode))
        except LookupError as exc:
            self.failed.emit(str(exc))
        finally:
            self.barcode = ""
            self.token = ""


class StaffSessionWorker(QThread):
    failed = Signal(str)

    def __init__(self, base_url, token, staff_session, *, logout=False, parent=None):
        super().__init__(parent)
        self.base_url, self.token, self.staff_session = base_url, token, staff_session
        self.logout = logout

    def run(self):
        try:
            update_staff_session(self.base_url, self.token, self.staff_session, logout=self.logout)
        except LookupError as exc:
            self.failed.emit(str(exc))
        finally:
            self.token = ""
            self.staff_session = ""


class QuoteWorker(QThread):
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, base_url: str, token: str, items: list[dict], parent=None, *, discount=None):
        super().__init__(parent)
        self.base_url = base_url
        self.token = token
        self.items = items
        self.discount = discount

    def run(self):
        try:
            self.succeeded.emit(quote_basket(
                self.base_url, self.token, self.items, discount=self.discount,
            ))
        except LookupError as exc:
            self.failed.emit(str(exc))


class SaleWorker(QThread):
    succeeded = Signal(object)
    rejected = Signal(object)
    failed = Signal(str)

    def __init__(self, base_url, token, pending, parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.token = token
        self.pending = pending

    def run(self):
        try:
            self.succeeded.emit(record_sale(self.base_url, self.token, self.pending))
        except SaleRejected as exc:
            self.rejected.emit(exc)
        except (LookupError, SaleStoreError) as exc:
            self.failed.emit(str(exc))


class PrintWorker(QThread):
    succeeded = Signal(bool)
    failed = Signal(str)

    def __init__(self, receipt: SaleReceipt, parent=None, *, reprint=False):
        super().__init__(parent)
        self.receipt = receipt
        self.reprint = reprint

    def run(self):
        try:
            self.succeeded.emit(print_receipt(
                self.receipt.text, self.receipt.receipt_number,
                reprint=self.reprint, open_drawer=not self.reprint and self.receipt.cash_received > 0,
                logo=self.receipt.data["store"].get("receipt_logo"),
            ))
        except ReceiptPrintError as exc:
            self.failed.emit(str(exc))


class LayawayWorker(QThread):
    succeeded = Signal(object)
    rejected = Signal(object)
    failed = Signal(str)

    def __init__(self, base_url, token, pending, parent=None):
        super().__init__(parent)
        self.base_url, self.token, self.pending = base_url, token, pending

    def run(self):
        try:
            self.succeeded.emit(perform_action(self.base_url, self.token, self.pending))
        except LayawayRejected as exc:
            self.rejected.emit(exc)
        except (LookupError, SaleStoreError) as exc:
            self.failed.emit(str(exc))


class SlipPrintWorker(QThread):
    succeeded = Signal(bool)
    failed = Signal(str)

    def __init__(self, held: Layaway, parent=None, *, reprint=False):
        super().__init__(parent)
        self.held, self.reprint = held, reprint

    def run(self):
        try:
            self.succeeded.emit(print_receipt(
                self.held.text, self.held.number, reprint=self.reprint, open_drawer=False,
                logo=self.held.data["snapshot"]["store"].get("receipt_logo"),
            ))
        except ReceiptPrintError as exc:
            self.failed.emit(str(exc))


class LayawayListWorker(QThread):
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, base_url, token, page, number, parent=None):
        super().__init__(parent)
        self.base_url, self.token, self.page, self.number = base_url, token, page, number

    def run(self):
        try:
            self.succeeded.emit(list_layaways(self.base_url, self.token, self.page, self.number))
        except LookupError as exc:
            self.failed.emit(str(exc))


class LayawayDialog(QDialog):
    def __init__(self, base_url, token, parent=None):
        super().__init__(parent)
        self.base_url, self.token = base_url, token
        self.worker = None
        self.rows = []
        self.page, self.has_more = 1, False
        self.chosen = None
        self.setWindowTitle("Store layaways")
        self.resize(960, 680)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.addWidget(screen_header("Layaways")[0])
        layout = screen_panel(root)
        content = QHBoxLayout()
        list_layout = QVBoxLayout()
        search = QHBoxLayout()
        self.number = QLineEdit()
        self.number.setMaxLength(40)
        self.number.setPlaceholderText("Layaway number, or leave empty for all")
        self.search = QPushButton("Find / refresh")
        self.search.clicked.connect(lambda: self.load_page(1))
        self.number.returnPressed.connect(lambda: self.load_page(1))
        search.addWidget(self.number)
        search.addWidget(self.search)
        list_layout.addLayout(search)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["Number", "Saved", "Till", "Items", "Estimated total", "Status", "Recalled till"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().setDefaultSectionSize(48)
        QScroller.grabGesture(self.table.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        self.table.itemSelectionChanged.connect(self.update_buttons)
        list_layout.addWidget(self.table)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        list_layout.addWidget(self.status)
        content.addLayout(list_layout, 1)
        self.keypad = NumericKeypad(self.number, self)
        self.keypad.setFixedWidth(250)
        self.keypad.submitted.connect(lambda: self.load_page(1))
        content.addWidget(self.keypad)
        layout.addLayout(content)
        actions = QHBoxLayout()
        self.previous = QPushButton("Previous")
        self.next = QPushButton("Next")
        self.recall = QPushButton("Recall")
        self.cancel_hold = QPushButton("Cancel\nlayaway")
        close = QPushButton("Close")
        for button, colour in (
            (self.previous, "#add8e6"), (self.next, "#add8e6"),
            (self.recall, "#90ee90"), (self.cancel_hold, "#ffc0cb"), (close, "#ffff00"),
        ):
            set_button_colour(button, colour)
        self.previous.clicked.connect(lambda: self.load_page(self.page - 1))
        self.next.clicked.connect(lambda: self.load_page(self.page + 1))
        self.recall.clicked.connect(lambda: self.choose("recall"))
        self.cancel_hold.clicked.connect(lambda: self.choose("cancel"))
        close.clicked.connect(self.reject)
        action_row(actions, (self.previous, self.next, self.recall, self.cancel_hold, close))
        layout.addLayout(actions)
        self.load_page(1)

    def load_page(self, page):
        if self.worker is not None:
            return
        self.page = page
        self.rows = []
        self.table.setRowCount(0)
        self.status.setText("Loading store layaways...")
        self.worker = LayawayListWorker(self.base_url, self.token, page, self.number.text().strip(), self)
        self.worker.succeeded.connect(self.show_rows)
        self.worker.failed.connect(self.status.setText)
        self.worker.finished.connect(self.list_finished)
        self.update_buttons()
        self.worker.start()

    def show_rows(self, data):
        self.rows, self.has_more = data["layaways"], data["has_more"]
        self.table.setRowCount(len(self.rows))
        for index, row in enumerate(self.rows):
            values = (
                row["number"], row["created_at"], row["till"], str(row["quantity"]),
                f"£{row['total']}", row["status"], row["claimed_till"],
            )
            for column, value in enumerate(values):
                self.table.setItem(index, column, QTableWidgetItem(value))
        self.status.setText(f"Page {self.page}. Prices/promotions are checked again when recalled.")

    def list_finished(self):
        self.worker.deleteLater()
        self.worker = None
        self.update_buttons()

    def update_buttons(self):
        idle = self.worker is None
        self.search.setEnabled(idle)
        self.number.setEnabled(idle)
        self.keypad.setEnabled(idle)
        self.previous.setEnabled(idle and self.page > 1)
        self.next.setEnabled(idle and self.has_more)
        index = self.table.currentRow()
        row = self.rows[index] if 0 <= index < len(self.rows) else None
        self.recall.setEnabled(idle and row is not None and row["can_recall"])
        self.cancel_hold.setEnabled(idle and row is not None and row["can_cancel"])

    def choose(self, action):
        index = self.table.currentRow()
        if self.worker is not None or not 0 <= index < len(self.rows):
            self.status.setText("Select an available layaway.")
            return
        row = self.rows[index]
        if not row["can_recall" if action == "recall" else "can_cancel"]:
            self.status.setText("This layaway is already in use on another till.")
            return
        if action == "cancel" and QMessageBox.question(
            self, "Cancel layaway", f"Cancel {row['number']}? No sale or refund will be recorded.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.chosen = (action, row["id"])
        super().accept()

    def reject(self):
        if self.worker is not None:
            self.status.setText("Wait for the layaway list request to finish before closing.")
            return
        super().reject()

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
            return
        super().closeEvent(event)


class CashDialog(QDialog):
    def __init__(self, total: Decimal, parent=None):
        super().__init__(parent)
        self.total = total
        self.payments: list[str] = []
        self.setWindowTitle("Cash payment")
        self.resize(960, 660)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.addWidget(screen_header("Cash payment")[0])
        layout = screen_panel(root)
        total_label = QLabel(f"Sale total: £{total:.2f}")
        total_label.setFont(QFont("Century Gothic", 24, QFont.Weight.Bold))
        layout.addWidget(total_label)
        note = QLabel("Handle cash manually. Card payments are not supported.")
        note.setWordWrap(True)
        layout.addWidget(note)
        content = QHBoxLayout()
        cash_layout = QVBoxLayout()
        self.entries = QListWidget()
        self.entries.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.entries.setStyleSheet("QListWidget::item { min-height: 48px; }")
        QScroller.grabGesture(self.entries.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        cash_layout.addWidget(self.entries)
        self.amount = ScanLineEdit()
        self.amount.keypad_only = True
        self.amount.setReadOnly(True)
        self.amount.rejected_scan.connect(
            lambda: self.error.setText("Scan not accepted as cash. Enter the cash received using the on-screen keypad."),
        )
        self.amount.setMaxLength(17)
        self.amount.setPlaceholderText("Cash received in pounds")
        cash_layout.addWidget(self.amount)
        actions = QHBoxLayout()
        add = QPushButton("Add cash")
        remove = QPushButton("Remove entry")
        set_button_colour(add, "#90ee90")
        set_button_colour(remove, "#ffc0cb")
        add.setDefault(True)
        remove.setAutoDefault(False)
        add.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        remove.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        add.clicked.connect(self.add_cash)
        remove.clicked.connect(self.remove_cash)
        actions.addWidget(add)
        actions.addWidget(remove)
        cash_layout.addLayout(actions)
        self.summary = QLabel()
        self.summary.setFont(QFont("Century Gothic", 16))
        self.summary.setWordWrap(True)
        cash_layout.addWidget(self.summary)
        content.addLayout(cash_layout, 1)
        self.keypad = NumericKeypad(self.amount, self, decimal=True)
        self.keypad.setFixedWidth(320)
        self.keypad.submitted.connect(self.add_cash)
        content.addWidget(self.keypad)
        layout.addLayout(content)
        self.error = QLabel()
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Record\ncash sale")
        set_button_colour(self.buttons.button(QDialogButtonBox.StandardButton.Ok), "#90ee90")
        set_button_colour(self.buttons.button(QDialogButtonBox.StandardButton.Cancel), "#ff0000")
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setAutoDefault(False)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setAutoDefault(False)
        for button in (self.buttons.button(QDialogButtonBox.StandardButton.Ok),
                       self.buttons.button(QDialogButtonBox.StandardButton.Cancel)):
            action_button(button)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.amount.textChanged.connect(self.update_summary)
        self.amount.setFocus()
        self.update_summary()

    def add_cash(self):
        try:
            amount = cash_amount(self.amount.text())
            received = sum((Decimal(value) for value in self.payments), Decimal("0.00"))
            if len(self.payments) >= 100 or received + amount > MAX_MONEY:
                raise LookupError("The cash entries exceed the permitted limit.")
        except LookupError as exc:
            self.error.setText(str(exc))
            return
        self.payments.append(f"{amount:.2f}")
        self.entries.addItem(f"Cash: £{amount:.2f}")
        self.amount.clear()
        self.error.clear()
        self.update_summary()
        self.amount.setFocus()

    def remove_cash(self):
        row = self.entries.currentRow()
        if row < 0:
            self.error.setText("Select a cash entry to remove.")
            return
        self.payments.pop(row)
        self.entries.takeItem(row)
        self.error.clear()
        self.update_summary()

    def update_summary(self):
        received = sum((Decimal(value) for value in self.payments), Decimal("0.00"))
        self.summary.setText(
            f"Cash entered: £{received:.2f}\n"
            f"Outstanding: £{max(self.total - received, Decimal('0.00')):.2f}\n"
            f"Estimated change: £{max(received - self.total, Decimal('0.00')):.2f}\n"
            "The store server verifies the final change."
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            received >= self.total and not self.amount.text().strip()
        )

    def accept(self):
        if self.amount.text().strip():
            self.error.setText("Add the entered cash amount, or clear it, before recording the sale.")
            return
        if sum((Decimal(value) for value in self.payments), Decimal("0.00")) < self.total:
            self.error.setText("Enter enough cash to cover the sale total.")
            return
        super().accept()

    def reject(self):
        if self.payments or self.amount.text().strip():
            answer = QMessageBox.question(
                self, "Cancel cash payment",
                "No sale has been recorded. Return any cash received before cancelling.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        super().reject()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.worker: QThread | None = None
        self.login_worker: LoginWorker | None = None
        self.operator: StaffUser | None = None
        self.staff_workers: set[StaffSessionWorker] = set()
        self.session_origin: tuple[str, str] | None = None
        self.idle_dialog: QDialog | None = None
        self.login_result: StaffUser | None = None
        self.login_error = ""
        self.items = []
        self.discount = None
        self.last_quote: BasketQuote | None = None
        self.checkout_quote: BasketQuote | None = None
        self.checkout_requested = False
        self.checkout_previous_quote: BasketQuote | None = None
        self.quote_succeeded = False
        self.payment_requested = False
        self.pending_cash_sale = None
        self.sale_rejected = False
        self.sales_state_error = False
        self.last_receipt: SaleReceipt | None = None
        self.receipt_to_print: SaleReceipt | None = None
        self.layaway_state = validate_state(None)
        self.layaway_saved_state = deepcopy(self.layaway_state)
        self.layaway_state_error = False
        self.layaway_loaded = False
        self.layaway_rejected = False
        self.layaway_completed_action = None
        self.last_layaway: Layaway | None = None
        self.sale_store = SaleStore()
        self.connection_store = ConnectionStore()
        self.till_mode = "choose"
        self.adding_product = False
        self.setWindowTitle(f"Millstores EPOS v{__version__} - Cash Sales")
        self.resize(1024, 768)
        self.setFont(QFont("Century Gothic", 13))
        self.setStyleSheet("""
            QMainWindow, QStackedWidget, QDialog { background: white; color: black; }
            QLabel { color: black; }
            QPushButton {
                min-height: 48px; min-width: 72px; font-size: 18px; color: black;
                background: white; border: 2px solid black; border-radius: 10px; padding: 0 6px;
            }
            QPushButton:pressed { border-color: red; }
            QPushButton:checked { border: 3px solid #a00000; font-weight: bold; }
            QPushButton:disabled { color: #777; border-color: #aaa; }
            QPushButton[touchAction="true"] { min-height: 68px; max-height: 68px; min-width: 164px; }
            QLineEdit { min-height: 34px; font-size: 20px; color: black; background: white;
                        border: 2px solid black; border-radius: 6px; padding: 2px; }
            QTableWidget, QListWidget, QTextEdit { color: black; background: white; }
            QTableWidget, QListWidget, QTextEdit { border: 2px solid black; border-radius: 6px; }
            QTableWidget { font-size: 16px; }
            QTableWidget::item:selected { background: #c9e7ff; color: black; }
            QListWidget::item:selected { background: #c9e7ff; color: black; }
            QHeaderView { background: #eeeeee; }
            QHeaderView::section { background: #eeeeee; color: black; padding: 4px; border: 1px solid #999; }
            QTabWidget::pane { background: white; }
            QTabBar::tab { background: #eeeeee; color: black; }
            QTabBar::tab:selected { background: white; }
            QScrollArea { background: white; }
            QScrollBar:vertical { width: 40px; }
            QScrollBar:horizontal { height: 40px; }
            QTabBar::tab { min-height: 44px; min-width: 150px; }
        """)
        self.screen = QStackedWidget()
        self.setCentralWidget(self.screen)
        self.login_page = QWidget()
        self.screen.addWidget(self.login_page)
        self.menu_page = QWidget()
        self.screen.addWidget(self.menu_page)
        self.till_page = QWidget()
        self.screen.addWidget(self.till_page)
        root = QVBoxLayout(self.till_page)
        root.setContentsMargins(8, 8, 8, 8)
        header_widget, header = screen_header("Till")
        self.program_label = header_widget.findChild(QLabel)
        root.addWidget(header_widget)
        layout = screen_panel(root)
        self.operator_label = QLabel()
        self.operator_label.setFont(QFont("Century Gothic", 18))
        self.operator_label.setTextFormat(Qt.TextFormat.PlainText)
        self.operator_label.setMaximumWidth(260)
        header.addWidget(self.operator_label)
        self.logout_button = QPushButton("Log out")
        self.logout_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.logout_button.clicked.connect(self.logout)
        self.menu_button = QPushButton("Back to menu")
        self.menu_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.menu_button.clicked.connect(self.show_menu)
        self.version_label = QLabel(f"v{__version__}")
        header.addWidget(self.version_label)
        body = QHBoxLayout()
        self.pages = QTabWidget()
        basket_page = QWidget()
        basket_layout = QVBoxLayout(basket_page)
        basket_layout.setContentsMargins(0, 4, 0, 0)
        self.pages.addTab(basket_page, "Till")
        tools_page = QWidget()
        tools_layout = QVBoxLayout(tools_page)
        tools_layout.addWidget(self.menu_button)
        tools_scroll = QScrollArea()
        tools_scroll.setWidgetResizable(True)
        tools_scroll.setWidget(tools_page)
        QScroller.grabGesture(tools_scroll.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        self.pages.addTab(tools_scroll, "Receipts")
        self.pages.currentChanged.connect(self.focus_barcode)

        self.url = QLineEdit(self)
        self.url.setPlaceholderText("https://store.example")
        self.token = QLineEdit(self)
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("Individual till credential")
        self.url.textChanged.connect(self.connection_changed)
        self.token.textChanged.connect(self.connection_changed)
        self.url.hide()
        self.token.hide()

        self.barcode = ScanLineEdit()
        self.barcode.setMaxLength(50)
        self.barcode.setPlaceholderText("Scan or enter barcode")
        self.barcode.rejected_scan.connect(self.scan_rejected)
        self.button = QPushButton("Add")
        self.button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.button.clicked.connect(self.add_barcode)
        self.barcode.returnPressed.connect(self.add_barcode)
        search = QHBoxLayout()
        search.addWidget(QLabel("Barcode"))
        search.addWidget(self.barcode)
        search.addWidget(self.button)
        self.quantity = ScanLineEdit()
        self.quantity.setText("1")
        self.quantity.keypad_only = True
        self.quantity.setReadOnly(True)
        self.quantity.rejected_scan.connect(self.scan_rejected)
        self.quantity.setMaxLength(3)
        self.quantity.setFixedWidth(72)
        self.quantity.returnPressed.connect(self.accept_quantity)
        search.addWidget(QLabel("Qty"))
        search.addWidget(self.quantity)
        self.carrier_bag_button = QPushButton("Carrier bag")
        self.pic_button = QPushButton("NHS/PIC")
        self.coach_party_button = QPushButton("Coach Party")
        for button in (self.pic_button, self.coach_party_button):
            button.setCheckable(True)
        self.pic_button.clicked.connect(self.toggle_pic_discount)
        self.coach_party_button.clicked.connect(self.toggle_coach_party_discount)

        self.status = QLabel("Enter the store address and credential, then scan a barcode.")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setStyleSheet("background: white; color: black;")
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels([
            "Barcode", "Description", "Concession", "Quantity", "Price", "Total", "Age restricted", "Till discount",
        ])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column in (0, 2, 7):
            self.table.setColumnHidden(column, True)
        self.table.setHorizontalHeaderItem(6, QTableWidgetItem("Age check"))
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(48)
        QScroller.grabGesture(self.table.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        basket_layout.addWidget(self.table, 1)
        self.change_due = QLabel()
        self.change_due.setFont(QFont("Century Gothic", 26, QFont.Weight.Bold))
        self.change_due.hide()
        basket_layout.addWidget(self.change_due)
        self.subtotal = QLabel("Subtotal: £0.00")
        basket_layout.addWidget(self.subtotal)
        self.promotions = QLabel("Promotions: none")
        self.promotions.setTextFormat(Qt.TextFormat.PlainText)
        self.promotions.setWordWrap(True)
        self.promotions.setStyleSheet("background: white; color: black;")
        promotion_scroll = QScrollArea()
        promotion_scroll.setWidgetResizable(True)
        promotion_scroll.setWidget(self.promotions)
        promotion_scroll.setFixedHeight(64)
        QScroller.grabGesture(promotion_scroll.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        basket_layout.addWidget(promotion_scroll)
        self.till_discount_label = QLabel("Till discount: none")
        self.till_discount_label.setTextFormat(Qt.TextFormat.PlainText)
        self.till_discount_label.setWordWrap(True)
        basket_layout.addWidget(self.till_discount_label)
        self.total = QLabel("Total: £0.00")
        self.total.setFont(QFont("Century Gothic", 26, QFont.Weight.Bold))
        self.total_items = QLabel("Items: 0")
        totals = QHBoxLayout()
        totals.addWidget(self.total, 1)
        totals.addWidget(self.total_items)
        basket_layout.addLayout(totals)
        actions = QGridLayout()
        actions.setVerticalSpacing(2)
        self.remove_button = QPushButton("Remove one selected")
        self.refresh_button = QPushButton("Refresh prices")
        self.clear_button = QPushButton("Clear basket")
        self.checkout_button = QPushButton("Review checkout")
        self.cash_button = QPushButton("Cash payment")
        self.remove_button.clicked.connect(self.remove_selected)
        self.refresh_button.clicked.connect(self.refresh_prices)
        self.clear_button.clicked.connect(self.void_or_reject)
        self.checkout_button.clicked.connect(self.review_checkout)
        self.cash_button.clicked.connect(self.payment_options)
        self.carrier_bag_button.clicked.connect(self.bag_or_cash)
        self.quantity_button = QPushButton("QUANTITY")
        self.quantity_button.clicked.connect(self.enter_quantity)
        self.manager_button = QPushButton("MANAGER")
        self.manager_button.clicked.connect(self.start_sale)
        self.plu_button = QPushButton("PLU ENQ")
        self.plu_button.clicked.connect(self.open_plu)
        self.action_buttons = (
            self.manager_button, self.plu_button, self.cash_button, self.carrier_bag_button,
            self.clear_button, self.coach_party_button, self.pic_button, self.quantity_button,
        )
        for index, button in enumerate(self.action_buttons):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            actions.addWidget(button, index % 4, index // 4)
        side = QVBoxLayout()
        side.setContentsMargins(0, 0, 0, 0)
        side.setSpacing(2)
        side.addLayout(actions)
        self.keypad = NumericKeypad(self.barcode, self)
        self.keypad.submitted.connect(self.keypad_enter)
        side.addWidget(self.keypad, 1)
        side_widget = QWidget()
        side_widget.setFixedWidth(350)
        side_widget.setLayout(side)
        body.addWidget(self.pages, 1)
        body.addWidget(side_widget)
        layout.addLayout(body, 1)
        layout.addLayout(search)
        self.scan_notice = QLabel()
        self.scan_notice.setTextFormat(Qt.TextFormat.PlainText)
        self.scan_notice.setWordWrap(True)
        self.scan_notice.setStyleSheet("color: #a00000; font-weight: bold;")
        self.scan_notice.hide()
        layout.addWidget(self.scan_notice)
        status_scroll = QScrollArea()
        status_scroll.setWidgetResizable(True)
        status_scroll.setWidget(self.status)
        status_scroll.setFixedHeight(48)
        QScroller.grabGesture(status_scroll.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        layout.addWidget(status_scroll)
        tools = QGridLayout()
        self.recover_sale_button = QPushButton("Recover cash sale")
        self.discard_sale_button = QPushButton("Discard rejected sale")
        self.view_receipt_button = QPushButton("View last receipt")
        self.reprint_button = QPushButton("Reprint last receipt")
        self.recover_sale_button.clicked.connect(self.recover_cash_sale)
        self.discard_sale_button.clicked.connect(self.discard_rejected_sale)
        self.view_receipt_button.clicked.connect(self.view_last_receipt)
        self.reprint_button.clicked.connect(self.reprint_receipt)
        self.active_layaway_label = QLabel()
        self.active_layaway_label.setTextFormat(Qt.TextFormat.PlainText)
        basket_layout.addWidget(self.active_layaway_label)
        self.hold_button = QPushButton("Hold transaction")
        self.layaways_button = QPushButton("Layaways / Recall")
        self.cancel_layaway_button = QPushButton("Cancel recalled layaway")
        self.hold_button.clicked.connect(self.hold_transaction)
        self.layaways_button.clicked.connect(self.manage_layaways)
        self.cancel_layaway_button.clicked.connect(self.cancel_recalled_layaway)
        self.recover_layaway_button = QPushButton("Recover layaway")
        self.discard_layaway_button = QPushButton("Discard rejected action")
        self.view_layaway_button = QPushButton("View last layaway")
        self.reprint_layaway_button = QPushButton("Reprint last layaway")
        self.recover_layaway_button.clicked.connect(self.recover_layaway)
        self.discard_layaway_button.clicked.connect(self.discard_layaway_action)
        self.view_layaway_button.clicked.connect(self.view_last_layaway)
        self.reprint_layaway_button.clicked.connect(lambda: self.print_layaway(reprint=True))
        self.details_button = QPushButton("Selected item details")
        self.details_button.clicked.connect(self.item_details)
        self.exit_button = QPushButton("Exit EPOS")
        self.exit_button.clicked.connect(self.close)
        for index, button in enumerate((
            self.view_receipt_button, self.reprint_button,
            self.hold_button, self.layaways_button,
            self.view_layaway_button, self.reprint_layaway_button,
            self.recover_sale_button, self.discard_sale_button,
            self.recover_layaway_button, self.discard_layaway_button,
            self.cancel_layaway_button, self.details_button,
            self.remove_button, self.refresh_button, self.checkout_button, self.logout_button, self.exit_button,
        )):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            tools.addWidget(button, index // 2, index % 2)
        tools_layout.addLayout(tools)
        tools_layout.addStretch()
        self.build_login_page()
        self.build_menu_page()
        self.load_connection()
        self.load_sales_state()
        self.load_layaways()
        self.set_busy(False)
        self.focus_barcode()
        self.last_activity = time.monotonic()
        application = QApplication.instance()
        if application is None:
            raise RuntimeError("The EPOS window requires a QApplication.")
        application.installEventFilter(self)
        self.idle_timer = QTimer(self)
        self.idle_timer.timeout.connect(self.check_idle)
        self.idle_timer.start(1000)
        self.staff_timer = QTimer(self)
        self.staff_timer.timeout.connect(self.refresh_staff_session)
        self.staff_timer.start(60000)

    def eventFilter(self, watched, event):
        if self.operator is not None and event.type() in (
            QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove,
            QEvent.Type.Wheel, QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate,
        ):
            self.last_activity = time.monotonic()
        return super().eventFilter(watched, event)

    def check_idle(self):
        if self.operator is None or time.monotonic() - self.last_activity < 300:
            return
        if (
            self.worker is not None or self.items or self.pending_cash_sale is not None
            or self.sales_state_error or self.layaway_state_error
            or self.layaway_state["pending"] is not None or self.layaway_state["active"] is not None
            or self.till_mode == "payment" or self.barcode.text() or self.barcode.rejecting_scan
            or self.checkout_requested or self.payment_requested or self.adding_product
        ):
            return
        modal = QApplication.activeModalWidget()
        if modal is None and self.screen.currentWidget() is self.idle_dialog:
            modal = self.idle_dialog
        if modal is not None:
            dialog = self.idle_dialog
            if dialog is None or getattr(dialog, "worker", None) is not None:
                return
            if isinstance(modal, TouchKeyboard) and modal.parentWidget() is dialog:
                modal.reject()
                return
            if modal is not dialog:
                return
            dialog.reject()
            if QApplication.activeModalWidget() is modal:
                return
        self.logout()
        if self.operator is None:
            self.login_status.setText("Logged out after five minutes of inactivity. Scan your badge to sign in.")

    def focus_barcode(self):
        if self.screen.currentWidget() is self.login_page:
            self.login_input.setFocus()
        elif self.screen.currentWidget() is self.till_page:
            self.barcode.setFocus()
        else:
            self.menu_page.setFocus()

    def build_menu_page(self):
        self.menu_page.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        root = QVBoxLayout(self.menu_page)
        root.setContentsMargins(8, 8, 8, 8)
        header_widget, header = screen_header("Menu")
        root.addWidget(header_widget)
        layout = screen_panel(root)
        self.menu_operator_label = QLabel()
        self.menu_operator_label.setFont(QFont("Century Gothic", 18))
        self.menu_operator_label.setTextFormat(Qt.TextFormat.PlainText)
        self.menu_operator_label.setMaximumWidth(260)
        header.addWidget(self.menu_operator_label)
        header.addWidget(QLabel(f"v{__version__}"))
        grid = QGridLayout()
        grid.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.menu_till_button = QPushButton("Till")
        self.menu_till_button.clicked.connect(self.open_till)
        self.menu_stock_button = QPushButton("Stock")
        self.menu_stock_button.clicked.connect(self.open_stock)
        self.menu_invoice_button = QPushButton("Invoices")
        self.menu_invoice_button.clicked.connect(self.open_invoices)
        self.menu_totals_button = QPushButton("Totals")
        self.menu_totals_button.clicked.connect(lambda: self.open_totals("till"))
        self.menu_grand_totals_button = QPushButton("Grand Totals")
        self.menu_grand_totals_button.clicked.connect(lambda: self.open_totals("store"))
        self.menu_future_buttons = [
            self.menu_invoice_button, self.menu_totals_button, self.menu_grand_totals_button,
        ]
        buttons = {
            "Till": self.menu_till_button, "Invoices": self.menu_invoice_button,
            "Totals": self.menu_totals_button, "Grand Totals": self.menu_grand_totals_button,
            "Stock": self.menu_stock_button,
        }
        for index, label in enumerate(("Till", "Invoices", "Totals", "Grand Totals", "Stock")):
            button = buttons[label]
            button.setFont(QFont("Century Gothic", 24))
            button.setStyleSheet(
                "font-size: 28px; min-width: 240px; max-width: 240px; "
                "min-height: 252px; max-height: 252px;"
            )
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            if label not in ("Till", "Stock"):
                button.setEnabled(False)
            grid.addWidget(button, index // 3, index % 3)
        layout.addLayout(grid, 1)
        self.menu_status = QLabel()
        self.menu_status.setTextFormat(Qt.TextFormat.PlainText)
        self.menu_status.setWordWrap(True)
        layout.addWidget(self.menu_status)
        actions = QHBoxLayout()
        actions.addStretch()
        self.menu_logout_button = QPushButton("Logout")
        self.menu_logout_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.menu_logout_button.setStyleSheet(
            "background-color: #ff0000; font-size: 24px; min-width: 184px; max-width: 184px; "
            "min-height: 68px; max-height: 68px;"
        )
        self.menu_logout_button.setFixedSize(200, 72)
        self.menu_logout_button.clicked.connect(self.logout)
        actions.addWidget(self.menu_logout_button)
        layout.addLayout(actions)

    def show_menu(self):
        if self.operator is None:
            return
        if self.worker is not None:
            self.status.setText("Please wait for the current operation before returning to the menu.")
            return
        if self.screen.currentWidget() is self.till_page and (self.barcode.text() or self.barcode.rejecting_scan):
            self.status.setText("Complete or clear the barcode entry before returning to the menu.")
            return
        if (
            not self.items and self.pending_cash_sale is None and self.layaway_state["pending"] is None
            and self.layaway_state["active"] is None and self.till_mode != "payment"
        ):
            self.set_till_mode("choose")
        message = (
            "Return to Till to complete, void or hold the transaction and resolve any recovery before logging out."
            if (self.items or self.pending_cash_sale is not None or self.layaway_state["pending"] is not None
                or self.layaway_state["active"] is not None or self.till_mode == "payment")
            else ""
        )
        if self.operator.staff_session is None:
            message += " Staff reports require the updated store API."
        elif self.session_origin != (self.url.text(), self.token.text()):
            message += " Restore the original store connection or log out and scan your badge again."
        self.menu_status.setText(message.strip())
        self.update_report_buttons()
        self.screen.setCurrentWidget(self.menu_page)
        self.focus_barcode()

    def open_till(self):
        if self.operator is None:
            return
        self.screen.setCurrentWidget(self.till_page)
        if (
            self.till_mode == "choose" and self.pending_cash_sale is None
            and not self.sales_state_error and not self.layaway_blocked()
        ):
            self.status.setText("Select SALE. Cash refunds are not available yet.")
        self.focus_barcode()

    def open_stock(self):
        if self.operator is None or self.worker is not None:
            return
        dialog = PluDialog(self.url.text(), self.token.text(), self, read_only=True)
        self.open_menu_dialog(dialog)

    def update_report_buttons(self):
        available = (
            self.operator is not None and self.operator.staff_session is not None
            and self.session_origin == (self.url.text(), self.token.text())
        )
        self.menu_invoice_button.setEnabled(available)
        manager = available and self.operator is not None and self.operator.user_level >= 3
        self.menu_totals_button.setEnabled(manager)
        self.menu_grand_totals_button.setEnabled(manager)
        for button in self.menu_future_buttons:
            button.setToolTip("" if button.isEnabled() else "A store staff session and the required permission are needed.")

    def open_invoices(self):
        if not self.menu_invoice_button.isEnabled() or self.operator is None or self.operator.staff_session is None:
            return
        dialog = InvoiceDialog(self.url.text(), self.token.text(), self.operator.staff_session, self)
        self.open_menu_dialog(dialog)

    def open_totals(self, scope):
        button = self.menu_totals_button if scope == "till" else self.menu_grand_totals_button
        if not button.isEnabled() or self.operator is None or self.operator.staff_session is None:
            return
        dialog = TotalsDialog(self.url.text(), self.token.text(), self.operator.staff_session, scope, self)
        self.open_menu_dialog(dialog)

    def open_menu_dialog(self, dialog):
        previous = self.screen.currentWidget()
        dialog.setWindowFlags(Qt.WindowType.Widget)
        self.screen.addWidget(dialog)
        self.screen.setCurrentWidget(dialog)
        self.idle_dialog = dialog
        dialog.exec()
        self.idle_dialog = None
        if self.screen.currentWidget() is dialog:
            self.screen.setCurrentWidget(previous)
        self.screen.removeWidget(dialog)
        dialog.deleteLater()
        self.focus_barcode()

    def build_login_page(self):
        layout = QVBoxLayout(self.login_page)
        layout.setContentsMargins(8, 8, 8, 8)
        header, header_layout = screen_header("Login")
        title = QLabel("Till")
        title.setFont(QFont("Century Gothic", 18))
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_layout.insertWidget(1, title, 1)
        layout.addWidget(header)
        panel = QWidget()
        panel.setObjectName("loginPanel")
        panel.setStyleSheet("#loginPanel { border: 2px solid black; border-radius: 9px; background: white; }")
        panel_layout = QVBoxLayout(panel)
        panel_layout.addStretch(2)
        prompt = QLabel("Please Scan your Employee Card")
        prompt.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prompt.setFont(QFont("Century Gothic", 25))
        panel_layout.addWidget(prompt)
        self.login_input = ScanLineEdit()
        self.login_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.login_input.setMaxLength(51)
        self.login_input.setFixedSize(1, 1)
        self.login_input.setStyleSheet(
            "border: none; padding: 0; background: transparent; color: transparent; min-height: 0;"
        )
        self.login_input.returnPressed.connect(self.start_login)
        self.login_input.rejected_scan.connect(self.login_scan_rejected)
        panel_layout.addWidget(self.login_input, 0, Qt.AlignmentFlag.AlignCenter)
        self.login_status = QLabel()
        self.login_status.setTextFormat(Qt.TextFormat.PlainText)
        self.login_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.login_status.setWordWrap(True)
        self.login_status.setMinimumHeight(52)
        self.login_status.setStyleSheet("color: #a00000; font-size: 18px; font-weight: bold;")
        panel_layout.addWidget(self.login_status)
        panel_layout.addStretch(3)
        actions = QHBoxLayout()
        actions.addStretch()
        exit_button = QPushButton("Shutdown")
        exit_button.setStyleSheet(
            "background-color: #ff0000; font-size: 24px; min-width: 184px; max-width: 184px; "
            "min-height: 68px; max-height: 68px;"
        )
        exit_button.setFont(QFont("Century Gothic", 24))
        exit_button.setFixedSize(200, 72)
        exit_button.clicked.connect(self.close)
        exit_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        actions.addWidget(exit_button)
        panel_layout.addLayout(actions)
        layout.addWidget(panel, 1)

    def login_setup(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Store connection")
        dialog.resize(800, 360)
        root = QVBoxLayout(dialog)
        root.setContentsMargins(8, 8, 8, 8)
        root.addWidget(screen_header("Store connection")[0])
        layout = screen_panel(root)
        address = QLineEdit(self.url.text())
        token = QLineEdit(self.token.text())
        token.setEchoMode(QLineEdit.EchoMode.Password)
        form = QFormLayout()
        form.addRow("Store HTTPS address:", address)
        form.addRow("Till credential:", token)
        layout.addLayout(form)
        for text, field in (("Enter store address", address), ("Enter till credential", token)):
            button = QPushButton(text)
            button.clicked.connect(lambda checked=False, target=field: edit_with_keyboard(target, dialog))
            layout.addWidget(button)
        message = QLabel()
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setWordWrap(True)
        layout.addWidget(message)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        for standard, colour in (
            (QDialogButtonBox.StandardButton.Save, "#90ee90"),
            (QDialogButtonBox.StandardButton.Cancel, "#ff0000"),
        ):
            button = buttons.button(standard)
            set_button_colour(button, colour)
            action_button(button)

        def save():
            try:
                self.connection_store.save(address.text(), token.text())
            except (ConnectionStoreError, LookupError) as exc:
                message.setText(str(exc))
                return
            self.url.setText(address.text())
            self.token.setText(token.text())
            dialog.accept()

        buttons.accepted.connect(save)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()
        token.clear()
        dialog.deleteLater()
        self.focus_barcode()

    def start_login(self):
        if self.login_worker is not None:
            return
        barcode = self.login_input.text().strip()
        self.login_input.clear()
        if not barcode:
            self.login_status.setText("Scan your staff badge.")
            return
        self.login_status.setText("Checking badge with the store...")
        self.login_input.blocked = True
        self.login_result = None
        self.login_error = ""
        self.login_worker = LoginWorker(self.url.text(), self.token.text(), barcode, self)
        self.login_worker.succeeded.connect(self.login_succeeded)
        self.login_worker.failed.connect(self.login_failed)
        self.login_worker.finished.connect(self.login_finished)
        self.login_worker.start()

    def login_succeeded(self, user):
        self.login_result = user

    def login_failed(self, message):
        self.login_error = message
        self.login_status.setText(message)

    def login_finished(self):
        self.login_worker.deleteLater()
        self.login_worker = None
        if self.login_input.rejecting_scan:
            self.login_status.setText("Wait for the current scan to finish.")
            return
        self.finish_login()

    def login_scan_rejected(self):
        if self.login_worker is None:
            self.finish_login()
        else:
            self.login_status.setText("Scan not accepted while checking the badge.")

    def finish_login(self):
        self.login_input.blocked = False
        if self.login_result is not None:
            self.operator = self.login_result
            self.session_origin = (self.url.text(), self.token.text())
            self.last_activity = time.monotonic()
            self.login_result = None
            name = self.operator.first_name
            self.operator_label.setText(self.operator_label.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, 260))
            self.operator_label.setToolTip(name)
            self.menu_operator_label.setText(self.operator_label.text())
            self.menu_operator_label.setToolTip(name)
            self.login_status.clear()
            self.show_menu()
        else:
            if self.login_error:
                self.login_status.setText(self.login_error)
            self.login_input.setFocus()

    def logout(self):
        if (
            self.worker is not None or self.items or self.pending_cash_sale is not None
            or self.layaway_state["pending"] is not None or self.layaway_state["active"] is not None
            or self.till_mode == "payment"
        ):
            message = "Complete, void or hold the current transaction and resolve any recovery before logging out."
            self.status.setText(message)
            self.menu_status.setText(message)
            return
        if self.operator is not None and self.operator.staff_session and self.session_origin is not None:
            self.start_staff_worker(*self.session_origin, self.operator.staff_session, logout=True)
        self.operator = None
        self.session_origin = None
        self.operator_label.clear()
        self.operator_label.setToolTip("")
        self.menu_operator_label.clear()
        self.menu_operator_label.setToolTip("")
        self.menu_status.clear()
        self.barcode.clear()
        self.login_input.clear()
        self.login_status.clear()
        self.screen.setCurrentWidget(self.login_page)
        self.focus_barcode()

    def start_staff_worker(self, base_url, token, session, *, logout=False):
        worker = StaffSessionWorker(base_url, token, session, logout=logout, parent=self)
        self.staff_workers.add(worker)
        worker.failed.connect(lambda message: self.staff_session_error(worker, message))
        worker.finished.connect(lambda: self.staff_session_finished(worker))
        worker.start()

    def staff_session_error(self, worker, message):
        if worker.logout:
            message = f"Logged out locally, but the store could not confirm logout: {message} The session expires automatically."
        else:
            message = f"Staff session could not be refreshed: {message} Resolve any transaction before logging in again."
        self.login_status.setText(message)
        self.menu_status.setText(message)
        self.status.setText(message)

    def staff_session_finished(self, worker):
        self.staff_workers.discard(worker)
        worker.deleteLater()

    def refresh_staff_session(self):
        if (
            self.operator is None or self.operator.staff_session is None or self.staff_workers
            or self.session_origin is None or self.session_origin != (self.url.text(), self.token.text())
        ):
            return
        self.start_staff_worker(*self.session_origin, self.operator.staff_session)

    def set_till_mode(self, mode):
        self.till_mode = mode
        self.program_label.setText({"choose": "Till", "sale": "Till - SALE", "payment": "Till - PAYMENT"}[mode])
        self.keypad.set_target(self.barcode)
        self.set_busy(self.worker is not None)
        self.update_discount_buttons()
        self.barcode.setFocus()

    def update_action_buttons(self, busy):
        sale = self.till_mode == "sale"
        choosing = self.till_mode == "choose"
        labels = (
            ("SALE", "REFUND", "", "", "VOID", "", "", "") if choosing else
            ("MANAGER", "PLU ENQ", "PAYMENT", "BAG +1", "VOID", "COACH\nDISCOUNT", "NHS/PIC\nDISCOUNT", "QUANTITY")
            if sale else ("CARD", "CREDIT NOTE", "", "CASH", "REJECT", "", "VOUCHER", "")
        )
        colours = (
            ("#9acd32", "#add8e6", "white", "white", "#ff0000", "white", "white", "white")
            if choosing else
            ("#808080", "#ffff00", "#90ee90", "white", "#ff0000", "#ffa500", "#ffc0cb", "white")
            if sale else
            ("#add8e6", "#ffff00", "white", "#90ee90", "#ff0000", "white", "#ffc0cb", "white")
        )
        for index, button in enumerate(self.action_buttons):
            button.setText(labels[index])
            text_colour = "color: black;" if sale and index == 0 else ""
            button.setStyleSheet(f"background-color: {colours[index]}; min-height: 68px; max-height: 68px; {text_colour}")
        available = not busy and self.pending_cash_sale is None and not self.layaway_blocked()
        self.manager_button.setEnabled(choosing and available and not self.sales_state_error)
        self.plu_button.setEnabled(sale and available)
        self.cash_button.setEnabled(sale and available and not self.sales_state_error)
        self.carrier_bag_button.setEnabled(available and (sale or (not choosing and not self.sales_state_error)))
        self.clear_button.setEnabled(available)
        self.coach_party_button.setEnabled(sale and available)
        self.pic_button.setEnabled(sale and available)
        self.quantity_button.setEnabled(sale and available)
        self.plu_button.setToolTip("Cash refunds are not available yet." if choosing else "")
        self.quantity.setEnabled(sale and available)
        self.keypad.setEnabled(sale and available)
        self.button.setEnabled(sale and available)
        self.barcode.blocked = not sale or not available
        for button in (self.coach_party_button, self.pic_button):
            button.setCheckable(sale)

    def start_sale(self):
        if self.till_mode != "choose" or not self.manager_button.isEnabled():
            return
        self.pages.setCurrentIndex(0)
        self.set_till_mode("sale")
        self.status.setText("Scan or enter a barcode.")

    def payment_options(self):
        if not self.items:
            self.status.setText("Add an item before taking payment.")
            return
        self.pages.setCurrentIndex(0)
        self.set_till_mode("payment")
        self.status.setText("Select CASH. Card, voucher and credit-note payments are not available yet.")

    def open_plu(self):
        if self.worker is not None or self.pending_cash_sale is not None or self.layaway_blocked():
            return
        dialog = PluDialog(self.url.text(), self.token.text(), self)
        result = dialog.exec()
        selected = dialog.chosen
        dialog.deleteLater()
        if result == QDialog.DialogCode.Accepted and selected is not None:
            quantity = self.next_quantity()
            if quantity is not None:
                self.add_product(selected.barcode, quantity=quantity, expected_product_id=selected.id)
        else:
            self.barcode.setFocus()

    def bag_or_cash(self):
        if self.till_mode == "payment":
            self.begin_cash_payment()
        else:
            self.add_carrier_bag()

    def void_or_reject(self):
        if self.till_mode == "choose":
            self.show_menu()
        elif self.till_mode == "payment":
            self.set_till_mode("sale")
            self.status.setText("Payment selection cancelled. Basket retained; no cash taken.")
        elif self.layaway_state["active"] is not None:
            self.clear_basket()
        elif self.items:
            if QMessageBox.question(
                self, "Void transaction", "Discard this basket? No sale has been recorded.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            ) == QMessageBox.StandardButton.Yes:
                self.clear_basket()
        else:
            self.clear_basket()

    def enter_quantity(self):
        self.keypad.set_target(self.quantity)
        self.quantity.setFocus()
        self.quantity.selectAll()
        self.status.setText("Enter the next scan quantity (1-999), then ENTER. Manager item edits are not available yet.")

    def next_quantity(self):
        text = self.quantity.text()
        if not text.isascii() or not text.isdigit() or not 1 <= int(text) <= 999:
            self.status.setText("Enter a quantity from 1 to 999.")
            return None
        return int(text)

    def accept_quantity(self):
        if self.next_quantity() is not None:
            self.keypad.set_target(self.barcode)
            self.barcode.setFocus()
            self.status.setText(f"Next scan quantity: {self.quantity.text()}. Scan or enter a barcode.")

    def keypad_enter(self):
        if self.keypad.target is self.quantity:
            self.accept_quantity()
        else:
            self.add_barcode()

    def scan_rejected(self):
        self.scan_notice.setText("SCAN NOT ACCEPTED - wait for pricing/recovery or return to SALE, then scan again.")
        self.scan_notice.show()

    def item_details(self):
        row = self.table.currentRow()
        if row < 0:
            self.status.setText("Select a basket item on the Till tab first.")
            return
        labels = ("Barcode", "Description", "Concession", "Quantity", "Price", "Total", "Age check", "Till discount")
        details = "\n".join(f"{label}: {self.table.item(row, column).text()}" for column, label in enumerate(labels))
        QMessageBox.information(self, "Selected item", details)

    def load_layaways(self):
        try:
            self.layaway_state = validate_state(self.sale_store.load_layaways())
            self.layaway_saved_state = deepcopy(self.layaway_state)
            self.layaway_loaded = True
            self.layaway_state_error = False
            state = self.layaway_state
            self.last_layaway = parse_layaway(state["last"]) if state["last"] is not None else None
            if self.pending_cash_sale is not None or self.sales_state_error:
                return
            if state["active"] is not None:
                self.set_till_mode("sale")
                self.show_quote(saved_quote(state["active"]["quote"]))
                self.status.setText(
                    f"Recalled layaway {state['active']['layaway']['number']} restored. "
                    "Use the original store connection to continue, hold again or cancel."
                )
            if state["pending"] is not None:
                if state["pending"]["quote"] is not None:
                    self.show_quote(saved_quote(state["pending"]["quote"]))
                self.status.setText("A layaway action needs recovery. Do not save or recall it again; select Recover layaway.")
        except (SaleStoreError, LookupError) as exc:
            self.layaway_state_error = True
            self.status.setText(str(exc))

    def layaway_blocked(self):
        return self.layaway_state_error or self.layaway_state["pending"] is not None

    def save_layaways(self, state):
        try:
            self.sale_store.save_layaways(validate_state(state), expected=self.layaway_saved_state)
        except SaleStoreError:
            self.layaway_state_error = True
            raise
        self.layaway_saved_state = deepcopy(state)
        self.layaway_state_error = False

    def hold_transaction(self):
        self.begin_layaway("hold", quote=self.last_quote)

    def manage_layaways(self):
        if self.worker is not None or self.pending_cash_sale is not None or self.layaway_blocked():
            return
        if self.items or self.layaway_state["active"] is not None:
            self.status.setText("Hold or cancel the current transaction before recalling another layaway.")
            return
        dialog = LayawayDialog(self.url.text(), self.token.text(), self)
        result = dialog.exec()
        chosen = dialog.chosen
        dialog.deleteLater()
        if result == QDialog.DialogCode.Accepted and chosen is not None:
            self.begin_layaway(chosen[0], layaway_id=chosen[1])

    def cancel_recalled_layaway(self):
        active = self.layaway_state["active"]
        if active is None or self.worker is not None or self.pending_cash_sale is not None or self.layaway_blocked():
            return
        if QMessageBox.question(
            self, "Cancel recalled layaway",
            f"Cancel {active['layaway']['number']} and discard the recalled basket? "
            "No sale or refund will be recorded.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) == QMessageBox.StandardButton.Yes:
            self.begin_layaway("cancel", layaway_id=active["layaway"]["id"])

    def begin_layaway(self, action, **fields):
        if (
            self.worker is not None or self.pending_cash_sale is not None
            or self.sales_state_error or self.layaway_blocked()
        ):
            return
        if action == "recall" and self.items:
            self.status.setText("Hold or clear the current basket before recalling a layaway.")
            return
        try:
            pending = pending_action(
                self.url.text(), self.token.text(), action, active=self.layaway_state["active"], **fields,
            )
            new_state = {**self.layaway_state, "pending": pending}
            self.save_layaways(new_state)
        except (LookupError, SaleStoreError) as exc:
            self.status.setText(f"{exc} Layaway request not sent; keep the basket.")
            self.set_busy(False)
            return
        self.layaway_state = new_state
        self.recover_layaway()

    def recover_layaway(self):
        if self.worker is not None or self.pending_cash_sale is not None:
            return
        if not self.layaway_loaded:
            self.load_layaways()
            self.set_busy(False)
            return
        try:
            self.save_layaways(self.layaway_state)
        except SaleStoreError as exc:
            self.status.setText(str(exc))
            return
        self.layaway_state_error = False
        pending = self.layaway_state["pending"]
        if pending is None:
            self.status.setText("Layaway recovery data saved. Continue the transaction.")
            self.set_busy(False)
            return
        self.layaway_rejected = False
        self.layaway_completed_action = None
        self.status.setText("Saving or recovering layaway action... Keep the goods until confirmed.")
        self.set_busy(True)
        self.worker = LayawayWorker(self.url.text(), self.token.text(), pending, self)
        self.worker.succeeded.connect(self.layaway_accepted)
        self.worker.rejected.connect(self.layaway_not_applied)
        self.worker.failed.connect(self.layaway_error)
        self.worker.finished.connect(self.layaway_finished)
        self.worker.start()

    def layaway_accepted(self, held: Layaway):
        pending = self.layaway_state["pending"]
        action = pending["payload"]["action"]
        active = None
        if action == "recall":
            active = {
                "store_url": pending["store_url"], "till_key": pending["till_key"],
                "layaway": held.data, "quote": held.data["recalled_quote"],
            }
        elif action == "cancel":
            current = self.layaway_state["active"]
            active = current if current is not None and current["layaway"]["id"] != held.id else None
        new_state = {**self.layaway_state, "pending": None, "active": active, "last": held.data}
        try:
            self.save_layaways(new_state)
        except SaleStoreError as exc:
            self.status.setText(f"Store confirmed {held.number}, but {exc} Recover the action before continuing.")
            return
        self.layaway_state = new_state
        self.last_layaway = held
        self.layaway_completed_action = action

    def layaway_not_applied(self, error: LayawayRejected):
        self.layaway_rejected = True
        self.status.setText(
            f"Layaway action was not applied. {error} Discard the rejected action to continue; the basket is retained."
        )

    def layaway_error(self, message):
        self.status.setText(f"{message} Layaway outcome is unknown. Select Recover layaway; do not repeat the action.")

    def layaway_finished(self):
        self.worker.deleteLater()
        self.worker = None
        action = self.layaway_completed_action
        self.layaway_completed_action = None
        if action == "hold":
            self.clear_basket()
            self.print_layaway()
        elif action == "recall":
            current = saved_quote(self.layaway_state["active"]["quote"])
            self.set_till_mode("sale")
            self.show_quote(current)
            previous = self.last_layaway.quote
            changes = quote_changes(previous, current)
            self.status.setText(
                f"Layaway {self.last_layaway.number} recalled. "
                f"Saved total £{previous.total:.2f}; current total £{current.total:.2f}. "
                + ("Prices/promotions or product details changed; review the basket." if changes else "Prices checked.")
            )
            if changes:
                QMessageBox.information(
                    self, "Layaway prices checked", self.status.text() + "\n\n" + "\n".join(changes),
                )
        elif action == "cancel":
            if self.layaway_state["active"] is None:
                self.clear_basket()
            self.status.setText(f"Layaway {self.last_layaway.number} cancelled. No sale or refund recorded.")
        elif self.status.text().startswith("Saving or recovering layaway action..."):
            self.layaway_error("The layaway request failed unexpectedly. Contact admin.")
        self.set_busy(self.worker is not None)

    def discard_layaway_action(self):
        if self.worker is not None or not self.layaway_rejected or self.layaway_state["pending"] is None:
            return
        new_state = {**self.layaway_state, "pending": None}
        try:
            self.save_layaways(new_state)
        except SaleStoreError as exc:
            self.status.setText(str(exc))
            return
        self.layaway_state = new_state
        self.layaway_rejected = False
        self.status.setText("Rejected layaway action discarded. Basket retained; no sale recorded.")
        self.set_busy(False)

    def print_layaway(self, *, reprint=False):
        if self.worker is not None or self.last_layaway is None:
            return
        self.status.setText(f"Layaway {self.last_layaway.number} saved. Sending goods slip...")
        self.set_busy(True)
        self.worker = SlipPrintWorker(self.last_layaway, self, reprint=reprint)
        self.worker.succeeded.connect(self.slip_sent)
        self.worker.failed.connect(self.slip_error)
        self.worker.finished.connect(self.slip_finished)
        self.worker.start()

    def slip_sent(self, substituted):
        warning = self.last_layaway.data["snapshot"]["store"].get("receipt_logo_error")
        self.status.setText(
            f"Layaway {self.last_layaway.number} goods slip sent. No payment taken."
            + (" Unsupported printer characters replaced with '?'; view the original slip." if substituted else "")
            + (f" {warning}" if isinstance(warning, str) else "")
        )

    def slip_error(self, message):
        self.status.setText(
            f"Layaway {self.last_layaway.number} is saved. {message} "
            "View/reprint the last layaway; do not save it again."
        )

    def slip_finished(self):
        self.worker.deleteLater()
        self.worker = None
        if self.status.text().endswith("Sending goods slip..."):
            self.slip_error("Slip sending failed unexpectedly. Contact admin.")
        self.set_busy(False)
        self.barcode.setFocus()

    def view_last_layaway(self):
        if self.last_layaway is not None:
            self.view_document(
                f"Layaway {self.last_layaway.number}", self.last_layaway.text,
                self.last_layaway.data["snapshot"]["store"],
            )

    def load_sales_state(self):
        try:
            self.pending_cash_sale = self.sale_store.load_pending()
            self.last_receipt = self.sale_store.load_receipt()
            if self.pending_cash_sale is not None:
                pending = self.pending_cash_sale
                self.set_till_mode("sale")
                self.show_quote(parse_basket_quote(
                    pending["quote"], pending["payload"]["items"],
                    discount=pending["payload"].get("discount"),
                ))
                self.status.setText(
                    "A cash sale needs recovery. Do not take cash again or start another sale. "
                    "Restore the original connection and select Recover cash sale."
                )
        except (SaleStoreError, LookupError) as exc:
            self.sales_state_error = True
            self.status.setText(
                str(exc) + (" A cash sale needs recovery; select Recover cash sale."
                            if self.pending_cash_sale is not None else "")
            )

    def begin_cash_payment(self):
        if (
            self.worker is not None or self.pending_cash_sale is not None
            or self.sales_state_error or self.layaway_blocked()
        ):
            return
        if not self.items or self.last_quote is None:
            self.status.setText("Add an item before taking cash.")
            return
        self.payment_requested = True
        self.review_checkout()

    def show_cash_dialog(self):
        if self.checkout_quote is None:
            return
        age_verified = False
        if any(item.age_restricted for item in self.checkout_quote.items):
            ages = sorted({item.minimum_age for item in self.checkout_quote.items if item.minimum_age is not None})
            unknown = any(item.age_restricted and item.minimum_age is None for item in self.checkout_quote.items)
            details = ""
            if ages:
                details += "Minimum ages: " + ", ".join(f"{age}+" for age in ages) + ".\n"
            if unknown:
                details += "Some items have no minimum age recorded; check their requirements.\n"
            answer = QMessageBox.question(
                self, "Age-restricted items",
                details + "Have you completed the required age check for all age-restricted items?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self.set_till_mode("sale")
                self.status.setText("Cash payment cancelled: age check not confirmed.")
                return
            age_verified = True
        dialog = CashDialog(self.checkout_quote.total, self)
        result = dialog.exec()
        payments = list(dialog.payments)
        dialog.deleteLater()
        if result != QDialog.DialogCode.Accepted:
            self.set_till_mode("sale")
            self.status.setText("Cash payment cancelled. No sale was recorded.")
            self.barcode.setFocus()
            return
        try:
            new_pending = pending_sale(
                self.url.text(), self.token.text(), self.checkout_quote, payments, age_verified,
            )
            active = self.layaway_state["active"]
            if active is not None:
                check_connection(self.url.text(), self.token.text(), active)
                new_pending["payload"]["layaway"] = active_reference(active)
        except LookupError as exc:
            self.status.setText(f"{exc} Sale not sent; return any received cash.")
            return
        self.pending_cash_sale = new_pending
        self.recover_cash_sale()

    def recover_cash_sale(self):
        if self.worker is not None or self.pending_cash_sale is None:
            return
        try:
            self.sale_store.save_pending(self.pending_cash_sale)
        except SaleStoreError as exc:
            self.status.setText(f"{exc} Sale request not sent; retain or return the entered cash.")
            self.set_busy(False)
            return
        self.sale_rejected = False
        self.receipt_to_print = None
        self.status.setText("Recording or recovering cash sale... Do not take cash again.")
        self.set_busy(True)
        self.worker = SaleWorker(self.url.text(), self.token.text(), self.pending_cash_sale, self)
        self.worker.succeeded.connect(self.sale_completed)
        self.worker.rejected.connect(self.sale_not_recorded)
        self.worker.failed.connect(self.sale_error)
        self.worker.finished.connect(self.sale_finished)
        self.worker.start()

    def sale_completed(self, receipt: SaleReceipt):
        self.last_receipt = receipt
        recalled = "layaway" in self.pending_cash_sale["payload"]
        try:
            self.sale_store.complete(receipt, self.pending_cash_sale["payload"])
        except SaleStoreError as exc:
            self.status.setText(
                f"Sale {receipt.receipt_number} is recorded, but local recovery data could not be updated. "
                f"{exc} Recover this sale before continuing."
            )
            return
        self.pending_cash_sale = None
        self.sales_state_error = False
        if recalled:
            self.layaway_state["active"] = None
            self.layaway_saved_state = deepcopy(self.layaway_state)
        self.receipt_to_print = receipt

    def sale_not_recorded(self, error: SaleRejected):
        self.sale_rejected = True
        self.status.setText(
            f"Sale not recorded. {error} Return any received cash before discarding this rejected attempt."
        )

    def sale_error(self, message: str):
        self.status.setText(
            f"{message} Sale status is not confirmed. Select Recover cash sale; do not take cash again."
        )

    def sale_finished(self):
        self.worker.deleteLater()
        self.worker = None
        if self.receipt_to_print is not None:
            receipt = self.receipt_to_print
            self.receipt_to_print = None
            self.clear_basket()
            self.set_busy(False)
            self.send_receipt(receipt)
        else:
            if self.status.text().startswith("Recording or recovering cash sale..."):
                self.sale_error("The sale request failed unexpectedly. Contact admin.")
            self.set_busy(False)

    def discard_rejected_sale(self):
        if self.worker is not None or self.pending_cash_sale is None or not self.sale_rejected:
            return
        answer = QMessageBox.question(
            self, "Discard rejected sale",
            "The store confirmed that this attempt did not record a sale. "
            "Have you returned any received cash?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.sale_store.clear_pending(self.pending_cash_sale["payload"]["request_id"])
        except SaleStoreError as exc:
            self.status.setText(str(exc))
            return
        self.pending_cash_sale = None
        self.sale_rejected = False
        if self.layaway_state["active"] is None:
            self.clear_basket()
            self.status.setText("Rejected cash sale discarded. Start a new basket.")
        else:
            self.checkout_quote = None
            self.status.setText("Rejected cash attempt discarded. Recalled layaway retained; review prices again.")
        self.set_busy(False)

    def send_receipt(self, receipt: SaleReceipt, *, reprint=False):
        if self.worker is not None:
            return
        if not reprint:
            self.change_due.setText(f"CHANGE DUE: £{receipt.change:.2f}")
            self.change_due.show()
            self.pages.setCurrentIndex(0)
        self.status.setText(
            f"Sale {receipt.receipt_number} recorded. Change: £{receipt.change:.2f}. Sending receipt..."
        )
        self.set_busy(True)
        self.worker = PrintWorker(receipt, self, reprint=reprint)
        self.worker.succeeded.connect(self.receipt_sent)
        self.worker.failed.connect(self.receipt_error)
        self.worker.finished.connect(self.receipt_finished)
        self.worker.start()

    def reprint_receipt(self):
        if self.last_receipt is not None:
            self.send_receipt(self.last_receipt, reprint=True)

    def receipt_sent(self, substituted: bool):
        receipt = self.last_receipt
        logo_warning = receipt.data["store"].get("receipt_logo_error")
        self.status.setText(
            f"Sale {receipt.receipt_number} recorded. Change: £{receipt.change:.2f}. "
            "Receipt sent to the Windows default printer."
            + (" Unsupported printer characters were replaced with '?'; view the original receipt on screen."
               if substituted else "")
            + (f" {logo_warning}" if isinstance(logo_warning, str) else "")
        )

    def receipt_error(self, message: str):
        self.status.setText(f"Sale is recorded. {message} View or reprint the last receipt; do not record the sale again.")

    def receipt_finished(self):
        self.worker.deleteLater()
        self.worker = None
        if self.status.text().endswith("Sending receipt..."):
            self.receipt_error("Receipt sending failed unexpectedly. Contact admin.")
        self.set_busy(False)
        self.barcode.setFocus()

    def view_last_receipt(self):
        if self.last_receipt is None:
            return
        self.view_document(
            f"Receipt {self.last_receipt.receipt_number}", self.last_receipt.text, self.last_receipt.data["store"],
        )

    def view_document(self, title, receipt_text, store):
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(title)
        root = QVBoxLayout(dialog)
        root.setContentsMargins(8, 8, 8, 8)
        root.addWidget(screen_header(title)[0])
        layout = screen_panel(root)
        logo_warning = store.get("receipt_logo_error")
        try:
            image = logo_image(store.get("receipt_logo"))
        except ReceiptPrintError as exc:
            self.status.setText(str(exc))
            logo_warning = str(exc)
            image = None
        if isinstance(logo_warning, str):
            warning = QLabel(logo_warning)
            warning.setTextFormat(Qt.TextFormat.PlainText)
            warning.setWordWrap(True)
            layout.addWidget(warning)
        elif image is None:
            layout.addWidget(QLabel("No logo was saved with this receipt. Check the store logo and sync for new sales."))
        paper = QWidget()
        paper.setObjectName("receiptPaper")
        paper_width = round(80 * dialog.logicalDpiX() / 25.4)
        printable_width = round(paper_width * 72 / 80)
        side_margin = (paper_width - printable_width) // 2
        paper.setFixedWidth(paper_width)
        paper.setStyleSheet(
            "QWidget#receiptPaper { background-color: white; }"
            "QLabel { background-color: white; color: black; }"
        )
        paper_layout = QVBoxLayout(paper)
        paper_layout.setContentsMargins(side_margin, 12, paper_width - printable_width - side_margin, 12)
        paper_layout.setSpacing(0)
        scroll = QScrollArea()
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(paper)
        layout.addWidget(scroll)
        actions = QHBoxLayout()
        actions.addStretch()
        close = QPushButton("CLOSE")
        set_button_colour(close, "#ffff00")
        close.clicked.connect(dialog.close)
        action_row(actions, (close,))
        layout.addLayout(actions)
        if image is not None:
            logo = QLabel()
            pixmap = QPixmap.fromImage(image)
            logo_width = max(1, round(image.width() / 576 * printable_width))
            pixmap = pixmap.scaledToWidth(logo_width, Qt.TransformationMode.SmoothTransformation)
            logo.setPixmap(pixmap)
            logo.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            paper_layout.addWidget(logo)
        text = QLabel(receipt_text)
        text.setObjectName("receiptText")
        text.setTextFormat(Qt.TextFormat.PlainText)
        text.setWordWrap(True)
        text.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        font = QFont("Courier New", 10)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        text.setFont(font)
        paper_layout.addWidget(text)
        text.ensurePolished()
        column_width = printable_width - 2
        font.setPointSizeF(font.pointSizeF() * column_width / text.fontMetrics().horizontalAdvance("0" * 48))
        text.setFont(font)
        # Font substitution and hinting can round the actual cell width upwards.
        while text.fontMetrics().horizontalAdvance("0" * 48) > column_width:
            font.setPointSizeF(font.pointSizeF() - 0.1)
            text.setFont(font)
        text.setFixedWidth(text.fontMetrics().horizontalAdvance("0" * 48) + 1)
        paper_layout.setAlignment(text, Qt.AlignmentFlag.AlignHCenter)
        paper.adjustSize()
        dialog.resize(500, 650)
        dialog.show()

    def load_connection(self):
        try:
            saved = self.connection_store.load()
        except ConnectionStoreError as exc:
            self.status.setText(str(exc))
            self.login_status.setText(str(exc))
            return
        if saved is not None:
            self.url.setText(saved[0])
            self.token.setText(saved[1])
            self.status.setText("Saved connection loaded. Scan a barcode.")

    def save_connection(self):
        try:
            self.connection_store.save(self.url.text(), self.token.text())
        except (ConnectionStoreError, LookupError) as exc:
            self.status.setText(str(exc))
            return
        self.status.setText("Connection saved for this Windows user.")

    def forget_connection(self):
        try:
            self.connection_store.forget()
        except ConnectionStoreError as exc:
            self.status.setText(str(exc))
            return
        self.url.clear()
        self.token.clear()
        self.status.setText("Saved connection removed. Enter connection details to continue.")

    def add_barcode(self):
        if (
            self.worker is not None or self.pending_cash_sale is not None
            or self.layaway_blocked() or self.till_mode != "sale"
        ):
            self.barcode.clear()
            self.scan_rejected()
            return
        barcode = self.barcode.text().strip()
        if not barcode:
            self.status.setText("Enter a barcode.")
            return
        if barcode.upper().startswith("EM"):
            self.barcode.clear()
            self.scan_notice.setText("Employee badge not accepted here. Log out to sign in; manager approval is not available yet.")
            self.scan_notice.show()
            return
        quantity = self.next_quantity()
        if quantity is not None:
            self.scan_notice.hide()
            self.add_product(barcode, quantity=quantity)

    def add_carrier_bag(self):
        self.add_product(CARRIER_BAG_BARCODE)

    def add_product(self, barcode, *, quantity=1, expected_product_id=None):
        if self.worker is not None or self.pending_cash_sale is not None or self.layaway_blocked():
            return
        items = [dict(item) for item in self.items]
        for item in items:
            if item["barcode"] == barcode:
                if item["quantity"] + quantity > 999:
                    self.status.setText("A product quantity cannot exceed 999.")
                    return
                item["quantity"] += quantity
                break
        else:
            if len(items) >= 100:
                self.status.setText("A basket may contain at most 100 different barcodes.")
                return
            items.append({"barcode": barcode, "quantity": quantity})
        if expected_product_id is not None:
            next(item for item in items if item["barcode"] == barcode)["expected_product_id"] = expected_product_id
        self.start_quote(items, discount=self.discount)
        self.adding_product = self.worker is not None

    def toggle_discount(self, mode):
        self.update_discount_buttons()
        self.start_quote(
            [dict(item) for item in self.items], discount=None if self.discount == mode else mode,
        )

    def toggle_pic_discount(self):
        self.toggle_discount("pic")

    def toggle_coach_party_discount(self):
        self.toggle_discount("coach_party")

    def update_discount_buttons(self):
        self.pic_button.setChecked(self.discount == "pic")
        self.coach_party_button.setChecked(self.discount == "coach_party")

    def remove_selected(self):
        row = self.table.currentRow()
        if row < 0:
            self.status.setText("Select an item to remove.")
            return
        items = [dict(item) for item in self.items]
        if items[row]["quantity"] > 1:
            items[row]["quantity"] -= 1
        else:
            items.pop(row)
        self.start_quote(items, discount=self.discount)

    def refresh_prices(self):
        self.start_quote([dict(item) for item in self.items], discount=self.discount)

    def review_checkout(self):
        if self.worker is not None:
            return
        if not self.items or self.last_quote is None:
            self.status.setText("Add an item before reviewing checkout.")
            return
        self.start_quote(
            [dict(item) for item in self.items], discount=self.discount, checkout=True,
        )

    def clear_basket(self):
        if self.worker is not None or self.pending_cash_sale is not None or self.layaway_blocked():
            return
        if self.layaway_state["active"] is not None:
            self.cancel_recalled_layaway()
            return
        self.items = []
        self.discount = None
        self.last_quote = None
        self.checkout_quote = None
        self.checkout_previous_quote = None
        self.update_discount_buttons()
        self.table.setRowCount(0)
        self.subtotal.setText("Subtotal: £0.00")
        self.promotions.setText("Promotions: none")
        self.till_discount_label.setText("Till discount: none")
        self.total.setText("Total: £0.00")
        self.total_items.setText("Items: 0")
        self.quantity.setText("1")
        self.barcode.clear()
        self.scan_notice.hide()
        self.change_due.hide()
        self.set_till_mode("choose")
        self.status.setText("Basket cleared. Select SALE. Cash refunds are not available yet.")
        self.barcode.setFocus()

    def start_quote(self, items, *, discount=None, checkout=False):
        if self.worker is not None or self.pending_cash_sale is not None or self.layaway_blocked():
            return
        active = self.layaway_state["active"]
        if active is not None:
            try:
                check_connection(self.url.text(), self.token.text(), active)
            except LookupError as exc:
                self.payment_requested = False
                self.status.setText(str(exc))
                return
        self.checkout_quote = None
        self.checkout_requested = checkout
        self.checkout_previous_quote = (self.checkout_previous_quote or self.last_quote) if checkout else None
        self.quote_succeeded = False
        self.adding_product = False
        self.status.setText("Checking checkout prices..." if checkout else "Updating basket...")
        self.set_busy(True)
        self.keypad.set_target(self.barcode)
        self.barcode.setFocus()
        self.worker = QuoteWorker(self.url.text(), self.token.text(), items, self, discount=discount)
        self.worker.succeeded.connect(self.show_quote)
        self.worker.failed.connect(self.show_error)
        self.worker.finished.connect(self.quote_finished)
        self.worker.start()

    def show_quote(self, quote: BasketQuote):
        self.last_quote = quote
        self.quote_succeeded = True
        self.items = [{"barcode": line.barcode, "quantity": line.quantity} for line in quote.items]
        self.discount = quote.till_discount.mode if quote.till_discount is not None else None
        self.update_discount_buttons()
        discount_lines = {item.barcode: item for item in quote.till_discount.items} if quote.till_discount else {}
        self.table.setRowCount(len(quote.items))
        for row, line in enumerate(quote.items):
            values = (
                line.barcode, line.description, line.concession_name, str(line.quantity),
                f"£{line.unit_price:.2f}", f"£{line.line_total:.2f}",
                "Yes" if line.age_restricted else "No",
                (
                    f"-£{discount_lines[line.barcode].discount:.2f} "
                    f"({discount_lines[line.barcode].percent:g}% x {discount_lines[line.barcode].quantity})"
                    if line.barcode in discount_lines else ""
                ),
            )
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))
        self.subtotal.setText(f"Subtotal: £{quote.subtotal:.2f}")
        promotion_text = ", ".join(f"{p.name}: -£{p.discount:.2f}" for p in quote.promotions)
        self.promotions.setText(f"Promotions: {promotion_text or 'none'}")
        self.till_discount_label.setText(
            f"Till discount: {quote.till_discount.name}: -£{quote.till_discount.discount:.2f}"
            if quote.till_discount is not None else "Till discount: none"
        )
        self.total.setText(f"Total: £{quote.total:.2f}")
        self.total_items.setText(f"Items: {sum(line.quantity for line in quote.items)}")
        self.change_due.hide()
        self.status.setText("Basket quoted by store. Prices may change; not valid for payment.")
        self.barcode.clear()
        active = self.layaway_state["active"]
        if active is not None and self.pending_cash_sale is None:
            self.layaway_state["active"] = {**active, "quote": quote_data(quote)}
            try:
                self.save_layaways(self.layaway_state)
            except SaleStoreError as exc:
                self.layaway_state_error = True
                self.checkout_quote = None
                self.status.setText(f"{exc} Select Recover layaway to save the recalled basket changes.")
                self.set_busy(self.worker is not None)

    def show_error(self, message: str):
        self.checkout_quote = None
        self.quote_succeeded = False
        self.status.setText(f"{message} Basket not updated; displayed prices may be out of date.")

    def quote_finished(self):
        if self.status.text() in ("Updating basket...", "Checking checkout prices..."):
            self.status.setText("Basket update failed unexpectedly. Contact admin.")
        checkout_quote = self.last_quote if self.checkout_requested and self.quote_succeeded else None
        previous_quote = self.checkout_previous_quote
        payment_requested = self.payment_requested
        self.payment_requested = False
        self.checkout_requested = False
        if self.quote_succeeded and self.adding_product:
            self.quantity.setText("1")
        self.adding_product = False
        self.worker.deleteLater()
        self.worker = None
        self.set_busy(False)
        if checkout_quote is not None and previous_quote is not None:
            if checkout_quote.total != previous_quote.total:
                answer = QMessageBox.question(
                    self,
                    "Checkout total changed",
                    f"Previous total: £{previous_quote.total:.2f}\n"
                    f"Updated total: £{checkout_quote.total:.2f}\n\n"
                    "Accept the updated total?\n"
                    "This confirms prices only; a sale is recorded separately.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    self.set_till_mode("sale")
                    self.status.setText(
                        "Updated total not confirmed. Review checkout again to continue. "
                        "No sale was recorded."
                    )
                    self.barcode.setFocus()
                    return
            self.checkout_quote = checkout_quote
            self.checkout_previous_quote = None
            self.status.setText(
                f"Checkout reviewed at £{checkout_quote.total:.2f}. "
                "No sale was recorded."
            )
        self.barcode.selectAll()
        self.barcode.setFocus()
        if payment_requested and self.checkout_quote is not None:
            if not self.layaway_blocked():
                self.show_cash_dialog()

    def set_busy(self, busy):
        active = self.layaway_state["active"]
        self.active_layaway_label.setText(
            f"Recalled layaway: {active['layaway']['number']} (this till)" if active is not None else "",
        )
        self.active_layaway_label.setVisible(active is not None)
        self.clear_button.setText("Cancel recalled basket" if active is not None else "Clear basket")
        for widget in (
            self.button, self.remove_button, self.refresh_button, self.clear_button,
            self.table,
            self.pic_button, self.coach_party_button, self.carrier_bag_button,
            self.checkout_button,
        ):
            widget.setEnabled(not busy and self.pending_cash_sale is None and not self.layaway_blocked())
        for widget in (self.url, self.token):
            widget.setEnabled(not busy)
        available = not busy and self.pending_cash_sale is None and not self.sales_state_error and not self.layaway_blocked()
        self.cash_button.setEnabled(available)
        self.hold_button.setEnabled(available and bool(self.items))
        self.layaways_button.setEnabled(available and self.layaway_state["active"] is None)
        self.cancel_layaway_button.setEnabled(available and self.layaway_state["active"] is not None)
        self.recover_layaway_button.setEnabled(
            not busy and self.pending_cash_sale is None and self.layaway_blocked(),
        )
        self.discard_layaway_button.setEnabled(
            not busy and self.pending_cash_sale is None
            and self.layaway_state["pending"] is not None and self.layaway_rejected,
        )
        self.view_layaway_button.setEnabled(self.last_layaway is not None)
        self.reprint_layaway_button.setEnabled(not busy and self.last_layaway is not None)
        self.recover_sale_button.setEnabled(not busy and self.pending_cash_sale is not None)
        self.discard_sale_button.setEnabled(not busy and self.pending_cash_sale is not None and self.sale_rejected)
        self.view_receipt_button.setEnabled(self.last_receipt is not None)
        self.reprint_button.setEnabled(not busy and self.last_receipt is not None)
        self.update_action_buttons(busy)

    def connection_changed(self):
        self.checkout_quote = None
        self.checkout_previous_quote = None
        if self.pending_cash_sale is not None:
            self.status.setText("A cash sale needs recovery. Restore its original connection; do not take cash again.")
        elif self.layaway_state["pending"] is not None or self.layaway_state["active"] is not None:
            self.status.setText("A layaway is pending/recalled. Restore its original store address and till credential.")
        elif self.items:
            self.status.setText("Connection changed. Refresh basket prices before continuing.")
        if self.operator is not None:
            self.update_report_buttons()

    def closeEvent(self, event):
        if self.login_worker is not None:
            self.login_status.setText("Please wait for the badge check to finish before closing.")
            event.ignore()
            return
        if self.staff_workers:
            self.login_status.setText("Please wait for the staff session request before closing.")
            self.status.setText("Please wait for the staff session request before closing.")
            event.ignore()
            return
        if self.worker is not None:
            self.status.setText("Please wait for the lookup to finish before closing.")
            event.ignore()
            return
        if (
            self.layaway_state_error and self.layaway_loaded
            and self.layaway_state["active"] is not None and self.layaway_state["pending"] is None
        ):
            self.status.setText("Save recalled basket recovery data with Recover layaway before closing.")
            event.ignore()
            return
        if self.idle_dialog is not None:
            if self.idle_dialog.worker is not None:
                self.idle_dialog.status.setText("Wait for the current operation to finish before closing.")
                event.ignore()
                return
            self.idle_dialog.reject()
        super().closeEvent(event)


def main():
    windowed = "--windowed" in sys.argv[1:]
    setup = "--setup" in sys.argv[1:]
    qt_args = [sys.argv[0], *(arg for arg in sys.argv[1:] if arg not in ("--windowed", "--setup"))]
    app = QApplication(qt_args)
    app.setApplicationVersion(__version__)
    window = MainWindow()
    if setup:
        window.login_setup()
        return 0
    if windowed:
        window.show()
    else:
        window.showFullScreen()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
