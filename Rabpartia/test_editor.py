"""Run directly to test core logic and the actual GUI with Qt's offscreen plugin."""
import os
from pathlib import Path
import tempfile
import time
import unittest
import wave

import av
import numpy as np
import pysubs2
from media import FrameReader, envelope
from subtitles import TimeIndex, read, split_line, write


def make_movie(path):
    # A seekable H.264 Matroska fixture: red, then green, then blue.
    with av.open(str(path), 'w') as movie:
        stream = movie.add_stream('libx264', rate=10)
        stream.width, stream.height = 160, 90
        stream.pix_fmt = 'yuv420p'
        stream.gop_size = 12
        for i in range(30):
            pixels = np.zeros((90, 160, 3), dtype=np.uint8)
            pixels[:, :, i // 10] = 240
            frame = av.VideoFrame.from_ndarray(pixels, format='rgb24')
            for packet in stream.encode(frame):
                movie.mux(packet)
        for packet in stream.encode():
            movie.mux(packet)


class Core(unittest.TestCase):
    def test_mkv_frames(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'Тест [1080].mkv'
            make_movie(path)
            with av.open(str(path)) as movie:
                reader = FrameReader(movie)
                for pos in (0, 2450, 720, 1050, 1570, 0, 2980):
                    rgb = reader.at(pos)
                    self.assertEqual(int(rgb[40, 60].argmax()), pos // 1000)
                self.assertIsNone(reader.at(0, lambda: True))

    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            srt = Path(folder) / 'Сцена 01.srt'
            srt.write_bytes('1\n00:00:01,000 --> 00:00:02,200\nПривет,\nмир!\n\n'.encode('cp1251'))
            doc = read(srt)
            self.assertEqual(doc[0].plaintext, 'Привет,\nмир!')
            doc[0].name = 'Алёна'
            doc[0].text = r'{\i1}Привет,\Nмир!'
            doc[0].layer = 4
            doc.append(pysubs2.SSAEvent(start=3000, end=4000, type='Comment', text='Дубль'))
            ass = srt.with_suffix('.ass')
            write(doc, ass)
            saved = read(ass)
            self.assertEqual(saved[0].as_dict(), doc[0].as_dict())
            self.assertTrue(saved[1].is_comment)
            write(saved, srt)
            self.assertEqual(len(read(srt)), 1)
            self.assertEqual(read(srt)[0].plaintext, 'Привет,\nмир!')
            original = ass.read_bytes()
            saved[0].name = 'А,Б'
            with self.assertRaises(ValueError):
                write(saved, ass)
            self.assertEqual(ass.read_bytes(), original)

    def test_intervals(self):
        doc = [pysubs2.SSAEvent(start=a, end=b, text=str(i))
               for i, (a, b) in enumerate([(2000, 3000), (0, 8000), (5000, 5100), (8000, 8900)])]
        index = TimeIndex(doc)
        self.assertEqual(index.overlaps, {0, 1, 2})
        self.assertEqual(index.caption(8000), '3')
        self.assertEqual(index.caption(2000), '1\n0')
        self.assertEqual(index.between(3000, 5000), [1])
        with self.assertRaises(ValueError):
            split_line(doc[0], 3000, 0)

    def test_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'трек.wav'
            samples = np.zeros(48000, dtype='<i2')
            samples[12000:24000] = 16384
            with wave.open(str(path), 'wb') as stream:
                stream.setparams((1, 2, 48000, 0, 'NONE', 'NONE'))
                stream.writeframes(samples.tobytes())
            peaks = envelope(path)
            self.assertEqual(len(peaks), 100)
            self.assertAlmostEqual(peaks[30], .5, places=3)
            self.assertEqual(peaks[80], 0)
            self.assertIsNone(envelope(path, lambda: True))


class Desktop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        from PySide6.QtWidgets import QApplication
        from main import HERE
        cls.app = QApplication([])
        cls.app.setStyle('Fusion')
        cls.app.setStyleSheet((HERE / 'theme.qss').read_text(encoding='utf8'))
        if (Path.cwd() / 'runtime').is_dir():
            assert HERE == Path.cwd(), 'Test the packaged editor, not the source checkout'

    def test_paused_video(self):
        from main import Editor
        from PySide6.QtCore import QUrl
        from PySide6.QtTest import QTest
        with tempfile.TemporaryDirectory() as folder:
            movie = Path(folder) / 'Сцена [AVC].mkv'
            make_movie(movie)
            ui = Editor()
            ui.show()
            try:
                self.assertFalse(ui.windowIcon().isNull())
                ui.open_media(movie)
                for pos, channel in ((0, 0), (2380, 2), (1200, 1)):
                    if pos:
                        ui.seek(pos)
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        QTest.qWait(25)
                        image = ui.preview.image
                        if not image.isNull() and image.pixelColor(50, 40).getRgb()[channel] > 200:
                            break
                    else:
                        self.fail(f'No paused video frame at {pos} ms')
                    self.assertFalse(ui.player.isPlaying())
            finally:
                ui.player.setSource(QUrl())
                ui.close()
                self.app.processEvents()

    def test_workflow(self):
        from main import Editor
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        ui = Editor()
        ui.show()
        self.app.processEvents()
        timeline = ui.wave
        timeline.peaks = np.ones(1200, dtype=np.float32) * .5
        timeline.cached = None
        self.assertFalse(timeline.grab().isNull())

        def drag(a, b):
            QTest.mousePress(timeline, Qt.MouseButton.LeftButton, pos=QPoint(a, 58))
            QTest.mouseMove(timeline, QPoint(b, 58))
            QTest.mouseRelease(timeline, Qt.MouseButton.LeftButton, pos=QPoint(b, 58))
            self.app.processEvents()

        drag(290, 100)
        self.assertEqual(timeline.preview, (1000, 2900))
        self.assertTrue(timeline.create.isVisible())
        QTest.keyClick(timeline, Qt.Key.Key_Escape)
        self.assertEqual(len(ui.lines), 0)
        drag(100, 300)
        timeline.create.click()
        self.assertEqual((ui.lines[0].start, ui.lines[0].end), (1000, 3000))
        # A prior selected clip must not turn the preview into a solid rectangle.
        drag(150, 240)
        self.assertLess(timeline.create.geometry().bottom(), timeline.ruler)
        image = timeline.grab().toImage()
        middle = (timeline.ruler + timeline.height() - timeline.track) // 2
        self.assertGreater(image.pixelColor(175, middle).red(),
                           image.pixelColor(175, timeline.ruler + 4).red() + 80)
        timeline.cancel()
        ui.text.setPlainText('Два слова')
        ui.edit_field('name', 'Оля')
        drag(300, 330)
        self.assertEqual(ui.lines[0].end, 3300)
        ui.seek(2100)
        c = ui.text.textCursor()
        c.setPosition(3)
        ui.text.setTextCursor(c)
        ui.split()
        self.assertEqual([e.text for e in ui.lines], ['Два', 'слова'])
        self.assertEqual(ui.lines[1].name, 'Оля')
        ui.choose_row(0)
        ui.choose_row(1)
        self.assertEqual(ui.lines[1].end, 3300)
        ui.history.undo()
        self.assertEqual(len(ui.lines), 1)
        ui.history.redo()
        self.assertEqual(len(ui.lines), 2)
        ui.delete()
        ui.delete()
        self.assertEqual(ui.row, -1)
        ui.history.setClean()
        ui.close()
        self.app.processEvents()


if __name__ == '__main__':
    unittest.main(verbosity=2)
