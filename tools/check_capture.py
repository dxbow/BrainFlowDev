"""Explicit real-device acceptance run for any of the three transports."""
import argparse
import json
from pathlib import Path
import sys
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from eeg_brainflow import BrainFlowEEG, load_recording


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, choices=("serial", "wifi", "ble"))
    parser.add_argument("--serial-port", default="")
    parser.add_argument("--ip-address", default="")
    parser.add_argument("--ble-address", default="")
    parser.add_argument("--seconds", type=float, required=True)
    parser.add_argument("--record-dir", default=str(ROOT / "recordings"))
    args = parser.parse_args()
    if not np.isfinite(args.seconds) or args.seconds < 1:
        parser.error("seconds must be finite and >=1")
    eeg = BrainFlowEEG(connection=args.connection, serial_port=args.serial_port,
                      ip_address=args.ip_address, ble_address=args.ble_address,
                      record_dir=args.record_dir)
    pieces = []
    with eeg:
        eeg.wait_until_ready(timeout=40)
        print("采集记录：" + str(eeg.recording_dir), flush=True)
        cursor = 0
        deadline = time.monotonic() + args.seconds
        while time.monotonic() < deadline:
            batch = eeg.read_since(cursor)
            pieces.append(batch.brainflow_data)
            cursor = batch.next_index
    status = eeg.get_status()
    saved = load_recording(eeg.recording_dir)
    live = np.concatenate(pieces, axis=1)
    np.testing.assert_array_equal(saved.brainflow_data[:, :live.shape[1]], live)
    if status["samples_received"] != status["samples_written"]:
        raise RuntimeError("received/saved counts do not match")
    intervals = np.diff(saved.timestamps_unix_seconds)
    report = {
        "connection": args.connection, "sample_rate_hz": saved.sample_rate_hz,
        "samples_received": status["samples_received"],
        "samples_saved": status["samples_written"],
        "live_prefix_identical_to_saved": True,
        "host_interval_ms_median": float(np.median(intervals) * 1000) if len(intervals) else None,
        "host_interval_ms_min": float(np.min(intervals) * 1000) if len(intervals) else None,
        "host_interval_ms_max": float(np.max(intervals) * 1000) if len(intervals) else None,
        "status": status,
        "signal_quality_validated": False,
        "note": "Host timestamp spacing includes transport buffering; not ADC hardware timing.",
    }
    (eeg.recording_dir / "acceptance_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
