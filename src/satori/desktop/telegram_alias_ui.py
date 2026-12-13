"""Explicit, foreground controls for private Telegram contact labels."""

# ruff: noqa: RUF001 - Russian owner-facing text.
from uuid import UUID

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from satori.application.assistant.telegram_contact_aliases import (
    AliasResult,
    label_forms,
    owner_label,
)
from satori.desktop.telegram_runtime import TelegramRuntimeController

_STATUS = {
    "listed": "Сохранённые имена этого аккаунта.",
    "saved": "Имя сохранено для выбранного чата.",
    "removed": "Привязка удалена.",
    "conflict": "Имя или его форма уже заняты. Удали прежнюю привязку либо выбери другое имя.",
    "limit": "Список полон. Удали ненужное имя.",
    "unavailable": "Не удалось проверить привязку. Проверь аккаунт и выбранный чат.",
}


class TelegramAliasesPanel(QWidget):
    def __init__(self, controller: TelegramRuntimeController) -> None:
        super().__init__()
        self.controller = controller
        self.last: AliasResult | None = None
        self.toggle = QPushButton("Мои имена контактов")
        self.toggle.setCheckable(True)
        self.body = QWidget()
        self.body.hide()
        self.edit = QLineEdit()
        self.edit.setMaxLength(64)
        self.edit.setPlaceholderText("Как ты называешь выбранного собеседника?")
        self.save_button = QPushButton("Запомнить для выбранного чата")
        self.names = QComboBox()
        self.names.setAccessibleName("Мои имена и привязанные чаты")
        self.delete_button = QPushButton("Удалить выбранную привязку")
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.toggle)
        outer.addWidget(self.body)
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        for widgets in ((self.edit, self.save_button), (self.names, self.delete_button)):
            row = QHBoxLayout()
            for widget in widgets:
                row.addWidget(widget)
            body.addLayout(row)
        body.addWidget(self.status)
        self.edit.textEdited.connect(self._show_forms)
        self.toggle.toggled.connect(self._toggle)
        self.save_button.clicked.connect(self._save)
        self.delete_button.clicked.connect(self._forget)

    def _toggle(self, expanded: bool) -> None:
        self.body.setVisible(expanded)
        if expanded:
            self.controller.manage_alias("list")

    def _show_forms(self, text: str) -> None:
        try:
            forms = sorted(label_forms(text))
        except ValueError:
            forms = []
        self.status.setText("В вопросе можно написать " + ", ".join(forms) if forms else "")

    def _save(self) -> None:
        try:
            label = owner_label(self.edit.text())
        except ValueError:
            self.status.setText("Введи имя из букв, например Андрей или Миша с работы.")
            return
        self.controller.manage_alias("bind", label=label)

    def _forget(self) -> None:
        ident = self.names.currentData()
        if isinstance(ident, str):
            self.controller.manage_alias("forget", binding_id=UUID(ident))

    def refresh(self, foreground: bool) -> None:
        controller = self.controller
        available = foreground and controller.task_account_binding is not None
        self.toggle.setEnabled(available)
        if not available:
            self.toggle.setChecked(False)
            self.edit.clear()
            self.names.clear()
            self.status.clear()
            self.last = None
            return
        result = controller.alias_result
        if result is not self.last and result is not None:
            self.names.clear()
            for entry in result.aliases:
                self.names.addItem(f"{entry.label} → {entry.title}", str(entry.binding_id))
            self.status.setText(_STATUS[result.status])
            if result.status == "saved":
                self.edit.clear()
            self.last = result
        self.edit.setEnabled(controller.read_enabled and not controller.busy)
        self.save_button.setEnabled(self.edit.isEnabled())
        self.delete_button.setEnabled(controller.list_enabled and self.names.count() > 0)
