"""List serial ports, or select one board and launch the live example.

Enumeration never opens a COM port. Only --run starts the selected acquisition.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys

from serial.tools import list_ports


def choose(ports, wanted=None):
    if wanted:
        matches = [p for p in ports if p.device.upper() == wanted.upper()]
        if len(matches) != 1:
            raise ValueError(f"未找到指定端口 {wanted}；请检查设备管理器。")
        return matches[0].device
    candidates = [p for p in ports if (p.vid, p.pid) == (0x303A, 0x1001)]
    if len(candidates) == 1:
        print("识别到一台 ESP32-S3，使用端口：" + candidates[0].device, flush=True)
        return candidates[0].device
    if not ports:
        raise ValueError("没有可见串口。请检查 USB 连接和设备管理器。")
    if len(candidates) > 1:
        print("检测到多台 ESP32-S3，请明确选择脑电板对应端口。")
    else:
        print("没有唯一匹配的 ESP32-S3。请依据设备管理器选择，避免连接其他设备。")
    answer = input("输入脑电板端口（例如 COM3；直接回车取消）：").strip()
    if not answer:
        raise ValueError("已取消，未打开任何设备。")
    return choose(ports, answer)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="select port and launch real USB acquisition")
    parser.add_argument("--port", help="explicit port; never assume another computer uses COM3")
    args = parser.parse_args()
    ports = list(list_ports.comports())
    print("当前可见串口（此步骤只枚举，不打开设备）：")
    for port in ports:
        identity = "" if port.vid is None else f" VID={port.vid:04X} PID={port.pid:04X}"
        print(f"  {port.device}: {port.description}{identity}")
    if not ports:
        print("  无")
    if not args.run:
        return 0
    print("采集前请关闭其他已连接该端口的软件。Ctrl+C 正常停止并保存。")
    selected = choose(ports, args.port)
    root = Path(__file__).resolve().parents[1]
    command = [
        sys.executable, "-B", "-X", "utf8", str(root / "examples" / "read_live.py"),
        "--connection", "serial", "--serial-port", selected,
        "--record-dir", str(root / "recordings"),
    ]
    child = subprocess.Popen(command, cwd=root)
    try:
        return child.wait()
    except KeyboardInterrupt:
        # Parent and child share the console. The child receives Ctrl+C too and
        # its context manager must finish recording; do not forcibly terminate.
        print("\n等待采集程序完成保存……", flush=True)
        while True:
            try:
                return child.wait()
            except KeyboardInterrupt:
                continue


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, EOFError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
