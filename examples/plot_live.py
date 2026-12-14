"""显示并记录 USB、BLE 或 BrainFlow 官方合成板的实时 EEG 波形。"""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import signal
import sys

import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtWidgets

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from eeg_brainflow import BrainFlowEEG, DataNotReadyError, DataTimeoutError, EEG_CHANNEL_COUNT
from tools.connection import scan_ble
from tools.ports import list_ports

WINDOW_SECONDS = 5
REFRESH_MS = 50
CONNECTIONS = {"serial": "USB 串口", "ble": "蓝牙 BLE", "synthetic": "官方合成板"}


class WaveformWindow(QtWidgets.QWidget):
    def __init__(self, connection, record_dir):
        super().__init__()
        self.record_dir = record_dir
        self.eeg = None
        self.scan_task = self.stop_task = None
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.closing = False
        self.last_index = 0
        self.capture_error = None

        self.setWindowTitle("BrainFlow EEG 实时波形")
        self.resize(1080, 950)
        self.mode = QtWidgets.QComboBox()
        for key, label in CONNECTIONS.items():
            self.mode.addItem(label, key)
        self.mode.setCurrentIndex(self.mode.findData(connection))
        self.device = QtWidgets.QComboBox()
        self.discover = QtWidgets.QPushButton()
        self.start_button = QtWidgets.QPushButton("开始")
        self.stop_button = QtWidgets.QPushButton("停止")
        self.status = QtWidgets.QLabel()
        self.path = QtWidgets.QLabel()
        for label in (self.status, self.path):
            label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setWordWrap(True)

        self.controls = QtWidgets.QHBoxLayout()
        for widget in (self.mode, self.device, self.discover, self.start_button, self.stop_button):
            self.controls.addWidget(widget, 1 if widget is self.device else 0)

        graph = pg.GraphicsLayoutWidget()
        graph.ci.layout.setSpacing(1)
        self.curves = []
        first_plot = None
        for channel in range(EEG_CHANNEL_COUNT):
            graph.addLabel(f"CH{channel + 1:02d}", row=channel, col=0, color="#f0f4f8")
            plot = graph.addPlot(row=channel, col=1, enableMenu=False)
            plot.hideButtons()
            plot.setMouseEnabled(x=False, y=False)
            plot.showGrid(x=True, y=True, alpha=0.2)
            axis = plot.getAxis("left")
            axis.enableAutoSIPrefix(False)
            axis.setWidth(80)
            if first_plot is None:
                first_plot = plot
                plot.setXRange(-WINDOW_SECONDS, 0, padding=0)
            else:
                plot.setXLink(first_plot)
            if channel < EEG_CHANNEL_COUNT - 1:
                plot.getAxis("bottom").setStyle(showValues=False)
                plot.getAxis("bottom").setHeight(2)
            else:
                plot.setLabel("bottom", "相对时间", units="s")
            self.curves.append(plot.plot(pen=pg.mkPen("#61d8dc")))

        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(self.controls)
        layout.addWidget(QtWidgets.QLabel("幅值 (µV)"))
        layout.addWidget(graph, 1)
        layout.addWidget(self.status)
        layout.addWidget(self.path)

        self.mode.currentIndexChanged.connect(self.change_connection)
        self.device.currentIndexChanged.connect(self.update_controls)
        self.discover.clicked.connect(self.discover_devices)
        self.start_button.clicked.connect(self.start_capture)
        self.stop_button.clicked.connect(self.stop_capture)
        self.timer = QtCore.QTimer(self, interval=REFRESH_MS)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.set_recording_path()
        self.change_connection()

    def set_recording_path(self, directory=None):
        self.path.setText(f"保存目录　{directory or self.record_dir}")

    def update_controls(self):
        connection = self.mode.currentData()
        idle = self.eeg is None and self.scan_task is None and not self.closing
        self.mode.setEnabled(idle)
        self.device.setEnabled(idle and self.device.count() > 0)
        self.discover.setEnabled(idle and connection != "synthetic")
        self.start_button.setEnabled(idle and (connection == "synthetic" or bool(self.device.currentData())))
        self.stop_button.setEnabled(self.eeg is not None and self.stop_task is None)

    def change_connection(self):
        connection = self.mode.currentData()
        self.device.clear()
        self.device.setVisible(connection != "synthetic")
        self.discover.setVisible(connection != "synthetic")
        self.discover.setText("刷新串口" if connection == "serial" else "扫描 BLE")
        if connection == "serial":
            self.discover_devices()
        else:
            self.status.setText("请扫描 BLE 采集板" if connection == "ble" else "合成数据，等待开始")
        self.update_controls()

    def discover_devices(self):
        if self.mode.currentData() == "ble":
            self.device.clear()
            self.status.setText("正在扫描 BLE 采集板…")
            # Bound the full scan, including Windows adapter setup and teardown.
            self.scan_task = self.worker.submit(lambda: asyncio.run(asyncio.wait_for(scan_ble(), 15)))
        else:
            selected = self.device.currentData()
            self.device.clear()
            try:
                ports = sorted(list_ports.comports())
            except Exception as error:
                self.status.setText(f"串口枚举失败：{error}")
                return
            if len(ports) > 1:
                self.device.addItem("请选择采集板串口")
            for port in ports:
                self.device.addItem(f"{port.device}  {port.description}", port.device)
            self.device.setCurrentIndex(max(0, self.device.findData(selected)))
            self.status.setText("请选择采集板串口并开始" if ports else "未发现串口")
        self.update_controls()

    def start_capture(self):
        connection = self.mode.currentData()
        device = self.device.currentData() or ""
        try:
            self.eeg = BrainFlowEEG(
                connection=connection, record_dir=self.record_dir,
                serial_port=device if connection == "serial" else "",
                ble_address=device if connection == "ble" else "",
            ).start()
        except Exception as error:
            self.status.setText(f"启动失败：{error}")
            return
        self.last_index = 0
        self.capture_error = None
        for curve in self.curves:
            curve.clear()
        self.set_recording_path()
        self.status.setText("正在连接采集设备…")
        self.update_controls()

    def stop_capture(self):
        message = "正在停止并完成写盘…"
        if self.capture_error:
            message = f"采集失败：{self.capture_error}\n{message}"
        self.status.setText(message)
        self.stop_task = self.worker.submit(self.eeg.stop)
        self.update_controls()

    def refresh(self):
        if self.scan_task is not None and self.scan_task.done():
            try:
                devices = self.scan_task.result()
                for address, name in devices:
                    self.device.addItem(f"{name}  {address}", address)
                self.status.setText("请选择 BLE 采集板并开始" if devices else "未发现 BLE 采集板")
            except TimeoutError:
                self.status.setText("BLE 扫描超时，请检查 Windows 蓝牙状态")
            except Exception as error:
                self.status.setText(f"BLE 扫描失败：{error}")
            self.scan_task = None
            self.update_controls()
            if self.closing:
                self.close()

        if self.eeg is None:
            return
        status = self.eeg.get_status()
        if status["recording_dir"]:
            self.set_recording_path(status["recording_dir"])
        if self.stop_task is not None:
            if self.stop_task.done():
                self.finish_capture()
            return

        try:
            if status["error"]:
                raise self.eeg.error
            if not status["ready"]:
                return
            count = status["samples_received"]
            if not count:
                self.status.setText("已连接，正在等待采样…")
                return
            if count == self.last_index:
                return
            self.refresh_waveforms(status)
        except DataNotReadyError:
            self.status.setText("正在准备波形数据…")
        except Exception as error:
            self.capture_error = str(error)
            self.stop_capture()

    def refresh_waveforms(self, status):
        count = min(status["samples_received"], WINDOW_SECONDS * status["sample_rate_hz"])
        batch = self.eeg.get_window(n_samples=count)
        self.draw_waveforms(batch.sample_indices, batch.data, batch.sample_rate_hz)
        self.last_index = batch.next_index
        self.status.setText(f"正在录制　{batch.sample_rate_hz} Hz　{self.last_index:,} 点")

    def draw_waveforms(self, indices, data, sample_rate_hz):
        time_seconds = (indices - indices[-1]) / sample_rate_hz
        for channel, curve in enumerate(self.curves):
            curve.setData(time_seconds, data[:, channel])

    def finish_capture(self):
        try:
            self.stop_task.result()
        except DataTimeoutError:
            # The acquisition thread still owns the files. Keep waiting for it.
            self.stop_task = self.worker.submit(self.eeg.stop)
            self.status.setText("仍在等待采集线程退出并完成写盘…")
            return
        except Exception as error:
            self.capture_error = str(error)
        status = self.eeg.get_status()
        self.set_recording_path(status["recording_dir"])
        if self.capture_error:
            self.status.setText(f"采集失败：{self.capture_error}")
        else:
            self.status.setText(f"已停止　已保存 {status['samples_written'] or 0:,} 点")
        self.eeg = self.stop_task = None
        self.update_controls()
        if self.closing:
            if self.capture_error:
                QtWidgets.QMessageBox.critical(self, "采集失败", self.status.text())
            self.close()

    def closeEvent(self, event):
        if self.eeg is not None or self.scan_task is not None:
            self.closing = True
            event.ignore()
            if self.eeg is not None and self.stop_task is None:
                self.stop_capture()
            return
        self.timer.stop()
        self.worker.shutdown(wait=False)
        event.accept()


def main(window_class=WaveformWindow, description=__doc__):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--connection", choices=CONNECTIONS, default="serial")
    parser.add_argument("--record-dir", type=Path, default=ROOT / "recordings")
    args = parser.parse_args()

    app = QtWidgets.QApplication([sys.argv[0]])
    window = window_class(args.connection, args.record_dir.expanduser().resolve())
    signal.signal(signal.SIGINT, lambda *_: window.close())
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
