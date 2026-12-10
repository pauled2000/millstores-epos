from PySide6.QtCore import QSize, QThread, Qt, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QListView, QListWidget, QListWidgetItem, QPushButton, QScroller, QStackedWidget,
    QStyle, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from .api import LookupError, SearchConcession, SearchPage, SearchProduct, search_concessions, search_products
from .touch import action_row, edit_with_keyboard, screen_header, screen_panel, set_button_colour


class SearchWorker(QThread):
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, base_url, token, mode, page, query, concession_id, parent=None):
        super().__init__(parent)
        self.base_url, self.token = base_url, token
        self.mode, self.page, self.query, self.concession_id = mode, page, query, concession_id

    def run(self):
        try:
            if self.mode == "concessions":
                result = search_concessions(self.base_url, self.token, self.page)
            else:
                result = search_products(self.base_url, self.token, self.query, self.concession_id, self.page)
            self.succeeded.emit(result)
        except LookupError as exc:
            self.failed.emit(str(exc))


class PluDialog(QDialog):
    def __init__(self, base_url: str, token: str, parent=None, *, read_only=False):
        super().__init__(parent)
        self.base_url, self.token = base_url, token
        self.read_only = read_only
        self.worker: SearchWorker | None = None
        self.mode = "products"
        self.page = 1
        self.has_more = False
        self.rows: list[SearchProduct | SearchConcession] = []
        self.concession: SearchConcession | None = None
        self.chosen: SearchProduct | None = None
        self.setWindowTitle("Stock Enquiry" if read_only else "PLU Enquiry")
        self.resize(960, 680)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.addWidget(screen_header(self.windowTitle())[0])
        layout = screen_panel(root)
        self.concession_label = QLabel("Concession: All")
        self.concession_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.concession_label)
        filters = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setMaxLength(100)
        self.query.setPlaceholderText("Description or barcode")
        self.keyboard = QPushButton("ENTER TEXT")
        self.keyboard.clicked.connect(
            lambda: edit_with_keyboard(self.query, self, title="PLU search"),
        )
        self.choose_concession = QPushButton("CHOOSE CONCESSION")
        self.choose_concession.clicked.connect(self.open_concessions)
        self.clear_concession = QPushButton("ALL")
        self.clear_concession.clicked.connect(self.reset_concession)
        filters.addWidget(self.query, 1)
        for button in (self.keyboard, self.choose_concession, self.clear_concession):
            filters.addWidget(button)
        layout.addLayout(filters)
        self.table = QTableWidget(0, 5 if read_only else 4)
        self.table.setHorizontalHeaderLabels(
            ["Barcode", "Description", "Price", "Concession", "Reference"]
            if read_only else ["Barcode", "Description", "Price", "Concession"]
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(48)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self.update_buttons)
        QScroller.grabGesture(self.table.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        self.concession_grid = QListWidget()
        self.concession_grid.setViewMode(QListView.ViewMode.IconMode)
        self.concession_grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.concession_grid.setMovement(QListView.Movement.Static)
        self.concession_grid.setWrapping(True)
        self.concession_grid.setWordWrap(True)
        self.concession_grid.setIconSize(QSize(96, 64))
        self.concession_grid.setGridSize(QSize(130, 120))
        self.concession_grid.setSpacing(2)
        self.concession_grid.itemSelectionChanged.connect(self.update_buttons)
        QScroller.grabGesture(self.concession_grid.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        self.results = QStackedWidget()
        self.results.addWidget(self.table)
        self.results.addWidget(self.concession_grid)
        layout.addWidget(self.results, 1)
        if self.read_only:
            note = QLabel("Catalogue enquiry only: stock quantities are not available.")
            note.setWordWrap(True)
            layout.addWidget(note)
        self.status = QLabel("Enter a description or barcode, or choose a concession.")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.search = QPushButton("SEARCH")
        self.previous = QPushButton("PREVIOUS")
        self.next = QPushButton("NEXT")
        self.accept_button = QPushButton("ACCEPT")
        self.back = QPushButton("EXIT")
        for button, colour in (
            (self.previous, "#add8e6"), (self.next, "#add8e6"),
            (self.accept_button, "#90ee90"),
        ):
            set_button_colour(button, colour)
        self.search.clicked.connect(lambda: self.load_page("products", 1))
        self.query.returnPressed.connect(lambda: self.load_page("products", 1))
        self.query.textChanged.connect(self.search_changed)
        self.previous.clicked.connect(lambda: self.load_page(self.mode, self.page - 1))
        self.next.clicked.connect(lambda: self.load_page(self.mode, self.page + 1))
        self.accept_button.clicked.connect(self.choose)
        self.back.clicked.connect(self.back_or_exit)
        action_row(actions, (self.search, self.previous, self.next, self.accept_button, self.back))
        layout.addLayout(actions)
        self.update_buttons()

    def open_concessions(self):
        self.load_page("concessions", 1)

    def reset_concession(self):
        self.concession = None
        self.concession_label.setText("Concession: All")
        self.mode = "products"
        self.clear_results()
        self.status.setText("Enter a description or barcode, or choose a concession.")

    def search_changed(self):
        if self.mode == "products":
            self.clear_results()

    def clear_results(self):
        self.rows = []
        self.has_more = False
        self.page = 1
        self.table.setRowCount(0)
        self.concession_grid.clear()
        self.results.setCurrentWidget(self.concession_grid if self.mode == "concessions" else self.table)
        self.update_buttons()

    def load_page(self, mode: str, page: int):
        if self.worker is not None:
            return
        query = self.query.text().strip()
        if mode == "products" and not query and self.concession is None:
            self.status.setText("Enter a description or barcode, or choose a concession.")
            return
        self.mode, self.page, self.has_more = mode, page, False
        self.rows = []
        self.table.setRowCount(0)
        self.concession_grid.clear()
        self.results.setCurrentWidget(self.concession_grid if mode == "concessions" else self.table)
        self.status.setText("Searching the store...")
        self.worker = SearchWorker(
            self.base_url, self.token, mode, page, query,
            self.concession.id if self.concession is not None else None, self,
        )
        self.worker.succeeded.connect(self.show_results)
        self.worker.failed.connect(self.status.setText)
        self.worker.finished.connect(self.finished_search)
        self.update_buttons()
        self.worker.start()

    def show_results(self, result: SearchPage):
        self.rows, self.page, self.has_more = result.items, result.page, result.has_more
        self.results.setCurrentWidget(self.concession_grid if self.mode == "concessions" else self.table)
        self.table.setRowCount(len(self.rows) if self.mode == "products" else 0)
        self.concession_grid.clear()
        logo_error = False
        for index, row in enumerate(self.rows):
            if isinstance(row, SearchProduct):
                values = (row.barcode, row.description, f"£{row.selling_price:.2f}", row.concession_name)
                if self.read_only:
                    values += (row.reference if row.reference is not None else "Unavailable",)
            else:
                pixmap = QPixmap()
                loaded = row.logo is not None and pixmap.loadFromData(row.logo, "JPEG")
                logo_error = logo_error or row.logo_error or (row.logo is not None and not loaded)
                icon = QIcon(pixmap) if loaded else self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
                item = QListWidgetItem(icon, row.name)
                item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
                item.setToolTip(row.name)
                self.concession_grid.addItem(item)
                continue
            for column, value in enumerate(values):
                self.table.setItem(index, column, QTableWidgetItem(value))
        if not self.rows:
            self.status.setText("No results found.")
        elif self.read_only and self.mode == "products":
            self.status.setText(f"Page {self.page}.")
        else:
            self.status.setText(
                f"Page {self.page}. Select {'a concession' if self.mode == 'concessions' else 'an item'} and press ACCEPT."
            )
        if logo_error:
            self.status.setText(self.status.text() + " Some concession logos are unavailable. Contact admin.")

    def finished_search(self):
        if self.worker is None:
            self.status.setText("Search worker was lost unexpectedly. Contact admin.")
            return
        if self.status.text() == "Searching the store...":
            self.status.setText("Search failed unexpectedly. Contact admin.")
        self.worker.deleteLater()
        self.worker = None
        self.update_buttons()

    def update_buttons(self):
        idle = self.worker is None
        for button in (self.search, self.keyboard, self.choose_concession, self.clear_concession):
            button.setEnabled(idle)
        self.query.setEnabled(idle)
        self.previous.setEnabled(idle and self.page > 1)
        self.next.setEnabled(idle and self.has_more)
        index = self.concession_grid.currentRow() if self.mode == "concessions" else self.table.currentRow()
        self.accept_button.setEnabled(
            idle and 0 <= index < len(self.rows)
            and (not self.read_only or isinstance(self.rows[index], SearchConcession))
        )
        self.back.setText("REJECT" if self.mode == "concessions" else "EXIT")
        set_button_colour(self.back, "#ffc0cb" if self.mode == "concessions" else "#ffff00")

    def choose(self):
        index = self.concession_grid.currentRow() if self.mode == "concessions" else self.table.currentRow()
        if self.worker is not None or not 0 <= index < len(self.rows):
            return
        item = self.rows[index]
        if isinstance(item, SearchConcession):
            self.concession = item
            self.concession_label.setText(f"Concession: {item.name}")
            self.mode = "products"
            self.clear_results()
            self.status.setText("Enter a description or barcode, or press SEARCH for this concession.")
        elif not self.read_only:
            self.chosen = item
            super().accept()

    def back_or_exit(self):
        if self.mode == "concessions" and self.worker is None:
            self.mode = "products"
            self.clear_results()
            self.status.setText("Enter a description or barcode, or choose a concession.")
        else:
            self.reject()

    def reject(self):
        if self.worker is not None:
            self.status.setText("Wait for the store search to finish before closing.")
            return
        super().reject()

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
            return
        super().closeEvent(event)
