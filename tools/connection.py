"""Interactive wireless setup and acquisition. No hardware opens on import."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import ipaddress
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ble_bridge import SERVICE_UUID


async def scan_ble(seconds=8):
    from bleak import BleakScanner
    print("正在扫描 BLE 采集板，请打开电脑蓝牙并给板子供电……", flush=True)
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    devices = []
    for device, advert in found.values():
        if SERVICE_UUID in [u.lower() for u in advert.service_uuids]:
            devices.append((device.address, advert.local_name or device.name or "EEG"))
    devices.sort()
    for number, (address, name) in enumerate(devices, 1):
        print(f"{number}. {name}  {address}")
    if not devices:
        print("没有找到本版 BLE 服务。确认已烧录本包新固件、蓝牙已打开，且没有其他程序连接板子。")
    return devices


def choose_port(port):
    if port:
        return port
    from serial.tools.list_ports import comports
    ports = list(comports())
    for item in ports:
        print(f"{item.device}: {item.description}")
    port = input("输入采集板端口，例如 COM3：").strip()
    if not port:
        raise ValueError("必须选择端口")
    return port


def read_status(serial):
    serial.reset_input_buffer()
    serial.write(b"!STATUS\n")
    serial.flush()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        line = serial.readline()
        if line.startswith(b"{"):
            return json.loads(line)
    raise RuntimeError("未收到状态。先停止所有采集程序，确认板子运行本版固件。")


def configure_wifi(port, status_only=False, reset=False):
    import serial
    port = choose_port(port)
    with serial.Serial(port, 115200, timeout=0.3, write_timeout=2) as handle:
        time.sleep(0.3)
        before = read_status(handle)
        print(json.dumps(before, ensure_ascii=False, indent=2))
        if status_only:
            return
        if before.get("active_link") != "idle":
            raise RuntimeError("先停止当前采集")
        if reset:
            handle.write(b"v")
            handle.flush()
            time.sleep(0.5)
            print("已请求恢复默认配置并清除锁存故障。")
            print(json.dumps(read_status(handle), ensure_ascii=False, indent=2))
            return
        ssid = input("2.4 GHz Wi-Fi 名称：").strip()
        password = getpass.getpass("Wi-Fi 密码（不显示，开放网络可留空）：")
        if not 1 <= len(ssid.encode()) <= 32 or any(x in ssid for x in "\t\r\n"):
            raise ValueError("SSID 必须为 1..32 个 UTF-8 字节，不能含制表符或换行")
        if (len(password.encode()) not in (0, *range(8, 64))
                or any(x in password for x in "\t\r\n")):
            raise ValueError("密码须为空或 8..63 个 UTF-8 字节，不能含制表符或换行")
        handle.write(f"!WIFI {ssid}\t{password}\n".encode())
        handle.flush()
        # Password remains on the board's NVS, never in a PC config file/log.
        print("已发送配网设置，等待板子获得 IP……", flush=True)
        for _ in range(15):
            time.sleep(1)
            status = read_status(handle)
            if status.get("ip") not in (None, "0.0.0.0"):
                print("采集板 IP：" + status["ip"])
                return
        raise RuntimeError("板子尚未获得 IP。检查 2.4 GHz 网络与密码后重试。")


def run_live(connection, target, chunks=None):
    command = [sys.executable, "-B", "-X", "utf8", str(ROOT / "examples/read_live.py"),
               "--connection", connection, "--record-dir", str(ROOT / "recordings")]
    command += ["--ip-address" if connection == "wifi" else "--ble-address", target]
    if chunks is not None:
        command += ["--chunks", str(chunks)]
    child = subprocess.Popen(command, cwd=ROOT)
    while True:
        try:
            return child.wait()
        except KeyboardInterrupt:
            # Windows console broadcasts Ctrl+C to the child as well. Let its
            # context manager stop acquisition and finish recording normally.
            print("正在等待采集程序停止并保存……", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("wifi", "ble", "scan-ble", "configure-wifi", "status", "reset"))
    parser.add_argument("--ip-address", default="")
    parser.add_argument("--ble-address", default="")
    parser.add_argument("--port", default="")
    parser.add_argument("--chunks", type=int)
    args = parser.parse_args()
    if args.action in ("configure-wifi", "status", "reset"):
        configure_wifi(args.port, status_only=args.action == "status", reset=args.action == "reset")
    elif args.action == "scan-ble":
        asyncio.run(scan_ble())
    elif args.action == "wifi":
        address = args.ip_address or input("采集板 IP（电脑与板子须在同一局域网）：").strip()
        ipaddress.IPv4Address(address)
        return run_live("wifi", address, args.chunks)
    else:
        address = args.ble_address
        if not address:
            devices = asyncio.run(scan_ble())
            if not devices:
                return 1
            number = int(input("选择设备编号："))
            if not 1 <= number <= len(devices):
                raise ValueError("设备编号无效")
            address = devices[number - 1][0]
        return run_live("ble", address, args.chunks)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("操作已取消。")
        raise SystemExit(130)
    except Exception as error:
        print(f"连接失败：{error}", file=sys.stderr)
        raise SystemExit(1)
