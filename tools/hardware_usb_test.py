"""One-session USB hardware data-path check, to be run only by the operator.

This script uses the actual BrainFlowEEG/BoardShim connection. It does not
flash firmware, reset faults after the session, create stimuli, or control a
robot. Acquisition is prepared once; all post-run checks are file-only.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys
import time
import traceback

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from eeg_brainflow import BrainFlowEEG, DataTimeoutError, load_recording


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def save_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def bitwise_equal(first, second):
    first = np.asarray(first, dtype=np.float64)
    second = np.asarray(second, dtype=np.float64)
    return first.shape == second.shape and np.array_equal(
        np.ascontiguousarray(first).view(np.uint64),
        np.ascontiguousarray(second).view(np.uint64),
    )


def rate_estimate(timestamps, initial_skip_samples=0):
    values = np.asarray(timestamps, dtype=np.float64)[initial_skip_samples:]
    result = {
        "sample_count": int(len(values)),
        "initial_skipped_samples": int(initial_skip_samples),
        "host_timestamps_are_adc_timestamps": False,
    }
    if len(values) < 2:
        result.update(span_seconds=None, estimated_hz=None, note="insufficient samples")
        return result
    span = float(values[-1] - values[0])
    result.update(
        span_seconds=span,
        estimated_hz=float((len(values) - 1) / span) if span > 0 else None,
        nonincreasing_timestamp_steps=int(np.count_nonzero(np.diff(values) <= 0)),
        note="BrainFlow host-generated timestamp estimate; batch arrival jitter remains",
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, help="明确指定接收方本机端口")
    parser.add_argument("--duration", type=float, default=30.0,
                        help="seconds to collect after the first received batch")
    parser.add_argument("--record-dir", default="validation/hardware_20261025/recordings")
    parser.add_argument("--report", required=True, help="JSON report path")
    args = parser.parse_args()
    if not math.isfinite(args.duration) or args.duration <= 0:
        parser.error("--duration must be a finite positive number")
    report_path = Path(args.report).expanduser().resolve()
    report = {
        "test": "BrainFlow USB hardware data path",
        "started_utc": utc_now(),
        "port": args.port,
        "requested_collection_seconds_after_first_batch": args.duration,
        "passed": False,
        "phase": "starting",
        "simulated": False,
        "signal_quality_assessed": False,
        "signal_quality_note": (
            "Statistics describe received values only. Noise, floating inputs, "
            "or a non-flat waveform do not establish usable physiological EEG."
        ),
        "one_prepare_only": True,
        "post_session_device_commands_sent": False,
        "checks": {},
        "progress": [],
    }
    save_report(report_path, report)
    native_chunks, eeg_chunks, time_chunks = [], [], []
    window_snapshots = []
    cursor = 0
    first_batch_mono = last_batch_mono = None
    first_batch_size = 0
    first_batch_wait_seconds = None
    duplicate_cursor_checks = 0
    windows_checked = 0
    pause_details = None
    connection_started = time.monotonic()
    failure = None
    eeg = BrainFlowEEG(
        connection="serial",
        serial_port=args.port,
        record_dir=Path(args.record_dir).expanduser().resolve(),
        buffer_seconds=max(120, args.duration + 10),
        brainflow_buffer_seconds=max(120, args.duration + 10),
    )
    try:
        with eeg:
            eeg.wait_until_ready(timeout=20)
            report["phase"] = "collecting"
            report["connection_ready_seconds"] = time.monotonic() - connection_started
            report["recording_dir"] = str(eeg.recording_dir)
            report["effective_sample_rate_hz"] = int(eeg.sample_rate_hz)
            report["checks"]["effective_rate_is_125_hz"] = eeg.sample_rate_hz == 125
            save_report(report_path, report)
            next_progress = None
            while True:
                batch = eeg.read_since(cursor, timeout=5)
                received_at = time.monotonic()
                if first_batch_mono is None:
                    first_batch_mono = received_at
                    first_batch_size = batch.n_samples
                    first_batch_wait_seconds = received_at - connection_started
                    next_progress = received_at + 2.0
                last_batch_mono = received_at
                if batch.simulated:
                    raise AssertionError("hardware test received a simulated batch")
                if batch.data.shape[1] != 16 or batch.brainflow_data.shape[0] != 32:
                    raise AssertionError("expected sixteen EEG channels and 32 native BrainFlow rows")
                if not np.isfinite(batch.data).all() or not np.isfinite(batch.brainflow_data).all():
                    raise AssertionError("non-finite values received")
                expected_indices = np.arange(cursor, batch.next_index, dtype=np.int64)
                if not np.array_equal(batch.sample_indices, expected_indices):
                    raise AssertionError("application sample cursor is discontinuous")
                # A second consumer reading the same explicit cursor must get
                # the same prefix, even if more data arrived in the meantime.
                duplicate = eeg.read_since(cursor, timeout=1, max_samples=batch.n_samples)
                if not bitwise_equal(duplicate.brainflow_data, batch.brainflow_data):
                    raise AssertionError("independent cursor read changed native data")
                duplicate_cursor_checks += 1
                native_chunks.append(batch.brainflow_data.copy())
                eeg_chunks.append(batch.data.copy())
                time_chunks.append(batch.timestamps_unix_seconds.copy())
                cursor = batch.next_index
                elapsed = received_at - first_batch_mono
                if pause_details is None and elapsed >= min(5.0, args.duration / 3):
                    before_pause = eeg.next_sample_index
                    pause_start = time.monotonic()
                    time.sleep(0.25)
                    after_pause = eeg.next_sample_index
                    pause_details = {
                        "requested_seconds": 0.25,
                        "actual_seconds": time.monotonic() - pause_start,
                        "samples_before": before_pause,
                        "samples_after": after_pause,
                        "background_samples_added": after_pause - before_pause,
                    }
                if received_at >= next_progress:
                    lengths = (7, 25, 63, 125)
                    chosen_length = lengths[len(report["progress"]) % len(lengths)]
                    if eeg.next_sample_index >= chosen_length:
                        chosen = eeg.get_window(n_samples=chosen_length, channels=[0, 7, 15])
                        if chosen.data.shape != (chosen_length, 3):
                            raise AssertionError("variable-length/channel-selected window has wrong shape")
                        if not np.isfinite(chosen.data).all():
                            raise AssertionError("selected window contains non-finite values")
                        window_snapshots.append(chosen)
                        windows_checked += 1
                    if eeg.next_sample_index >= 25:
                        short_window = eeg.get_window(seconds=0.2)
                        if short_window.n_samples != 25 or short_window.data.shape != (25, 16):
                            raise AssertionError("0.2 second USB window must contain 25 x 16 values")
                        window_snapshots.append(short_window)
                        windows_checked += 1
                    progress = {
                        "elapsed_seconds_after_first_batch": round(elapsed, 3),
                        "samples_consumed": cursor,
                        "samples_received": eeg.next_sample_index,
                        "effective_fs": int(eeg.sample_rate_hz),
                        "windows_checked": windows_checked,
                        "independent_cursor_checks": duplicate_cursor_checks,
                        "session": str(eeg.recording_dir),
                    }
                    report["progress"].append(progress)
                    print(json.dumps(progress, ensure_ascii=False), flush=True)
                    save_report(report_path, report)
                    next_progress += 2.0
                if elapsed >= args.duration:
                    break
            report["phase"] = "stopping"
            save_report(report_path, report)
        report["phase"] = "checking_saved_files"
    except BaseException as error:
        failure = error
        report["error"] = f"{type(error).__name__}: {error}"
        report["traceback"] = traceback.format_exc()
        report["phase"] = "failed"
    finally:
        # The context above performs the only stop/release. In particular this
        # script does not re-prepare a board to inspect or clear a firmware fault.
        report["ended_utc"] = utc_now()
        report["status_after_stop"] = eeg.get_status()
        report["recording_dir"] = str(eeg.recording_dir) if eeg.recording_dir else None
        report["live_prefix_samples"] = cursor
        report["independent_cursor_checks"] = duplicate_cursor_checks
        report["variable_window_checks"] = windows_checked
        report["first_batch_wait_seconds_including_prepare"] = first_batch_wait_seconds
        report["application_pause"] = pause_details
        if first_batch_mono is not None and last_batch_mono is not None:
            observed_span = last_batch_mono - first_batch_mono
            report["observed_collection_seconds_after_first_batch"] = observed_span
            report["observed_arrival_rate_excluding_first_batch_hz"] = (
                (cursor - first_batch_size) / observed_span if observed_span > 0 else None
            )
        try:
            if eeg.recording_dir:
                session = Path(eeg.recording_dir)
                with (session / "metadata.json").open(encoding="utf-8") as handle:
                    report["metadata"] = metadata = json.load(handle)
                saved = load_recording(session)
                report["saved_samples"] = saved.n_samples
                report["checks"].update({
                    "not_simulated": not saved.simulated,
                    "sixteen_finite_eeg_columns": saved.data.shape[1] == 16 and bool(np.isfinite(saved.data).all()),
                    "native_all_rows_finite": saved.brainflow_data.shape[0] == 32 and bool(np.isfinite(saved.brainflow_data).all()),
                    "sample_indices_continuous": bool(np.array_equal(saved.sample_indices, np.arange(saved.n_samples))),
                    "received_equals_written_equals_saved": (
                        metadata.get("samples_received") == metadata.get("samples_written") == saved.n_samples
                    ),
                    "session_closed_without_error": metadata.get("state") == "stopped" and metadata.get("error") is None,
                    "independent_cursor_reads_equal": duplicate_cursor_checks > 0,
                    "variable_windows_checked": windows_checked > 0,
                    "background_sampling_during_application_pause": bool(
                        pause_details and pause_details["background_samples_added"] > 0
                    ),
                })
                if native_chunks:
                    live_native = np.concatenate(native_chunks, axis=1)
                    live_eeg = np.concatenate(eeg_chunks, axis=0)
                    live_time = np.concatenate(time_chunks)
                    report["checks"]["live_native_prefix_bitwise_equals_saved"] = bitwise_equal(
                        live_native, saved.brainflow_data[:, :cursor])
                    report["checks"]["live_eeg_prefix_bitwise_equals_saved"] = bitwise_equal(
                        live_eeg, saved.data[:cursor])
                    report["checks"]["live_host_timestamps_bitwise_equal_saved"] = bitwise_equal(
                        live_time, saved.timestamps_unix_seconds[:cursor])
                snapshot_matches = True
                for snapshot in window_snapshots:
                    locations = snapshot.sample_indices
                    expected = saved.data[locations][:, snapshot.channels]
                    snapshot_matches = snapshot_matches and bitwise_equal(snapshot.data, expected)
                report["checks"]["all_window_snapshots_bitwise_equal_saved"] = snapshot_matches and bool(window_snapshots)
                package_steps = np.diff(saved.package_numbers.astype(np.int64)) & 255
                gaps = int(np.count_nonzero(package_steps != 2))
                report["package_diagnostics"] = {
                    "expected_step_modulo_256": 2,
                    "gap_or_duplicate_or_reorder_count": gaps,
                    "observed_steps": sorted(int(value) for value in np.unique(package_steps)),
                    "first_package": int(saved.package_numbers[0]),
                    "last_package": int(saved.package_numbers[-1]),
                }
                report["checks"]["package_step_two_without_gap"] = gaps == 0 and saved.n_samples >= 2
                report["host_timestamp_rate_full"] = rate_estimate(saved.timestamps_unix_seconds)
                # Avoid letting first-batch buffering/jitter dominate a short
                # test. Rate is assessed only after two initial seconds, with
                # at least eight more seconds available for the estimate.
                steady = rate_estimate(saved.timestamps_unix_seconds, initial_skip_samples=min(250, saved.n_samples))
                report["host_timestamp_rate_after_initial_two_seconds"] = steady
                if steady.get("span_seconds") is not None and steady["span_seconds"] >= 8:
                    report["checks"]["steady_host_timestamp_rate_within_five_percent_of_125"] = bool(
                        steady["estimated_hz"] is not None and abs(steady["estimated_hz"] - 125) <= 6.25
                    )
                    report["rate_assessment"] = "assessed after excluding the initial two seconds"
                else:
                    report["rate_assessment"] = "not assessed: recording too short after initial jitter exclusion"
                report["signal_summary_uv"] = [
                    {"channel": channel + 1,
                     "minimum": float(np.min(saved.data[:, channel])),
                     "maximum": float(np.max(saved.data[:, channel])),
                     "standard_deviation": float(np.std(saved.data[:, channel]))}
                    for channel in range(16)
                ]
                report["files"] = {
                    filename: {
                        "bytes": (session / filename).stat().st_size,
                        "sha256": hashlib.sha256((session / filename).read_bytes()).hexdigest(),
                    }
                    for filename in ("metadata.json", "samples.csv", "brainflow.tsv")
                }
        except BaseException as error:
            report["saved_data_check_error"] = f"{type(error).__name__}: {error}"
            if failure is None:
                failure = error
                report["traceback"] = traceback.format_exc()
        report["passed"] = failure is None and bool(report["checks"]) and all(report["checks"].values())
        report["phase"] = "passed" if report["passed"] else "failed"
        save_report(report_path, report)
        print(json.dumps({
            "passed": report["passed"], "report": str(report_path),
            "recording_dir": report["recording_dir"],
            "saved_samples": report.get("saved_samples"),
            "error": report.get("error") or report.get("saved_data_check_error"),
        }, ensure_ascii=False), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
