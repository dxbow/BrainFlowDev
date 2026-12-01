"""BrainFlow edition: OpenBCI-compatible acquisition and reusable live data API.

All device data are obtained through the official BrainFlow BoardShim. This
module does not decode V8 packets, emulate a BrainFlow API, or rescale EEG that
BrainFlow has already converted to microvolts. No device is opened on import.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import queue
import threading
import time
import uuid

import numpy as np
from brainflow.board_shim import BoardIds, BoardShim, BrainFlowInputParams, IpProtocolTypes

__version__ = "1.1.0"
EDITION = "BrainFlow"
EEG_CHANNEL_COUNT = 16
CSV_HEADER = [
    "sample_index", "package_number", "brainflow_timestamp", "timestamp_unix_ns",
    "readout_unix_ns", "readout_monotonic_ns",
] + [f"ch{i}_uv" for i in range(1, 17)]


class EEGError(RuntimeError):
    pass


class AcquisitionError(EEGError):
    pass


class RecordingError(EEGError):
    pass


class DataNotReadyError(EEGError):
    pass


class DataTimeoutError(EEGError):
    pass


class StreamStoppedError(EEGError):
    pass


class WindowOverrunError(EEGError):
    pass


def _positive(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite positive number")
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return value


def _integer(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return int(value)


def _channels(value):
    result = tuple(range(16)) if value is None else tuple(value)
    if (not result or len(set(result)) != len(result)
            or any(isinstance(c, bool) or not isinstance(c, (int, np.integer))
                   or not 0 <= c < 16 for c in result)):
        raise ValueError("channels must be distinct zero-based EEG channel indices in 0..15")
    return tuple(int(c) for c in result)


def _readonly(value, dtype=None):
    result = np.array(value, dtype=dtype, copy=True)
    result.setflags(write=False)
    return result


def _samples(seconds, fs):
    value = _positive(seconds, "seconds") * fs
    count = round(value)
    if count < 1 or not math.isclose(value, count, abs_tol=1e-7):
        raise ValueError(f"duration must contain an integer number of samples at {fs} Hz")
    return count


def _json_write(path, value):
    path = Path(path)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


@dataclass(frozen=True)
class EEGBatch:
    """Copied read-only data; data is samples x EEG channels in microvolts."""
    data: np.ndarray
    brainflow_data: np.ndarray
    timestamps_unix_seconds: np.ndarray
    timestamps_unix_ns: np.ndarray
    readout_unix_ns: np.ndarray
    readout_monotonic_ns: np.ndarray
    package_numbers: np.ndarray
    sample_indices: np.ndarray
    channels: tuple[int, ...]
    sample_rate_hz: int
    session_id: str
    simulated: bool
    unit: str = "uV"

    @property
    def n_samples(self):
        return self.data.shape[0]

    @property
    def next_index(self):
        return int(self.sample_indices[-1]) + 1 if self.n_samples else 0

    @property
    def duration_seconds(self):
        return self.n_samples / self.sample_rate_hz


def _batch(native, sample_indices, readout_wall, readout_mono, *, channels,
           eeg_rows, timestamp_row, package_row, fs, session_id, simulated):
    selected = _channels(channels)
    native = _readonly(native, np.float64)
    # BoardShim EXG values are already uV. Do not multiply by ADC LSB again.
    data = _readonly(native[np.asarray(eeg_rows)[list(selected)], :].T)
    timestamps = _readonly(native[timestamp_row], np.float64)
    ns_float = np.rint(timestamps * 1_000_000_000.0)
    if np.any(ns_float < np.iinfo(np.int64).min) or np.any(ns_float >= 2**63):
        raise AcquisitionError("BrainFlow timestamp outside int64 nanosecond range")
    return EEGBatch(
        data=data, brainflow_data=native, timestamps_unix_seconds=timestamps,
        timestamps_unix_ns=_readonly(ns_float, np.int64),
        readout_unix_ns=_readonly(readout_wall, np.int64),
        readout_monotonic_ns=_readonly(readout_mono, np.int64),
        package_numbers=_readonly(native[package_row], np.uint8),
        sample_indices=_readonly(sample_indices, np.int64),
        channels=selected, sample_rate_hz=int(fs), session_id=session_id,
        simulated=simulated,
    )


class _Ring:
    def __init__(self, capacity, rows):
        self.capacity = capacity
        self.total = 0
        self.native = np.empty((rows, capacity), dtype=np.float64)
        self.wall = np.empty(capacity, dtype=np.int64)
        self.mono = np.empty(capacity, dtype=np.int64)

    def append(self, native, wall_ns, mono_ns):
        n = native.shape[1]
        skip = max(0, n - self.capacity)
        positions = np.arange(self.total + skip, self.total + n) % self.capacity
        self.native[:, positions] = native[:, skip:]
        self.wall[positions] = wall_ns
        self.mono[positions] = mono_ns
        self.total += n

    def snapshot(self, start, end, **kwargs):
        if start < max(0, self.total - self.capacity):
            raise WindowOverrunError("requested data have been overwritten; restart from an explicit newer cursor")
        if start < 0 or end > self.total or end <= start:
            raise DataNotReadyError("requested range is not available")
        indices = np.arange(start, end)
        positions = indices % self.capacity
        return _batch(self.native[:, positions], indices, self.wall[positions],
                      self.mono[positions], **kwargs)


class _Recorder:
    """One bounded writing queue; disk/queue failures terminate acquisition."""
    def __init__(self, directory, on_error, eeg_rows, timestamp_row, package_row,
                 queue_size=1024):
        self.directory = directory
        self.on_error = on_error
        self.eeg_rows = eeg_rows
        self.timestamp_row = timestamp_row
        self.package_row = package_row
        self.samples_written = 0
        self.error = None
        self.queue = queue.Queue(maxsize=queue_size)
        self.finished = threading.Event()
        self.csv_file = (directory / "samples.csv").open("x", newline="", encoding="utf-8")
        try:
            self.native_file = (directory / "brainflow.tsv").open("x", newline="", encoding="utf-8")
        except Exception:
            self.csv_file.close()
            raise
        try:
            self.csv_writer = csv.writer(self.csv_file)
            self.native_writer = csv.writer(self.native_file, delimiter="\t")
            self.csv_writer.writerow(CSV_HEADER)
            self.thread = threading.Thread(target=self._run, name="BrainFlow-recorder", daemon=True)
            self.thread.start()
        except Exception:
            for handle in (self.csv_file, self.native_file):
                try:
                    handle.close()
                except Exception:
                    pass
            raise

    def submit(self, item):
        if self.error:
            raise self.error
        try:
            self.queue.put_nowait(item)
        except queue.Full as error:
            raise RecordingError("recording queue full; no samples were silently dropped") from error

    def _sync(self):
        for handle in (self.csv_file, self.native_file):
            handle.flush()
            os.fsync(handle.fileno())

    def _run(self):
        last_sync = time.monotonic()
        try:
            while not self.finished.is_set() or not self.queue.empty():
                try:
                    item = self.queue.get(timeout=0.1)
                except queue.Empty:
                    item = None
                if item is not None:
                    start, native, wall_ns, mono_ns = item
                    eeg = native[np.asarray(self.eeg_rows), :]
                    timestamp = native[self.timestamp_row]
                    package = native[self.package_row]
                    native_rows, data_rows = [], []
                    for i in range(native.shape[1]):
                        native_rows.append([format(float(v), ".17g") for v in native[:, i]])
                        data_rows.append([
                            start + i, int(package[i]), format(float(timestamp[i]), ".17g"),
                            int(round(float(timestamp[i]) * 1e9)), wall_ns, mono_ns,
                            *[format(float(v), ".17g") for v in eeg[:, i]],
                        ])
                    # Native rows are tab-delimited and headerless, matching
                    # BrainFlow DataFilter.read_file (points x all native rows).
                    self.native_writer.writerows(native_rows)
                    self.csv_writer.writerows(data_rows)
                    self.samples_written += native.shape[1]
                if time.monotonic() - last_sync >= 1:
                    self._sync()
                    last_sync = time.monotonic()
            self._sync()
        except Exception as error:
            self.error = RecordingError(f"local BrainFlow recording failed: {error}")
            self.on_error(self.error)
        finally:
            for handle in (self.csv_file, self.native_file):
                try:
                    handle.close()
                except Exception as error:
                    if self.error is None:
                        self.error = RecordingError(f"recording close failed: {error}")
                        self.on_error(self.error)

    def finish(self):
        self.finished.set()
        self.thread.join()
        if self.error:
            raise self.error


class BrainFlowEEG:
    """Official BoardShim acquisition with disk recording and independent cursors.

    serial: CYTON_DAISY_BOARD, native 16-channel rate 125 Hz.
    wifi: CYTON_DAISY_WIFI_BOARD, explicitly configure ~6 (250 Hz) or ~4
          (1000 Hz) before starting, then read the INSTANCE sampling rate.
    ble: BLE packet transport via loopback to the same official native Wi-Fi
         decoder. The peripheral advertises its effective rate (125 or 250 Hz).
    synthetic: BrainFlow's real built-in synthetic board, for offline work.

    Window length and step are application arguments; no fixed recognition
    duration is part of acquisition.
    """
    def __init__(self, *, connection="serial", serial_port="", ip_address="",
                 ip_port=6677, record_dir="recordings", buffer_seconds=120,
                 poll_interval=0.02, stale_timeout=1.0,
                 brainflow_buffer_seconds=120, wifi_sample_rate=250,
                 ble_address="", ble_timeout=15, _board_factory=None):
        if connection not in ("serial", "wifi", "ble", "synthetic"):
            raise ValueError("connection must be serial, wifi, ble or synthetic")
        if connection == "serial" and not serial_port:
            raise ValueError("serial_port must explicitly identify the EEG board, e.g. COM5")
        if connection == "wifi" and not ip_address:
            raise ValueError("ip_address must be the EEG board's Wi-Fi address")
        if connection == "ble" and not ble_address:
            raise ValueError("ble_address is required; scan with tools/connection.py scan-ble")
        if connection == "ble" and wifi_sample_rate != 250:
            raise ValueError("BLE transport requires a 250 Hz ADC configuration")
        if wifi_sample_rate not in (250, 1000):
            raise ValueError("this firmware supports Wi-Fi 250 or 1000 Hz")
        self.connection = connection
        self.serial_port = serial_port
        self.ip_address = ip_address
        self.ble_address = ble_address
        self.ble_timeout = _positive(ble_timeout, "ble_timeout")
        self._ble_bridge = None
        self.ip_port = _integer(ip_port, "ip_port")
        if not 1 <= self.ip_port <= 65535:
            raise ValueError("ip_port must be in 1..65535")
        self.buffer_seconds = _positive(buffer_seconds, "buffer_seconds")
        self.poll_interval = _positive(poll_interval, "poll_interval")
        self.stale_timeout = _positive(stale_timeout, "stale_timeout")
        self.brainflow_buffer_seconds = _positive(brainflow_buffer_seconds, "brainflow_buffer_seconds")
        self.wifi_sample_rate = wifi_sample_rate
        self.board_id = {
            "serial": BoardIds.CYTON_DAISY_BOARD.value,
            "wifi": BoardIds.CYTON_DAISY_WIFI_BOARD.value,
            "ble": BoardIds.CYTON_DAISY_WIFI_BOARD.value,
            "synthetic": BoardIds.SYNTHETIC_BOARD.value,
        }[connection]
        self._description = BoardShim.get_board_descr(self.board_id)
        self.eeg_rows = tuple(BoardShim.get_eeg_channels(self.board_id))
        self.timestamp_row = BoardShim.get_timestamp_channel(self.board_id)
        self.package_row = BoardShim.get_package_num_channel(self.board_id)
        if len(self.eeg_rows) != 16:
            raise ValueError("this interface requires exactly sixteen BrainFlow EEG channels")
        self.num_rows = self._description["num_rows"]
        self.sample_rate_hz = {"serial": 125, "wifi": wifi_sample_rate,
                               "ble": 125, "synthetic": 250}[connection]
        self._ring = _Ring(_samples(self.buffer_seconds, self.sample_rate_hz), self.num_rows)
        self.record_root = None if record_dir is None else Path(record_dir).expanduser().resolve()
        self.recording_dir = None
        self.session_id = str(uuid.uuid4())
        self.simulated = connection == "synthetic" or _board_factory is not None
        self._board_factory = _board_factory or BoardShim
        self._board = None
        self._condition = threading.Condition()
        self._stop_event = threading.Event()
        self._thread = None
        self._state = "new"
        self._ready = False
        self._error = None
        self._recorder = None
        self._metadata = {}
        self._last_readout_mono_ns = None
        self._previous_package = None
        self._previous_timestamp = None
        self._timestamp_nonmonotonic_count = 0
        self._package_step = 2 if connection == "serial" else 1
        self._native_capacity = 0

    @property
    def error(self):
        with self._condition:
            return self._error

    @property
    def next_sample_index(self):
        with self._condition:
            return self._ring.total

    def _fail(self, error):
        if not isinstance(error, EEGError):
            error = AcquisitionError(str(error))
        with self._condition:
            if self._error is None:
                self._error = error
            self._state = "failed"
            self._stop_event.set()
            self._condition.notify_all()

    def start(self):
        with self._condition:
            if self._state != "new":
                raise StreamStoppedError("use a new BrainFlowEEG object for a new session")
            self._state = "starting"
            self._thread = threading.Thread(target=self._run, name="BrainFlow-acquisition", daemon=True)
            self._thread.start()
        return self

    def _open_recording(self):
        if self.record_root is None:
            return
        self.record_root.mkdir(parents=True, exist_ok=True)
        name = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + self.session_id[:8]
        self.recording_dir = self.record_root / name
        self.recording_dir.mkdir()
        from importlib.metadata import version
        self._metadata = {
            "edition": EDITION, "sdk_version": __version__,
            "brainflow_version": version("brainflow"),
            "protocol": "OpenBCI_Cyton_Daisy" if self.connection != "synthetic" else "BrainFlow_Synthetic",
            "state": "recording", "session_id": self.session_id,
            "connection": self.connection, "simulated": self.simulated,
            "transport_adapter": "BLE GATT -> unchanged OpenBCI pairs -> loopback TCP -> official BrainFlow" if self.connection == "ble" else None,
            "board_id": self.board_id, "board_description": self._description,
            "sample_rate_hz": self.sample_rate_hz,
            "static_description_sample_rate_hz": self._description["sampling_rate"],
            "eeg_rows": list(self.eeg_rows), "timestamp_row": self.timestamp_row,
            "package_row": self.package_row, "num_rows": self.num_rows,
            "channel_count": 16, "eeg_unit": "uV",
            "package_step": self._package_step,
            "started_unix_ns": time.time_ns(),
            "timestamp_notes": {
                "brainflow_timestamp": "original float64 Unix seconds from BrainFlow; OpenBCI driver generates these on host",
                "timestamp_unix_ns": "derived integer representation, not a nanosecond accuracy claim",
                "readout_times": "Python poll time, not ADC time or native packet arrival time",
                "timestamps_repaired": False,
                "device_time_available": False,
                "raw_adc_counts_available": False,
            },
            "continuity_notes": {
                "package_gap_stops_stream": True,
                "standard_packets_have_crc32": False,
                "package_counter_bits": 8,
                "counter_cannot_prove_all_hardware_faults": True,
                "serial_daisy_pair": "two same-time eight-channel packets form one native 125 Hz sample",
                "serial_firmware_downsampling": "two complete 250 Hz ADC groups averaged before USB packet pair",
            },
            "brainflow_file": "brainflow.tsv; tab-delimited numeric data, samples x native rows, no header",
            "flush_interval_seconds": 1.0,
        }
        _json_write(self.recording_dir / "metadata.json", self._metadata)
        self._recorder = _Recorder(self.recording_dir, self._fail, self.eeg_rows,
                                   self.timestamp_row, self.package_row)

    def _run(self):
        prepared = started = False
        try:
            params = BrainFlowInputParams()
            params.timeout = 5
            if self.connection == "serial":
                params.serial_port = self.serial_port
            elif self.connection == "wifi":
                params.ip_address = self.ip_address
                params.ip_port = self.ip_port
                params.ip_protocol = IpProtocolTypes.TCP.value
            elif self.connection == "ble":
                from ble_bridge import BLEBridge
                self._ble_bridge = BLEBridge(self.ble_address, timeout=self.ble_timeout)
                self._ble_bridge.start()
                params.ip_address = "127.0.0.1"
                params.ip_port = self._ble_bridge.tcp_port
                params.ip_protocol = IpProtocolTypes.TCP.value
            self._board = self._board_factory(self.board_id, params)
            self._board.prepare_session()
            prepared = True
            if self._stop_event.is_set():
                return
            if self.connection in ("wifi", "ble"):
                self._board.config_board("~6" if self.wifi_sample_rate == 250 else "~4")
            if self._stop_event.is_set():
                return
            native_rate = int(self._board.get_board_sampling_rate())
            expected_native_rate = 250 if self._ble_bridge else self.sample_rate_hz
            if native_rate != expected_native_rate:
                raise AcquisitionError(
                    f"effective BrainFlow rate {native_rate} does not match requested {expected_native_rate} Hz")
            # The native Wi-Fi driver tracks ~6 (ADC at 250 Hz). The BLE
            # peripheral separately reports the rate of the groups it sends.
            effective = self._ble_bridge.sample_rate_hz if self._ble_bridge else native_rate
            with self._condition:
                self.sample_rate_hz = effective
                self._ring = _Ring(_samples(self.buffer_seconds, effective), self.num_rows)
                self._native_capacity = _samples(self.brainflow_buffer_seconds, effective)
            try:
                self._open_recording()
            except EEGError:
                raise
            except Exception as error:
                raise RecordingError(f"could not start local recording: {error}") from error
            if self._stop_event.is_set():
                return
            self._board.start_stream(self._native_capacity)
            started = True
            start_mono = time.monotonic()
            with self._condition:
                self._ready = True
                self._state = "running"
                self._condition.notify_all()
            while not self._stop_event.is_set():
                if self._ble_bridge is not None:
                    self._ble_bridge.check()
                count = int(self._board.get_board_data_count())
                if count >= self._native_capacity:
                    raise WindowOverrunError("BrainFlow native buffer reached capacity; data loss cannot be excluded")
                if count > 0:
                    self._ingest(self._board.get_board_data())
                now = time.monotonic()
                if self._last_readout_mono_ns is not None:
                    if time.monotonic_ns() - self._last_readout_mono_ns > self.stale_timeout * 1e9:
                        raise AcquisitionError("no fresh BrainFlow samples; current session stopped")
                elif now - start_mono > max(5, self.stale_timeout):
                    raise AcquisitionError("BrainFlow started but no complete sample arrived")
                self._stop_event.wait(self.poll_interval)
        except Exception as error:
            self._fail(error)
        finally:
            self._stop_event.set()
            if self._board is not None:
                if started:
                    try:
                        self._board.stop_stream()
                    except Exception as error:
                        self._fail(AcquisitionError(f"BrainFlow stop_stream failed: {error}"))
                    # stop_stream joins the native reader. Drain its final tail
                    # before releasing the buffer; no concurrent readers exist.
                    try:
                        tail = self._board.get_board_data()
                        if np.asarray(tail).size:
                            self._ingest(tail, final=True)
                    except Exception as error:
                        self._fail(error)
                if prepared:
                    try:
                        self._board.release_session()
                    except Exception as error:
                        self._fail(AcquisitionError(f"BrainFlow release_session failed: {error}"))
                # Release the native wrapper before Python interpreter shutdown,
                # even if the recorder callback keeps this session in a cycle.
                self._board = None
            if self._ble_bridge is not None:
                try:
                    self._ble_bridge.close()
                    self._ble_bridge.check()
                except Exception as error:
                    self._fail(error)
            if self._recorder:
                try:
                    self._recorder.finish()
                except Exception as error:
                    self._fail(error)
            with self._condition:
                if self._error is None:
                    self._state = "stopped"
                self._ready = False
                self._condition.notify_all()
            self._finalize_metadata()

    def _ingest(self, values, final=False):
        if self._error is not None:
            return
        native = np.array(values, dtype=np.float64, copy=True)
        if native.ndim != 2 or native.shape[0] != self.num_rows:
            raise AcquisitionError(f"expected native BrainFlow matrix ({self.num_rows}, N), got {native.shape}")
        if native.shape[1] == 0:
            return
        if not np.isfinite(native).all():
            raise AcquisitionError("BrainFlow data contain NaN or infinity")
        wall_ns, mono_ns = time.time_ns(), time.monotonic_ns()
        packages = native[self.package_row]
        if (np.any(packages != np.rint(packages)) or np.any(packages < 0)
                or np.any(packages > 255)):
            raise AcquisitionError("invalid native BrainFlow package counter")
        numbers = packages.astype(np.int64)
        if self.connection == "serial" and np.any(numbers & 1):
            raise AcquisitionError("serial Daisy complete-sample package IDs must be even")
        check = numbers if self._previous_package is None else np.concatenate(([self._previous_package], numbers))
        if np.any((np.diff(check) & 255) != self._package_step):
            raise AcquisitionError("BrainFlow package gap, duplicate or reorder")
        timestamps = native[self.timestamp_row]
        if np.any(timestamps <= 0) or np.any(timestamps >= (2**63 - 1) / 1e9):
            raise AcquisitionError("invalid BrainFlow Unix timestamp")
        history = timestamps if self._previous_timestamp is None else np.concatenate(([self._previous_timestamp], timestamps))
        nonmonotonic = int(np.count_nonzero(np.diff(history) <= 0))
        with self._condition:
            if self._error is not None:
                return
            if not final and self._stop_event.is_set():
                return
            if self._recorder:
                self._recorder.submit((self._ring.total, native, wall_ns, mono_ns))
            self._ring.append(native, wall_ns, mono_ns)
            self._previous_package = int(numbers[-1])
            self._previous_timestamp = float(timestamps[-1])
            self._timestamp_nonmonotonic_count += nonmonotonic
            self._last_readout_mono_ns = mono_ns
            self._condition.notify_all()

    def _finalize_metadata(self):
        if self.recording_dir is None:
            return
        self._metadata.update({
            "state": "failed" if self._error else "stopped",
            "error": None if self._error is None else f"{type(self._error).__name__}: {self._error}",
            "ended_unix_ns": time.time_ns(), "samples_received": self._ring.total,
            "samples_written": self._recorder.samples_written if self._recorder else 0,
            "timestamp_nonmonotonic_count": self._timestamp_nonmonotonic_count,
        })
        try:
            _json_write(self.recording_dir / "metadata.json", self._metadata)
        except Exception as error:
            self._fail(RecordingError(f"session metadata could not be finalized: {error}"))

    def _check_running(self):
        if self._error:
            raise self._error
        if self._state in ("new", "stopping", "stopped") or self._stop_event.is_set():
            raise StreamStoppedError("stream is not running")
        if (self._last_readout_mono_ns is not None
                and time.monotonic_ns() - self._last_readout_mono_ns > self.stale_timeout * 1e9):
            error = AcquisitionError("latest BrainFlow data are stale")
            self._fail(error)
            raise error

    def _wait(self, target, timeout):
        deadline = None if timeout is None else time.monotonic() + _positive(timeout, "timeout")
        while True:
            self._check_running()
            if self._ready and self._ring.total >= target:
                return
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                raise DataTimeoutError(f"waiting for {target} BrainFlow samples timed out")
            self._condition.wait(left)

    def wait_until_ready(self, timeout=15):
        with self._condition:
            self._wait(0, timeout)
        return self

    def wait_for_samples(self, n, timeout=15):
        n = _integer(n, "n")
        if n < 1:
            raise ValueError("n must be positive")
        with self._condition:
            self._wait(n, timeout)

    def _batch_args(self, channels):
        return dict(channels=channels, eeg_rows=self.eeg_rows,
                    timestamp_row=self.timestamp_row, package_row=self.package_row,
                    fs=self.sample_rate_hz, session_id=self.session_id,
                    simulated=self.simulated)

    def get_window(self, *, seconds=None, n_samples=None, channels=None):
        if (seconds is None) == (n_samples is None):
            raise ValueError("specify exactly one of seconds or n_samples")
        selected = _channels(channels)
        with self._condition:
            n = _samples(seconds, self.sample_rate_hz) if seconds is not None else _integer(n_samples, "n_samples")
            if n < 1 or n > self._ring.capacity:
                raise ValueError("window must contain 1..buffer capacity samples")
            self._check_running()
            if not self._ready or self._ring.total < n:
                raise DataNotReadyError(f"need {n} samples, have {self._ring.total}")
            return self._ring.snapshot(self._ring.total - n, self._ring.total,
                                       **self._batch_args(selected))

    def read_since(self, sample_index, *, timeout=10, max_samples=None, channels=None):
        """Return new samples at/after a caller-owned cursor; never drains others."""
        start = _integer(sample_index, "sample_index")
        maximum = None if max_samples is None else _integer(max_samples, "max_samples")
        if maximum is not None and maximum < 1:
            raise ValueError("max_samples must be positive")
        selected = _channels(channels)
        with self._condition:
            self._wait(start + 1, timeout)
            end = self._ring.total if maximum is None else min(self._ring.total, start + maximum)
            return self._ring.snapshot(start, end, **self._batch_args(selected))

    def iter_windows(self, *, seconds, step_seconds, channels=None, timeout=15):
        selected = _channels(channels)
        with self._condition:
            deadline = None if timeout is None else time.monotonic() + _positive(timeout, "timeout")
            self._wait(0, timeout)
            n = _samples(seconds, self.sample_rate_hz)
            step = _samples(step_seconds, self.sample_rate_hz)
            if n > self._ring.capacity:
                raise ValueError("window exceeds buffer_seconds")
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0 and self._ring.total < n:
                raise DataTimeoutError(f"waiting for {n} BrainFlow samples timed out")
            if self._ring.total < n:
                self._wait(n, remaining)
            target = self._ring.total
        while True:
            with self._condition:
                self._wait(target, timeout)
                if self._ring.total - target >= step:
                    raise WindowOverrunError("consumer missed a complete window step; choose a new cursor explicitly")
                snapshot = self._ring.snapshot(target - n, target, **self._batch_args(selected))
            yield snapshot
            target += step

    def get_status(self):
        with self._condition:
            return {
                "edition": EDITION, "state": self._state, "ready": self._ready and not self._stop_event.is_set(),
                "connection": self.connection, "board_id": self.board_id,
                "sample_rate_hz": self.sample_rate_hz, "session_id": self.session_id,
                "simulated": self.simulated, "samples_received": self._ring.total,
                "buffered_samples": min(self._ring.total, self._ring.capacity),
                "samples_written": self._recorder.samples_written if self._recorder else None,
                "timestamp_nonmonotonic_count": self._timestamp_nonmonotonic_count,
                "ble_forwarded_pairs": self._ble_bridge.forwarded_pairs if self._ble_bridge else None,
                "ble_device_status": self._ble_bridge.last_device_status if self._ble_bridge else None,
                "recording_dir": str(self.recording_dir) if self.recording_dir else None,
                "error": None if self._error is None else f"{type(self._error).__name__}: {self._error}",
            }

    def stop(self, timeout=15):
        timeout = _positive(timeout, "timeout")
        with self._condition:
            if self._state == "new":
                self._state = "stopped"
                return
            if self._state not in ("stopped", "failed"):
                self._state = "stopping"
            self._stop_event.set()
            self._condition.notify_all()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)
            if self._thread.is_alive():
                raise DataTimeoutError("BrainFlow/recorder is still shutting down; recording is not finalized")
        if self._error:
            raise self._error

    close = stop

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            self.stop()
        except EEGError:
            if exc_type is None:
                raise
        return False


def load_recording(session_dir, *, channels=None):
    """Read saved native BrainFlow data and verify the matching CSV index."""
    root = Path(session_dir)
    try:
        with (root / "metadata.json").open(encoding="utf-8") as handle:
            meta = json.load(handle)
        if meta.get("edition") != EDITION:
            raise RecordingError("not a BrainFlow edition recording")
        with (root / "brainflow.tsv").open(encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle, delimiter="\t"))
        if not rows:
            raise DataNotReadyError("session contains no recorded samples")
        native = np.asarray([[float(value) for value in row] for row in rows], dtype=np.float64).T
        with (root / "samples.csv").open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames != CSV_HEADER:
                raise RecordingError("unexpected samples.csv schema")
            data_rows = list(reader)
        count = native.shape[1]
        if len(data_rows) != count or native.shape[0] != meta["num_rows"] or not np.isfinite(native).all():
            raise RecordingError("native and application recording shapes disagree")
        indices = np.asarray([int(row["sample_index"]) for row in data_rows], dtype=np.int64)
        if not np.array_equal(indices, np.arange(count)):
            raise RecordingError("saved sample indices are discontinuous")
        pk = native[meta["package_row"]]
        if (np.any(pk < 0) or np.any(pk > 255) or np.any(pk != np.rint(pk))
                or np.any((np.diff(pk.astype(np.int64)) & 255) != meta["package_step"])):
            raise RecordingError("saved package counters are discontinuous")
        times = native[meta["timestamp_row"]]
        if np.any(times <= 0):
            raise RecordingError("invalid saved BrainFlow timestamp")
        for i, row in enumerate(data_rows):
            if int(row["package_number"]) != int(pk[i]) or float(row["brainflow_timestamp"]) != times[i]:
                raise RecordingError("saved CSV and native metadata disagree")
            if int(row["timestamp_unix_ns"]) != int(round(times[i] * 1e9)):
                raise RecordingError("saved derived timestamp disagrees with original")
            for j, native_row in enumerate(meta["eeg_rows"]):
                if float(row[f"ch{j+1}_uv"]) != native[native_row, i]:
                    raise RecordingError("saved CSV EEG disagrees with native BrainFlow values")
        wall = np.asarray([int(row["readout_unix_ns"]) for row in data_rows], dtype=np.int64)
        mono = np.asarray([int(row["readout_monotonic_ns"]) for row in data_rows], dtype=np.int64)
        return _batch(native, indices, wall, mono, channels=channels,
                      eeg_rows=meta["eeg_rows"], timestamp_row=meta["timestamp_row"],
                      package_row=meta["package_row"], fs=meta["sample_rate_hz"],
                      session_id=meta["session_id"], simulated=bool(meta["simulated"]))
    except EEGError:
        raise
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        raise RecordingError(f"could not read recording: {error}") from error


def _main():
    parser = argparse.ArgumentParser(description="BrainFlow edition EEG acquisition, saving and live access")
    parser.add_argument("--connection", choices=("serial", "wifi", "ble", "synthetic"), required=True)
    parser.add_argument("--serial-port", default="")
    parser.add_argument("--ble-address", default="")
    parser.add_argument("--ip-address", default="")
    parser.add_argument("--ip-port", type=int, default=6677)
    parser.add_argument("--record-dir", default="recordings")
    parser.add_argument("--seconds", type=float, default=None, help="optional total acquisition duration")
    args = parser.parse_args()
    if args.seconds is not None:
        _positive(args.seconds, "seconds")
    eeg = BrainFlowEEG(connection=args.connection, serial_port=args.serial_port, ble_address=args.ble_address,
                       ip_address=args.ip_address, ip_port=args.ip_port,
                       record_dir=args.record_dir)
    timer = None
    try:
        with eeg:
            eeg.wait_until_ready()
            print(json.dumps(eeg.get_status(), ensure_ascii=False), flush=True)
            if args.seconds is not None:
                timer = threading.Timer(args.seconds, eeg._stop_event.set)
                timer.daemon = True
                timer.start()
            cursor = 0
            try:
                while True:
                    batch = eeg.read_since(cursor)
                    cursor = batch.next_index
                    print(f"new={batch.n_samples} total={cursor} shape={batch.data.shape} "
                          f"fs={batch.sample_rate_hz} unit={batch.unit}", flush=True)
            except StreamStoppedError:
                pass
    except KeyboardInterrupt:
        pass
    except EEGError as error:
        parser.exit(1, f"{type(error).__name__}: {error}\n")
    finally:
        if timer:
            timer.cancel()
    print(json.dumps(eeg.get_status(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
