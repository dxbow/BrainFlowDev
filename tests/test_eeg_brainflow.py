"""Offline API contracts using real BrainFlow metadata and a controlled board.

The native-driver/device-emulator integration is tested separately. These tests
exercise the public SDK, threads and actual local files without physical EEG.
"""
from __future__ import annotations

from contextlib import contextmanager
import csv
import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import eeg_brainflow as sdk
from brainflow.board_shim import BoardIds, BoardShim, IpProtocolTypes
from brainflow.data_filter import DataFilter


def native_samples(n, *, fs=125, start_index=0, package_step=2,
                   start_package=None, timestamp_start=1_700_000_000.0):
    """Build BrainFlow output, not OpenBCI wire packets or SDK-normalized data."""
    index = np.arange(start_index, start_index + n)
    data = np.empty((32, n), dtype=np.float64)
    for row in range(32):
        data[row] = row * 100.0 + index * 0.01
    first = start_index * package_step if start_package is None else start_package
    data[0] = (first + np.arange(n) * package_step) % 256
    # BrainFlow already reports EEG in microvolts. Keep these distinct from raw
    # counts so accidental repeated ADC scaling is immediately apparent.
    for channel in range(16):
        data[channel + 1] = (channel + 1) * 12.25 + index * 0.125
    data[30] = timestamp_start + index / fs
    data[31] = index % 3
    return data


class FakeBoard:
    def __init__(self, board_id):
        self.board_id = int(board_id)
        self.fs = {2: 125, 6: 1000, -1: 250}[self.board_id]
        self.commands = []
        self.prepared = False
        self.streaming = False
        self.released = False
        self.prepare_calls = 0
        self.stop_calls = 0
        self.release_calls = 0
        self.start_args = None
        self.error = None
        self._queue = queue.Queue()
        self._read_lock = threading.Lock()
        self.prepare_error = None
        self.start_error = None
        self.stop_error = None
        self.release_error = None

    def prepare_session(self):
        self.prepare_calls += 1
        if self.prepare_error:
            raise self.prepare_error
        self.prepared = True

    def config_board(self, command):
        self.commands.append(command)
        if command == "~6":
            self.fs = 250
        elif command == "~4":
            self.fs = 1000
        return "Success"

    def get_board_sampling_rate(self, *args, **kwargs):
        return self.fs

    def get_board_id(self):
        return self.board_id

    def is_prepared(self):
        return self.prepared and not self.released

    def start_stream(self, *args, **kwargs):
        self.start_args = (args, kwargs)
        if self.start_error:
            raise self.start_error
        self.streaming = True

    def push(self, data):
        self._queue.put(np.array(data, copy=True))

    def get_board_data_count(self, *args, **kwargs):
        if self.error:
            raise self.error
        with self._queue.mutex:
            return sum(arr.shape[1] for arr in self._queue.queue)

    def get_board_data(self, *args, **kwargs):
        with self._read_lock:
            if self.error:
                raise self.error
            chunks = []
            while True:
                try:
                    chunks.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            return np.concatenate(chunks, axis=1) if chunks else np.empty((32, 0))

    def stop_stream(self):
        self.stop_calls += 1
        self.streaming = False
        if self.stop_error:
            raise self.stop_error

    def release_session(self):
        self.release_calls += 1
        self.released = True
        self.prepared = False
        if self.release_error:
            raise self.release_error


class FakeFactory:
    def __init__(self, connection="serial"):
        self.id = {"serial": 2, "wifi": 6, "synthetic": -1}[connection]
        self.board = FakeBoard(self.id)
        self.calls = []

    def __call__(self, board_id, params):
        self.calls.append((int(board_id), params))
        if int(board_id) != self.id:
            raise AssertionError(f"expected board {self.id}, got {board_id}")
        return self.board


def wait_for_error(eeg, timeout=2):
    deadline = time.monotonic() + timeout
    while eeg.error is None and time.monotonic() < deadline:
        time.sleep(0.005)
    if eeg.error is None:
        raise AssertionError("background error did not reach the application")
    return eeg.error


class BrainFlowSDKTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def make_stream(self, connection="serial", **kwargs):
        factory = FakeFactory(connection)
        arguments = dict(connection=connection, serial_port="COM_FAKE",
                         ip_address="127.0.0.1", record_dir=None,
                         stale_timeout=5.0, poll_interval=0.002,
                         _board_factory=factory)
        arguments.update(kwargs)
        eeg = sdk.BrainFlowEEG(**arguments)
        self.addCleanup(self.stop_cleanly, eeg)
        return eeg, factory

    @staticmethod
    def stop_cleanly(eeg):
        try:
            eeg.stop()
        except sdk.EEGError:
            pass

    @contextmanager
    def opened(self, connection="serial", **kwargs):
        eeg, factory = self.make_stream(connection, **kwargs)
        eeg.start()
        try:
            eeg.wait_until_ready(timeout=2)
            yield eeg, factory.board, factory
        finally:
            try:
                eeg.stop()
            except sdk.EEGError:
                pass

    def test_constructor_does_not_prepare_board_or_create_recording(self):
        destination = self.root / "not-created"
        eeg, factory = self.make_stream(record_dir=destination)
        self.assertEqual(factory.calls, [])
        self.assertFalse(destination.exists())
        self.assertEqual(eeg.next_sample_index, 0)

    def test_serial_uses_cyton_daisy_native_metadata(self):
        with self.opened() as (eeg, board, factory):
            self.assertEqual(factory.calls[0][0], BoardIds.CYTON_DAISY_BOARD.value)
            self.assertEqual(factory.calls[0][1].serial_port, "COM_FAKE")
            self.assertTrue(board.prepared)
            self.assertTrue(board.streaming)
            board.push(native_samples(7))
            eeg.wait_for_samples(7, timeout=2)
            batch = eeg.get_window(n_samples=7)
            self.assertEqual(batch.sample_rate_hz, 125)
            self.assertEqual(batch.data.shape, (7, 16))
            self.assertEqual(batch.unit, "uV")

    def test_wifi_configures_effective_rate_not_static_1000_hz(self):
        self.assertEqual(BoardShim.get_sampling_rate(BoardIds.CYTON_DAISY_WIFI_BOARD.value), 1000)
        with self.opened("wifi", wifi_sample_rate=250) as (eeg, board, factory):
            self.assertIn("~6", board.commands)
            self.assertEqual(board.fs, 250)
            self.assertEqual(factory.calls[0][1].ip_address, "127.0.0.1")
            self.assertEqual(factory.calls[0][1].ip_protocol, IpProtocolTypes.TCP.value)
            board.push(native_samples(50, fs=250, package_step=1))
            eeg.wait_for_samples(50, timeout=2)
            self.assertEqual(eeg.get_window(seconds=0.2).n_samples, 50)
            self.assertEqual(eeg.get_window(seconds=0.2).sample_rate_hz, 250)

    def test_wifi_1000_hz_is_explicit_and_uses_its_effective_rate(self):
        with self.opened("wifi", wifi_sample_rate=1000) as (eeg, board, _):
            self.assertIn("~4", board.commands)
            self.assertEqual(board.fs, 1000)
            board.push(native_samples(40, fs=1000, package_step=1))
            eeg.wait_for_samples(40, timeout=2)
            batch = eeg.get_window(seconds=0.01)
            self.assertEqual(batch.n_samples, 10)
            self.assertEqual(batch.sample_rate_hz, 1000)

    def test_native_units_and_all_auxiliary_rows_are_preserved(self):
        raw = native_samples(5)
        with self.opened() as (eeg, board, _):
            board.push(raw)
            eeg.wait_for_samples(5, timeout=2)
            batch = eeg.get_window(n_samples=5)
            np.testing.assert_array_equal(batch.data, raw[1:17].T)
            np.testing.assert_array_equal(batch.brainflow_data, raw)
            np.testing.assert_array_equal(batch.timestamps_unix_seconds, raw[30])
            np.testing.assert_array_equal(batch.package_numbers, raw[0].astype(np.uint8))
            self.assertFalse(hasattr(batch, "device_time_us"))
            self.assertFalse(hasattr(batch, "counts"))

    def test_channel_selection_preserves_requested_order(self):
        raw = native_samples(8)
        with self.opened() as (eeg, board, _):
            board.push(raw)
            eeg.wait_for_samples(8, timeout=2)
            batch = eeg.get_window(n_samples=8, channels=[15, 0, 6])
            self.assertEqual(tuple(batch.channels), (15, 0, 6))
            np.testing.assert_array_equal(batch.data, raw[[16, 1, 7]].T)
            # Native BrainFlow rows remain intact independently of EEG selection.
            np.testing.assert_array_equal(batch.brainflow_data, raw)

    def test_no_fixed_window_is_imposed_on_application(self):
        with self.opened() as (eeg, board, _):
            board.push(native_samples(100))
            eeg.wait_for_samples(100, timeout=2)
            self.assertEqual(eeg.get_window(seconds=0.2).n_samples, 25)
            self.assertEqual(eeg.get_window(n_samples=17).n_samples, 17)
            with self.assertRaises((ValueError, TypeError)):
                eeg.get_window()
            with self.assertRaises(ValueError):
                eeg.get_window(seconds=0.2, n_samples=25)

    def test_invalid_duration_channels_and_window_larger_than_ring_rejected(self):
        with self.opened(buffer_seconds=1) as (eeg, board, _):
            board.push(native_samples(130))
            eeg.wait_for_samples(130, timeout=2)
            for channels in ([], [0, 0], [-1], [16], [True]):
                with self.subTest(channels=channels), self.assertRaises(ValueError):
                    eeg.get_window(n_samples=5, channels=channels)
            for seconds in (0, -1, float("nan"), 0.001):
                with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                    eeg.get_window(seconds=seconds)
            with self.assertRaises(ValueError):
                eeg.get_window(seconds=2)

    def test_incomplete_window_is_explicit_and_never_zero_padded(self):
        with self.opened() as (eeg, board, _):
            board.push(native_samples(5))
            eeg.wait_for_samples(5, timeout=2)
            with self.assertRaises(sdk.DataNotReadyError):
                eeg.get_window(n_samples=6)

    def test_snapshots_are_read_only_copies(self):
        with self.opened() as (eeg, board, _):
            raw = native_samples(10)
            board.push(raw)
            eeg.wait_for_samples(10, timeout=2)
            first = eeg.get_window(n_samples=5)
            expected = first.data.copy()
            for array in (first.data, first.brainflow_data, first.sample_indices,
                          first.timestamps_unix_seconds, first.package_numbers):
                self.assertFalse(array.flags.writeable)
                with self.assertRaises(ValueError):
                    array.flat[0] = 0
            board.push(native_samples(20, start_index=10))
            eeg.wait_for_samples(30, timeout=2)
            np.testing.assert_array_equal(first.data, expected)

    def test_read_since_supports_independent_consumer_cursors(self):
        with self.opened() as (eeg, board, _):
            raw = native_samples(12)
            board.push(raw)
            eeg.wait_for_samples(12, timeout=2)
            first = eeg.read_since(0, timeout=1, max_samples=5)
            self.assertEqual(first.next_index, 5)
            second_consumer = eeg.read_since(0, timeout=1)
            self.assertEqual(second_consumer.n_samples, 12)
            next_batch = eeg.read_since(first.next_index, timeout=1)
            self.assertEqual(next_batch.n_samples, 7)
            self.assertEqual(next_batch.next_index, 12)
            np.testing.assert_array_equal(next_batch.data, raw[1:17, 5:].T)
            self.assertEqual(eeg.next_sample_index, 12)

    def test_read_since_timeout_does_not_return_old_samples(self):
        with self.opened() as (eeg, _, _):
            with self.assertRaises(sdk.DataTimeoutError):
                eeg.read_since(0, timeout=0.05)

    def test_wait_for_samples_timeout_is_explicit(self):
        with self.opened() as (eeg, _, _):
            with self.assertRaises(sdk.DataTimeoutError):
                eeg.wait_for_samples(1, timeout=0.05)

    def test_ring_keeps_latest_samples_and_rejects_overwritten_cursor(self):
        with self.opened(buffer_seconds=0.2) as (eeg, board, _):
            raw = native_samples(50)
            board.push(raw)
            eeg.wait_for_samples(50, timeout=2)
            latest = eeg.get_window(n_samples=25)
            np.testing.assert_array_equal(latest.sample_indices, np.arange(25, 50))
            np.testing.assert_array_equal(latest.data, raw[1:17, 25:].T)
            with self.assertRaises(sdk.WindowOverrunError):
                eeg.read_since(0, timeout=0.1)

    def test_window_iterator_has_application_selected_length_and_step(self):
        with self.opened() as (eeg, board, _):
            board.push(native_samples(50))
            eeg.wait_for_samples(50, timeout=2)
            iterator = eeg.iter_windows(seconds=0.2, step_seconds=0.08, timeout=1)
            first = next(iterator)
            self.assertEqual(first.n_samples, 25)
            np.testing.assert_array_equal(first.sample_indices, np.arange(25, 50))
            board.push(native_samples(10, start_index=50))
            eeg.wait_for_samples(60, timeout=2)
            second = next(iterator)
            np.testing.assert_array_equal(second.sample_indices, np.arange(35, 60))
            np.testing.assert_array_equal(first.data[10:], second.data[:-10])

    def test_window_iterator_reports_consumer_that_misses_an_entire_step(self):
        with self.opened() as (eeg, board, _):
            board.push(native_samples(50))
            eeg.wait_for_samples(50, timeout=2)
            iterator = eeg.iter_windows(seconds=0.2, step_seconds=0.08, timeout=1)
            next(iterator)
            board.push(native_samples(25, start_index=50))
            eeg.wait_for_samples(75, timeout=2)
            with self.assertRaises(sdk.WindowOverrunError):
                next(iterator)

    def test_serial_package_step_is_two_and_wrap_is_valid(self):
        with self.opened() as (eeg, board, _):
            board.push(native_samples(5, start_package=252))
            eeg.wait_for_samples(5, timeout=2)
            batch = eeg.get_window(n_samples=5)
            np.testing.assert_array_equal(batch.package_numbers, [252, 254, 0, 2, 4])

    def test_duplicate_missing_and_wrong_serial_package_step_are_rejected(self):
        for bad_package in (0, 1, 4):
            with self.subTest(package=bad_package), self.opened() as (eeg, board, _):
                first = native_samples(1)
                board.push(first)
                eeg.wait_for_samples(1, timeout=2)
                bad = native_samples(1, start_index=1, start_package=bad_package)
                board.push(bad)
                self.assertIsInstance(wait_for_error(eeg), sdk.AcquisitionError)
                with self.assertRaises(sdk.AcquisitionError):
                    eeg.get_window(n_samples=1)

    def test_wifi_package_step_is_one_and_wrap_is_valid(self):
        with self.opened("wifi") as (eeg, board, _):
            board.push(native_samples(4, fs=250, package_step=1, start_package=254))
            eeg.wait_for_samples(4, timeout=2)
            np.testing.assert_array_equal(eeg.get_window(n_samples=4).package_numbers, [254, 255, 0, 1])

    def test_non_finite_native_data_and_bad_shape_are_rejected(self):
        cases = [np.zeros((31, 2)), native_samples(2)]
        cases[1][3, 0] = np.nan
        for raw in cases:
            with self.subTest(shape=raw.shape), self.opened() as (eeg, board, _):
                board.push(raw)
                self.assertIsInstance(wait_for_error(eeg), sdk.AcquisitionError)

    def test_invalid_fractional_negative_or_oversized_package_numbers_rejected(self):
        for value in (0.5, -1, 256):
            with self.subTest(value=value), self.opened() as (eeg, board, _):
                raw = native_samples(2)
                raw[0, 0] = value
                board.push(raw)
                self.assertIsInstance(wait_for_error(eeg), sdk.AcquisitionError)

    def test_same_values_with_distinct_packages_remain_distinct_samples(self):
        raw = native_samples(4)
        raw[1:17] = 17.5
        with self.opened() as (eeg, board, _):
            board.push(raw)
            eeg.wait_for_samples(4, timeout=2)
            self.assertEqual(eeg.get_window(n_samples=4).n_samples, 4)
            np.testing.assert_array_equal(eeg.get_window(n_samples=4).data, np.full((4, 16), 17.5))

    def test_duplicate_or_backwards_host_timestamps_are_preserved_and_diagnosed(self):
        raw = native_samples(4)
        raw[30] = [1_700_000_000.0, 1_700_000_000.008,
                   1_700_000_000.008, 1_699_999_999.0]
        with self.opened(record_dir=self.root) as (eeg, board, _):
            board.push(raw[:, :2])
            eeg.wait_for_samples(2, timeout=2)
            board.push(raw[:, 2:])
            eeg.wait_for_samples(4, timeout=2)
            batch = eeg.get_window(n_samples=4)
            np.testing.assert_array_equal(batch.timestamps_unix_seconds, raw[30])
            self.assertEqual(eeg.get_status()["timestamp_nonmonotonic_count"], 2)
            directory = Path(eeg.recording_dir)
        with (directory / "metadata.json").open(encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["timestamp_nonmonotonic_count"], 2)
        np.testing.assert_array_equal(sdk.load_recording(directory).timestamps_unix_seconds, raw[30])

    def test_full_brainflow_native_buffer_reports_possible_overrun(self):
        with self.opened(brainflow_buffer_seconds=0.2) as (eeg, board, _):
            board.push(native_samples(25))
            self.assertIsInstance(wait_for_error(eeg), sdk.WindowOverrunError)

    def test_background_board_exception_reaches_reader_and_stop(self):
        eeg, factory = self.make_stream()
        eeg.start()
        eeg.wait_until_ready(timeout=2)
        factory.board.error = OSError("controlled native read failure")
        self.assertIsInstance(wait_for_error(eeg), sdk.AcquisitionError)
        with self.assertRaises(sdk.AcquisitionError):
            eeg.read_since(0, timeout=1)
        with self.assertRaises(sdk.AcquisitionError):
            eeg.stop()
        self.assertTrue(factory.board.released)

    def test_stale_stream_rejected_without_fabricating_more_samples(self):
        with self.opened(stale_timeout=0.08) as (eeg, board, _):
            board.push(native_samples(3))
            eeg.wait_for_samples(3, timeout=2)
            self.assertIsInstance(wait_for_error(eeg), sdk.AcquisitionError)
            self.assertEqual(eeg.next_sample_index, 3)

    def test_stop_releases_board_and_blocks_live_reads(self):
        eeg, factory = self.make_stream()
        eeg.start()
        eeg.wait_until_ready(timeout=2)
        factory.board.push(native_samples(5))
        eeg.wait_for_samples(5, timeout=2)
        eeg.stop()
        self.assertFalse(factory.board.streaming)
        self.assertTrue(factory.board.released)
        with self.assertRaises(sdk.StreamStoppedError):
            eeg.get_window(n_samples=1)

    def test_context_manager_releases_board_after_application_exception(self):
        eeg, factory = self.make_stream()
        with self.assertRaisesRegex(ValueError, "application failed"):
            with eeg:
                eeg.wait_until_ready(timeout=2)
                raise ValueError("application failed")
        self.assertTrue(factory.board.released)

    def test_stop_error_still_releases_native_session(self):
        eeg, factory = self.make_stream()
        eeg.start()
        eeg.wait_until_ready(timeout=2)
        factory.board.stop_error = OSError("native stop failed")
        with self.assertRaises(sdk.AcquisitionError):
            eeg.stop()
        self.assertTrue(factory.board.released)

    def test_prepare_and_start_failures_are_explicit_and_cleanup(self):
        for stage in ("prepare", "start"):
            with self.subTest(stage=stage):
                eeg, factory = self.make_stream()
                setattr(factory.board, stage + "_error", OSError(stage + " failed"))
                eeg.start()
                with self.assertRaises(sdk.AcquisitionError):
                    eeg.wait_until_ready(timeout=2)
                try:
                    eeg.stop()
                except sdk.AcquisitionError:
                    pass
                if stage == "start":
                    self.assertTrue(factory.board.released)

    def test_effective_sample_rate_mismatch_is_rejected_before_streaming(self):
        eeg, factory = self.make_stream()
        factory.board.fs = 250
        eeg.start()
        with self.assertRaises(sdk.AcquisitionError):
            eeg.wait_until_ready(timeout=2)
        try:
            eeg.stop()
        except sdk.AcquisitionError:
            pass
        self.assertFalse(factory.board.streaming)
        self.assertTrue(factory.board.released)

    def test_each_session_has_separate_recording_directory(self):
        folders = []
        for _ in range(2):
            with self.opened(record_dir=self.root) as (eeg, board, _):
                board.push(native_samples(3))
                eeg.wait_for_samples(3, timeout=2)
                folders.append(eeg.recording_dir)
        self.assertNotEqual(folders[0], folders[1])

    def test_recording_reloads_exact_native_and_eeg_values(self):
        raw = native_samples(17)
        with self.opened(record_dir=self.root) as (eeg, board, _):
            board.push(raw[:, :5])
            eeg.wait_for_samples(5, timeout=2)
            board.push(raw[:, 5:])
            eeg.wait_for_samples(17, timeout=2)
            directory = Path(eeg.recording_dir)
        loaded = sdk.load_recording(directory)
        np.testing.assert_array_equal(loaded.data, raw[1:17].T)
        np.testing.assert_array_equal(loaded.brainflow_data, raw)
        np.testing.assert_array_equal(loaded.timestamps_unix_seconds, raw[30])
        np.testing.assert_array_equal(loaded.sample_indices, np.arange(17))
        native_loaded = DataFilter.read_file(str(directory / "brainflow.tsv"))
        np.testing.assert_array_equal(native_loaded, raw)
        with (directory / "metadata.json").open(encoding="utf-8") as handle:
            metadata = json.load(handle)
        self.assertEqual(metadata["state"], "stopped")
        self.assertEqual(metadata["sample_rate_hz"], 125)
        with (directory / "samples.csv").open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 17)

    def test_reload_channel_selection_keeps_original_native_rows(self):
        raw = native_samples(7)
        with self.opened(record_dir=self.root) as (eeg, board, _):
            board.push(raw)
            eeg.wait_for_samples(7, timeout=2)
            directory = eeg.recording_dir
        batch = sdk.load_recording(directory, channels=[8, 0])
        np.testing.assert_array_equal(batch.data, raw[[9, 1]].T)
        np.testing.assert_array_equal(batch.brainflow_data, raw)

    def test_failed_session_can_reload_already_valid_prefix(self):
        eeg, factory = self.make_stream(record_dir=self.root)
        eeg.start()
        eeg.wait_until_ready(timeout=2)
        raw = native_samples(5)
        factory.board.push(raw)
        eeg.wait_for_samples(5, timeout=2)
        factory.board.error = OSError("failed after valid prefix")
        wait_for_error(eeg)
        with self.assertRaises(sdk.AcquisitionError):
            eeg.stop()
        loaded = sdk.load_recording(eeg.recording_dir)
        np.testing.assert_array_equal(loaded.brainflow_data, raw)
        with (Path(eeg.recording_dir) / "metadata.json").open(encoding="utf-8") as handle:
            metadata = json.load(handle)
        self.assertEqual(metadata["state"], "failed")
        self.assertTrue(metadata["error"])

    def test_recording_root_that_is_file_fails_before_board_streaming(self):
        destination = self.root / "not-a-directory"
        destination.write_text("occupied", encoding="utf-8")
        eeg, factory = self.make_stream(record_dir=destination)
        eeg.start()
        with self.assertRaises(sdk.RecordingError):
            eeg.wait_until_ready(timeout=2)
        self.stop_cleanly(eeg)
        self.assertIsNone(factory.board.start_args)
        self.assertTrue(factory.board.released)

    def test_background_disk_sync_error_stops_acquisition_and_is_recorded(self):
        eeg, factory = self.make_stream(record_dir=self.root)
        with mock.patch.object(sdk._Recorder, "_sync", side_effect=OSError("controlled fsync failure")):
            eeg.start()
            eeg.wait_until_ready(timeout=2)
            factory.board.push(native_samples(5))
            eeg.wait_for_samples(5, timeout=2)
            self.assertIsInstance(wait_for_error(eeg), sdk.RecordingError)
            with self.assertRaises(sdk.RecordingError):
                eeg.get_window(n_samples=1)
            with self.assertRaises(sdk.RecordingError):
                eeg.stop()
        self.assertTrue(factory.board.released)
        with (Path(eeg.recording_dir) / "metadata.json").open(encoding="utf-8") as handle:
            metadata = json.load(handle)
        self.assertEqual(metadata["state"], "failed")
        self.assertIn("controlled fsync failure", metadata["error"])

    def test_recording_queue_full_stops_instead_of_silently_dropping(self):
        original_init = sdk._Recorder.__init__
        original_run = sdk._Recorder._run
        entered, release = threading.Event(), threading.Event()

        def tiny_queue_init(recorder, *args, **kwargs):
            kwargs["queue_size"] = 1
            original_init(recorder, *args, **kwargs)

        def blocked_writer(recorder):
            entered.set()
            release.wait(5)
            original_run(recorder)

        eeg, factory = self.make_stream(record_dir=self.root)
        try:
            with mock.patch.object(sdk._Recorder, "__init__", tiny_queue_init), \
                    mock.patch.object(sdk._Recorder, "_run", blocked_writer):
                eeg.start()
                eeg.wait_until_ready(timeout=2)
                self.assertTrue(entered.wait(1))
                factory.board.push(native_samples(3))
                eeg.wait_for_samples(3, timeout=2)
                factory.board.push(native_samples(3, start_index=3))
                self.assertIsInstance(wait_for_error(eeg), sdk.RecordingError)
                self.assertEqual(eeg.next_sample_index, 3)
                release.set()
                with self.assertRaises(sdk.RecordingError):
                    eeg.stop()
        finally:
            release.set()
        self.assertTrue(factory.board.released)
        loaded = sdk.load_recording(eeg.recording_dir)
        self.assertEqual(loaded.n_samples, 3)

    def test_recording_header_failure_closes_both_created_handles(self):
        destination = self.root / "recording"
        destination.mkdir()
        handles = []
        real_writer = sdk.csv.writer

        class HeaderFailureWriter:
            def writerow(self, _row):
                raise OSError("controlled header failure")

        def fail_header(handle, *args, **kwargs):
            handles.append(handle)
            if not kwargs.get("delimiter"):
                return HeaderFailureWriter()
            return real_writer(handle, *args, **kwargs)

        with mock.patch.object(sdk.csv, "writer", side_effect=fail_header):
            with self.assertRaisesRegex(OSError, "controlled header failure"):
                sdk._Recorder(destination, lambda _error: None, tuple(range(1, 17)), 30, 0)
        self.assertEqual(len(handles), 2)
        self.assertTrue(all(handle.closed for handle in handles))


if __name__ == "__main__":
    unittest.main()
