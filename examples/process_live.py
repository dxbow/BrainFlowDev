"""Application integration example. Replace process(batch) with your own code."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from eeg_brainflow import BrainFlowEEG


def process(batch):
    """Replace this function with preprocessing, feature extraction or a model.

    Returned arrays are read-only snapshots. Copy data for in-place operations.
    The statistics below only demonstrate data access; they do not identify
    emotions, validate electrode contact, or establish EEG signal quality.
    """
    data_uv = batch.data.copy()
    sample_rate_hz = batch.sample_rate_hz
    timestamps = batch.timestamps_unix_seconds
    return {
        "sample_count": len(data_uv),
        "channel_count": data_uv.shape[1],
        "sample_rate_hz": sample_rate_hz,
        "last_host_unix_seconds": float(timestamps[-1]),
        "max_abs_uv_per_channel": np.max(np.abs(data_uv), axis=0).round(3).tolist(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", choices=("serial", "wifi", "ble", "synthetic"), required=True)
    parser.add_argument("--serial-port", default="")
    parser.add_argument("--ble-address", default="")
    parser.add_argument("--ip-address", default="")
    parser.add_argument("--ip-port", type=int, default=6677)
    parser.add_argument("--record-dir", default="recordings")
    parser.add_argument("--batches", type=int, default=None)
    parser.add_argument("--channels", type=int, nargs="+", default=None)
    parser.add_argument("--window-seconds", type=float)
    parser.add_argument("--step-seconds", type=float)
    args = parser.parse_args()
    if args.batches is not None and args.batches < 1:
        parser.error("--batches must be positive")
    if (args.window_seconds is None) != (args.step_seconds is None):
        parser.error("window length and step must both be supplied by the application")
    eeg = BrainFlowEEG(connection=args.connection, serial_port=args.serial_port, ble_address=args.ble_address,
                      ip_address=args.ip_address, ip_port=args.ip_port,
                      record_dir=args.record_dir)
    try:
        with eeg:
            eeg.wait_until_ready(timeout=40)
            print("记录目录：" + str(eeg.recording_dir), flush=True)
            print("输入：官方合成板" if eeg.simulated else "输入：真实设备", flush=True)
            if args.window_seconds is None:
                def batches():
                    cursor = 0
                    while True:
                        batch = eeg.read_since(cursor, channels=args.channels)
                        cursor = batch.next_index
                        yield batch
                iterator = batches()
            else:
                iterator = eeg.iter_windows(seconds=args.window_seconds,
                                            step_seconds=args.step_seconds,
                                            channels=args.channels)
            for number, batch in enumerate(iterator, 1):
                result = process(batch)
                print(json.dumps(result, ensure_ascii=False), flush=True)
                if args.batches is not None and number >= args.batches:
                    break
    except KeyboardInterrupt:
        status = eeg.get_status()
        if status["state"] != "stopped" or status["error"] is not None:
            print("停止采集后未确认正常保存：" +
                  str(status["error"] or status["state"]), file=sys.stderr, flush=True)
            return 1
        print("已停止采集并完成保存。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
