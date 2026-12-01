"""回读 BrainFlow 版的本地记录；不连接采集板。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from eeg_brainflow import load_recording


def beijing_text(unix_ns: int) -> str:
    seconds, nanos = divmod(int(unix_ns), 1_000_000_000)
    time_utc = datetime.fromtimestamp(seconds, timezone.utc)
    time_local = time_utc.astimezone(timezone(timedelta(hours=8)))
    return time_local.strftime("%Y-%m-%d %H:%M:%S") + f".{nanos:09d}+08:00"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session_dir", help="包含 metadata.json 的会话目录")
    parser.add_argument("--channels", type=int, nargs="+", default=None,
                        help="从 0 开始的通道索引")
    args = parser.parse_args()
    directory = Path(args.session_dir)
    metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
    batch = load_recording(directory, channels=args.channels)
    print(json.dumps({
        "session_id": batch.session_id,
        "recording_state": metadata.get("state"),
        "recording_error": metadata.get("error"),
        "simulated": batch.simulated,
        "shape": list(batch.data.shape),
        "brainflow_shape": list(batch.brainflow_data.shape),
        "sample_rate_hz": batch.sample_rate_hz,
        "channels_zero_based": list(batch.channels),
        "unit": batch.unit,
    }, ensure_ascii=False, indent=2))
    if batch.n_samples:
        print("BrainFlow 时间的北京时间显示：")
        print(beijing_text(batch.timestamps_unix_ns[0]))
        print(beijing_text(batch.timestamps_unix_ns[-1]))
        print(f"前 3 行脑电数据（{batch.unit}）：")
        print(batch.data[:3])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
