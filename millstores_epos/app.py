import sys
from copy import deepcopy
from decimal import Decimal

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QFont, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QMainWindow, QMessageBox,
    QPushButton, QScrollArea, QScroller, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from . import __version__
from .api import (
    BasketQuote, CARRIER_BAG_BARCODE, LayawayRejected, LookupError,
    SaleRejected, parse_basket_quote, quote_basket,
)
from .connection_store import ConnectionStore, ConnectionStoreError
from .touch import NumericKeypad, ScanLineEdit, edit_with_keyboard
from .plu import PluDialog
from .receipt_printer import ReceiptPrintError, logo_image, print_receipt
from .sales import MAX_MONEY, SaleReceipt, SaleStore, SaleStoreError, cash_amount, pending_sale, record_sale
from .sales import quote_data
from .layaways import (
    Layaway, active_reference, check_connection, list_layaways, parse_layaway,
    pending_action, perform_action, quote_changes, saved_quote, validate_state,
)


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
        layout = QVBoxLayout(self)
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
        self.cancel_hold = QPushButton("Cancel layaway")
        close = QPushButton("Close")
        self.previous.clicked.connect(lambda: self.load_page(self.page - 1))
        self.next.clicked.connect(lambda: self.load_page(self.page + 1))
        self.recall.clicked.connect(lambda: self.choose("recall"))
        self.cancel_hold.clicked.connect(lambda: self.choose("cancel"))
        close.clicked.connect(self.reject)
        for button in (self.previous, self.next, self.recall, self.cancel_hold, close):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            actions.addWidget(button)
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
        layout = QVBoxLayout(self)
        total_label = QLabel(f"Sale total: £{total:.2f}")
        total_label.setFont(QFont("Century Gothic", 24, QFont.Weight.Bold))
        layout.addWidget(total_label)
        layout.addWidget(QLabel("Handle cash manually. Card payments are not supported."))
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
        add = QPushButton("Add cash amount")
        remove = QPushButton("Remove selected entry")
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
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Record cash sale")
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setAutoDefault(False)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setAutoDefault(False)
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
        self.till_mode = "sale"
        self.adding_product = False
        self.setWindowTitle(f"Millstores EPOS v{__version__} - Cash Sales")
        self.resize(1024, 768)
        self.setFont(QFont("Century Gothic", 11))
        self.setStyleSheet("""
            QMainWindow { background: #f4f4f4; color: black; }
            QPushButton {
                min-height: 48px; min-width: 72px; font-size: 18px; color: black;
                background: white; border: 2px solid #333; border-radius: 10px;
            }
            QPushButton:pressed { border-color: red; }
            QPushButton:checked { border: 3px solid #a00000; font-weight: bold; }
            QPushButton:disabled { color: #777; border-color: #aaa; }
            QLineEdit { min-height: 40px; font-size: 20px; color: black; background: white; }
            QTableWidget { color: black; background: white; font-size: 16px; }
            QTableWidget::item:selected { background: #c9e7ff; color: black; }
            QScrollBar:vertical { width: 40px; }
            QScrollBar:horizontal { height: 40px; }
            QTabBar::tab { min-height: 44px; min-width: 150px; }
        """)
        container = QWidget()
        self.setCentralWidget(container)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(8, 8, 8, 8)
        header = QHBoxLayout()
        self.program_label = QLabel("Till - SALE")
        self.program_label.setFont(QFont("Century Gothic", 18, QFont.Weight.Bold))
        header.addWidget(self.program_label)
        header.addStretch()
        header.addWidget(QLabel("TEST TILL - staff login not yet available"))
        self.version_label = QLabel(f"v{__version__}")
        header.addWidget(self.version_label)
        layout.addLayout(header)
        body = QHBoxLayout()
        self.pages = QTabWidget()
        basket_page = QWidget()
        basket_layout = QVBoxLayout(basket_page)
        basket_layout.setContentsMargins(0, 4, 0, 0)
        self.pages.addTab(basket_page, "Till")
        tools_page = QWidget()
        tools_layout = QVBoxLayout(tools_page)
        tools_scroll = QScrollArea()
        tools_scroll.setWidgetResizable(True)
        tools_scroll.setWidget(tools_page)
        QScroller.grabGesture(tools_scroll.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        self.pages.addTab(tools_scroll, "Receipts / Setup")
        self.pages.currentChanged.connect(self.focus_barcode)

        self.url = QLineEdit()
        self.url.setPlaceholderText("https://store.example")
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("Individual till credential")
        self.url.textChanged.connect(self.connection_changed)
        self.token.textChanged.connect(self.connection_changed)
        config = QFormLayout()
        config.addRow("Store HTTPS address:", self.url)
        config.addRow("Till credential:", self.token)
        tools_layout.addLayout(config)
        keyboard_actions = QHBoxLayout()
        for text, field in (("Enter store address", self.url), ("Enter till credential", self.token)):
            button = QPushButton(text)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda checked=False, target=field: edit_with_keyboard(target, self))
            keyboard_actions.addWidget(button)
        tools_layout.addLayout(keyboard_actions)
        settings_actions = QHBoxLayout()
        self.save_connection_button = QPushButton("Save connection")
        self.forget_connection_button = QPushButton("Forget saved connection")
        self.save_connection_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.forget_connection_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.save_connection_button.clicked.connect(self.save_connection)
        self.forget_connection_button.clicked.connect(self.forget_connection)
        settings_actions.addWidget(self.save_connection_button)
        settings_actions.addWidget(self.forget_connection_button)
        tools_layout.addLayout(settings_actions)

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
        self.plu_button = QPushButton("PLU ENQ")
        self.plu_button.clicked.connect(self.open_plu)
        self.action_buttons = (
            self.manager_button, self.plu_button, self.cash_button, self.carrier_bag_button,
            self.clear_button, self.coach_party_button, self.pic_button, self.quantity_button,
        )
        for index, button in enumerate(self.action_buttons):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setMinimumHeight(64)
            actions.addWidget(button, index % 4, index // 4)
        side = QVBoxLayout()
        side.setContentsMargins(0, 0, 0, 0)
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
            self.remove_button, self.refresh_button, self.checkout_button, self.exit_button,
        )):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            tools.addWidget(button, index // 2, index % 2)
        tools_layout.addLayout(tools)
        tools_layout.addStretch()
        self.load_connection()
        self.load_sales_state()
        self.load_layaways()
        self.set_busy(False)
        self.focus_barcode()

    def focus_barcode(self):
        self.barcode.setFocus()

    def set_till_mode(self, mode):
        self.till_mode = mode
        self.program_label.setText("Till - PAYMENT" if mode == "payment" else "Till - SALE")
        self.keypad.set_target(self.barcode)
        self.set_busy(self.worker is not None)
        self.update_discount_buttons()
        self.barcode.setFocus()

    def update_action_buttons(self, busy):
        sale = self.till_mode == "sale"
        labels = (
            ("MANAGER", "PLU ENQ", "PAYMENT", "BAG +1", "VOID", "COACH\nDISCOUNT", "NHS/PIC\nDISCOUNT", "QUANTITY")
            if sale else ("CARD", "CREDIT NOTE", "", "CASH", "REJECT", "", "VOUCHER", "")
        )
        colours = ("#c0c0c0", "#ffff80", "#90ee90", "white", "#ff8080", "#ffbf70", "#ffb6c1", "#e0ffff")
        for index, button in enumerate(self.action_buttons):
            button.setText(labels[index])
            button.setStyleSheet(f"background-color: {colours[index]}; min-height: 64px;")
        available = not busy and self.pending_cash_sale is None and not self.layaway_blocked()
        self.manager_button.setEnabled(False)
        self.plu_button.setEnabled(sale and available)
        self.cash_button.setEnabled(sale and available and not self.sales_state_error)
        self.carrier_bag_button.setEnabled(available and (sale or not self.sales_state_error))
        self.clear_button.setEnabled(available)
        self.coach_party_button.setEnabled(sale and available)
        self.pic_button.setEnabled(sale and available)
        self.quantity_button.setEnabled(sale and available)
        self.quantity.setEnabled(sale and available)
        self.keypad.setEnabled(sale and available)
        self.button.setEnabled(sale and available)
        self.barcode.blocked = not sale or not available
        for button in (self.coach_party_button, self.pic_button):
            button.setCheckable(sale)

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
        if self.till_mode == "payment":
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
            answer = QMessageBox.question(
                self, "Age-restricted items",
                "Have you completed the required age check for all age-restricted items?",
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
        layout = QVBoxLayout(dialog)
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
            self.scan_notice.setText("Employee badge not accepted - staff login and manager approval are not implemented yet.")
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
        self.change_due.hide()
        self.set_till_mode("sale")
        self.status.setText("Basket cleared.")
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
        for widget in (self.url, self.token, self.save_connection_button, self.forget_connection_button):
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

    def closeEvent(self, event):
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
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setApplicationVersion(__version__)
    window = MainWindow()
    window.showFullScreen()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
