"""显示实时 EEG 波形，并用开花视频进行专注度反馈。"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

from attention_signal import AttentionSignal
from plot_live import WINDOW_SECONDS, WaveformWindow, main as run_waveform_window

VIDEO_PATH = Path(__file__).resolve().parents[1] / "assets" / "flower_3.mp4"
BLOCK_SIZE = 10
HISTORY_SIZE = 100
SIDE_CROP = 24  # The arrow covers x=5..17. Trim both sides to keep the flower centred.


class VideoDecoder:
    """Owned by one background worker. Seek only in the in-memory MP4."""

    def __init__(self):
        self.container = None

    def open(self, path):
        if not path.is_file():
            raise FileNotFoundError(f"找不到开花视频，请恢复文件：{path}")
        try:
            import av
        except ImportError as error:
            raise RuntimeError("视频解码组件不可用，请运行 01b_安装专注度训练依赖.cmd") from error

        self.container = av.open(BytesIO(path.read_bytes()))
        self.stream = self.container.streams.video[0]
        # The MP4 edit list trims 60 leading frames. stream.frames includes them.
        self.timestamps = [frame.pts for frame in self.container.decode(video=0)]
        if len(self.timestamps) < 2:
            raise ValueError("视频中没有足够的可播放帧")
        return len(self.timestamps), self.read_block(0)

    def read_block(self, start):
        timestamps = self.timestamps[start:start + BLOCK_SIZE]
        self.container.seek(timestamps[0], stream=self.stream)
        images = []
        for frame in self.container.decode(video=0):
            if frame.pts < timestamps[0]:
                continue
            if frame.pts != timestamps[len(images)]:
                break
            rgb = frame.to_ndarray(format="rgb24")
            image = QtGui.QImage(rgb.data, frame.width, frame.height, rgb.strides[0],
                                 QtGui.QImage.Format.Format_RGB888)
            images.append(image.copy(SIDE_CROP, 0, frame.width - 2 * SIDE_CROP, frame.height))
            if len(images) == len(timestamps):
                return images
        raise ValueError("视频帧不完整，请检查视频文件")

    def close(self):
        if self.container is not None:
            self.container.close()


class FlowerWindow(QtWidgets.QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("专注度训练")
        self.resize(960, 700)
        self.setMinimumSize(480, 360)
        self.setStyleSheet("QDialog, QLabel { background: #101010; color: white; }")
        prompt = QtWidgets.QLabel("你的专注程度越高，花朵绽放地越彻底哦！")
        prompt.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        prompt.setStyleSheet("font-size: 21px; font-weight: bold;")
        self.video = QtWidgets.QLabel()
        self.video.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.video.setWordWrap(True)
        ignored = QtWidgets.QSizePolicy.Policy.Ignored
        self.video.setSizePolicy(ignored, ignored)

        self.history = deque(maxlen=HISTORY_SIZE)
        self.plot = pg.PlotWidget(background="#101010", enableMenu=False)
        self.plot.setMinimumHeight(90)
        self.plot.setTitle("你的专注程度", color="white", size="12pt", bold=True)
        self.plot.hideAxis("left")
        self.plot.hideAxis("bottom")
        self.plot.hideButtons()
        self.plot.setMouseEnabled(x=False, y=False)
        self.plot.setRange(xRange=(-HISTORY_SIZE, 1), yRange=(0, 1), padding=0)
        self.curve = self.plot.plot(pen=pg.mkPen("#75d2ff", width=2.5), antialias=True)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 0, 12, 8)
        layout.setSpacing(0)
        layout.addWidget(prompt, 10)
        layout.addWidget(self.video, 77)
        layout.addWidget(self.plot, 13)

        self.decoder = VideoDecoder()
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.pending = self.worker.submit(self.decoder.open, VIDEO_PATH)
        self.total = 0
        self.blocks = {}
        self.reset()
        self.animation = QtCore.QTimer(self, interval=100)
        self.animation.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self.animation.timeout.connect(self.step)
        self.animation.start()
        self.finished.connect(self.shutdown)

    def shutdown(self):
        self.animation.stop()
        if self.pending is not None:
            self.pending.cancel()
        self.worker.submit(self.decoder.close)
        self.worker.shutdown(wait=False)

    def reset(self):
        self.previous_power = 0.0
        self.direction = 0
        self.latest_score = None
        self.history.clear()
        self.curve.clear()
        self.frame = 0
        self.show_frame()

    def update_power(self, power):
        self.direction = 1 if power < self.previous_power else -1
        self.previous_power = power
        self.latest_score = 1 - min(power, 199.9) / 200

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.show_frame()

    def show_frame(self):
        if not self.total:
            return
        start = self.frame // BLOCK_SIZE * BLOCK_SIZE
        image = self.blocks[start][self.frame - start]
        scaled = image.scaled(self.video.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                              QtCore.Qt.TransformationMode.SmoothTransformation)
        self.video.setPixmap(QtGui.QPixmap.fromImage(scaled))

    def step(self):
        if self.latest_score is not None:
            self.history.append(self.latest_score)
            self.curve.setData(np.arange(1 - len(self.history), 1), list(self.history))

        if self.pending is not None and self.pending.done():
            try:
                if not self.total:
                    self.total, self.blocks[0] = self.pending.result()
                    self.show_frame()
                else:
                    self.blocks[self.requested] = self.pending.result()
            except Exception as error:
                self.pending = None
                self.total = 0
                self.blocks.clear()
                self.video.setText(f"开花视频加载或解码失败（assets/flower_3.mp4）。\n{error}")
                return
            self.pending = None

        if not self.total:
            return
        target = max(0, min(self.total - 1, self.frame + self.direction))
        if target != self.frame and target // BLOCK_SIZE * BLOCK_SIZE in self.blocks:
            self.frame = target
            self.show_frame()

        # Keep the first block for instant resets and both neighbours for reversals.
        start = self.frame // BLOCK_SIZE * BLOCK_SIZE
        for key in list(self.blocks):
            if key and abs(key - start) > BLOCK_SIZE:
                del self.blocks[key]
        if self.pending is None:
            for key in (start + BLOCK_SIZE, start - BLOCK_SIZE):
                if 0 <= key < self.total and key not in self.blocks:
                    self.requested = key
                    self.pending = self.worker.submit(self.decoder.read_block, key)
                    break


class AttentionWindow(WaveformWindow):
    processed = QtCore.Signal(object)

    def __init__(self, connection, record_dir):
        super().__init__(connection, record_dir)
        self.setWindowTitle("BrainFlow EEG 专注度训练系统")
        self.processor = None
        self.processing_task = None
        self.processing_worker = ThreadPoolExecutor(max_workers=1)
        self.processed.connect(self.show_processed, QtCore.Qt.ConnectionType.QueuedConnection)
        self.training = None
        self.training_start = None
        self.denoised = True
        self.display_start = 0
        self.display_indices = np.empty(0, dtype=np.int64)
        self.display_data = None

        self.waveform_button = QtWidgets.QPushButton()
        self.waveform_button.setCheckable(True)
        self.waveform_button.setToolTip("切换波形来源并清空当前画面")
        self.waveform_button.toggled.connect(self.change_waveform)
        self.waveform_button.setChecked(True)
        training_button = QtWidgets.QPushButton("开始专注度训练")
        training_button.clicked.connect(self.open_training)
        self.controls.addWidget(self.waveform_button)
        self.controls.addWidget(training_button)

    def change_waveform(self, denoised):
        self.denoised = denoised
        self.waveform_button.setText("当前显示去噪波形" if denoised else "当前显示原始波形")
        color = "#d9efd7" if denoised else "#ffffff"
        self.waveform_button.setStyleSheet(
            f"QPushButton {{ background-color: {color}; color: #202c23; "
            "border: 1px solid #aebdaf; border-radius: 4px; padding: 5px 10px; }"
        )
        self.display_start = self.eeg.next_sample_index if self.eeg is not None else 0
        self.display_indices = np.empty(0, dtype=np.int64)
        self.display_data = None
        for curve in self.curves:
            curve.clear()

    def open_training(self):
        if self.training is not None:
            self.training.raise_()
            self.training.activateWindow()
            return
        self.training = FlowerWindow(self)
        self.training.finished.connect(self.finish_training)
        if self.eeg is not None and self.stop_task is None:
            self.begin_training(self.eeg.next_sample_index)
        self.training.show()

    def begin_training(self, start_index):
        # A new marker invalidates results from tasks queued for a previous window.
        self.training_start = (object(), start_index)
        self.training.reset()

    def finish_training(self, result):
        self.training.deleteLater()
        self.training = None
        self.training_start = None

    def start_capture(self):
        super().start_capture()
        if self.eeg is not None:
            self.processor = None
            self.processing_task = None
            self.display_start = 0
            self.display_indices = np.empty(0, dtype=np.int64)
            self.display_data = None
            if self.training is not None:
                self.begin_training(0)

    def stop_capture(self):
        self.training_start = None
        if self.training is not None:
            self.training.reset()
        super().stop_capture()

    def refresh_waveforms(self, status):
        if self.processing_task is not None:
            return
        batch = self.eeg.read_since(self.last_index, timeout=0.001,
                                    max_samples=status["sample_rate_hz"])
        if self.processor is None:
            self.processor = AttentionSignal(batch.sample_rate_hz)
        self.last_index = batch.next_index
        self.processing_task = self.processing_worker.submit(self.processor.process, batch, self.training_start)
        self.processing_task.add_done_callback(self.processed.emit)

    @QtCore.Slot(object)
    def show_processed(self, future):
        if future is not self.processing_task:
            return
        self.processing_task = None
        if self.eeg is None or self.stop_task is not None:
            return
        try:
            batch, filtered, training_start, powers = future.result()
        except Exception as error:
            self.capture_error = str(error)
            self.stop_capture()
            return

        offset = max(0, self.display_start - int(batch.sample_indices[0]))
        if offset < batch.n_samples:
            data = filtered if self.denoised else batch.data
            size = WINDOW_SECONDS * batch.sample_rate_hz
            self.display_indices = np.concatenate((self.display_indices, batch.sample_indices[offset:]))[-size:]
            self.display_data = (data[offset:] if self.display_data is None else
                                 np.concatenate((self.display_data, data[offset:]))[-size:])
            self.draw_waveforms(self.display_indices, self.display_data, batch.sample_rate_hz)
        if self.training is not None and training_start is self.training_start:
            for power in powers:
                self.training.update_power(power)
        self.status.setText(f"正在录制　{batch.sample_rate_hz} Hz　{batch.next_index:,} 点")

    def closeEvent(self, event):
        super().closeEvent(event)
        if event.isAccepted():
            if self.training is not None:
                self.training.close()
            self.processing_worker.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    raise SystemExit(run_waveform_window(AttentionWindow, __doc__))
