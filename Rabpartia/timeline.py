"""Interactive, horizontally scrollable waveform and subtitle track."""

import numpy as np
from PySide6.QtCore import QLine, QRect, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QPushButton, QWidget

from subtitles import MAX_MS, clock, snap


class Timeline(QWidget):
    seek = Signal(int, bool)  # final position vs throttled preview
    select = Signal(int)
    insert = Signal(int, int)
    retime = Signal(int, int, int)
    rangeChanged = Signal(int, int, int)
    hint = Signal(str)
    ruler = 30
    track = 37

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(126)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.index = None
        self.active = -1
        self.position = self.offset = self.duration = 0
        self.scale = 100  # logical pixels / second
        self.peaks = None
        self.cached = None
        self.drag = self.preview = None
        self.create = QPushButton('+  Создать саб', self)
        self.create.setObjectName('rangeAction')
        self.create.setFixedHeight(self.ruler - 4)
        self.create.setCursor(Qt.CursorShape.PointingHandCursor)
        self.create.hide()
        self.create.clicked.connect(self.confirm)

    def x(self, time):
        return round((time - self.offset) * self.scale / 1000)

    def ms(self, x):
        return snap(self.offset + max(0, min(self.width(), x)) * 1000 / self.scale)

    def span(self):
        return max(1, round(self.width() * 1000 / self.scale))

    def extent(self):
        return min(MAX_MS, max(self.duration, self.index.duration + 5000, 30000))

    def scroll(self, value):
        value = max(0, min(int(value), self.extent() - self.span()))
        if value != self.offset:
            self.cancel()
            self.offset = value
        self.rangeChanged.emit(max(0, self.extent() - self.span()), self.span(), value)
        self.update()

    def reveal(self, ms, center=False):
        if center or not self.offset <= ms < self.offset + self.span() - 50:
            self.scroll(ms - self.span() // (2 if center else 8))

    def zoom(self, factor, at=None):
        if self.drag:
            return
        self.cancel()
        if at is None:
            at = self.x(self.position)
            if not 0 <= at <= self.width():
                at = self.width() // 2
        anchor = self.ms(at)
        self.scale = max(10, min(800, round(self.scale * factor)))
        self.scroll(anchor - at * 1000 / self.scale)

    def wheelEvent(self, event):
        delta = (event.angleDelta().y() or event.angleDelta().x()) / 120
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1.25 ** delta, event.position().x())
        elif not self.drag:
            self.scroll(self.offset - self.span() * delta / 8)
        event.accept()

    def resizeEvent(self, event):
        if self.index is not None:
            self.cancel()
            self.scroll(self.offset)

    def waveform(self):
        # Moving the playhead and resizing a clip reuse the same rasterized audio.
        key = (self.width(), self.height(), self.offset, self.scale)
        if self.cached and self.cached[0] == key:
            return self.cached[1]
        image = QPixmap(self.size())
        image.fill(QColor('#121011'))
        p = QPainter(image)
        w, bottom = self.width(), self.height() - self.track
        middle = (self.ruler + bottom) // 2
        p.fillRect(0, 0, w, self.ruler, QColor('#241f20'))
        step = next(i for i in (100, 200, 500, 1000, 2000, 5000, 10000, 30000)
                    if i * self.scale >= 82000)
        for ms in range(self.offset // step * step, self.offset + self.span() + step, step):
            x = self.x(ms)
            p.setPen(QColor('#332b2d'))
            p.drawLine(x, self.ruler - 4, x, bottom)
            p.setPen(QColor('#c6b9ba'))
            label = clock(ms)[3:10] if ms < 3600000 else clock(ms)[:10]
            p.drawText(x + 5, 20, label)
        p.setPen(QColor('#683330'))
        p.drawLine(0, middle, w, middle)
        if self.peaks is not None and len(self.peaks):
            # One peak per screen column, independent of the recording length.
            bins = ((self.offset + np.arange(w + 1) * 1000 / self.scale) / 10).astype(int)
            n = min(w, int(np.searchsorted(bins, len(self.peaks))))
            if n:
                data = self.peaks[:max(bins[n - 1] + 1, bins[n])]
                heights = np.maximum.reduceat(data, bins[:n]) * (middle - self.ruler - 3)
                p.setPen(QColor('#fd7567'))
                p.drawLines([QLine(x, middle - int(h), x, middle + int(h))
                             for x, h in enumerate(heights)])
        p.end()
        self.cached = key, image
        return image

    def bounds(self, row):
        if row == self.active and self.preview and self.drag and self.drag[0] in ('left', 'right', 'move'):
            return self.preview
        e = self.index.lines[row]
        return e.start, e.end

    def visible(self):
        rows = self.index.between(self.offset, self.offset + self.span())
        if self.active in rows:
            rows.remove(self.active)
            rows.append(self.active)
        return rows

    def paintEvent(self, event):
        if self.index is None:
            return
        p = QPainter(self)
        p.drawPixmap(0, 0, self.waveform())
        bottom = self.height() - self.track
        rows = self.visible()
        for row in rows:
            a, b = map(self.x, self.bounds(row))
            a, b = max(-10, a), min(self.width() + 10, b)
            if b < a:
                continue
            e = self.index.lines[row]
            selected = row == self.active
            if selected:
                p.fillRect(a, self.ruler, b - a, bottom - self.ruler, QColor(242, 51, 38, 34))
            rect = QRect(a + 1, bottom + 4, max(3, b - a - 2), self.track - 8)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor('#c82f27' if selected else '#4d3a3b'))
            p.drawRoundedRect(rect, 4, 4)
            if row in self.index.overlaps:
                p.fillRect(a, bottom + 2, b - a, 2, QColor('#ffba65'))
            if rect.width() > 18:
                p.setPen(QColor('#ffffff' if selected else '#f0e8e8'))
                text = f'{row + 1}   {e.plaintext.replace(chr(10), " ")}'
                p.drawText(rect.adjusted(7, 0, -4, 0), Qt.AlignmentFlag.AlignVCenter,
                           p.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, rect.width() - 12))
        if self.active in rows:
            for time in self.bounds(self.active):
                x = self.x(time)
                p.fillRect(x - 1, self.ruler, 2, self.height() - self.ruler, QColor('#ff5446'))
                p.fillRect(x - 4, self.ruler, 8, 6, QColor('#ff5446'))
        if self.preview and (not self.drag or self.drag[0] == 'new'):
            a, b = map(self.x, self.preview)
            p.fillRect(a, self.ruler, b - a, self.height() - self.ruler, QColor(255, 75, 57, 38))
            # drawRect also fills with the last clip brush unless explicitly disabled.
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor('#ffb7a8'), 2))
            p.drawRect(a, self.ruler, b - a, self.height() - self.ruler - 1)
        x = self.x(self.position)
        if 0 <= x <= self.width():
            p.fillRect(x - 1, 0, 2, self.height(), QColor('#fff2e8'))
            p.fillRect(x - 5, 0, 10, 6, QColor('#fff2e8'))
        p.end()

    def hit(self, point):
        if point.y() < self.ruler:
            return 'seek', -1
        for row in reversed(self.visible()):
            a, b = map(self.x, self.bounds(row))
            if row == self.active or point.y() >= self.height() - self.track:
                if min(abs(point.x() - a), abs(point.x() - b)) <= 6:
                    return ('left' if abs(point.x() - a) < abs(point.x() - b) else 'right'), row
            if point.y() >= self.height() - self.track and a < point.x() < b:
                return 'move', row
        return 'new', -1

    def mousePressEvent(self, event):
        self.setFocus()
        self.cancel()
        if event.button() != Qt.MouseButton.LeftButton:
            return
        point = event.position().toPoint()
        kind, row = self.hit(point)
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            kind, row = 'new', -1
        if row >= 0:
            self.select.emit(row)
        time = self.ms(point.x())
        self.drag = kind, time, row, point.x()
        self.seek.emit(time, True)

    def mouseMoveEvent(self, event):
        point = event.position().toPoint()
        if not self.drag:
            kind, _ = self.hit(point)
            self.setCursor({'left': Qt.CursorShape.SizeHorCursor, 'right': Qt.CursorShape.SizeHorCursor,
                            'move': Qt.CursorShape.SizeAllCursor}.get(kind, Qt.CursorShape.CrossCursor))
            return
        kind, start, row, x = self.drag
        time = self.ms(point.x())
        if kind == 'seek' or (not self.preview and abs(x - point.x()) < 3):
            self.seek.emit(time, False)
            return
        if kind == 'new':
            a, b = sorted((start, time))
        else:
            line = self.index.lines[row]
            a, b = line.start, line.end
            if kind == 'left':
                a = time = max(0, min(b - 10, time))
            elif kind == 'right':
                b = time = min(MAX_MS, max(a + 10, time))
            else:
                shift = max(-a, min(time - start, MAX_MS - b))
                a, b = a + shift, b + shift
        self.preview = a, b
        self.hint.emit(f'{clock(a)}  —  {clock(b)}     ·     {(b-a)/1000:.2f} с')
        self.seek.emit(time, False)
        self.update()

    def mouseReleaseEvent(self, event):
        if not self.drag or event.button() != Qt.MouseButton.LeftButton:
            return
        self.mouseMoveEvent(event)
        kind, _, row, _ = self.drag
        self.drag = None
        time = self.ms(event.position().x())
        if self.preview and kind in ('left', 'right'):
            time = self.preview[kind == 'right']
        self.seek.emit(time, True)
        if not self.preview or self.preview[0] >= self.preview[1]:
            self.cancel()
            return
        a, b = self.preview
        if kind == 'new':
            self.create.adjustSize()
            x = (self.x(a) + self.x(b) - self.create.width()) // 2
            self.create.move(max(0, min(self.width() - self.create.width(), x)), 2)
            self.create.show()
        else:
            self.cancel()
            self.retime.emit(row, a, b)

    def confirm(self):
        if self.preview and not self.drag:
            a, b = self.preview
            self.cancel()
            self.insert.emit(a, b)

    def cancel(self):
        self.drag = self.preview = None
        self.create.hide()
        self.hint.emit('')
        self.update()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.cancel()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.preview:
            self.confirm()
        else:
            super().keyPressEvent(event)
