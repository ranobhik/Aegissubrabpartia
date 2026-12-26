"""Find and replace in the open document, without changing unrelated ASS fields."""
from bisect import bisect_left

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QCompleter, QDialog, QFormLayout,
                               QHBoxLayout, QLabel, QPushButton, QVBoxLayout)

from subtitles import actor_names, matches, replacements


def input_box():
    box = QComboBox()
    box.setEditable(True)
    box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumContentsLength(12)
    box.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
    box.completer().setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
    return box


class ReplaceDialog(QDialog):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.rows = editor.selected_rows()
        self.setWindowTitle('Найти и заменить · Rabpartia')
        self.setMinimumWidth(500)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.field = QComboBox()
        self.field.addItems(['Текст реплик', 'Актёр'])
        form.addRow('Где искать', self.field)
        self.query = input_box()
        self.new = input_box()
        self.new.lineEdit().setPlaceholderText('Оставьте пустым, чтобы удалить совпадение')
        form.addRow('Найти', self.query)
        form.addRow('Заменить на', self.new)
        self.case = QCheckBox('Учитывать регистр')
        self.exact = QCheckBox()
        options = QHBoxLayout()
        options.addWidget(self.case)
        options.addWidget(self.exact)
        layout.addLayout(options)
        self.raw = QCheckBox('Искать также в командах и тегах ASS')
        self.selection = QCheckBox(f'Только в выделенных строках ({len(self.rows)})')
        self.selection.setEnabled(bool(self.rows))
        layout.addWidget(self.raw)
        layout.addWidget(self.selection)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setMinimumHeight(54)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        for title, slot in [('Найти далее', self.next_hit), ('Заменить', self.replace_one),
                            ('Заменить всё', self.replace_all), ('Закрыть', self.reject)]:
            button = QPushButton(title)
            button.setAutoDefault(False)
            button.clicked.connect(slot)
            if title == 'Найти далее':
                button.setDefault(True)
            if title == 'Заменить всё':
                button.setObjectName('primary')
            buttons.addWidget(button)
        self.field.currentIndexChanged.connect(self.configure)
        self.query.editTextChanged.connect(self.reset)
        for box in (self.case, self.exact, self.raw, self.selection):
            box.toggled.connect(self.reset)
        self.configure()
        self.query.setEditText(editor.search.text())
        self.query.setFocus()
        self.query.lineEdit().selectAll()

    def configure(self):
        actor = self.field.currentIndex() == 1
        self.key = 'name' if actor else 'text'
        self.exact.setText('Имя целиком' if actor else 'Слово целиком')
        self.exact.setChecked(actor)
        self.raw.setVisible(not actor)
        self.raw.setChecked(False)
        self.populate()
        self.reset()

    def populate(self):
        names = actor_names(self.editor.lines) if self.key == 'name' else []
        for box in (self.query, self.new):
            box.clear()
            box.addItems(names)
            box.setCurrentIndex(-1)
            box.setEditText('')
        if names and self.editor.row >= 0:
            self.query.setEditText(self.editor.lines[self.editor.row].name)

    def reset(self):
        self.hits = None
        self.index = -1
        self.status.setText('Введите запрос и нажмите «Найти далее».')

    def scan(self):
        query = self.query.currentText()
        if not query:
            self.status.setText('Введите, что нужно найти.')
            return False
        if self.hits is None:
            rows = self.rows if self.selection.isChecked() else range(len(self.editor.lines))
            self.hits = matches(self.editor.lines, rows, self.key, query,
                                self.case.isChecked(), self.exact.isChecked(), self.raw.isChecked())
        if not self.hits:
            self.status.setText('Совпадений не найдено.')
        return bool(self.hits)

    def next_hit(self):
        if self.scan():
            self.show_hit(self.index + 1)

    def show_hit(self, index):
        self.index = index % len(self.hits)
        row, start, end = self.hits[self.index]
        self.editor.choose_row(row)
        value = getattr(self.editor.lines[row], self.key)
        snippet = value[max(0, start - 26):start] + '【' + value[start:end] + '】' + value[end:end + 32]
        self.status.setText(f'Строка {row + 1}   ·   {self.index + 1} из {len(self.hits)}\n{snippet}')

    def replace_one(self):
        if not self.scan():
            return
        row, start, end = hit = self.hits[max(0, self.index)]
        value = self.new.currentText()
        if not self.perform([hit]):
            return
        # Resume after the inserted value, never inside it (e.g. A → AA).
        if self.scan():
            following = bisect_left(self.hits, (row, start + len(value)))
            if following < len(self.hits):
                self.show_hit(following)
                return
        self.status.setText(f'Заменено в строке {row + 1}. Достигнут конец поиска.')

    def replace_all(self):
        if self.scan():
            self.perform(self.hits)

    def perform(self, hits):
        try:
            edits = replacements(self.editor.lines, hits, self.key, self.new.currentText())
        except ValueError as exc:
            self.status.setText(str(exc))
            return False
        if not edits:
            self.status.setText('Нет изменений.')
            return False
        self.editor.batch('Замена', edits)
        if self.key == 'name':
            old, new = self.query.currentText(), self.new.currentText()
            self.populate()
            self.query.setEditText(old)
            self.new.setEditText(new)
        self.reset()
        self.status.setText(f'Совпадений: {len(hits)}. Изменено строк: {len(edits)}. Отмена: Ctrl+Z после закрытия.')
        return True
