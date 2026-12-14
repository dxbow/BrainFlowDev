"""显示实时 EEG 波形，并用花朵动画进行专注度反馈。"""
import math
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

from attention_signal import AttentionSignal
from plot_live import WINDOW_SECONDS, WaveformWindow, main as run_waveform_window


class Flower(QtWidgets.QWidget):
    FRAMES = 40

    def __init__(self):
        super().__init__()
        self.setMinimumSize(300, 280)
        self.frame = 0

    def set_frame(self, frame):
        if frame != self.frame:
            self.frame = frame
            self.update()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QtGui.QColor("#f1f7eb"))
        scale = min(self.width() / 360, self.height() / 320)
        painter.translate(self.width() / 2, self.height() / 2 - 37 * scale)
        painter.scale(scale, scale)
        progress = self.frame / self.FRAMES
        opened = progress * progress * (3 - 2 * progress)

        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#dce9d2"))
        painter.drawEllipse(QtCore.QRectF(-102, 158, 204, 15))

        stem = QtGui.QPainterPath(QtCore.QPointF(-7, 164))
        stem.cubicTo(-10, 112, 12, 70, 0, 0)
        stem_pen = QtGui.QPen(QtGui.QColor("#4a785a"), 7)
        stem_pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        painter.setPen(stem_pen)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.drawPath(stem)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        for side, height, color in ((-1, 123, "#7a9e62"), (1, 94, "#5c8c65")):
            painter.save()
            painter.translate(1, height)
            painter.scale(side, 1)
            leaf = QtGui.QPainterPath(QtCore.QPointF(0, 0))
            leaf.cubicTo(9, -29, 33, -36, 60, -28)
            leaf.cubicTo(40, -11, 23, 5, 0, 0)
            painter.fillPath(leaf, QtGui.QColor(color))
            painter.restore()

        for index in (3, -3, 2, -2, 1, -1, 0):
            painter.save()
            painter.rotate(index * (8 + 43 * opened))
            length = 45 + 38 * opened - 3 * abs(index)
            width = 13 + 14 * opened
            petal = QtGui.QPainterPath(QtCore.QPointF(0, 5))
            petal.cubicTo(-width, -16, -1.35 * width, -length + 10, 0, -length)
            petal.cubicTo(1.35 * width, -length + 10, width, -16, 0, 5)
            gradient = QtGui.QLinearGradient(0, 0, 0, -length)
            gradient.setColorAt(0, QtGui.QColor("#aa4068"))
            gradient.setColorAt(1, QtGui.QColor("#f5adbc" if index % 2 == 0 else "#e685a3"))
            painter.fillPath(petal, QtGui.QBrush(gradient))
            painter.restore()

        radius = 16 * opened
        if radius > 0:
            painter.setOpacity(opened)
            painter.setBrush(QtGui.QColor("#edbe64"))
            painter.drawEllipse(QtCore.QPointF(0, 0), radius, radius)
            painter.setBrush(QtGui.QColor("#ab7543"))
            for index in range(6):
                angle = math.tau * index / 6
                center = QtCore.QPointF(radius * 0.56 * math.cos(angle), radius * 0.56 * math.sin(angle))
                painter.drawEllipse(center, radius * 0.10, radius * 0.10)


class FlowerWindow(QtWidgets.QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("专注度训练")
        self.resize(460, 485)
        self.flower = Flower()
        self.score = QtWidgets.QLabel()
        self.detail = QtWidgets.QLabel()
        self.score.setStyleSheet("font-size: 22px; font-weight: 600;")
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(self.flower, 1)
        for label in (self.score, self.detail):
            label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(label)
        self.animation = QtCore.QTimer(self, interval=100)
        self.animation.timeout.connect(self.step)
        self.reset("等待开始采集")

    def reset(self, message):
        self.animation.stop()
        self.previous_power = 0.0
        self.direction = 0
        self.flower.set_frame(0)
        self.score.setText("专注度　—")
        self.detail.setText(message)

    def update_power(self, power):
        self.direction = 1 if power < self.previous_power else -1
        self.previous_power = power
        score = 1 - min(power, 199.9) / 200
        self.score.setText(f"专注度　{score:.1%}")
        self.detail.setText(f"CH01 Alpha（8–14 Hz）　{power:.3f} µV²")
        if not self.animation.isActive():
            self.animation.start()

    def step(self):
        frame = self.flower.frame + self.direction
        self.flower.set_frame(max(0, min(self.flower.FRAMES, frame)))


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
        self.training.reset("正在收集 2 秒 EEG 数据…")

    def finish_training(self, result):
        self.training.animation.stop()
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
            self.training.reset("采集已停止，等待重新开始" if not self.capture_error else "采集中断")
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
