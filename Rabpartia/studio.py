"""Project tabs and background work for the portable editor."""
from dataclasses import replace
from functools import wraps
import json
from pathlib import Path
from time import monotonic

from media import open_local
import pysubs2
from PySide6.QtCore import QSaveFile, QIODevice, QThread, QTimer, Qt, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox, QProgressBar,
                               QScrollArea, QSpinBox, QTabWidget, QVBoxLayout, QWidget)

import converter
import pipeline as media
from sounds import analyse, CATEGORIES, detect
from subtitles import clock, read, validate_ass
from project import FIELDS, load_project

VIDEO = 'Видео (*.mkv *.mp4 *.mks)'
AUDIO = 'Звук (*.wav *.flac *.aac *.m4a *.mp3)'
SUBS = 'Субтитры (*.ass *.srt)'
PROJECT = 'Проект Rabpartia (*.rabpartia)'
CHECKED = Qt.CheckState.Checked


def guarded(method):
    @wraps(method)
    def call(self, *args):
        try:
            return method(self, *args)
        except Exception as exc:
            QMessageBox.warning(self, 'Rabpartia', str(exc))
    return call


def row(*widgets):
    line = QHBoxLayout()
    for w in widgets:
        if w is None:
            line.addStretch()
        else:
            line.addWidget(QLabel(w) if isinstance(w, str) else w)
    return line


def combo(values, editable=False):
    box = QComboBox()
    box.addItems(list(values))
    box.setEditable(editable)
    return box


def spin(lo, hi, value, suffix=''):
    field = QSpinBox()
    field.setRange(lo, hi)
    field.setValue(value)
    field.setSuffix(suffix)
    return field


def check(label, default=True):
    box = QCheckBox(label)
    box.setChecked(default)
    return box


def pick(widget, filters, field=None):
    name = QFileDialog.getOpenFileName(widget, 'Выбрать файл', '', filters)[0]
    if name and field is not None:
        field.setText(name)
    return name


def folder(widget, field):
    name = QFileDialog.getExistingDirectory(widget, 'Папка', field.text())
    if name:
        field.setText(name)


def existing(field):
    path = Path(field.text().strip()).resolve()
    if not path.is_file():
        raise ValueError('Выберите файл: ' + field.placeholderText())
    return path


def item_in(box, label, data, checked):
    item = QListWidgetItem(label, box)
    item.setData(Qt.ItemDataRole.UserRole, data)
    item.setCheckState(CHECKED if checked else Qt.CheckState.Unchecked)
    return item


def chosen(box):
    return [box.item(i).data(Qt.ItemDataRole.UserRole) for i in range(box.count())
            if box.item(i).checkState() == CHECKED]


class Worker(QThread):
    progress = Signal(int)

    def __init__(self, work, callback, parent):
        super().__init__(parent)
        self.work, self.callback = work, callback
        self.error = None
        self.cancelled = False

    def tick(self, value):
        if self.isInterruptionRequested():
            raise InterruptedError('Операция отменена')
        self.progress.emit(value)

    def run(self):
        try:
            self.result = self.work(self.tick)
        except InterruptedError as exc:
            self.cancelled = True
            self.error = str(exc)
        except Exception as exc:
            self.error = str(exc) or repr(exc)


class Profile(QGroupBox):
    def __init__(self, ui):
        super().__init__('HandBrake  /  профиль кодирования')
        layout = QFormLayout(self)
        self.list = QComboBox()
        self.list.currentIndexChanged.connect(self.reset)
        layout.addRow('Пресет', row(self.list, ui.button('Импорт JSON', self.load),
                                    ui.button('Сохранить как…', self.export)))
        self.advanced = check('Изменить параметры', False)
        self.details = QLabel()
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        layout.addRow(self.advanced, self.details)
        self.panel = QWidget()
        self.panel.setVisible(False)
        self.advanced.toggled.connect(self.panel.setVisible)
        grid = QFormLayout(self.panel)
        self.encoder = combo(['x264','x265','svt_av1','nvenc_h264','nvenc_h265','qsv_h264','vce_h264'], True)
        self.rf = spin(0, 63, 24)
        self.height = spin(0, 4320, 0, ' px')
        self.height.setSpecialValueText('Исходная')
        self.fps = combo(['auto','23.976','24','25','29.97','30','50','60'], True)
        self.mode = combo(['cfr', 'vfr', 'pfr'])
        self.audio = spin(32, 512, 160, ' кбит/с')
        self.crop = combo(['Авто','Осторожно','Без обрезки','Как в JSON'])
        self.size = spin(0, 100000, 0, ' МБ')
        self.size.setSpecialValueText('По качеству RF')
        grid.addRow('Видео', row(self.encoder, 'RF', self.rf, 'Макс. высота', self.height, 'Обрезка', self.crop))
        grid.addRow('Частота кадров', row(self.fps, self.mode, 'AAC', self.audio, 'Примерный размер', self.size))
        layout.addRow(self.panel)
        self.add(media.ANIME)

    def add(self, path, items=None):
        if items is None:
            _, items = media.presets(path)
        for i, item in enumerate(items):
            self.list.addItem(item['PresetName'], (str(path), i))

    @guarded
    def load(self, name=None):
        name = name or pick(self, 'HandBrake (*.json)')
        if name:
            n = self.list.count()
            self.add(name)
            self.list.setCurrentIndex(n)

    def current(self):
        path, index = self.list.currentData()
        data, items = media.presets(path)
        return data, items[index]

    @guarded
    def reset(self, _):
        _, p = self.current()
        self.encoder.setCurrentText(p['VideoEncoder'])
        self.rf.setValue(int(p.get('VideoQualitySlider', 24)))
        self.height.setValue(int(p.get('PictureHeight', 0)))
        self.mode.setCurrentText(p.get('VideoFramerateMode', 'cfr'))
        self.fps.setCurrentText(p.get('VideoFramerate', 'auto'))
        self.crop.setCurrentIndex(p.get('PictureCropMode', 0))
        self.audio.setValue((p.get('AudioList') or [{}])[0].get('AudioBitrate', 160))
        self.size.setValue(0)
        self.advanced.setChecked(False)
        self.details.setText(f"{self.encoder.currentText()}   ·   {p.get('VideoPreset', '')}   ·   RF {self.rf.value()}   ·   {self.mode.currentText().upper()}")

    def settings(self):
        path, index = self.list.currentData()
        opts = dict(preset=path, index=index)
        if self.advanced.isChecked():
            _, p = self.current()
            enc = self.encoder.currentText()
            changes = dict(VideoEncoder=enc, VideoQualitySlider=self.rf.value(), VideoQualityType=2,
                           VideoFramerate=self.fps.currentText(), VideoFramerateMode=self.mode.currentText(),
                           PictureHeight=self.height.value(), PictureCropMode=self.crop.currentIndex(),
                           AudioList=[dict(AudioEncoder='av_aac', AudioBitrate=self.audio.value(),
                                           AudioMixdown='stereo', AudioSamplerate='auto')])
            if enc != p['VideoEncoder']:
                changes.update(VideoPreset='medium' if enc in ('x264','x265') else '', VideoLevel='auto',
                               VideoProfile='auto', VideoTune='', VideoOptionExtra='')
            opts.update(changes=changes, mb=self.size.value(), kbps=self.audio.value())
        return opts

    @guarded
    def export(self):
        path = QFileDialog.getSaveFileName(self, 'Новый пресет', '', 'HandBrake (*.json)')[0]
        if path:
            data, p = self.current()
            p.update(self.settings().get('changes', {}))
            p['PresetName'] = Path(path).stem
            data['PresetList'] = [p]
            with open(path, 'x', encoding='utf8') as stream:
                json.dump(data, stream, indent=2)
            self.add(path)
            self.list.setCurrentIndex(self.list.count()-1)


class Review(QDialog):
    def __init__(self, ui, path, track, analysis):
        super().__init__(ui)
        self.setWindowTitle('YAMNet   /   Проверка звуков')
        self.resize(820, 680)
        self.analysis = analysis
        self.intervals = [(e.start, e.end) for e in ui.lines
                          if e.is_text and e.style != 'Sounds' and e.effect != 'YAMNet']
        self.existing = {(e.start, e.end) for e in ui.lines if e.style == 'Sounds' or e.effect == 'YAMNet'}
        self.audio = QAudioOutput(self)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio)
        self.stop = 0
        self.player.tracksChanged.connect(lambda: self.player.setActiveAudioTrack(track)
                                          if self.player.activeAudioTrack() != track else None)
        self.player.positionChanged.connect(self.position)
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.finished.connect(lambda _: self.player.stop())
        layout = QVBoxLayout(self)
        grid = QGridLayout()
        self.boxes = []
        for i, name in enumerate(CATEGORIES):
            box = check(name, i < 18)
            grid.addWidget(box, i//5, i%5)
            self.boxes.append(box)
        layout.addLayout(grid)
        self.sense, self.minimum, self.exclude = spin(1,99,70,'%'), spin(100,5000,500,' мс'), spin(0,100,50,'%')
        self.minimum.setSingleStep(50)
        layout.addLayout(row('Чувствительность', self.sense, 'Мин. длина', self.minimum,
                             'Порог пересечения с репликой', self.exclude))
        self.count = QLabel()
        layout.addLayout(row(self.count, None, ui.button('Пересчитать по настройкам', self.populate)))
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(self.listen)
        layout.addWidget(self.list)
        layout.addLayout(row(ui.button('▶ Прослушать', self.listen), None,
                             ui.button('Все', lambda: self.select(CHECKED)),
                             ui.button('Снять все', lambda: self.select(Qt.CheckState.Unchecked))))
        self.template = combo(['*звук*', '*{тип}*', '[{тип}]', '({тип})', '{тип}'], True)
        self.style = combo(dict.fromkeys(['Sounds', *ui.model.doc.styles]))
        self.actor = combo(['', *sorted({e.name for e in ui.lines if e.name})], True)
        layout.addLayout(row('Шаблон', self.template, 'Стиль', self.style, 'Актёр', self.actor))
        layout.addLayout(row(None, ui.button('Отмена', self.reject),
                             ui.button('Добавить выбранные', self.accept, primary=True)))
        self.populate()

    def position(self, ms):
        if self.player.isPlaying() and ms >= self.stop:
            self.player.pause()

    def listen(self):
        item = self.list.currentItem()
        if item:
            start, end, *_ = item.data(Qt.ItemDataRole.UserRole)
            self.stop = end + 150
            self.player.setPosition(max(0, start - 150))
            self.player.play()

    def select(self, state):
        for i in range(self.list.count()):
            self.list.item(i).setCheckState(state)

    def populate(self):
        self.list.clear()
        enabled = [box.text() for box in self.boxes if box.isChecked()]
        for hit in detect(self.analysis, enabled, 1-self.sense.value()/100, self.minimum.value(),
                          self.intervals, self.exclude.value()):
            a, b, name, score = hit
            if (a,b) not in self.existing:
                item_in(self.list, f'{clock(a)}   →   {clock(b)}       {score:.0%}      {name}', hit, True)
        self.count.setText(f'Новых событий: {self.list.count()}   ·   двойной щелчок для прослушивания')

    def events(self):
        return [pysubs2.SSAEvent(start=a, end=b, name=self.actor.currentText(), style=self.style.currentText(),
                                 effect='YAMNet', text=self.template.currentText().replace('{тип}', name))
                for a,b,name,_ in chosen(self.list)]


class Studio(QWidget):
    def __init__(self, ui, editor):
        super().__init__()
        self.ui = ui
        self.btn = ui.button
        self.job = self.project = self.probe = None
        self.diff = None
        self.probe_timer = QTimer(self, singleShot=True, interval=120)
        self.probe_timer.timeout.connect(self.probe_durations)
        self.tabs = QTabWidget()
        self.build_prep()
        self.tabs.addTab(editor, '02    Работа с субтитрами')
        self.build_finish()
        self.build_tools()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.addWidget(self.tabs)
        tools = QWidget()
        toolbar = row(self.btn('Открыть проект', self.open_project), self.btn('Сохранить проект', self.save_project))
        toolbar.setContentsMargins(4, 0, 4, 0)
        tools.setLayout(toolbar)
        self.tabs.setCornerWidget(tools)
        self.status = QLabel('')
        for label in (self.status, self.info, self.lengths):
            label.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setMinimumWidth(0)
        self.status.setWordWrap(True)
        self.progress = QProgressBar()
        self.cancel = self.btn('Отменить задачу', self.interrupt)
        layout.addLayout(row(self.status, self.progress, self.cancel))
        self.progress.hide()
        self.cancel.hide()
        self.tabs.currentChanged.connect(lambda i: ui.player.pause() if i != 1 else None)
        self.tabs.setCurrentIndex(1)

    def page(self, title):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(26, 22, 26, 18)
        layout.setSpacing(14)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        self.tabs.addTab(scroll, title)
        return layout

    def file_row(self, field, filters):
        field.setReadOnly(True)
        return row(field, self.btn('Обзор…', lambda: pick(self, filters, field)))

    def build_prep(self):
        layout = self.page('01    Подготовка видео')
        self.raw = QLineEdit(placeholderText='Оригинал · перетащите MKV, MKS или MP4 сюда')
        self.raw.setReadOnly(True)
        layout.addLayout(row(self.raw, self.btn('Выбрать исходник…', self.choose_raw, primary=True),
                             self.btn('В редактор', self.edit_raw)))
        self.info = QLabel('Выберите исходник, чтобы увидеть дорожки и вложения.')
        layout.addWidget(self.info)
        group = QGroupBox('Дорожки субтитров и шрифты   /   MKVExtract')
        grid = QVBoxLayout(group)
        self.tracks = QListWidget()
        self.tracks.setMinimumHeight(105)
        grid.addWidget(self.tracks)
        grid.addLayout(row(self.btn('Извлечь выбранные…', self.unpack),
                           self.btn('Извлечь и открыть ASS / SRT…', lambda: self.unpack(True)), None))
        layout.addWidget(group, 1)
        self.profile = Profile(self.ui)
        layout.addWidget(self.profile)
        self.track = combo(['По пресету'])
        self.auto = check('Открыть готовый MP4 в редакторе')
        layout.addLayout(row('Звук', self.track, self.auto, None, self.btn('Очередь файлов…', self.queue),
                             self.btn('Сжать в MP4…', self.compress, primary=True)))
        self.proxy = QLineEdit(placeholderText='Здесь появится путь к рабочей копии')
        self.proxy.setReadOnly(True)
        layout.addLayout(row('Рабочая копия', self.proxy, self.btn('Открыть копию', self.edit_proxy)))

    def build_finish(self):
        layout = self.page('03    Финальный вывод')
        self.video = QLineEdit(placeholderText='Исходное видео MKV или MP4')
        layout.addLayout(self.file_row(self.video, VIDEO))
        self.out = QLineEdit(placeholderText='Папка для готовых файлов')
        layout.addLayout(row(self.out, self.btn('Папка вывода…', lambda: folder(self, self.out))))
        self.intro = QLineEdit(placeholderText='Необязательно · перетащите сюда видео со звуком')
        self.intro.setReadOnly(True)
        layout.addLayout(row('Заставка', self.intro,
                             self.btn('Выбрать заставку…', lambda: pick(self, 'Видео (*.mkv *.mp4 *.mov *.webm *.avi *.m4v)', self.intro)),
                             self.btn('Убрать', self.intro.clear)))
        self.intro_quality = combo(['Сборка MKV · сохранить видео серии без перекодирования',
                                    'Сборка MKV · перекодировать в H.264, CRF 14 (высокое качество)',
                                    'Сборка MKV · перекодировать в H.264, CRF 18 (стандарт)'])
        self.intro_quality.hide()
        layout.addWidget(self.intro_quality)
        self.intro_note = QLabel('При несовместимости заставки сборка без потерь остановится. '
                                 'Звук склейки — стерео 48 кГц, без озвучки используется первая дорожка серии. '
                                 'Прожиг всегда меняет изображение и использует звук видео.')
        self.intro_note.setWordWrap(True)
        self.intro_note.hide()
        layout.addWidget(self.intro_note)
        self.make_mp4 = check('После сборки MKV создать рядом MP4', True)
        self.mp4_audio = combo(['Без потерь · WAV 16/24 бит → ALAC', 'Совместимость · AAC 320 кбит/с'])
        self.mp4_audio.setEnabled(True)
        self.make_mp4.toggled.connect(self.mp4_audio.setEnabled)
        layout.addLayout(row(self.make_mp4, 'Звук MP4', self.mp4_audio, None))
        burn = QGroupBox('Прожиг  /  текст становится частью изображения')
        grid = QVBoxLayout(burn)
        self.sub = QLineEdit(placeholderText='ASS или SRT')
        self.current = check('Из редактора')
        self.sub.setReadOnly(True)
        self.sub.textChanged.connect(lambda _: self.current.setChecked(False))
        grid.addLayout(row(self.current, self.sub, self.btn('Выбрать субтитры…', self.pick_sub)))
        self.engine = combo(['HandBrake', 'FFmpeg · libass / x264 RF 18'])
        self.format = combo(['MP4', 'MKV'])
        self.format.setCurrentIndex(1)
        self.fonts_dir = QLineEdit(placeholderText='Дополнительные шрифты TTF / OTF')
        self.font_button = self.btn('Шрифты…', lambda: folder(self, self.fonts_dir))
        grid.addLayout(row(self.engine, self.format, self.fonts_dir, self.font_button))
        self.final_profile = Profile(self.ui)
        grid.addWidget(self.final_profile)
        self.engine.currentIndexChanged.connect(self.switch_engine)
        self.switch_engine(0)
        self.burn_button = self.btn('Прожечь субтитры…', self.burn, primary=True)
        grid.addLayout(row(None, self.burn_button))
        layout.addWidget(burn)
        mux = QGroupBox('Сборка MKV  /  замена звука и сохранение исходного видео по умолчанию')
        grid = QVBoxLayout(mux)
        self.audio = QLineEdit(placeholderText='Сведённая озвучка WAV / FLAC / AAC / M4A / MP3')
        grid.addLayout(self.file_row(self.audio, AUDIO))
        self.lengths = QLabel('')
        self.audio.textChanged.connect(self.compare)
        self.video.textChanged.connect(self.compare)
        grid.addWidget(self.lengths)
        self.name = QLineEdit('Рабочая партия')
        self.lang = combo(['rus','eng','jpn','und'], True)
        self.delay = spin(-3600000, 3600000, 0, ' мс')
        grid.addLayout(row('Название', self.name, 'Язык', self.lang, 'Сдвиг озвучки', self.delay))
        self.keep = [check('Главы'), check('Вложения и шрифты'), check('Субтитры', False)]
        note = QLabel('MKV → MP4: видеодорожка готового MKV копируется без перекодирования. Отдельные субтитры и шрифты остаются только в MKV.')
        note.setObjectName('muted')
        note.setWordWrap(True)
        grid.addWidget(note)
        grid.addLayout(row('Оставить:', *self.keep, None, self.btn('Собрать MKV…', self.mux, primary=True)))
        layout.addWidget(mux)
        self.intro.textChanged.connect(self.intro_changed)
        layout.addStretch()

    def intro_changed(self, path):
        enabled = bool(path)
        self.intro_note.setVisible(enabled)
        self.intro_quality.setVisible(enabled)
        self.intro_quality.setCurrentIndex(0)
        self.format.setVisible(not enabled)
        self.burn_button.setText('Прожечь и собрать MKV с заставкой…' if enabled else 'Прожечь субтитры…')

    def final_options(self, opts):
        if self.intro.text():
            opts['intro'] = existing(self.intro)
            if opts.get('mux'):
                opts['intro_quality'] = ('copy', '14', '18')[self.intro_quality.currentIndex()]
        if self.make_mp4.isChecked():
            opts['mp4'] = 'aac' if self.mp4_audio.currentIndex() else 'lossless'
        return opts

    def build_tools(self):
        layout = self.page('04    Инструменты')
        self.tool_files = QListWidget()
        self.tool_files.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.tool_files.setMinimumHeight(120)
        self.tool_count = QLabel('Файлов: 0')
        layout.addLayout(row('Перетащите видео или аудио в окно', None, self.tool_count,
                             self.btn('Добавить файлы…', self.choose_tools),
                             self.btn('Убрать выбранные', self.remove_tools),
                             self.btn('Очистить', lambda: self.remove_tools(True))))
        layout.addWidget(self.tool_files, 1)
        group = QGroupBox('FFmpeg   /   обработка очереди')
        grid = QVBoxLayout(group)
        self.operation = combo(converter.ACTIONS.values())
        self.operation.setMinimumWidth(320)
        self.track_no = spin(1, 128, 1)
        self.sound_type = combo(converter.AUDIO_FORMATS)
        self.mp3_rate = combo(['128', '160', '192', '256', '320'])
        self.mp3_rate.setCurrentText('320')
        self.copy_audio = check('Копировать звук без перекодирования', False)
        self.crf = spin(0, 51, 22)
        self.start_sec = QDoubleSpinBox()
        self.start_sec.setRange(0, 36000)
        self.start_sec.setSuffix(' с')
        self.length_sec = QDoubleSpinBox()
        self.length_sec.setRange(0, 36000)
        self.length_sec.setValue(5)
        self.length_sec.setSuffix(' с')
        self.length_sec.setSpecialValueText('До конца')
        self.image_type = combo(['PNG','JPG'])
        self.gif_width = spin(100,1920,640,' px')
        self.gif_fps = spin(1,50,15)
        grid.addLayout(row('Действие', self.operation, None))
        controls = QGridLayout()
        self.tool_fields = {}
        for label, field in [('Аудиодорожка №', self.track_no), ('Формат', self.sound_type),
                             ('MP3 · кбит/с', self.mp3_rate), ('Качество CRF', self.crf),
                             ('Начало', self.start_sec), ('Длина', self.length_sec),
                             ('Кадры', self.image_type), ('Макс. ширина', self.gif_width), ('FPS', self.gif_fps)]:
            self.tool_fields[field] = QLabel(label)
        self.tool_controls = controls
        grid.addLayout(controls)
        grid.addWidget(self.copy_audio)
        self.tool_note = QLabel()
        self.tool_note.setObjectName('muted')
        self.tool_note.setWordWrap(True)
        grid.addWidget(self.tool_note)
        layout.addWidget(group)
        self.tools_folder = QLineEdit(placeholderText='Рядом с каждым исходником')
        self.tools_folder.setClearButtonEnabled(True)
        layout.addLayout(row('Папка вывода', self.tools_folder, self.btn('Обзор…', lambda: folder(self, self.tools_folder))))
        layout.addLayout(row('При совпадении имён добавится номер. Исходники не изменяются.', None,
                             self.btn('Запустить очередь', self.run_tools, primary=True)))
        self.operation.currentIndexChanged.connect(self.tool_settings)
        self.sound_type.currentIndexChanged.connect(self.tool_settings)
        self.tool_settings()

    def tool_settings(self):
        action = list(converter.ACTIONS)[self.operation.currentIndex()]
        fields = {'mp4': [self.track_no], 'mkv': [], 'mute': [],
                  'audio': [self.track_no, self.sound_type], 'compress': [self.track_no, self.crf],
                  'gif': [self.start_sec, self.length_sec, self.gif_width, self.gif_fps],
                  'frames': [self.start_sec, self.length_sec, self.image_type]}[action]
        if action == 'audio' and self.sound_type.currentText() == 'MP3':
            fields.append(self.mp3_rate)
        self.copy_audio.setVisible(action == 'mp4')
        self.length_sec.setMinimum(.1 if action == 'gif' else 0)
        self.length_sec.setSpecialValueText('' if action == 'gif' else 'До конца')
        self.length_sec.setMaximum(60 if action == 'gif' else 36000)
        for field, label in self.tool_fields.items():
            for widget in (label, field):
                self.tool_controls.removeWidget(widget)
                widget.setVisible(field in fields)
        for i, field in enumerate(fields):
            self.tool_controls.addWidget(self.tool_fields[field], 0, i*2)
            self.tool_controls.addWidget(field, 0, i*2+1)
        self.tool_note.setText({
            'mp4': 'Первый видеопоток и выбранный звук (AAC 320 кбит/с или копия при совместимости). Без отдельных субтитров.',
            'mkv': 'Первый видеопоток и все аудиодорожки без перекодирования. Без вложений и отдельных субтитров.',
            'mute': 'Только первый видеопоток, без перекодирования. Прожжённый текст останется на изображении.',
            'audio': 'Номер дорожки считается от 1. MKA сохраняет исходный кодек; WAV — PCM 16 бит.',
            'compress': 'Чем меньше CRF, тем выше качество и больше файл. Звук — AAC 160 кбит/с.',
            'gif': 'Зацикленный GIF без звука, до 60 секунд. Время отсчитывается от начала видео.',
            'frames': 'Каждый кадр — отдельный файл в новой папке. Длина 0 — до конца видео. Потребуется много места.',
        }[action])

    def choose_tools(self):
        patterns = ' '.join('*'+ext for ext in converter.VIDEOS + converter.AUDIO)
        names = QFileDialog.getOpenFileNames(self, 'Добавить в очередь', '', f'Видео и звук ({patterns})')[0]
        self.add_tools([Path(n) for n in names])

    def tool_paths(self):
        return [Path(self.tool_files.item(i).text()) for i in range(self.tool_files.count())]

    def add_tools(self, paths):
        known = set(self.tool_paths())
        if not known and paths and all(p.suffix.lower() in converter.AUDIO for p in paths):
            self.operation.setCurrentIndex(list(converter.ACTIONS).index('audio'))
        for path in paths:
            path = path.resolve()
            if path not in known:
                self.tool_files.addItem(str(path))
                known.add(path)
        self.tool_count.setText(f'Файлов: {len(known)}')

    def remove_tools(self, clear=False):
        if clear:
            self.tool_files.clear()
        else:
            for item in self.tool_files.selectedItems():
                self.tool_files.takeItem(self.tool_files.row(item))
        self.tool_count.setText(f'Файлов: {self.tool_files.count()}')

    @guarded
    def run_tools(self):
        action = list(converter.ACTIONS)[self.operation.currentIndex()]
        opts = converter.Options(action, audio=self.sound_type.currentText(), track=self.track_no.value(),
                                 bitrate=int(self.mp3_rate.currentText()), quality=self.crf.value(),
                                 start=self.start_sec.value(), length=self.length_sec.value(),
                                 image=self.image_type.currentText().lower(), fps=self.gif_fps.value(),
                                 width=self.gif_width.value(), copy_audio=self.copy_audio.isChecked())
        directory = self.tools_folder.text().strip()
        jobs = converter.plan(self.tool_paths(), Path(directory).resolve() if directory else None, opts)
        if action == 'frames' and (not opts.length or opts.length > 60):
            if QMessageBox.question(self, 'Извлечение кадров', 'Будет создано много файлов. Продолжить?') != QMessageBox.StandardButton.Yes:
                return
        self.start(f'{converter.ACTIONS[action]} · {len(jobs)}', lambda tick: converter.convert(jobs, opts, tick))

    def switch_engine(self, i):
        self.final_profile.setVisible(not i)
        self.font_button.setVisible(bool(i))
        self.fonts_dir.setVisible(bool(i))

    def pick_sub(self):
        if pick(self, SUBS, self.sub):
            self.current.setChecked(False)

    def compare(self, _):
        # Several fields can change during a project load or one Explorer drop.
        self.diff = None
        self.probe_timer.stop()
        self.lengths.clear()
        if self.audio.text() and self.video.text():
            self.lengths.setText('Проверяем длительность…')
            self.probe_timer.start()

    def probe_durations(self):
        if self.probe:
            return  # finished() will check for a newer pair
        pair = self.video.text(), self.audio.text()
        if not all(pair):
            return

        def measure(tick):
            times = []
            for filename in pair:
                tick(-1)
                if not Path(filename).is_file():
                    raise FileNotFoundError(filename)
                times.append(round(media.duration(Path(filename).resolve()) * 1000))
            return times

        self.probe = Worker(measure, None, self)
        self.probe.pair = pair
        self.probe.finished.connect(self.durations_ready)
        self.probe.start()

    def durations_ready(self):
        task, self.probe = self.probe, None
        task.deleteLater()
        if task.pair != (self.video.text(), self.audio.text()):
            self.compare(None)
        elif task.error:
            self.lengths.setText(task.error)
        else:
            v, a = task.result
            self.diff = a - v
            self.lengths.setText(f'Видео  {clock(v)}     Звук  {clock(a)}     Разница  {a-v:+} мс')

    def interrupt(self):
        if self.job:
            self.job.requestInterruption()
            self.cancel.setEnabled(False)

    def start(self, title, work, callback=None):
        if self.job:
            raise ValueError('Дождитесь окончания текущей задачи или отмените её.')
        self.job = Worker(work, callback, self)
        self.job.progress.connect(self.update_progress)
        self.job.finished.connect(self.complete)
        self.started = monotonic()
        self.status.setText(title)
        self.progress.show()
        self.update_progress(-1)
        self.cancel.setEnabled(True)
        self.cancel.show()
        self.job.start()

    def update_progress(self, n):
        self.progress.setRange(0, 0 if n < 0 else 100)
        if n >= 0:
            self.progress.setValue(n)
            eta = int((monotonic()-self.started)*(100-n)/n) if n else 0
            self.progress.setFormat(f'%p%   ≈ {eta//60}:{eta%60:02}' if eta else '%p%')

    @guarded
    def complete(self):
        job, self.job = self.job, None
        self.progress.hide()
        self.cancel.hide()
        job.deleteLater()
        if job.error:
            self.status.setText('Задача остановлена')
            if self.info.text() == 'Чтение дорожек…':
                self.info.setText('Анализ не завершён. Выберите файл повторно.')
            if job.cancelled:
                self.status.setText(job.error)
            else:
                QMessageBox.warning(self, 'Задача не завершена', job.error)
            return
        self.status.setText('Готово' + (': ' + str(job.result) if isinstance(job.result, (Path,str)) else ''))
        if job.callback:
            job.callback(job.result)

    def choose_raw(self):
        name = pick(self, VIDEO)
        if name:
            self.set_raw(Path(name))

    @guarded
    def set_raw(self, path):
        if self.job:
            raise ValueError('Дождитесь завершения задачи.')
        path = path.resolve()
        self.raw.setText(str(path))
        self.video.setText(str(path))
        self.out.setText(str(path.parent))
        self.proxy.clear()
        self.tracks.clear()
        self.track.clear()
        self.track.addItem('По пресету')
        self.info.setText('Чтение дорожек…')
        self.start('Анализ исходника', lambda tick: media.identify(path, tick), self.scanned)

    def scanned(self, info):
        props = info['container']['properties']
        desc = [clock(int(props.get('duration',0)/1e6)), f"{Path(self.raw.text()).stat().st_size/1e6:.1f} МБ"]
        for t in info['tracks']:
            p = t['properties']
            if t['type'] == 'video':
                desc.extend([t['codec'], p.get('pixel_dimensions','')])
                if p.get('default_duration'):
                    desc.append(f"{1e9/p['default_duration']:.3f} FPS")
            elif t['type'] == 'audio':
                self.track.addItem(f"{self.track.count()} · {p.get('language','und')} · {t['codec']} {p.get('track_name','')}")
        self.info.setText('    /    '.join(desc))
        for item in media.track_files(info):
            entry = item_in(self.tracks, item[0], item, False)
            if not item[-1]:
                entry.setFlags(Qt.ItemFlag.NoItemFlags)
        if not self.tracks.count():
            self.info.setText(self.info.text() + '    /    Субтитров и шрифтов нет')

    @guarded
    def unpack(self, edit=False):
        src = existing(self.raw)
        selected = chosen(self.tracks)
        if not selected or (edit and not any(s[-1].endswith(('.ass','.srt')) for s in selected)):
            raise ValueError('Отметьте дорожки. Для редактора нужны ASS или SRT.')
        dest = QFileDialog.getExistingDirectory(self, 'Извлечь в папку', str(src.parent))
        if not dest:
            return
        def ready(paths):
            self.status.setText(f'Извлечено: {len(paths)}   ·   {dest}')
            if edit:
                if not self.ui.open_subs(next(f for f in paths if f.suffix in ('.ass','.srt'))):
                    return
                if src.suffix.lower() != '.mks':
                    self.edit_video(Path(self.proxy.text()) if self.proxy.text() else src)
                else:
                    self.tabs.setCurrentIndex(1)
        self.start('Извлечение', lambda tick: media.extract(src, Path(dest), selected, tick), ready)

    def edit_video(self, path):
        self.tabs.setCurrentIndex(1)
        self.ui.open_media(path)

    @guarded
    def edit_raw(self):
        self.edit_video(existing(self.raw))

    @guarded
    def edit_proxy(self):
        self.edit_video(existing(self.proxy))

    def target(self, src, label, ext, prep=False):
        base = src.parent if prep or not self.out.text() else Path(self.out.text())
        name = QFileDialog.getSaveFileName(self, 'Имя результата', str(base / (src.stem+label+ext)), f'Видео (*{ext})')[0]
        if name:
            dest = Path(name if name.lower().endswith(ext) else name + ext).resolve()
            if dest.exists():
                raise FileExistsError('Для защиты исходников выберите новое имя.')
            if not prep:
                self.out.setText(str(dest.parent))
            return dest

    @guarded
    def compress(self):
        src = existing(self.raw)
        dest = self.target(src, ' — работа', '.mp4', True)
        if dest:
            settings = dict(self.profile.settings(), track=self.track.currentIndex())
            previous = self.ui.player.source()
            auto = self.auto.isChecked()
            def ready(path):
                self.proxy.setText(str(path))
                if auto and self.ui.player.source() == previous and self.tabs.currentIndex() == 0:
                    self.edit_video(path)
            self.start('Сжатие MP4', lambda tick: media.render(src, dest, settings, tick), ready)

    @guarded
    def queue(self, names=None):
        names = names or QFileDialog.getOpenFileNames(self, 'Очередь · звук по пресету', '', 'Видео (*.mkv *.mp4)')[0]
        if not names:
            return
        dest = QFileDialog.getExistingDirectory(self, 'Папка для рабочих копий')
        if not dest:
            return
        jobs = [(Path(name), Path(dest)/(Path(name).stem+' — работа.mp4')) for name in names]
        if len({p for _,p in jobs}) < len(jobs) or any(p.exists() for _,p in jobs):
            raise ValueError('Имена результатов совпадают или файлы уже существуют.')
        opts = self.profile.settings()
        def work(tick):
            for i,(src,out) in enumerate(jobs):
                tick(i*100//len(jobs))
                media.render(src, out, opts, lambda n: tick((i*100+max(0,n))//len(jobs)))
            return dest
        self.start(f'Очередь MP4 · {len(jobs)}', work)

    @guarded
    def burn(self):
        src = existing(self.video)
        doc = self.ui.model.doc if self.current.isChecked() else read(existing(self.sub))
        if not doc.events:
            raise ValueError('Нет реплик для прожига.')
        validate_ass(doc)
        ass = doc.to_string('ass').encode('utf-8-sig')
        ext = '.mkv' if self.intro.text() else '.' + self.format.currentText().lower()
        dest = self.target(src, ' — прожиг', ext)
        if dest:
            opts = (dict(libass=True, fonts_dir=self.fonts_dir.text()) if self.engine.currentIndex()
                    else self.final_profile.settings())
            if ext == '.mkv':
                self.final_options(opts)
                title = 'Прожиг с заставкой' if opts.get('intro') else 'Прожиг субтитров'
                self.start(title, lambda tick: media.assemble(src, dest, opts, tick, ass))
            else:
                self.start('Прожиг субтитров', lambda tick: media.render(src, dest, opts, tick, ass))

    @guarded
    def mux(self):
        src = existing(self.video)
        audio = existing(self.audio) if self.audio.text() or not self.intro.text() else None
        if audio and self.diff is None:
            raise ValueError(self.lengths.text() or 'Не удалось проверить длительность.')
        if audio and abs(self.diff) > 500 and QMessageBox.question(self,'Проверьте синхронизацию',
                self.lengths.text() + '\nПродолжить?') != QMessageBox.StandardButton.Yes:
            return
        if self.intro.text() and self.intro_quality.currentIndex() != 0:
            if QMessageBox.question(self, 'Перекодирование серии',
                                    'Вся серия будет перекодирована в H.264, 8 бит (SDR). '
                                    'Возможна потеря качества. Продолжить?',
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        dest = self.target(src, ' [Рабочая партия]', '.mkv')
        if dest:
            ch, fonts, subs = [box.isChecked() for box in self.keep]
            opts = dict(mux=True, audio=audio, name=self.name.text(), delay=self.delay.value(),
                        lang=self.lang.currentText(), chapters=ch, fonts=fonts, subs=subs)
            self.final_options(opts)
            title = 'Сборка MKV → MP4' if opts.get('mp4') else 'Сборка MKV'
            if opts.get('intro'):
                title += ' · с заставкой'
            self.start(title, lambda tick: media.assemble(src, dest, opts, tick))

    @guarded
    def sounds(self):
        from PySide6.QtWidgets import QInputDialog
        source = self.ui.player.source().toLocalFile()
        sources = list(dict.fromkeys(p for p in [source, self.raw.text()] if p))
        other = 'Другой файл…'
        choice, ok = QInputDialog.getItem(self,'Анализ звуков','Видео или аудио', [*sources,other], 0, False)
        if not ok:
            return
        if choice == other:
            choice = pick(self, 'Видео и звук (*.*)')
            if not choice:
                return
        if not Path(choice).is_file():
            raise FileNotFoundError(choice)
        with open_local(choice) as src:
            tracks = [f"{i+1} · {s.metadata.get('language','')} · {s.metadata.get('title','')} · {s.name}"
                      for i,s in enumerate(src.streams.audio)]
        if not tracks:
            raise ValueError('Нет аудиодорожек.')
        track = 0
        if len(tracks)>1:
            label, ok = QInputDialog.getItem(self, 'Анализ звуков','Дорожка', tracks, 0, False)
            if not ok:
                return
            track = tracks.index(label)
        doc = self.ui.model.doc
        previous = self.ui.player.source()
        def ready(data):
            if doc is not self.ui.model.doc or previous != self.ui.player.source():
                raise ValueError('Документ сменился. Повторите анализ для нового документа.')
            self.ui.player.pause()
            dlg = Review(self.ui, choice, track, data)
            try:
                if dlg.exec():
                    self.ui.add_sounds(dlg.events())
            finally:
                dlg.deleteLater()
        self.start('YAMNet · анализ звуков', lambda tick: analyse(choice, track, tick, compact=True), ready)

    @guarded
    def save_project(self):
        if not self.ui.history.isClean() and not self.ui.save():
            return
        name = QFileDialog.getSaveFileName(self, 'Сохранить проект', str(self.project or 'Серия.rabpartia'), PROJECT)[0]
        if not name:
            return
        path = self.ui.output_path(name, '.rabpartia')
        if not path:
            return
        data = {k:getattr(self,k).text() for k in FIELDS}
        data.update(version=1, media=self.ui.player.source().toLocalFile(),
                    subtitles=str(self.ui.path or ''), position=self.ui.wave.position,
                    delay=self.delay.value(), language=self.lang.currentText(), tab=self.tabs.currentIndex(),
                    engine=self.engine.currentIndex(), fmt=self.format.currentIndex(), current=self.current.isChecked(),
                    make_mp4=self.make_mp4.isChecked(), mp4_audio=self.mp4_audio.currentIndex(),
                    keep=[b.isChecked() for b in self.keep], track=self.track.currentIndex(),
                    profiles=[p.settings() for p in (self.profile,self.final_profile)])
        target = QSaveFile(str(path))
        raw = json.dumps(data, ensure_ascii=False, indent=2).encode('utf8')
        if not target.open(QIODevice.OpenModeFlag.WriteOnly) or target.write(raw) != len(raw) or not target.commit():
            raise OSError(target.errorString())
        self.project = path
        self.status.setText('Проект сохранён: ' + str(path))

    @guarded
    def open_project(self, path=None):
        if self.job:
            raise ValueError('Дождитесь окончания текущей задачи.')
        path = path or pick(self, PROJECT)
        if not path:
            return
        data = load_project(path)
        # Check references before discarding any current UI state. Do not follow
        # a network share from a project without explicit user confirmation.
        refs = [data[k] for k in FIELDS if k != 'name'] + [data['media'], data['subtitles']]
        refs += [opts['preset'] for opts in data['profiles']]
        if any(ref.replace('\\', '/').startswith('//') for ref in refs):
            if QMessageBox.question(self, 'Сетевые файлы', 'Проект ссылается на сетевые пути. Разрешить доступ?',
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        imported = []
        for opts in data['profiles']:
            preset = Path(opts['preset'])
            if not preset.is_file():
                if preset.name != media.ANIME.name:
                    if QMessageBox.question(self, 'Не найден пресет',
                                            f'{preset}\nОткрыть проект с пресетом «Аниме 1080»?',
                                            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                            QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                        return
                preset = media.ANIME
                opts['index'] = 0
            _, items = media.presets(preset)
            if opts['index'] >= len(items):
                raise ValueError(f'Пресет не найден: {preset}')
            imported.append((preset, items))
        if not self.ui.confirm_loss():
            return
        # Save may have just rewritten the very ASS referenced by this project.
        doc = read(data['subtitles']) if data['subtitles'] else pysubs2.SSAFile()
        self.project = Path(path)
        self.ui.stop_jobs()
        self.ui.current_job = self.ui.video_job = None
        self.ui.player.stop()
        self.ui.player.setSource(QUrl())
        self.ui.seek_timer.stop()
        self.ui.pending_seek = self.ui.stop_at = None
        self.ui.wave.position = self.ui.wave.duration = 0
        self.ui.set_document(doc, Path(data['subtitles']) if data['subtitles'] else None)
        self.ui.preview.image = type(self.ui.preview.image)()
        self.ui.preview.name = ''
        self.ui.wave.peaks = self.ui.wave.cached = None
        self.ui.hint('')
        self.ui.refresh_preview()
        self.ui.preview.update()
        self.tracks.clear()
        self.track.clear()
        self.track.addItem('По пресету')
        self.info.clear()
        if Path(data['raw']).is_file():
            self.set_raw(Path(data['raw']))
            if self.job:
                def restore_track():
                    index = data['track']
                    self.track.setCurrentIndex(index if 0 <= index < self.track.count() else 0)
                self.job.finished.connect(restore_track)
        for k in FIELDS:
            getattr(self,k).setText(data[k])
        self.intro_quality.setCurrentIndex(0)
        self.delay.setValue(data['delay'])
        self.lang.setCurrentText(data['language'])
        self.engine.setCurrentIndex(data['engine'])
        self.format.setCurrentIndex(data['fmt'])
        self.current.setChecked(data['current'])
        self.make_mp4.setChecked(data.get('make_mp4', False))
        self.mp4_audio.setCurrentIndex(data.get('mp4_audio', 0))
        for b, flag in zip(self.keep, data['keep']):
            b.setChecked(flag)
        self.tabs.setCurrentIndex(data['tab'])
        if Path(data['media']).is_file():
            self.ui.open_media(Path(data['media']))
        self.ui.seek(data['position'])
        self.ui.wave.reveal(data['position'])
        for profile, opts, (preset, items) in zip((self.profile,self.final_profile), data['profiles'], imported):
            profile.list.setCurrentIndex(0)
            profile.reset(0)
            if preset != media.ANIME:
                index = next((i for i in range(profile.list.count())
                              if tuple(profile.list.itemData(i)) == (str(preset), opts['index'])), None)
                if index is None:
                    index = profile.list.count() + opts['index']
                    profile.add(preset, items)
                profile.list.setCurrentIndex(index)
            if 'changes' in opts:
                c = opts['changes']
                profile.advanced.setChecked(True)
                profile.encoder.setCurrentText(c['VideoEncoder'])
                profile.rf.setValue(c['VideoQualitySlider'])
                profile.mode.setCurrentText(c['VideoFramerateMode'])
                profile.fps.setCurrentText(c['VideoFramerate'])
                profile.crop.setCurrentIndex(c['PictureCropMode'])
                profile.height.setValue(c['PictureHeight'])
                profile.size.setValue(opts['mb'])
                profile.audio.setValue(opts['kbps'])
        missing = [data[k] for k in ('raw','media','audio','proxy','video','sub','intro') if data[k] and not Path(data[k]).is_file()]
        if missing:
            QMessageBox.warning(self, 'Файлы не найдены', '\n'.join(missing))
