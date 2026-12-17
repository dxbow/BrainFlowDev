"""Offscreen regression tests for the optional attention training environment."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
try:
    import av
    import attention_training as training
except ModuleNotFoundError as exc:
    if exc.name not in {"av", "pyqtgraph", "scipy", "PySide6"}:
        raise
    raise unittest.SkipTest("Install requirements_attention.txt for GUI tests") from exc


class TrainingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = training.QtWidgets.QApplication.instance() or training.QtWidgets.QApplication([])

    def wait_for(self, condition, timeout=8):
        end = time.monotonic() + timeout
        while not condition():
            self.app.processEvents()
            self.assertLess(time.monotonic(), end)
            time.sleep(.005)

    def test_playback(self):
        w = training.FlowerWindow(None)
        self.addCleanup(w.close)
        w.show()
        self.wait_for(lambda: w.total)
        self.assertEqual((w.frame, w.total, w.animation.interval()), (0, 155, 100))
        w.animation.stop()
        self.assertEqual(w.plot.viewRange()[1], [0, 1])
        with av.open(str(training.VIDEO_PATH)) as source:
            expected = [hash(f.to_ndarray(format="rgb24")[:, 24:-24].tobytes())
                        for f in source.decode(video=0)]

        def check_frame(index):
            self.assertEqual(w.frame, index)
            offset = index % training.BLOCK_SIZE
            image = w.blocks[index - offset][offset]
            self.assertEqual(hash(bytes(image.constBits())), expected[index])
            self.assertLessEqual(len(w.blocks), 4)

        check_frame(0)
        self.assertFalse(w.history)
        w.update_power(250)
        self.assertFalse(w.history)
        w.step()
        self.assertEqual(w.frame, 0)
        self.assertAlmostEqual(w.history[-1], .0005)
        for index in range(1, 161):
            if (index - 1) % 20 == 0:
                w.update_power(180 - index)
            if w.pending:
                w.pending.result(timeout=5)
            w.step()
            check_frame(min(index, 154))
        self.assertEqual(list(w.history), [1 - (180 - i) / 200
                                           for i in range(61, 161, 20) for _ in range(20)])
        w.update_power(w.previous_power)
        w.step()
        check_frame(153)
        w.update_power(10)
        w.step()
        check_frame(154)
        for index in range(153, -3, -1):
            if (153 - index) % 20 == 0:
                w.update_power(180 - index)
            if w.pending:
                w.pending.result(timeout=5)
            w.step()
            check_frame(max(0, index))
            if index == 82:
                w.update_power(5)
                w.step()
                check_frame(83)
                w.update_power(80)
                w.step()
                check_frame(82)
        for power in range(110):
            w.update_power(power)
            w.step()
        self.assertEqual(list(w.history), [1 - p / 200 for p in range(10, 110)])
        for size in [(520, 760), (1100, 460)]:
            w.resize(*size)
            self.app.processEvents()
            pix = w.video.pixmap()
            self.assertLess(abs(pix.width() - pix.height() * 1148 / 676), 2)
            self.assertLessEqual(pix.width(), w.video.width())
            self.assertLessEqual(pix.height(), w.video.height())
        w.reset()
        w.step()
        self.assertFalse(w.history)

    def test_video_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "broken.mp4"
            for missing in (True, False):
                if not missing:
                    path.write_bytes(b"broken")
                with patch.object(training, "VIDEO_PATH", path):
                    w = training.FlowerWindow(None)
                    w.show()
                    self.wait_for(lambda: w.video.text())
                    self.assertIn("找不到" if missing else "解码失败", w.video.text())
                    w.update_power(100)
                    self.wait_for(lambda: len(w.history) >= 2)
                    self.assertEqual(w.history[-1], .5)
                    w.close()

    def test_capture(self):
        with tempfile.TemporaryDirectory() as folder:
            main = training.AttentionWindow("synthetic", Path(folder))
            main.show()
            try:
                main.open_training()
                main.training.close()
                main.open_training()
                w = main.training
                main.start_capture()
                self.wait_for(lambda: len(w.history) == 1)
                self.assertTrue(all(c.getData()[0] is not None for c in main.curves))
                main.waveform_button.click()
                self.wait_for(lambda: main.display_data is not None)
                self.assertFalse(main.denoised)
                main.waveform_button.click()
                self.wait_for(lambda: len(w.history) >= 21)
                self.assertTrue(main.denoised)
                w.close()
                main.open_training()
                w = main.training
                self.wait_for(lambda: w.total)
                self.assertFalse(w.history)
                w.update_power(100)
                w.update_power(50)
                self.wait_for(lambda: w.frame > 0)
                main.stop_capture()
                self.wait_for(lambda: main.eeg is None)
                self.assertIsNone(main.capture_error)
                self.assertTrue(any(p.stat().st_size > 1000 for p in Path(folder).rglob("*.csv")))
                main.start_capture()
                self.assertEqual((w.frame, w.previous_power, w.direction, len(w.history)), (0, 0, 0, 0))
                self.wait_for(lambda: len(w.history) == 1)
            finally:
                main.close()
                self.wait_for(lambda: not main.isVisible())


if __name__ == "__main__":
    unittest.main()
