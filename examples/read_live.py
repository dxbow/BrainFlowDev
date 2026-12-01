"""通过 BrainFlow 版数据接口增量取数；窗口长度与步长由应用显式指定。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from eeg_brainflow import BrainFlowEEG

BEIJING_TIMEZONE = timezone(timedelta(hours=8))


def format_sample(values, channels, timestamp_seconds) -> str:
    """One received sample: requested EEG channels and its host time."""
    fields = [f"ch{channel + 1}={float(value):.8f}"
              for channel, value in zip(channels, values)]
    computer_time = datetime.fromtimestamp(
        float(timestamp_seconds), tz=BEIJING_TIMEZONE,
    ).strftime("%Y-%m-%d %H:%M:%S.%f")
    fields.append(f"电脑时间={computer_time}")
    return ", ".join(fields)


def process_data(batch, output="text") -> None:
    """在这里接入应用。batch.data 是采样点 × 所选通道，单位 uV。

    默认逐点显示通道值和该点的 BrainFlow 主机时间（北京时间）。
    JSON 摘要模式仍可用于调试，但只预览每批的第一个采样点。
    """
    if output == "text":
        lines = [format_sample(row, batch.channels, timestamp)
                 for row, timestamp in zip(batch.data, batch.timestamps_unix_seconds)]
        if lines:
            print("\n".join(lines), flush=True)
        return
    print(json.dumps({
        "shape": list(batch.data.shape),
        "brainflow_shape": list(batch.brainflow_data.shape),
        "channels_zero_based": list(batch.channels),
        "sample_rate_hz": batch.sample_rate_hz,
        "unit": batch.unit,
        "simulated": batch.simulated,
        "first_sample_index": int(batch.sample_indices[0]),
        "next_index": batch.next_index,
        "first_package_number": int(batch.package_numbers[0]),
        "last_package_number": int(batch.package_numbers[-1]),
        "last_brainflow_timestamp": float(batch.timestamps_unix_seconds[-1]),
        "first_row_uv": batch.data[0].tolist(),
    }, ensure_ascii=False), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", choices=("serial", "wifi", "ble", "synthetic"), default="serial")
    parser.add_argument("--serial-port", default="", help="USB 串口，例如 COM5")
    parser.add_argument("--ble-address", default="")
    parser.add_argument("--ip-address", default="", help="Wi-Fi 模式下采集板的 IP")
    parser.add_argument("--ip-port", type=int, default=6677, help="BrainFlow 本机 TCP 接收端口")
    parser.add_argument("--record-dir", default="recordings")
    parser.add_argument("--output", choices=("text", "json"), default="text",
                        help="默认逐点显示 ch1～ch16 和电脑时间；json 为原来的每批摘要")
    parser.add_argument("--channels", type=int, nargs="+", default=None,
                        help="从 0 开始的通道索引；不指定时返回全部通道")
    parser.add_argument("--chunks", type=int, default=None,
                        help="输出多少批数据后退出；不指定时持续读取")
    parser.add_argument("--window-seconds", type=float, default=None,
                        help="显式指定窗口长度；须与 --step-seconds 一起使用")
    parser.add_argument("--step-seconds", type=float, default=None,
                        help="显式指定窗口步长；须与 --window-seconds 一起使用")
    args = parser.parse_args()
    if args.chunks is not None and args.chunks < 1:
        parser.error("--chunks 必须为正整数")
    if (args.window_seconds is None) != (args.step_seconds is None):
        parser.error("窗口模式须同时指定 --window-seconds 和 --step-seconds")
    if args.connection == "serial" and not args.serial_port:
        parser.error("串口模式须指定 --serial-port COM号")
    if args.connection == "wifi" and not args.ip_address:
        parser.error("Wi-Fi 模式须指定 --ip-address 采集板IP")

    eeg = BrainFlowEEG(
        connection=args.connection,
        serial_port=args.serial_port,
        ble_address=args.ble_address,
        ip_address=args.ip_address,
        ip_port=args.ip_port,
        record_dir=args.record_dir,
    )
    try:
        with eeg:
            eeg.wait_until_ready(timeout=40)
            print(f"记录目录：{eeg.recording_dir}", flush=True)
            print("输入：BrainFlow 官方合成板" if args.connection == "synthetic"
                  else "输入：真实采集连接", flush=True)
            if args.output == "text":
                print("输出：每个采样点一行，通道单位 uV；电脑时间为北京时间（UTC+8）。",
                      flush=True)
            if args.window_seconds is not None:
                for number, batch in enumerate(eeg.iter_windows(
                    seconds=args.window_seconds,
                    step_seconds=args.step_seconds,
                    channels=args.channels,
                    timeout=max(20.0, args.window_seconds + 5.0),
                ), start=1):
                    process_data(batch, output=args.output)
                    if args.chunks is not None and number >= args.chunks:
                        break
            else:
                cursor = 0
                number = 0
                while True:
                    batch = eeg.read_since(cursor, timeout=10, channels=args.channels)
                    process_data(batch, output=args.output)
                    cursor = batch.next_index
                    number += 1
                    if args.chunks is not None and number >= args.chunks:
                        break
    except KeyboardInterrupt:
        status = eeg.get_status()
        if status["state"] != "stopped" or status["error"] is not None:
            print("停止采集后未确认正常保存：" +
                  str(status["error"] or status["state"]), file=sys.stderr, flush=True)
            return 1
        print("已停止采集并关闭本次记录。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
