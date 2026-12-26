"""Document-scoped ASS style presets and a lightweight Qt preview."""
from dataclasses import replace

import pysubs2
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPainter
from PySide6.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QDialog, QDoubleSpinBox,
                               QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QSpinBox, QVBoxLayout, QWidget)

from subtitles import style_edit


def qt_color(c):
    return QColor(c.r, c.g, c.b, 255 - c.a)  # ASS alpha is transparency


def draw_captions(painter, area, captions, resolution):
    """Approximate base styles (not libass overrides), stacking simultaneous lines."""
    sx, sy = area.width() / resolution[0], area.height() / resolution[1]
    offsets = {}
    painter.save()
    painter.setClipRect(area)
    for text, style in captions:
        if not text:
            continue
        font = QFont(style.fontname)
        font.setPixelSize(max(1, min(512, round(style.fontsize * sy))))
        font.setBold(style.bold)
        font.setItalic(style.italic)
        font.setUnderline(style.underline)
        font.setStrikeOut(style.strikeout)
        painter.setFont(font)
        alignment = int(style.alignment) - 1
        x = (Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignHCenter,
             Qt.AlignmentFlag.AlignRight)[alignment % 3]
        y = (Qt.AlignmentFlag.AlignBottom, Qt.AlignmentFlag.AlignVCenter,
             Qt.AlignmentFlag.AlignTop)[alignment // 3]
        flags = (x | y).value | Qt.TextFlag.TextWordWrap.value
        rect = area.adjusted(round(style.marginl * sx), round(style.marginv * sy),
                             -round(style.marginr * sx), -round(style.marginv * sy))
        offset = offsets.get(alignment, 0)
        rect.translate(0, -offset if alignment < 3 else offset)
        shadow = min(30, round(style.shadow * sy))
        stroke = min(24, round(style.outline * sy))
        if shadow:
            painter.setPen(qt_color(style.backcolor))
            painter.drawText(rect.translated(shadow, shadow), flags, text)
        if stroke:
            painter.setPen(qt_color(style.outlinecolor))
            for dx, dy in ((-stroke, 0), (stroke, 0), (0, -stroke), (0, stroke)):
                painter.drawText(rect.translated(dx, dy), flags, text)
        painter.setPen(qt_color(style.primarycolor))
        painter.drawText(rect, flags, text)
        bounds = painter.fontMetrics().boundingRect(rect, flags, text)
        offsets[alignment] = offset + bounds.height() + 2 * stroke
    painter.restore()


class Sample(QWidget):
    def __init__(self, doc):
        super().__init__()
        self.setFixedHeight(146)
        self.style_value = None
        self.resolution = script_size(doc)

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#101011'))
        if self.style_value:
            draw_captions(p, self.rect(), [('Пример реплики', self.style_value)], self.resolution)
        p.end()


def script_size(doc):
    try:
        x, y = int(doc.info.get('PlayResX', 384)), int(doc.info.get('PlayResY', 288))
        if x > 0 and y > 0:
            return x, y
    except (TypeError, ValueError):
        pass
    return 384, 288


class StyleDialog(QDialog):
    def __init__(self, parent, doc, current, rows):
        super().__init__(parent)
        self.doc, self.rows = doc, rows
        self.setWindowTitle('Стили ASS · Rabpartia')
        self.setMinimumWidth(535)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.source = QComboBox()
        self.source.addItems(list(dict.fromkeys([*doc.styles, current])) if current else list(doc.styles))
        if not self.source.count():
            self.source.addItem('Default')
        self.source.setCurrentText(current)
        self.mode = QComboBox()
        self.mode.addItems(['Изменить стиль', 'Создать копию', 'Новый стиль'])
        form.addRow('Действие', self.pair(self.mode, self.source))
        self.name = QLineEdit()
        form.addRow('Название', self.name)
        self.font_box = QComboBox()
        self.font_box.setEditable(True)
        self.font_box.addItems(QFontDatabase.families())
        self.font_box.setMinimumWidth(200)
        self.size_box = QDoubleSpinBox(minimum=1, maximum=5000, decimals=2)
        form.addRow('Шрифт и размер', self.pair(self.font_box, self.size_box))
        self.flags = {key: QCheckBox(title) for key, title in (
            ('bold', 'Жирный'), ('italic', 'Курсив'), ('underline', 'Подчёркнутый'), ('strikeout', 'Зачёркнутый'))}
        form.addRow(self.pair(*self.flags.values()))
        self.colors = {}
        self.swatches = {}
        for key, title in [('primarycolor', 'Текст'), ('outlinecolor', 'Контур'), ('backcolor', 'Тень')]:
            btn = QPushButton(title)
            btn.clicked.connect(lambda checked=False, k=key: self.pick(k))
            self.swatches[key] = btn
        form.addRow('Цвета', self.pair(*self.swatches.values()))
        self.stroke = QDoubleSpinBox(maximum=999, decimals=2)
        self.shadow = QDoubleSpinBox(maximum=999, decimals=2)
        form.addRow('Контур / тень', self.pair(self.stroke, self.shadow))
        self.align = QComboBox()
        for vertical in ('Снизу', 'Посередине', 'Сверху'):
            for horizontal in ('слева', 'по центру', 'справа'):
                self.align.addItem(f'{vertical} · {horizontal}')
        form.addRow('Положение', self.align)
        self.margins = {key: QSpinBox(maximum=99999, prefix=title) for key, title in (
            ('marginl', 'Л: '), ('marginr', 'П: '), ('marginv', 'Верт.: '))}
        form.addRow('Отступы', self.pair(*self.margins.values()))
        self.sample = Sample(doc)
        layout.addWidget(self.sample)
        self.info = QLabel()
        self.info.setObjectName('muted')
        layout.addWidget(self.info)
        self.assign = QCheckBox(f'Применить к выбранным строкам ({len(rows)})')
        self.assign.setEnabled(bool(rows))
        layout.addWidget(self.assign)
        self.error = QLabel()
        self.error.setStyleSheet('color: #ff897c')
        layout.addWidget(self.error)
        cancel = QPushButton('Отмена')
        cancel.clicked.connect(self.reject)
        save = QPushButton('Сохранить стиль')
        save.setObjectName('primary')
        save.clicked.connect(self.save)
        layout.addLayout(self.pair(cancel, save))
        self.source.currentIndexChanged.connect(self.load)
        self.mode.currentIndexChanged.connect(self.load)
        self.font_box.currentTextChanged.connect(self.refresh)
        for box in [self.size_box, self.stroke, self.shadow, *self.margins.values()]:
            box.valueChanged.connect(self.refresh)
        for flag in self.flags.values():
            flag.toggled.connect(self.refresh)
        self.align.currentIndexChanged.connect(self.refresh)
        self.load()

    @staticmethod
    def pair(*widgets):
        row = QHBoxLayout()
        for widget in widgets:
            row.addWidget(widget)
        return row

    def load(self):
        self.loading = True
        key = self.source.currentText()
        mode = self.mode.currentIndex()
        self.source.setEnabled(mode != 2)
        self.original = key if mode == 0 else None
        self.base = self.doc.styles.get(key, pysubs2.SSAStyle()) if mode != 2 else pysubs2.SSAStyle()
        self.name.setText([key, key + ' — копия', 'Новый стиль'][mode])
        self.font_box.setCurrentText(self.base.fontname)
        self.size_box.setValue(self.base.fontsize)
        self.stroke.setValue(self.base.outline)
        self.shadow.setValue(self.base.shadow)
        self.align.setCurrentIndex(int(self.base.alignment) - 1)
        for field, flag in self.flags.items():
            flag.setChecked(getattr(self.base, field))
        for field, margin in self.margins.items():
            margin.setValue(getattr(self.base, field))
        for field in self.swatches:
            self.set_color(field, getattr(self.base, field))
        count = sum(e.style == key for e in self.doc.events)
        self.info.setText(f'Изменятся все строки с этим стилем: {count}.' if mode == 0
                          else 'Исходные пресеты останутся без изменений.')
        self.assign.setChecked(mode != 0 and bool(self.rows))
        self.error.clear()
        self.loading = False
        self.refresh()

    def set_color(self, field, color):
        self.colors[field] = color
        self.swatches[field].setStyleSheet(f'border-bottom: 5px solid {qt_color(color).name()};')

    def pick(self, field):
        c = QColorDialog.getColor(qt_color(self.colors[field]), self, 'Цвет и прозрачность',
                                  QColorDialog.ColorDialogOption.ShowAlphaChannel)
        if c.isValid():
            self.set_color(field, pysubs2.Color(c.red(), c.green(), c.blue(), 255 - c.alpha()))
            self.refresh()

    def refresh(self):
        if self.loading:
            return
        # Preserve every ASS attribute not exposed in this dialog.
        self.sample.style_value = replace(
            self.base, fontname=self.font_box.currentText().strip(), fontsize=self.size_box.value(),
            alignment=pysubs2.Alignment(self.align.currentIndex() + 1),
            outline=self.stroke.value(), shadow=self.shadow.value(), **self.colors,
            **{key: flag.isChecked() for key, flag in self.flags.items()},
            **{key: box.value() for key, box in self.margins.items()})
        self.sample.update()

    def save(self):
        try:
            self.styles, self.edits = style_edit(self.doc, self.original, self.name.text(),
                                                   self.sample.style_value, self.rows if self.assign.isChecked() else [])
        except ValueError as exc:
            self.error.setText(str(exc))
            return
        self.accept()
