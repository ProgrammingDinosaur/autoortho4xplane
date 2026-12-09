"""Categorized settings workspace with search.

Two views: the essential categories only (the default, for most users), or
every category. Searching always looks through every category.
"""

from dataclasses import dataclass

from PySide6.QtCore import Signal, Qt
from PySide6.QtWidgets import (
    QAbstractButton,
    QCheckBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)


@dataclass
class CategoryEntry:
    name: str
    page: QWidget
    searchable_text: str = ""
    essential: bool = False


class SettingsPage(QWidget):
    restore_defaults_requested = Signal(str)
    show_all_changed = Signal(bool)

    def __init__(self, apply_button, revert_button, restart_label, parent=None):
        super().__init__(parent)
        self.entries: list[CategoryEntry] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        title_row = QHBoxLayout()
        title = QLabel("Settings")
        title.setProperty("textRole", "pageTitle")
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search settings…")
        self.search_edit.setAccessibleName("Search settings")
        self.show_all_check = QCheckBox("Show &all settings")
        self.show_all_check.setToolTip(
            "Off: only the settings most people need. AutoOrtho sizes the "
            "rest for this PC. On: every category."
        )
        title_row.addWidget(title)
        title_row.addStretch()
        title_row.addWidget(self.search_edit)
        title_row.addWidget(self.show_all_check)
        root.addLayout(title_row)

        body = QHBoxLayout()
        self.category_list = QListWidget()
        self.category_list.setObjectName("settingsCategoryList")
        self.category_list.setSpacing(1)
        self.category_list.setMinimumWidth(180)
        self.category_list.setAccessibleName("Settings categories")
        self.stack = QStackedWidget()
        self.empty_page = QWidget()
        empty_layout = QVBoxLayout(self.empty_page)
        empty_layout.addStretch()
        self.empty_label = QLabel(
            "No settings match your search. Try a broader term."
        )
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setProperty("textRole", "secondary")
        empty_layout.addWidget(self.empty_label)
        empty_layout.addStretch()
        self.stack.addWidget(self.empty_page)
        body.addWidget(self.category_list)
        body.addWidget(self.stack, 1)
        root.addLayout(body, 1)

        footer = QHBoxLayout()
        restart_label.setParent(self)
        apply_button.setParent(self)
        revert_button.setParent(self)
        footer.addWidget(restart_label)
        footer.addStretch()
        footer.addWidget(revert_button)
        footer.addWidget(apply_button)
        root.addLayout(footer)

        self.search_edit.textChanged.connect(self._refresh_categories)
        self.category_list.currentRowChanged.connect(
            self._show_category_row
        )
        self.show_all_check.toggled.connect(self._show_all_toggled)

    def add_category(
        self,
        name,
        widgets,
        *,
        recommendation="",
        numeric_bindings=(),
        restore_defaults=True,
        essential=False,
    ):
        page_content = QWidget()
        content_layout = QVBoxLayout(page_content)
        content_layout.setContentsMargins(8, 8, 8, 8)
        if recommendation:
            recommendation_label = QLabel(recommendation)
            recommendation_label.setWordWrap(True)
            recommendation_label.setProperty("validationState", "info")
            content_layout.addWidget(recommendation_label)
        if numeric_bindings:
            exact_group = QGroupBox("Exact Values")
            exact_form = QFormLayout(exact_group)
            for label, slider, scale, suffix in numeric_bindings:
                if scale == 1:
                    spin = QSpinBox()
                    spin.setRange(slider.minimum(), slider.maximum())
                    spin.setValue(slider.value())
                else:
                    spin = QDoubleSpinBox()
                    spin.setDecimals(2)
                    spin.setRange(
                        slider.minimum() / scale,
                        slider.maximum() / scale,
                    )
                    spin.setValue(slider.value() / scale)
                spin.setSuffix(suffix)
                spin.setProperty(
                    "boundSliderObjectName",
                    slider.objectName(),
                )
                self._bind_slider(slider, spin, scale)
                exact_form.addRow(label, spin)
            content_layout.addWidget(exact_group)
        for widget in widgets:
            if widget is None:
                continue
            widget.setParent(page_content)
            content_layout.addWidget(widget)
        content_layout.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        scroll.setWidget(page_content)

        wrapper = QWidget()
        wrapper_layout = QVBoxLayout(wrapper)
        category_header = QHBoxLayout()
        heading = QLabel(name)
        heading.setProperty("textRole", "sectionTitle")
        restore = QPushButton("Restore Category Defaults")
        restore.setVisible(bool(restore_defaults))
        restore.clicked.connect(
            lambda checked=False, category=name: (
                self.restore_defaults_requested.emit(category)
            )
        )
        category_header.addWidget(heading)
        category_header.addStretch()
        category_header.addWidget(restore)
        wrapper_layout.addLayout(category_header)
        wrapper_layout.addWidget(scroll, 1)

        search_parts = [name, recommendation]
        for widget in widgets:
            if widget is None:
                continue
            if hasattr(widget, "text"):
                search_parts.append(str(widget.text()))
            if widget.toolTip():
                search_parts.append(widget.toolTip())
            search_parts.extend(
                child.text() for child in widget.findChildren(QLabel)
            )
            # Check boxes and buttons carry their own text, not a QLabel.
            search_parts.extend(
                child.text() for child in widget.findChildren(QAbstractButton)
            )
            search_parts.extend(
                child.toolTip()
                for child in widget.findChildren(QWidget)
                if child.toolTip()
            )
        text = " ".join(search_parts).lower()
        self.entries.append(
            CategoryEntry(
                name, wrapper, searchable_text=text, essential=bool(essential)
            )
        )
        self.stack.addWidget(wrapper)
        self._refresh_categories()

    def select_category(self, name):
        aliases = {
            "Paths & Storage": "Setup & Storage",
            "Imagery Quality": "Imagery",
            "Dynamic Zoom": "Imagery",
            "Prefetching": "Streaming",
            "Performance": "Streaming",
            "Compression & Pipeline": "Advanced",
            "Flight Data": "Connections & Integrations",
            "Diagnostics": "Logging & Reports",
            "Platform & Mounting": "Advanced",
        }
        name = aliases.get(name, name)
        entry = next((e for e in self.entries if e.name == name), None)
        if entry is not None and not entry.essential and not self.show_all:
            # Asking for a category means wanting to see it.
            self.set_show_all(True)
        for row in range(self.category_list.count()):
            item = self.category_list.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == name:
                self.category_list.setCurrentRow(row)
                return True
        if self.search_edit.text():
            self.search_edit.clear()
            return self.select_category(name)
        return False

    def _refresh_categories(self):
        current_name = ""
        current = self.category_list.currentItem()
        if current is not None:
            current_name = current.data(Qt.ItemDataRole.UserRole)
        query = self.search_edit.text().strip().lower()
        self.category_list.blockSignals(True)
        self.category_list.clear()
        for entry in self.entries:
            if query and query not in entry.searchable_text:
                continue
            if not query and not self.show_all and not entry.essential:
                continue
            item = QListWidgetItem(entry.name)
            item.setData(Qt.ItemDataRole.UserRole, entry.name)
            self.category_list.addItem(item)
        self.category_list.blockSignals(False)
        if self.category_list.count() == 0:
            self.stack.setCurrentWidget(self.empty_page)
            return
        target = 0
        for row in range(self.category_list.count()):
            if (
                self.category_list.item(row).data(
                    Qt.ItemDataRole.UserRole
                )
                == current_name
            ):
                target = row
                break
        self.category_list.setCurrentRow(target)
        self._show_category_row(target)

    def _show_category_row(self, row):
        item = self.category_list.item(row)
        if item is None:
            return
        name = item.data(Qt.ItemDataRole.UserRole)
        entry = next(
            (entry for entry in self.entries if entry.name == name),
            None,
        )
        if entry is not None:
            self.stack.setCurrentWidget(entry.page)

    def category_names(self):
        return [entry.name for entry in self.entries]

    @property
    def show_all(self):
        return self.show_all_check.isChecked()

    def set_show_all(self, show_all):
        self.show_all_check.setChecked(bool(show_all))

    def _show_all_toggled(self, checked):
        self._refresh_categories()
        self.show_all_changed.emit(bool(checked))

    def visible_category_names(self):
        return [
            self.category_list.item(row).data(Qt.ItemDataRole.UserRole)
            for row in range(self.category_list.count())
        ]

    @staticmethod
    def _bind_slider(slider, spin, scale):
        def slider_changed(value):
            target = value / scale
            if spin.value() != target:
                blocked = spin.blockSignals(True)
                spin.setValue(target)
                spin.blockSignals(blocked)

        def spin_changed(value):
            target = round(value * scale)
            if slider.value() != target:
                slider.setValue(target)

        slider.valueChanged.connect(slider_changed)
        spin.valueChanged.connect(spin_changed)
