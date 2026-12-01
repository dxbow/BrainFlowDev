"""Fake radio + actual loopback transport + actual BrainFlow DLL + disk.

Only the BLE peripheral is simulated. These tests do not establish RF range,
adapter throughput, ESP32 scheduling or physical ADS1299 signal quality.
"""
import asyncio
import json
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ble_bridge import BLEBridge, BLETransportError, PairValidator
from eeg_brainflow import BrainFlowEEG, load_recording


COUNTS = [1000 * (i + 1) * (-1 if i % 2 else 1) for i in range(16)]


def pair(number):
    result = b""
    for start in (0, 8):
        result += (bytes((0xa0, number & 255))
                   + b"".join((x & 0xffffff).to_bytes(3, "big") for x in COUNTS[start:start+8])
                   + bytes(6) + b"\xc0")
    return result


class FakeRadio:
    instances = []
    mtu = 247
    hardware_ready = True
    fault_latched = False
    active_link = "idle"
    protocol = 1
    effective_rate = 125
    fail_connect = False
    reject_start = False
    groups_per_notification = 1

    def __init__(self, address, timeout, disconnected_callback):
        self.address = address
        self.is_connected = False
        self.callback = None
        self.disconnected_callback = disconnected_callback
        self.reply = b"{}"
        self.commands = []
        self.task = None
        self.adc_rate = 250
        self.sample_id = 0
        self.instances.append(self)

    async def connect(self):
        if self.fail_connect:
            raise BLETransportError("fake radio unavailable")
        self.is_connected = True

    async def start_notify(self, uuid, callback):
        self.callback = callback

    async def _emit(self):
        while self.is_connected:
            self.callback(None, b"".join(pair(self.sample_id + i)
                                         for i in range(self.groups_per_notification)))
            self.sample_id = (self.sample_id + self.groups_per_notification) % 256
            await asyncio.sleep(self.groups_per_notification / self.effective_rate)

    async def write_gatt_char(self, uuid, data, response):
        request_id, command = data.decode().split("|", 1)
        self.commands.append(command)
        reply = {"id": request_id, "ok": True}
        if command == "?":
            reply["status"] = dict(ble_protocol=self.protocol, ble_mtu=self.mtu,
                                   ble_effective_rate_hz=self.effective_rate,
                                   hardware_ready=self.hardware_ready,
                                   fault_latched=self.fault_latched,
                                   active_link=self.active_link)
        elif command in ("~4", "~6"):
            self.adc_rate = 1000 if command == "~4" else 250
        elif command == "b":
            reply["ok"] = not self.reject_start and self.adc_rate == 250
            if reply["ok"]:
                self.sample_id = 0
                self.task = asyncio.create_task(self._emit())
        elif command == "s" and self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        self.reply = json.dumps(reply).encode()

    async def read_gatt_char(self, uuid, use_cached):
        return self.reply

    async def disconnect(self):
        await self.write_gatt_char("", b"0|s", True)
        self.is_connected = False
        self.disconnected_callback(self)


class PairTests(unittest.TestCase):
    def test_channel_bytes_preserved_and_counter_wraps(self):
        validator = PairValidator()
        for i in range(520):
            raw = pair(i)
            self.assertEqual(validator.check(raw), raw)

    def test_grouped_notifications_preserve_bytes_and_wrap_counter(self):
        validator = PairValidator()
        for start in range(0, 520, 3):
            raw = b"".join(pair(i) for i in range(start, start + 3))
            self.assertEqual(validator.check(raw), raw)

    def test_invalid_group_does_not_advance_any_sample_ids(self):
        validator = PairValidator()
        validator.check(pair(0))
        broken = pair(3)[:-1] + b"\0"
        for value in (pair(1) + pair(2) + broken, pair(1) + pair(3), pair(1) * 4):
            with self.subTest(length=len(value)), self.assertRaises(BLETransportError):
                validator.check(value)
            self.assertEqual(validator.previous, 0)
        self.assertEqual(validator.check(pair(1) + pair(2)), pair(1) + pair(2))

    def test_rejects_first_sample_loss(self):
        with self.assertRaisesRegex(BLETransportError, "zero"):
            PairValidator().check(pair(1))

    def test_rejects_short_frame_wrong_pair_and_markers(self):
        for offset in (0, 1, 32, 33, 34, 65):
            value = bytearray(pair(0))
            value[offset] ^= 1
            with self.subTest(offset=offset), self.assertRaises(BLETransportError):
                PairValidator().check(value)
        with self.assertRaises(BLETransportError):
            PairValidator().check(pair(0)[:65])

    def test_rejects_gap_duplicate_and_reorder(self):
        for next_id in (0, 2, 255):
            validator = PairValidator()
            validator.check(pair(0))
            with self.subTest(next_id=next_id), self.assertRaises(BLETransportError):
                validator.check(pair(next_id))


class BridgeTests(unittest.TestCase):
    def assert_port_available(self):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", 80))
            except OSError as error:
                self.skipTest(f"loopback HTTP 80 occupied: {error}")

    def test_bounded_notification_queue_fails_visibly(self):
        bridge = BLEBridge("fake", queue_capacity=1)
        bridge._forwarding.set()
        bridge._notification(None, pair(0))
        bridge._notification(None, pair(1))
        with self.assertRaisesRegex(BLETransportError, "queue full"):
            bridge.check()

    def test_disconnect_is_error_and_late_callbacks_are_ignored(self):
        bridge = BLEBridge("fake")
        bridge._disconnected(None)
        with self.assertRaisesRegex(BLETransportError, "disconnected"):
            bridge.check()
        bridge._notification(None, b"bad")
        self.assertTrue(bridge._queue.empty())

    def test_invalid_ble_configuration(self):
        with self.assertRaises(ValueError):
            BrainFlowEEG(connection="ble")
        with self.assertRaises(ValueError):
            BrainFlowEEG(connection="ble", ble_address="fake", wifi_sample_rate=1000)

    def test_preflight_rejection_releases_threads_and_http_port(self):
        self.assert_port_available()
        for name, value in (("mtu", 23), ("hardware_ready", False),
                            ("fault_latched", True), ("active_link", "usb"),
                            ("effective_rate", None), ("effective_rate", 1000),
                            ("protocol", 0), ("fail_connect", True)):
            bridge = BLEBridge("fake", _client_factory=FakeRadio)
            with self.subTest(name=name), patch.object(FakeRadio, name, value):
                with self.assertRaises(Exception):
                    bridge.start()
                self.assertTrue(bridge._closed.is_set())
                self.assertFalse(bridge._radio_thread.is_alive())
                self.assert_port_available()

    def test_does_not_replace_service_already_using_port_80(self):
        self.assert_port_available()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 80))
            sock.listen()
            bridge = BLEBridge("fake", _client_factory=FakeRadio)
            with self.assertRaises(OSError):
                bridge.start()
            self.assertIsNone(bridge._radio_thread)

    def test_windows_reusable_listener_cannot_share_ble_control_port(self):
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
        self.assert_port_available()
        server = ThreadingHTTPServer(("127.0.0.1", 80), BaseHTTPRequestHandler)
        try:
            bridge = BLEBridge("fake", _client_factory=FakeRadio)
            with self.assertRaises(OSError):
                bridge.start()
            self.assertIsNone(bridge._radio_thread)
        finally:
            server.server_close()

    def test_actual_native_brainflow_ble_path_and_saved_selected_windows(self):
        self.assert_port_available()
        class GroupedRadio(FakeRadio):
            groups_per_notification = 3

        factory = lambda *a, **kw: BLEBridge(*a, **kw, _client_factory=GroupedRadio)
        with tempfile.TemporaryDirectory() as root, patch("ble_bridge.BLEBridge", factory):
            eeg = BrainFlowEEG(connection="ble", ble_address="fake", record_dir=root)
            with eeg:
                eeg.wait_for_samples(300, timeout=10)
                batch = eeg.get_window(seconds=2)
                np.testing.assert_allclose(
                    batch.data,
                    np.tile(np.asarray(COUNTS) * 4.5 / 24 / (2**23-1) * 1e6, (250, 1)),
                    rtol=2e-7)
                self.assertEqual(batch.sample_rate_hz, 125)
                self.assertEqual(batch.duration_seconds, 2)
                self.assertEqual(next(eeg.iter_windows(seconds=1, step_seconds=0.4)).n_samples, 125)
                self.assertEqual(eeg._native_capacity, 120 * 125)
                np.testing.assert_array_equal(np.diff(batch.package_numbers.astype(int)) % 256, 1)
                first = eeg.read_since(0, max_samples=10)
                again = eeg.read_since(0, max_samples=10)
                np.testing.assert_array_equal(first.data, again.data)
                selected = eeg.get_window(n_samples=10, channels=[15, 0])
                self.assertEqual(selected.channels, (15, 0))
                self.assertEqual(selected.data.shape, (10, 2))
                self.assertEqual(eeg._board.get_board_sampling_rate(), 250)
                session = eeg.recording_dir
            status = eeg.get_status()
            self.assertIsNone(status["error"])
            self.assertEqual(status["sample_rate_hz"], 125)
            self.assertEqual(status["samples_received"], status["samples_written"])
            self.assertGreaterEqual(status["ble_forwarded_pairs"], status["samples_received"])
            saved = load_recording(session)
            self.assertEqual(saved.sample_rate_hz, 125)
            np.testing.assert_array_equal(saved.data[batch.sample_indices], batch.data)
            np.testing.assert_array_equal(saved.timestamps_unix_seconds[batch.sample_indices],
                                          batch.timestamps_unix_seconds)
            metadata = json.loads((session / "metadata.json").read_text())
            self.assertEqual(metadata["connection"], "ble")
            self.assertEqual(metadata["sample_rate_hz"], 125)
            self.assertIn("official BrainFlow", metadata["transport_adapter"])
            radio = FakeRadio.instances[-1]
            self.assertEqual(radio.commands[:4], ["?", "~4", "d", "~6"])
            self.assertIn("b", radio.commands)
            self.assertIn("s", radio.commands)
            self.assertFalse(radio.is_connected)
            self.assertFalse(eeg._ble_bridge._radio_thread.is_alive())
        self.assert_port_available()

    def test_legacy_ble_rate_is_detected_before_windows_and_recording(self):
        self.assert_port_available()

        class LegacyRadio(FakeRadio):
            effective_rate = 250

        factory = lambda *a, **kw: BLEBridge(*a, **kw, _client_factory=LegacyRadio)
        with tempfile.TemporaryDirectory() as root, patch("ble_bridge.BLEBridge", factory):
            eeg = BrainFlowEEG(connection="ble", ble_address="fake", record_dir=root)
            eeg.start()
            try:
                window = next(eeg.iter_windows(seconds=0.2, step_seconds=0.1))
                self.assertEqual(window.n_samples, 50)
                self.assertEqual(window.sample_rate_hz, 250)
            finally:
                eeg.stop()
            self.assertEqual(load_recording(eeg.recording_dir).sample_rate_hz, 250)

    def test_ble_gap_stops_public_api_and_marks_recording_failed(self):
        self.assert_port_available()
        factory = lambda *a, **kw: BLEBridge(*a, **kw, _client_factory=FakeRadio)
        with tempfile.TemporaryDirectory() as root, patch("ble_bridge.BLEBridge", factory):
            eeg = BrainFlowEEG(connection="ble", ble_address="fake", record_dir=root)
            eeg.start()
            eeg.wait_for_samples(10, timeout=10)
            bridge = eeg._ble_bridge
            bridge._loop.call_soon_threadsafe(bridge._notification, None, b"bad")
            deadline = time.monotonic() + 3
            while eeg.error is None and time.monotonic() < deadline:
                time.sleep(0.01)
            with self.assertRaisesRegex(Exception, "invalid BLE"):
                eeg.read_since(0)
            with self.assertRaises(Exception):
                eeg.stop()
            meta = json.loads((eeg.recording_dir / "metadata.json").read_text())
            self.assertEqual(meta["state"], "failed")
            self.assertFalse(FakeRadio.instances[-1].is_connected)

    def test_start_rejection_cleans_up_native_session(self):
        self.assert_port_available()
        factory = lambda *a, **kw: BLEBridge(*a, **kw, _client_factory=FakeRadio)
        with tempfile.TemporaryDirectory() as root, patch("ble_bridge.BLEBridge", factory), \
                patch.object(FakeRadio, "reject_start", True):
            eeg = BrainFlowEEG(connection="ble", ble_address="fake", record_dir=root)
            eeg.start()
            with self.assertRaises(Exception):
                eeg.wait_until_ready(timeout=10)
            with self.assertRaises(Exception):
                eeg.stop()
            self.assertFalse(FakeRadio.instances[-1].is_connected)
            self.assertIsNone(eeg._board)
        self.assert_port_available()

    def test_radio_disconnect_fails_session_and_keeps_saved_prefix(self):
        self.assert_port_available()
        factory = lambda *a, **kw: BLEBridge(*a, **kw, _client_factory=FakeRadio)
        with tempfile.TemporaryDirectory() as root, patch("ble_bridge.BLEBridge", factory):
            eeg = BrainFlowEEG(connection="ble", ble_address="fake", record_dir=root)
            eeg.start()
            eeg.wait_for_samples(12, timeout=10)
            bridge = eeg._ble_bridge
            bridge._call(FakeRadio.instances[-1].disconnect())
            deadline = time.monotonic() + 3
            while eeg.error is None and time.monotonic() < deadline:
                time.sleep(0.01)
            with self.assertRaisesRegex(Exception, "disconnected"):
                eeg.stop()
            meta = json.loads((eeg.recording_dir / "metadata.json").read_text())
            self.assertEqual(meta["state"], "failed")
            self.assertGreater(meta["samples_written"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
