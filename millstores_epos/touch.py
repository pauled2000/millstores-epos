from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QLineEdit,
    QPushButton, QVBoxLayout, QWidget,
)


class ScanLineEdit(QLineEdit):
    rejected_scan = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.blocked = False
        self.rejecting_scan = False
        self.keypad_only = False

    def keyPressEvent(self, event):
        # Consume the whole rejected scan even if the request finishes mid-scan.
        printable = bool(event.text()) and event.text().isprintable()
        if self.blocked or self.rejecting_scan or (self.keypad_only and printable):
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if not self.keypad_only:
                    self.clear()
                self.rejecting_scan = False
                self.rejected_scan.emit()
            elif printable:
                self.rejecting_scan = True
            event.accept()
            return
        super().keyPressEvent(event)


class NumericKeypad(QWidget):
    submitted = Signal()

    def __init__(self, target: QLineEdit, parent=None, *, decimal=False):
        super().__init__(parent)
        self.target = target
        self.keys: dict[str, QPushButton] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        grid = QGridLayout()
        for index, text in enumerate(("7", "8", "9", "4", "5", "6", "1", "2", "3", "0", ".", "00")):
            button = self.make_button(text)
            button.clicked.connect(lambda checked=False, value=text: self.target.insert(value))
            grid.addWidget(button, index // 3, index % 3)
        layout.addLayout(grid)
        actions = QHBoxLayout()
        delete = self.make_button("DEL")
        enter = self.make_button("ENTER")
        delete.clicked.connect(lambda: self.target.backspace())
        enter.clicked.connect(self.submitted.emit)
        actions.addWidget(delete)
        actions.addWidget(enter)
        layout.addLayout(actions)
        self.keys["."].setEnabled(decimal)

    def make_button(self, text):
        button = QPushButton(text)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setAutoDefault(False)
        button.setMinimumSize(72, 50)
        self.keys[text] = button
        return button

    def set_target(self, target: QLineEdit):
        self.target = target


class TouchKeyboard(QDialog):
    def __init__(self, target: QLineEdit, parent=None, *, title="Enter connection details"):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(960, 540)
        layout = QVBoxLayout(self)
        self.value = QLineEdit(target.text())
        self.value.setMaxLength(target.maxLength())
        self.value.setEchoMode(target.echoMode())
        layout.addWidget(self.value)
        grid = QGridLayout()
        self.letter_keys = []
        for row, letters in enumerate(("1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm", ".:/-_@")):
            for column, letter in enumerate(letters):
                button = QPushButton(letter)
                button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                button.setAutoDefault(False)
                button.setMinimumHeight(50)
                button.clicked.connect(lambda checked=False, key=button: self.value.insert(key.text()))
                grid.addWidget(button, row, column)
                if letter.isalpha():
                    self.letter_keys.append(button)
        layout.addLayout(grid)
        actions = QHBoxLayout()
        for text, handler in (
            ("SHIFT", self.shift), ("SPACE", lambda: self.value.insert(" ")),
            ("DEL", self.value.backspace), ("CLEAR", self.value.clear),
        ):
            button = QPushButton(text)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(handler)
            actions.addWidget(button)
        layout.addLayout(actions)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.value.returnPressed.connect(self.accept)
        self.value.setFocus()

    def shift(self):
        for button in self.letter_keys:
            text = button.text()
            button.setText(text.upper() if text.islower() else text.lower())


def edit_with_keyboard(target: QLineEdit, parent: QWidget, *, title="Enter connection details"):
    dialog = TouchKeyboard(target, parent, title=title)
    if dialog.exec() == QDialog.DialogCode.Accepted:
        target.setText(dialog.value.text())
    dialog.deleteLater()
