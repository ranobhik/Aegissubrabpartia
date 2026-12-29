"""Rabpartia — a portable subtitle timing workspace."""
from dataclasses import replace
from pathlib import Path
from hashlib import blake2s
from uuid import uuid4
import sys
from threading import Condition
import time

from media import open_local
import converter
import pysubs2
from PySide6.QtCore import (QAbstractTableModel, QItemSelection, QItemSelectionModel, QModelIndex, QRegularExpression, QSignalBlocker,
                            QThread, QTime, QTimer, Qt, QUrl, Signal)
from PySide6.QtGui import (QAction, QColor, QFont, QIcon, QImage, QKeySequence, QPainter,
                           QRegularExpressionValidator, QUndoCommand, QUndoStack)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QFileDialog,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow,
                               QMessageBox, QPlainTextEdit, QPushButton, QScrollBar, QSlider,
                               QSplitter, QTableView, QTimeEdit, QVBoxLayout, QWidget)

from find_replace import ReplaceDialog, input_box
from media import FrameReader, envelope
from presets import StyleDialog, draw_captions, script_size
from subtitles import sort_order, MAX_MS, TimeIndex, actor_names, clock, read, snap, split_line, write
from timeline import Timeline
from studio import Studio

HERE = Path(__file__).resolve().parent
MEDIA = 'Видео и звук (*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.wav *.mp3 *.m4a *.flac *.ogg *.aac);;Все файлы (*)'


class AudioJob(QThread):
    result = Signal(object, str)

    def __init__(self, path, parent):
        super().__init__(parent)
        self.path = path

    def run(self):
        try:
            peaks = envelope(self.path, self.isInterruptionRequested)
            if peaks is not None:
                self.result.emit(peaks, '' if len(peaks) else 'Нет звуковой дорожки')
        except Exception as exc:
            self.result.emit(None, f'Не удалось прочитать звук: {exc}')


class VideoJob(QThread):
    """Decode only the most recent pending request, away from the GUI thread."""
    ready = Signal(int, QImage)
    failed = Signal(str)

    def __init__(self, path, parent):
        super().__init__(parent)
        self.path = path
        self.condition = Condition()
        self.pending = None

    def request(self, ms):
        with self.condition:
            self.pending = ms
            self.condition.notify()

    def stop(self):
        self.requestInterruption()
        with self.condition:
            self.condition.notify()

    def run(self):
        try:
            with open_local(self.path) as media:
                if not media.streams.video:
                    return  # audio-only recording
                reader = FrameReader(media)
                while not self.isInterruptionRequested():
                    with self.condition:
                        self.condition.wait_for(lambda: self.pending is not None or self.isInterruptionRequested())
                        if self.isInterruptionRequested():
                            return
                        ms, self.pending = self.pending, None
                    pixels = reader.at(ms, self.isInterruptionRequested)
                    if pixels is not None:
                        h, w, _ = pixels.shape
                        image = QImage(pixels.data, w, h, pixels.strides[0], QImage.Format.Format_RGB888)
                        # The numpy buffer belongs to this thread, not the GUI.
                        self.ready.emit(ms, image.copy())
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(f'Не удалось прочитать видеокадр: {exc}')


class Preview(QWidget):
    def __init__(self):
        super().__init__()
        self.image = QImage()
        self.captions = []
        self.resolution = (384, 288)
        self.name = ''
        self.setMinimumHeight(100)

    def show_image(self, image):
        if not image.isNull():
            self.image = image
            self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#0d0b0c'))
        target = self.rect()
        if self.image.isNull():
            p.setPen(QColor('#bdb3b3'))
            p.setFont(QFont('Segoe UI', 12))
            p.drawText(self.rect().adjusted(18, 0, -18, -32), Qt.AlignmentFlag.AlignCenter,
                       self.name or 'Перетащите сюда видео, аудио или субтитры')
        else:
            size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
            target.setSize(size)
            target.moveCenter(self.rect().center())
            p.drawImage(target, self.image)
        if self.captions:
            draw_captions(p, target, self.captions, self.resolution)
        p.end()


SORT_COLUMNS = {1: ('start', 'По началу'), 2: ('end', 'По концу'), 4: ('name', 'По актёру')}


class Lines(QAbstractTableModel):
    titles = ('№', 'Начало', 'Конец', 'Сек.', 'Актёр', 'Стиль', 'Текст реплики')

    def __init__(self):
        super().__init__()
        self.doc = pysubs2.SSAFile()
        self.times = TimeIndex(self.doc.events)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.doc.events)

    def columnCount(self, parent=QModelIndex()):
        return len(self.titles)

    def headerData(self, section, orientation, role):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.titles[section]
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.ToolTipRole and section in SORT_COLUMNS:
            return 'Сортировать все строки. Повторный щелчок — в обратном порядке.'

    def data(self, idx, role):
        if not idx.isValid():
            return None
        i, col = idx.row(), idx.column()
        line = self.doc.events[i]
        if role == Qt.ItemDataRole.DisplayRole:
            return (str(i + 1), clock(line.start), clock(line.end), f'{line.duration / 1000:.2f}',
                    line.name or '—', line.style, line.text.replace(r'\N', ' ↵ '))[col]
        if role == Qt.ItemDataRole.ForegroundRole:
            if col in (0, 1, 2) and i in self.times.overlaps:
                return QColor('#ff996e')
            if line.is_comment:
                return QColor('#8591a5')
        if role == Qt.ItemDataRole.ToolTipRole and i in self.times.overlaps:
            return 'Пересечение с другой репликой'


class Reorder(QUndoCommand):
    def __init__(self, ui, order, indicator):
        super().__init__('Сортировка реплик')
        self.ui = ui
        self.before = list(ui.lines)
        self.after = [ui.lines[i] for i in order]
        self.previous = ui.row
        self.selected = set(ui.selected_rows())
        self.target = order.index(ui.row) if ui.row >= 0 else -1
        self.moved = [i for i, old in enumerate(order) if old in self.selected]
        self.indicator = indicator
        self.old_indicator = ui.sort_indicator

    def redo(self):
        self.ui.reorder(self.after, self.target, self.moved, self.indicator)

    def undo(self):
        self.ui.reorder(self.before, self.previous, sorted(self.selected), self.old_indicator)


class Change(QUndoCommand):
    """Store only changed rows. Consecutive typing is one undo operation."""
    def __init__(self, ui, row, count, lines, title, field=None):
        super().__init__(title)
        self.ui, self.row, self.field = ui, row, field
        self.before = ui.lines[row:row + count]
        self.after = lines
        self.previous = ui.row
        self.when = time.monotonic()
        self.first = True

    def id(self):
        return 1 if self.field else -1

    def mergeWith(self, other):
        if self.row != other.row or self.field != other.field or other.when - self.when > 1.2:
            return False
        self.after, self.when = other.after, other.when
        return True

    def redo(self):
        self.ui.apply(self.row, len(self.before), self.after, self.row + max(0, len(self.after) - 1),
                      self.field if self.first else None)
        self.first = False

    def undo(self):
        self.ui.apply(self.row, len(self.after), self.before, self.previous, None)


class BatchChange(QUndoCommand):
    """A single undo step for sparse field edits and optional preset updates."""
    def __init__(self, editor, title, edits, styles):
        super().__init__(title)
        self.editor = editor
        self.after = edits, styles
        self.before = ({row: editor.lines[row] for row in edits},
                       editor.model.doc.styles if styles is not None else None)

    def redo(self):
        self.editor.apply_batch(*self.after)

    def undo(self):
        self.editor.apply_batch(*self.before)


class Editor(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowIcon(QIcon(str(HERE / 'logo.png')))
        self.setAcceptDrops(True)
        self.resize(1240, 890)
        self.model = Lines()
        self.path = None
        self.row = -1
        self.updating = False
        self.jobs = []
        self.current_job = None
        self.stop_at = self.pending_seek = None
        self.history = QUndoStack(self)
        self.history.setUndoLimit(500)
        self.history.cleanChanged.connect(self.title)
        self.history.indexChanged.connect(self.backup_changed)
        self.player = QMediaPlayer(self)
        self.output = QAudioOutput(self)
        self.player.setAudioOutput(self.output)
        self.output.setVolume(.8)
        self.sink = QVideoSink(self)
        self.player.setVideoSink(self.sink)
        self.preview = Preview()
        self.video_job = None
        self.last_live_frame = 0
        self.sink.videoFrameChanged.connect(self.live_frame)
        self.seek_timer = QTimer(self, singleShot=True, interval=33)
        self.seek_timer.timeout.connect(self.flush_seek)
        self.make_ui()
        # Let the main window handle Explorer URLs even over text fields and viewports.
        for child in self.studio.findChildren(QWidget):
            if child.acceptDrops():
                child.setAcceptDrops(False)
        self.player.positionChanged.connect(self.on_position)
        self.player.durationChanged.connect(self.on_duration)
        self.player.playbackStateChanged.connect(self.play_state)
        self.player.errorOccurred.connect(lambda code, msg: self.alert('Ошибка воспроизведения: ' + msg))
        self.make_actions()
        self.set_document(pysubs2.SSAFile(), None)
        self.backup_timer = QTimer(self, interval=60000)
        self.backup_timer.timeout.connect(self.backup)
        self.backup_timer.start()

    @property
    def lines(self):
        return self.model.doc.events

    def button(self, label, slot, tip='', primary=False):
        btn = QPushButton(label)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(lambda: slot())
        btn.setToolTip(tip)
        if primary:
            btn.setObjectName('primary')
        return btn

    def make_ui(self):
        base = QWidget()
        self.studio = Studio(self, base)
        self.setCentralWidget(self.studio)
        layout = QVBoxLayout(base)
        layout.setContentsMargins(12, 8, 12, 6)
        layout.setSpacing(6)
        bar = QHBoxLayout()
        emblem = QLabel()
        emblem.setPixmap(self.windowIcon().pixmap(38, 38))
        emblem.setToolTip('Рабочая партия')
        bar.addWidget(emblem)
        logo = QLabel('Rabpartia')
        logo.setObjectName('brand')
        bar.addWidget(logo)
        bar.addSpacing(12)
        bar.addWidget(self.button('Видео / аудио', self.choose_media, 'Ctrl+M'))
        bar.addWidget(self.button('Субтитры', self.choose_subs, 'Ctrl+O'))
        bar.addWidget(self.button('Анализ звуков', self.studio.sounds, 'Локальный анализ YAMNet'))
        self.file_label = QLabel()
        self.file_label.setObjectName('muted')
        bar.addWidget(self.file_label, 1)
        self.search = QLineEdit(placeholderText='Найти текст или актёра…')
        self.search.setMaximumWidth(235)
        self.search.returnPressed.connect(self.find_next)
        bar.addWidget(self.search)
        bar.addWidget(self.button('Замена', self.replace_dialog, 'Найти и заменить (Ctrl+H)'))
        bar.addWidget(self.button('Сохранить', self.save, 'Ctrl+S', True))
        layout.addLayout(bar)

        panes = QSplitter(Qt.Orientation.Vertical)
        panes.setChildrenCollapsible(False)
        layout.addWidget(panes, 1)
        top = QWidget()
        video_layout = QVBoxLayout(top)
        video_layout.setContentsMargins(0, 0, 0, 0)
        video_layout.addWidget(self.preview, 1)
        controls = QHBoxLayout()
        self.play_btn = self.button('▶', self.play, 'Воспроизведение / пауза (F4)')
        self.play_btn.setFixedWidth(42)
        controls.addWidget(self.play_btn)
        controls.addWidget(self.button('−1 c', lambda: self.seek(self.wave.position - 1000)))
        controls.addWidget(self.button('+1 c', lambda: self.seek(self.wave.position + 1000)))
        controls.addWidget(self.button('▶  Реплика', self.play_line, 'Прослушать выбранную строку (F5)'))
        self.time = QLabel()
        self.time.setObjectName('time')
        controls.addWidget(self.time)
        controls.addStretch()
        controls.addWidget(QLabel('Звук'))
        volume = QSlider(Qt.Orientation.Horizontal)
        volume.setRange(0, 100)
        volume.setValue(80)
        volume.setFixedWidth(85)
        volume.valueChanged.connect(lambda v: self.output.setVolume(v / 100))
        controls.addWidget(volume)
        speed = QComboBox()
        speed.addItems(['0.5×', '0.75×', '1×', '1.25×', '1.5×', '2×'])
        speed.setCurrentIndex(2)
        speed.currentTextChanged.connect(lambda v: self.player.setPlaybackRate(float(v[:-1])))
        controls.addWidget(speed)
        controls.addSpacing(8)
        controls.addWidget(self.button('−', lambda: self.wave.zoom(.8), 'Уменьшить масштаб'))
        controls.addWidget(self.button('+', lambda: self.wave.zoom(1.25), 'Увеличить масштаб'))
        video_layout.addLayout(controls)
        panes.addWidget(top)

        middle = QWidget()
        track = QVBoxLayout(middle)
        track.setContentsMargins(0, 0, 0, 0)
        track.setSpacing(1)
        self.wave = Timeline()
        self.wave.index = self.model.times
        self.wave.seek.connect(self.seek)
        self.wave.select.connect(lambda row: self.choose_row(row, False))
        self.wave.insert.connect(self.insert)
        self.wave.retime.connect(self.retime)
        self.wave.hint.connect(self.hint)
        self.scroll = QScrollBar(Qt.Orientation.Horizontal)
        self.scroll.valueChanged.connect(self.wave.scroll)
        self.wave.rangeChanged.connect(self.set_scroll)
        track.addWidget(self.wave)
        track.addWidget(self.scroll)
        panes.addWidget(middle)

        lower = QWidget()
        entry = QVBoxLayout(lower)
        entry.setContentsMargins(0, 0, 0, 0)
        fields = QHBoxLayout()
        self.start, self.end = QTimeEdit(), QTimeEdit()
        for label, field in [('От', self.start), ('До', self.end)]:
            field.setDisplayFormat('HH:mm:ss.zzz')
            field.setMaximumTime(QTime.fromMSecsSinceStartOfDay(MAX_MS))
            field.editingFinished.connect(self.change_times)
            fields.addWidget(QLabel(label))
            fields.addWidget(field)
        self.actor = input_box()
        self.actor.lineEdit().setPlaceholderText('Актёр / персонаж')
        self.actor.setToolTip('Введите имя или выберите актёра из этого документа')
        self.actor.setValidator(QRegularExpressionValidator(QRegularExpression('[^,]*'), self.actor))
        self.actor.lineEdit().textEdited.connect(lambda s: self.edit_field('name', s))
        self.actor.textActivated.connect(lambda s: self.assign_field('name', s))
        fields.addWidget(self.actor, 1)
        self.style_box = QComboBox()
        self.style_box.setToolTip('Применить стиль ко всем выделенным строкам')
        self.style_box.setMinimumWidth(100)
        self.style_box.setMaximumWidth(175)
        self.style_box.textActivated.connect(lambda s: self.assign_field('style', s))
        fields.addWidget(self.style_box)
        fields.addWidget(self.button('Стили…', self.styles_dialog, 'Редактор пресетов ASS (Ctrl+Alt+S)'))
        fields.addWidget(self.button('+  Реплика', self.add_at_cursor, 'Новая реплика здесь (Ctrl+Enter)', True))
        fields.addWidget(self.button('Разделить', self.split, 'Разделить в позиции видео и текстового курсора (Ctrl+B)'))
        fields.addWidget(self.button('Удалить', self.delete, 'Удалить строку (Ctrl+Delete)'))
        entry.addLayout(fields)
        self.text = QPlainTextEdit(placeholderText='Текст реплики. Enter — новая строка, Ctrl+Enter — новая реплика.')
        self.text.setUndoRedoEnabled(False)
        self.text.setMaximumHeight(80)
        self.text.setMinimumHeight(52)
        self.text.textChanged.connect(lambda: self.edit_field('text', self.text.toPlainText().replace('\n', r'\N')))
        entry.addWidget(self.text)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.sort_indicator = None
        self.table.horizontalHeader().setSectionsClickable(True)
        self.table.horizontalHeader().sectionClicked.connect(self.sort_column)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(27)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for i, size in enumerate((55, 125, 125, 72, 154, 130)):
            self.table.setColumnWidth(i, size)
        self.table.selectionModel().currentRowChanged.connect(self.table_changed)
        self.table.doubleClicked.connect(lambda _: self.text.setFocus())
        entry.addWidget(self.table, 1)
        panes.addWidget(lower)
        panes.setSizes([390, 176, 270])
        self.help = QLabel()
        self.help.setObjectName('muted')
        self.stats = QLabel()
        self.statusBar().addWidget(self.help, 1)
        self.statusBar().addPermanentWidget(self.stats)
        self.hint('')

    def make_actions(self):
        def action(menu, label, shortcut, slot):
            a = QAction(label, self)
            a.setShortcut(QKeySequence(shortcut))
            a.triggered.connect(lambda: slot())
            menu.addAction(a)
        files = self.menuBar().addMenu('Файл')
        action(files, 'Новые субтитры', 'Ctrl+N', self.new)
        action(files, 'Открыть видео или аудио…', 'Ctrl+M', self.choose_media)
        action(files, 'Открыть субтитры…', 'Ctrl+O', self.choose_subs)
        action(files, 'Сохранить', 'Ctrl+S', self.save)
        action(files, 'Сохранить как ASS…', 'Ctrl+Shift+S', lambda: self.save(True))
        action(files, 'Экспортировать SRT…', 'Ctrl+E', self.export_srt)
        if sys.platform == 'win32':
            files.addSeparator()
            action(files, 'Открывать .ass в Rabpartia…', '', self.association)
        edit = self.menuBar().addMenu('Правка')
        action(edit, 'Отменить', 'Ctrl+Z', self.history.undo)
        action(edit, 'Повторить', 'Ctrl+Y', self.history.redo)
        action(edit, 'Поиск', 'Ctrl+F', self.search.setFocus)
        action(edit, 'Найти и заменить…', 'Ctrl+H', self.replace_dialog)
        action(edit, 'Стили ASS…', 'Ctrl+Alt+S', self.styles_dialog)
        for selected, label in ((False, 'Сортировать все строки'), (True, 'Сортировать выделенные строки')):
            menu = edit.addMenu(label)
            for column, (_, title) in SORT_COLUMNS.items():
                action(menu, title, '', lambda c=column, part=selected: self.sort_lines(c, part))
        action(edit, 'Следующее совпадение', 'F3', self.find_next)
        action(edit, 'Новая реплика', 'Ctrl+Return', self.add_at_cursor)
        action(edit, 'Разделить реплику', 'Ctrl+B', self.split)
        action(edit, 'Удалить реплику', 'Ctrl+Delete', self.delete)
        playback = self.menuBar().addMenu('Просмотр')
        action(playback, 'Пуск / пауза', 'F4', self.play)
        action(playback, 'Прослушать реплику', 'F5', self.play_line)
        action(playback, 'К началу реплики', 'F6', self.go_to_line)

    def association(self):
        import os
        from association import configure
        dialog = QMessageBox(self)
        dialog.setWindowTitle('Rabpartia · файлы ASS')
        dialog.setText('Добавить Rabpartia в список приложений для .ass?')
        dialog.setInformativeText('В параметрах Windows найдите .ass и выберите Rabpartia. '
                                  'Если перенесёте папку программы, повторите регистрацию.')
        add = dialog.addButton('Добавить и открыть параметры', QMessageBox.ButtonRole.AcceptRole)
        remove = dialog.addButton('Убрать из списка', QMessageBox.ButtonRole.DestructiveRole)
        dialog.addButton('Отмена', QMessageBox.ButtonRole.RejectRole)
        dialog.exec()
        selected = dialog.clickedButton()
        if selected not in (add, remove):
            return
        try:
            configure(selected == add)
            if selected == add:
                os.startfile('ms-settings:defaultapps?registeredAppUser=Rabpartia')
            else:
                self.alert('Регистрация Rabpartia для .ass удалена.')
        except OSError as exc:
            QMessageBox.warning(self, 'Открытие ASS', str(exc))

    def title(self):
        name = self.path.name if self.path else 'Новые субтитры'
        if not self.history.isClean():
            name = '● ' + name
        self.file_label.setText(name if len(name) < 28 else name[:24] + '…')
        self.setWindowTitle(name + '  —  Rabpartia')

    def hint(self, message):
        self.help.setText(message or 'Протяните по волне → Создать саб   ·   Ctrl + колесо: масштаб   ·   F5: реплика')

    def alert(self, message):
        self.statusBar().showMessage(str(message), 7000)

    def set_scroll(self, maximum, page, value):
        with QSignalBlocker(self.scroll):
            self.scroll.setRange(0, maximum)
            self.scroll.setPageStep(page)
            self.scroll.setValue(value)

    def live_frame(self, frame):
        if self.player.isPlaying() and frame.isValid():
            image = frame.toImage()
            if not image.isNull():
                self.last_live_frame = time.monotonic()
                self.preview.show_image(image)

    def still_frame(self, ms, image):
        if self.sender() is not self.video_job:
            return
        if self.player.isPlaying():
            if time.monotonic() - self.last_live_frame < .35:
                return
        elif ms != self.wave.position and not self.wave.drag:
            return  # an older seek completed after the final mouse release
        self.preview.show_image(image)

    def on_duration(self, value):
        # Qt loads asynchronously. A row may have been selected before metadata arrived.
        if value and not self.player.isPlaying() and self.wave.position:
            self.player.setPosition(min(value - 1, self.wave.position))
        self.wave.duration = max(value, 10 * len(self.wave.peaks) if self.wave.peaks is not None else 0)
        if value and not self.player.isPlaying() and self.wave.position > self.wave.offset + self.wave.span():
            self.wave.reveal(self.wave.position)
        self.wave.scroll(self.wave.offset)
        self.refresh_preview()

    def refresh_preview(self):
        pos = self.wave.position
        self.time.setText(clock(pos) + '  /  ' + clock(self.wave.duration or self.model.times.duration))
        rows = self.model.times.between(pos, pos + 1)
        events = sorted((self.lines[i] for i in rows), key=lambda event: event.layer)
        styles = self.model.doc.styles
        fallback = styles.get('Default', pysubs2.SSAStyle.DEFAULT_STYLE)
        captions = [(e.plaintext, styles.get(e.style, fallback)) for e in events if e.is_text]
        if captions != self.preview.captions:
            self.preview.captions = captions
            self.preview.update()
        self.wave.update()

    def seek(self, ms, final=True):
        self.stop_at = None
        if self.player.isPlaying():
            self.player.pause()
        self.wave.position = max(0, min(MAX_MS, ms))
        self.refresh_preview()
        self.pending_seek = self.wave.position
        if final:
            self.flush_seek()
        elif not self.seek_timer.isActive():
            self.seek_timer.start()

    def flush_seek(self):
        self.seek_timer.stop()
        ms, self.pending_seek = self.pending_seek, None
        if ms is None:
            return
        if self.video_job:
            self.video_job.request(ms)
        if self.player.duration():
            target = min(ms, self.player.duration() - 1)
            if target != self.player.position():
                self.player.setPosition(target)

    def on_position(self, ms):
        if not self.player.isPlaying() or self.wave.drag:
            return
        if self.stop_at is not None and ms >= self.stop_at:
            self.seek(self.stop_at)
            return
        if self.video_job and time.monotonic() - self.last_live_frame > .35:
            # Fallback when a Windows video surface cannot supply CPU images.
            self.video_job.request(ms)
        self.wave.position = min(ms, MAX_MS)
        self.wave.reveal(self.wave.position)
        self.refresh_preview()

    def play_state(self, state):
        self.play_btn.setText('Ⅱ' if state == QMediaPlayer.PlaybackState.PlayingState else '▶')

    def play(self):
        if self.player.source().isEmpty():
            self.choose_media()
            return
        if self.player.isPlaying():
            self.player.pause()
        else:
            self.wave.cancel()
            self.stop_at = None
            if self.wave.position >= self.player.duration():
                self.seek(0)
            self.player.play()

    def play_line(self):
        if self.row < 0 or self.player.source().isEmpty():
            self.alert('Выберите реплику и откройте видео или аудио.')
            return
        self.go_to_line()
        self.stop_at = self.lines[self.row].end
        self.player.play()

    def add_sounds(self, events):
        if not events:
            return
        self.history.beginMacro('Добавить звуки')
        if events[0].style == 'Sounds' and 'Sounds' not in self.model.doc.styles:
            base = self.model.doc.styles.get('Default', pysubs2.SSAStyle())
            style = replace(base, alignment=pysubs2.Alignment.TOP_CENTER)
            self.batch('Стиль звуков', {}, {**self.model.doc.styles, 'Sounds': style})
        merged = sorted([*self.lines, *events], key=lambda e: e.start)
        self.history.push(Change(self, 0, len(self.lines), merged, 'Звуки'))
        self.history.endMacro()
        self.alert(f'Добавлено звуков: {len(events)}')

    def choose_media(self):
        name, _ = QFileDialog.getOpenFileName(self, 'Видео или аудио', '', MEDIA)
        if name:
            self.studio.tabs.setCurrentIndex(1)
            self.open_media(Path(name))

    def stop_jobs(self):
        for job in self.jobs:
            if isinstance(job, VideoJob):
                job.stop()
            else:
                job.requestInterruption()

    def open_media(self, path):
        self.stop_jobs()
        self.wave.cancel()
        self.wave.peaks = self.wave.cached = None
        self.wave.duration = 0
        self.player.stop()
        self.preview.image = QImage()
        self.preview.name = path.name
        self.preview.update()
        self.last_live_frame = 0
        self.video_job = VideoJob(path, self)
        self.jobs.append(self.video_job)
        self.video_job.ready.connect(self.still_frame)
        self.video_job.failed.connect(self.video_failed)
        self.video_job.finished.connect(self.job_finished)
        self.video_job.start()
        self.player.setSource(QUrl.fromLocalFile(str(path.resolve())))
        self.seek(0)
        self.wave.scroll(0)
        self.hint('Строится звуковая волна…')
        job = AudioJob(path, self)
        self.jobs.append(job)
        self.current_job = job
        job.result.connect(self.audio_ready)
        job.finished.connect(self.job_finished)
        job.start()

    def video_failed(self, error):
        if self.sender() is self.video_job:
            self.alert(error)

    def job_finished(self):
        job = self.sender()
        self.jobs.remove(job)
        if job is self.video_job:
            self.video_job = None
        if job is self.current_job:
            self.current_job = None
        job.deleteLater()

    def audio_ready(self, peaks, error):
        if self.sender() is not self.current_job:
            return
        self.wave.peaks, self.wave.cached = peaks, None
        self.on_duration(self.player.duration())
        self.hint(error)

    def set_document(self, doc, path):
        self.mark_sort(None)
        self.updating = True
        self.wave.cancel()
        self.model.beginResetModel()
        self.model.doc = doc
        self.wave.index = self.model.times = TimeIndex(self.lines)
        self.model.endResetModel()
        self.path = path
        self.preview.resolution = script_size(doc)
        self.preview.update()
        self.refresh_styles()
        self.actor_list_dirty = True
        self.history.clear()
        self.backup_pending = False
        self.untitled_id = uuid4().hex[:12]
        self.updating = False
        self.title()
        self.choose_row(0 if self.lines else -1)
        self.wave.scroll(self.wave.offset)

    def table_changed(self, idx, previous):
        if not self.updating and idx.isValid():
            self.choose_row(idx.row())

    def choose_row(self, row, jump=True, preserve=None):
        self.updating = True
        self.row = self.wave.active = row
        self.wave.cancel()
        if row >= 0:
            if self.table.currentIndex().row() != row:
                self.table.selectRow(row)
            line = self.lines[row]
            if jump:
                self.go_to_line()
        else:
            line = pysubs2.SSAEvent(end=0, text='')
        for widget in (self.start, self.end, self.actor, self.text):
            widget.setEnabled(row >= 0)
        self.start.setTime(QTime.fromMSecsSinceStartOfDay(line.start))
        self.end.setTime(QTime.fromMSecsSinceStartOfDay(line.end))
        if preserve != 'name':
            self.refresh_actors(line.name)
        if row >= 0:
            self.style_box.setCurrentText(line.style)
        if preserve != 'text':
            self.text.setPlainText(line.text.replace(r'\N', '\n'))
        self.updating = False
        self.stats.setText(f'Реплик: {len(self.lines)}    Пересечений (строк): {len(self.model.times.overlaps)}')
        self.refresh_preview()

    def go_to_line(self):
        if self.row >= 0:
            self.wave.cancel()
            ms = self.lines[self.row].start
            self.seek(ms)
            self.wave.reveal(ms)

    def apply(self, row, count, lines, target, preserve):
        self.mark_sort(None)
        structural = count != len(lines)
        timing = structural or self.lines[row].start != lines[0].start or self.lines[row].end != lines[0].end
        self.updating = True
        if structural:
            self.model.beginResetModel()
        if structural or self.lines[row].name != lines[0].name:
            self.actor_list_dirty = True
        self.lines[row:row + count] = lines
        if timing:
            self.wave.index = self.model.times = TimeIndex(self.lines)
            self.wave.scroll(self.wave.offset)
        if structural:
            self.model.endResetModel()
        elif timing:
            self.model.dataChanged.emit(self.model.index(0, 0), self.model.index(len(self.lines) - 1, 6))
        else:
            self.model.dataChanged.emit(self.model.index(row, 0), self.model.index(row, 6))
        if preserve in ('text', 'name') and row == self.row:
            # The editing widget already holds the new value. Do not cancel a
            # pending timeline selection or rewrite other controls per keystroke.
            self.updating = False
            self.refresh_preview()
        else:
            self.choose_row(min(target, len(self.lines) - 1), False, preserve)

    def mark_sort(self, indicator):
        self.sort_indicator = indicator
        header = self.table.horizontalHeader()
        if indicator:
            column, reverse = indicator
            header.setSortIndicator(column, Qt.SortOrder.DescendingOrder if reverse else Qt.SortOrder.AscendingOrder)
        header.setSortIndicatorShown(indicator is not None)

    def sort_column(self, column):
        if column in SORT_COLUMNS:
            self.sort_lines(column, reverse=self.sort_indicator == (column, False))

    def sort_lines(self, column, selected=False, reverse=False):
        rows = self.selected_rows() if selected else list(range(len(self.lines)))
        if len(rows) < 2:
            self.alert('Для сортировки нужны хотя бы две строки.')
            return
        order = sort_order(self.lines, rows, SORT_COLUMNS[column][0], reverse)
        indicator = None if selected else (column, reverse)
        if any(i != old for i, old in enumerate(order)):
            self.history.push(Reorder(self, order, indicator))
        else:
            self.mark_sort(indicator)

    def reorder(self, events, current, selected, indicator):
        # A permutation can change every timestamp without changing the row count.
        self.updating = True
        self.model.beginResetModel()
        self.lines[:] = events
        self.model.times = self.wave.index = TimeIndex(self.lines)
        self.model.endResetModel()
        self.actor_list_dirty = True
        self.choose_row(current, False)
        selection = QItemSelection()
        for i in selected:
            selection.select(self.model.index(i, 0), self.model.index(i, 6))
        self.table.selectionModel().select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        self.mark_sort(indicator)
        self.wave.scroll(self.wave.offset)

    def selected_rows(self):
        rows = sorted(idx.row() for idx in self.table.selectionModel().selectedRows())
        return rows or ([self.row] if self.row >= 0 else [])

    def refresh_styles(self):
        self.style_box.clear()
        names = [*self.model.doc.styles, *(e.style for e in self.lines)]
        self.style_box.addItems(list(dict.fromkeys(names)) or ['Default'])

    def refresh_actors(self, name):
        with QSignalBlocker(self.actor):
            if self.actor_list_dirty:
                self.actor.clear()
                self.actor.addItems(actor_names(self.lines))
                self.actor_list_dirty = False
            self.actor.setCurrentIndex(self.actor.findText(name))
            self.actor.setEditText(name)

    def assign_field(self, key, value):
        if self.updating:
            return
        edits = {i: replace(self.lines[i], **{key: value}) for i in self.selected_rows()
                 if getattr(self.lines[i], key) != value}
        self.batch('Назначение стиля' if key == 'style' else 'Назначение актёра', edits)

    def batch(self, title, edits, styles=None):
        if edits or (styles is not None and styles != self.model.doc.styles):
            self.history.push(BatchChange(self, title, edits, styles))

    def apply_batch(self, edits, styles):
        self.mark_sort(None)
        # Do not reset the table or rebuild the time index: timings are unchanged.
        for row, event in edits.items():
            if self.lines[row].name != event.name:
                self.actor_list_dirty = True
            self.lines[row] = event
        if styles is not None:
            self.model.doc.styles = styles
            self.refresh_styles()
        if edits:
            self.model.dataChanged.emit(self.model.index(min(edits), 4), self.model.index(max(edits), 6))
        self.choose_row(self.row, False)

    def replace_dialog(self):
        dialog = ReplaceDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def styles_dialog(self):
        dialog = StyleDialog(self, self.model.doc, self.style_box.currentText(), self.selected_rows())
        if dialog.exec():
            self.batch('Редактирование стиля', dialog.edits, dialog.styles)
            if self.row < 0:
                self.style_box.setCurrentText(dialog.name.text().strip())
        dialog.deleteLater()

    def edit_field(self, key, value):
        if self.updating or self.row < 0:
            return
        line = self.lines[self.row]
        if getattr(line, key) != value:
            edited = replace(line, **{key: value})
            self.history.push(Change(self, self.row, 1, [edited], 'Правка реплики', key))

    def change_times(self):
        if not self.updating and self.row >= 0:
            self.retime(self.row, self.start.time().msecsSinceStartOfDay(), self.end.time().msecsSinceStartOfDay())

    def retime(self, row, a, b):
        line = self.lines[row]
        if (a, b) == (line.start, line.end):
            return
        if not 0 <= a < b <= MAX_MS:
            self.alert('Конец должен быть позже начала.')
            self.choose_row(row, False)
            return
        self.history.push(Change(self, row, 1, [replace(line, start=a, end=b)], 'Тайминг'))
        self.wave.reveal(a)

    def add_at_cursor(self):
        if self.wave.preview and not self.wave.drag:
            self.wave.confirm()
            return
        a = snap(self.wave.position)
        if a == MAX_MS:
            self.alert('Достигнут предел длительности ASS.')
            return
        b = min(a + 2000, MAX_MS)
        for i in self.model.times.between(a, b):
            if self.lines[i].start > a:
                b = self.lines[i].start
                break
        self.insert(a, b)

    def insert(self, a, b):
        style = self.style_box.currentText() or 'Default'
        new = pysubs2.SSAEvent(start=a, end=b, style=style)
        row = next((i for i, line in enumerate(self.lines) if line.start > a), len(self.lines))
        self.history.push(Change(self, row, 0, [new], 'Создание реплики'))
        self.go_to_line()
        self.text.setFocus()

    def delete(self):
        if self.row >= 0:
            self.history.push(Change(self, self.row, 1, [], 'Удаление реплики'))

    def split(self):
        if self.row < 0:
            return
        # QTextCursor counts UTF-16 units, unlike Python string indices.
        cursor = self.text.textCursor().position()
        prefix = self.text.toPlainText().encode('utf-16-le')[:2 * cursor].decode('utf-16-le')
        try:
            lines = split_line(self.lines[self.row], self.wave.position, len(prefix))
        except ValueError as exc:
            self.alert(exc)
            return
        self.history.push(Change(self, self.row, 1, lines, 'Разделение реплики'))
        self.text.setFocus()

    def find_next(self):
        query = self.search.text().strip().casefold()
        if not query:
            return
        for delta in range(1, len(self.lines) + 1):
            row = (self.row + delta) % len(self.lines)
            line = self.lines[row]
            if query in (line.name + ' ' + line.plaintext).casefold():
                self.choose_row(row)
                return
        self.alert('Совпадений не найдено')

    def confirm_loss(self):
        if self.history.isClean():
            return True
        buttons = QMessageBox.StandardButton
        answer = QMessageBox.question(self, 'Rabpartia', 'Сохранить изменения субтитров?',
                                      buttons.Save | buttons.Discard | buttons.Cancel, buttons.Save)
        return answer == buttons.Discard or (answer == buttons.Save and self.save())

    def new(self):
        if self.confirm_loss():
            self.set_document(pysubs2.SSAFile(), None)

    def choose_subs(self):
        name, _ = QFileDialog.getOpenFileName(self, 'Субтитры', '', 'Субтитры (*.ass *.srt)')
        if name:
            self.open_subs(Path(name))

    def open_subs(self, path):
        if not self.confirm_loss():
            return
        try:
            doc = read(path)
        except Exception as exc:
            QMessageBox.warning(self, 'Не удалось открыть субтитры', str(exc))
            return
        self.set_document(doc, path)
        self.studio.tabs.setCurrentIndex(1)
        if path.suffix.lower() == '.srt':
            self.alert('Импорт SRT. Ctrl+S — сохранить в ASS, Ctrl+E — экспортировать SRT.')
        return True

    def output_path(self, filename, extension):
        if filename.lower().endswith(extension):
            return Path(filename)
        # The native dialog only checked the literal name, not the appended suffix.
        dest = Path(filename + extension)
        if dest.exists() and QMessageBox.question(
                self, 'Заменить файл?', f'Файл уже существует: {dest}\nЗаменить его?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return None
        return dest

    def save(self, save_as=False):
        path = self.path
        if save_as or not path or path.suffix.lower() != '.ass':
            name, _ = QFileDialog.getSaveFileName(self, 'Сохранить субтитры',
                                                   str(path.with_suffix('.ass')) if path else 'Реплики.ass',
                                                   'Advanced SubStation Alpha (*.ass)')
            if not name:
                return False
            path = self.output_path(name, '.ass')
            if not path:
                return False
        if not self.save_to(path):
            return False
        self.path = path
        self.history.setClean()
        self.title()
        return True

    def export_srt(self):
        name, _ = QFileDialog.getSaveFileName(self, 'Экспорт текста без актёров и стилей',
                                               str(self.path.with_suffix('.srt')) if self.path else 'Реплики.srt',
                                               'SubRip (*.srt)')
        if name:
            path = self.output_path(name, '.srt')
            if path:
                self.save_to(path)

    def save_to(self, path):
        try:
            write(self.model.doc, path)
        except Exception as exc:
            QMessageBox.warning(self, 'Не удалось сохранить', str(exc))
            return False
        self.alert('Сохранено: ' + str(path))
        return True

    def backup_changed(self, _):
        self.backup_pending = True

    def backup(self):
        if self.history.isClean() or not self.lines or not self.backup_pending:
            return
        try:
            data = HERE / 'data'
            data.mkdir(exist_ok=True)
            name = self.path.stem if self.path else 'Новые субтитры'
            key = self.untitled_id
            if self.path:
                key = blake2s(str(self.path.absolute()).encode('utf8'), digest_size=6).hexdigest()
            write(self.model.doc, data / f'{name[:90]}.{key}.autosave.ass')
            self.backup_pending = False
        except Exception as exc:
            self.alert('Ошибка резервного копирования: ' + str(exc))

    def dragEnterEvent(self, event):
        if any(u.isLocalFile() for u in event.mimeData().urls()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()

    def dropEvent(self, event):
        paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        if paths:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            studio = self.studio
            if (studio.tabs.currentIndex() == 2 and len(paths) == 1
                    and studio.intro.rect().contains(studio.intro.mapFrom(self, event.position().toPoint()))
                    and paths[0].is_file() and paths[0].suffix.lower() in converter.VIDEOS):
                studio.intro.setText(str(paths[0].resolve()))
                return
            self.open_paths(paths)

    def open_path(self, path):
        self.open_paths([path])

    def open_paths(self, paths):
        studio = self.studio
        tab = studio.tabs.currentIndex()
        paths = list(dict.fromkeys(p.resolve() for p in paths if p.is_file()))
        if not paths:
            self.alert('Перетащите файлы, а не папку.')
            return
        if any(p.suffix.lower() == '.rabpartia' for p in paths):
            if len(paths) == 1:
                studio.open_project(paths[0])
            else:
                self.alert('Открывайте проект отдельно от других файлов.')
            return
        if len(paths) == 1 and paths[0].suffix.lower() == '.mks':
            studio.tabs.setCurrentIndex(0)
            studio.set_raw(paths[0])
            return
        if tab == 3:
            supported = [p for p in paths if p.suffix.lower() in converter.VIDEOS + converter.AUDIO]
            studio.add_tools(supported)
            if len(supported) != len(paths):
                self.alert('В инструменты добавляются только видео и аудио.')
            return
        if tab == 0 and len(paths) > 1 and all(p.suffix.lower() in ('.mkv','.mp4') for p in paths):
            studio.queue(paths)
            return
        if tab in (0, 2) and len(paths) == 1 and paths[0].suffix.lower() == '.json':
            profile = studio.profile if tab == 0 else studio.final_profile
            profile.load(str(paths[0]))
            return
        files = {}
        for p in paths:
            ext = p.suffix.lower()
            if ext in ('.ass', '.srt'):
                key = 'subs'
            elif ext in converter.AUDIO:
                key = 'audio' if tab == 2 else 'media'
            elif ext in converter.VIDEOS or (tab == 0 and ext == '.mks'):
                key = 'media'
            else:
                self.alert(f'Неподдерживаемый файл: {p.name}')
                return
            if key in files:
                self.alert('Для этой вкладки выберите по одному файлу каждого типа.')
                return
            files[key] = p
        if tab == 2:
            for key, field in [('media', studio.video), ('audio', studio.audio), ('subs', studio.sub)]:
                if key in files:
                    field.setText(str(files[key]))
            if 'subs' in files:
                studio.current.setChecked(False)
            if 'media' in files and not studio.out.text():
                studio.out.setText(str(files['media'].parent))
            return
        if 'subs' in files and not self.open_subs(files['subs']):
            return
        if 'media' in files:
            path = files['media']
            if tab == 0 and path.suffix.lower() in converter.VIDEOS + ('.mks',):
                studio.set_raw(path)
                if 'subs' in files and path.suffix.lower() != '.mks':
                    studio.edit_video(path)
            else:
                studio.edit_video(path)

    def closeEvent(self, event):
        if self.studio.job:
            event.ignore()
            self.alert('Дождитесь окончания задачи или отмените её перед закрытием.')
            return
        if not self.confirm_loss():
            event.ignore()
            return
        self.studio.probe_timer.stop()
        if self.studio.probe:
            if not self.studio.probe.wait(1500):
                event.ignore()
                self.alert('Ещё проверяется длительность. Повторите закрытие через несколько секунд.')
                return
        self.player.stop()
        self.stop_jobs()
        for job in self.jobs:
            if not job.wait(2000):
                event.ignore()
                self.alert('Завершается чтение звука. Повторите закрытие через несколько секунд.')
                return
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName('Rabpartia')
    app.setStyle('Fusion')
    app.setStyleSheet((HERE / 'theme.qss').read_text(encoding='utf8'))
    ui = Editor()
    ui.showMaximized()
    for arg in sys.argv[1:]:
        ui.open_path(Path(arg))
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
