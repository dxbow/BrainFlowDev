"""Exercise the real BrainFlow 5.23.0 Cyton Daisy Wi-Fi native driver.

The fake board is only a loopback HTTP/TCP device. BoardShim, its DLL and its
OpenBCI decoder are real, and are never monkeypatched. Nothing opens hardware.
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

import numpy as np

try:
    from brainflow.board_shim import BoardIds, BoardShim, BrainFlowInputParams
    from brainflow.data_filter import DataFilter
except ImportError:
    BoardShim = None


SCALE_UV = 4.5 / (24 * (2**23 - 1)) * 1e6


def openbci_packet(sample_id: int, values) -> bytes:
    if len(values) != 8:
        raise ValueError("an OpenBCI packet contains eight channels")
    return (bytes((0xA0, sample_id & 255))
            + b"".join((int(x) & 0xffffff).to_bytes(3, "big") for x in values)
            + bytes(6) + b"\xc0")


class LoopbackWiFiShield:
    """Minimal OpenBCI Wi-Fi Shield device bound exclusively to 127.0.0.1.

    BrainFlow has HTTP port 80 hardcoded, so tests skip if that loopback port is
    occupied; they never stop another service or bind an external interface.
    """
    counts = (1000, -2000, 3000, -4000, 5000, -6000, 7000, -8000,
              9000, -10000, 11000, -12000, 13000, -14000, 15000, -16000)

    def __init__(self):
        self.requests = []
        self.rate_hz = 1000
        self.sent_samples = 0
        self.tcp = None
        self.stop_event = threading.Event()
        self.emit_event = threading.Event()
        self.connected = threading.Event()
        self.writer = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                pass

            def reply(self, value, code=200):
                payload = json.dumps(value).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                owner.requests.append(("GET", self.path, None))
                if self.path == "/board":
                    self.reply({"board": "cyton", "num_channels": 16,
                                "board_connected": True})
                elif self.path == "/stream/start":
                    owner.emit_event.set()
                    self.reply({"streaming": True})
                elif self.path == "/stream/stop":
                    owner.emit_event.clear()
                    self.reply({"streaming": False})
                else:
                    self.reply({"error": "unknown endpoint"}, 404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode())
                owner.requests.append(("POST", self.path, body))
                if self.path == "/tcp":
                    # Do not permit this fixture to connect to a non-loopback
                    # address even if a caller passes an unexpected target.
                    if body["ip"] != "127.0.0.1":
                        self.reply({"error": "loopback only"}, 400)
                        return
                    owner.tcp = socket.create_connection(("127.0.0.1", int(body["port"])), timeout=3)
                    owner.tcp.settimeout(0.5)
                    owner.connected.set()
                    self.reply({"connected": True})
                elif self.path == "/command":
                    command = body["command"]
                    if command == "~4":
                        owner.rate_hz = 1000
                    elif command == "~6":
                        owner.rate_hz = 250
                    self.reply({"command": command, "ok": True})
                else:
                    self.reply({"error": "unknown endpoint"}, 404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 80), Handler)
        self.server.daemon_threads = True
        self.server_thread = threading.Thread(target=self.server.serve_forever,
                                              name="BrainFlow-loopback-http", daemon=True)

    @staticmethod
    def available_tcp_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def start(self):
        self.server_thread.start()
        self.writer = threading.Thread(target=self._emit, name="BrainFlow-loopback-wire", daemon=True)
        self.writer.start()
        return self

    def _emit(self):
        sample_id = 0
        next_due = None
        while not self.stop_event.wait(0.001):
            if not self.emit_event.is_set() or not self.connected.is_set():
                next_due = None
                continue
            now = time.monotonic()
            if next_due is None:
                next_due = now
            if now < next_due:
                continue
            # Wi-Fi Daisy MUST repeat each ID for a complete 16-channel sample:
            # chip1 ID N, chip2 ID N. Serial's even/odd scheme is different.
            payload = (openbci_packet(sample_id, self.counts[:8])
                       + openbci_packet(sample_id, self.counts[8:]))
            try:
                self.tcp.sendall(payload)
            except OSError:
                self.connected.clear()
                continue
            self.sent_samples += 1
            sample_id = (sample_id + 1) & 255
            next_due += 1.0 / self.rate_hz

    def close(self):
        self.emit_event.clear()
        self.stop_event.set()
        if self.tcp is not None:
            try:
                self.tcp.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.tcp.close()
        if self.writer is not None:
            self.writer.join(2)
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(2)


@unittest.skipIf(BoardShim is None, "BrainFlow is not installed")
class NativeBrainFlowContractTests(unittest.TestCase):
    def test_official_native_board_metadata_and_data_units(self):
        serial = BoardIds.CYTON_DAISY_BOARD.value
        wifi = BoardIds.CYTON_DAISY_WIFI_BOARD.value
        self.assertEqual(BoardShim.get_sampling_rate(serial), 125)
        self.assertEqual(BoardShim.get_sampling_rate(wifi), 1000)
        for board_id in (serial, wifi):
            self.assertEqual(BoardShim.get_num_rows(board_id), 32)
            self.assertEqual(BoardShim.get_eeg_channels(board_id), list(range(1, 17)))
            self.assertEqual(BoardShim.get_package_num_channel(board_id), 0)
            self.assertEqual(BoardShim.get_timestamp_channel(board_id), 30)
            self.assertEqual(BoardShim.get_marker_channel(board_id), 31)

    def test_real_native_wifi_driver_decodes_channel_pairs_rate_and_file_streamer(self):
        try:
            fixture = LoopbackWiFiShield().start()
        except OSError as error:
            self.skipTest(f"loopback HTTP port 80 unavailable: {error}")
        board = None
        streaming = False
        try:
            params = BrainFlowInputParams()
            params.ip_address = "127.0.0.1"
            params.ip_port = fixture.available_tcp_port()
            params.timeout = 3
            board_id = BoardIds.CYTON_DAISY_WIFI_BOARD.value
            board = BoardShim(board_id, params)
            board.prepare_session()
            # Native prepare_session first selects ~4 = 1000 Hz. Explicitly
            # request 250 Hz for this application, then query the INSTANCE rate.
            self.assertIn(("POST", "/command", {"command": "~4"}), fixture.requests)
            self.assertIn(("POST", "/command", {"command": "d"}), fixture.requests)
            board.config_board("~6")
            self.assertEqual(board.get_board_sampling_rate(), 250)
            self.assertEqual(BoardShim.get_sampling_rate(board_id), 1000)
            with tempfile.TemporaryDirectory(prefix="brainflow_native_loopback_") as temp:
                output = Path(temp) / "native_brainflow.tsv"
                started = time.time()
                board.start_stream(4096, f"file://{output.as_posix()}:w")
                streaming = True
                deadline = time.monotonic() + 3
                while board.get_board_data_count() < 40 and time.monotonic() < deadline:
                    time.sleep(0.01)
                data = board.get_board_data()
                self.assertEqual(data.shape[0], 32)
                self.assertGreaterEqual(data.shape[1], 40)
                np.testing.assert_allclose(
                    data[BoardShim.get_eeg_channels(board_id), :],
                    np.repeat((np.asarray(fixture.counts) * SCALE_UV)[:, None], data.shape[1], axis=1),
                    rtol=2e-7, atol=1e-9,
                )
                ids = data[0].astype(np.int64)
                np.testing.assert_array_equal(np.diff(ids) % 256, np.ones(len(ids) - 1))
                self.assertTrue(np.all(data[30] >= started - 0.1))
                self.assertTrue(np.all(data[30] <= time.time() + 0.1))
                self.assertTrue(np.all(np.diff(data[30]) >= 0))
                board.stop_stream()
                streaming = False
                board.release_session()
                board = None
                saved = DataFilter.read_file(str(output))
                self.assertEqual(saved.shape[0], 32)
                self.assertGreaterEqual(saved.shape[1], data.shape[1])
                np.testing.assert_allclose(saved[1:17, :data.shape[1]], data[1:17], rtol=2e-6, atol=1e-7)
            self.assertTrue(any(r[:2] == ("GET", "/stream/stop") for r in fixture.requests))
        finally:
            if board is not None:
                try:
                    if streaming:
                        board.stop_stream()
                finally:
                    board.release_session()
            fixture.close()

    def test_sdk_real_native_wifi_path_records_and_reloads_identical_windows(self):
        from eeg_brainflow import BrainFlowEEG, load_recording

        try:
            fixture = LoopbackWiFiShield().start()
        except OSError as error:
            self.skipTest(f"loopback HTTP port 80 unavailable: {error}")
        try:
            with tempfile.TemporaryDirectory(prefix="brainflow_sdk_native_") as temp:
                # This is the real constructor and the default BoardShim
                # factory, not the SDK's private test injection argument.
                eeg = BrainFlowEEG(
                    connection="wifi", ip_address="127.0.0.1",
                    ip_port=fixture.available_tcp_port(), record_dir=temp,
                )
                with eeg:
                    eeg.wait_for_samples(40, timeout=5)
                    window = eeg.get_window(n_samples=10)
                    self.assertEqual(window.data.shape, (10, 16))
                    self.assertEqual(window.brainflow_data.shape, (32, 10))
                    self.assertEqual(window.sample_rate_hz, 250)
                    self.assertEqual(window.unit, "uV")
                    np.testing.assert_allclose(
                        window.data,
                        np.repeat((np.asarray(fixture.counts) * SCALE_UV)[None, :], 10, axis=0),
                        rtol=2e-7, atol=1e-9,
                    )
                    np.testing.assert_array_equal(window.brainflow_data[1:17].T, window.data)
                    np.testing.assert_array_equal(window.brainflow_data[30], window.timestamps_unix_seconds)
                    np.testing.assert_array_equal(
                        np.diff(window.package_numbers.astype(np.int64)) % 256,
                        np.ones(9),
                    )
                    self.assertFalse(window.data.flags.writeable)
                    session_dir = eeg.recording_dir
                    self.assertEqual(eeg.get_status()["state"], "running")

                status = eeg.get_status()
                self.assertEqual(status["state"], "stopped")
                self.assertIsNone(status["error"])
                self.assertEqual(status["samples_received"], status["samples_written"])
                saved = load_recording(session_dir)
                self.assertEqual(saved.sample_rate_hz, 250)
                self.assertEqual(saved.brainflow_data.shape[0], 32)
                np.testing.assert_array_equal(saved.brainflow_data[:, window.sample_indices],
                                              window.brainflow_data)
                np.testing.assert_array_equal(saved.data[window.sample_indices], window.data)
                np.testing.assert_array_equal(saved.timestamps_unix_seconds[window.sample_indices],
                                              window.timestamps_unix_seconds)
                np.testing.assert_array_equal(saved.timestamps_unix_ns[window.sample_indices],
                                              window.timestamps_unix_ns)
                with (session_dir / "metadata.json").open(encoding="utf-8") as handle:
                    metadata = json.load(handle)
                self.assertEqual(metadata["state"], "stopped")
                self.assertEqual(metadata["sample_rate_hz"], 250)
                self.assertEqual(metadata["static_description_sample_rate_hz"], 1000)
                self.assertFalse(metadata["timestamp_notes"]["raw_adc_counts_available"])
                self.assertFalse(metadata["timestamp_notes"]["device_time_available"])
                self.assertIn(("POST", "/command", {"command": "~6"}), fixture.requests)
                self.assertTrue(any(r[:2] == ("GET", "/stream/stop") for r in fixture.requests))
        finally:
            fixture.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
