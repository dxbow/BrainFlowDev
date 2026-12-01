"""Flash only the bundled, hash-verified ESP32-S3 8 MB firmware, on request."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from connection import choose_port


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default="")
    parser.add_argument("--check", action="store_true", help="verify files only, no device access")
    args = parser.parse_args()
    folder = ROOT / "firmware/compiled_8MB"
    manifest = json.loads((folder / "build_manifest.json").read_text(encoding="utf-8"))
    for relative, expected in manifest["sha256"].items():
        path = ROOT / relative
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise RuntimeError("固件或源码校验失败：" + relative)
    print("固件与源码 SHA-256 校验通过。")
    if args.check:
        return 0
    print("仅适用于本项目相同引脚的 ESP32-S3、8 MB Flash、双 ADS1299 采集板。")
    print("本操作将替换板上程序。先停止串口助手及所有采集程序。")
    port = choose_port(args.port)
    if input(f"确认将本包固件烧录到 {port}？输入 FLASH 继续：").strip() != "FLASH":
        print("已取消。")
        return 0
    command = [sys.executable, "-m", "esptool", "--chip", "esp32s3", "--port", port,
               "--baud", "460800", "--before", "default_reset", "--after", "hard_reset",
               "write_flash", "--flash_mode", "dio", "--flash_freq", "80m", "--flash_size", "8MB"]
    for offset, filename in manifest["flash_images"]:
        command.extend([offset, str(folder / filename)])
    subprocess.run(command, cwd=ROOT, check=True)
    print("烧录完成。断电重启后先测试 USB，再配置 Wi-Fi / BLE。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print("烧录失败：" + str(error), file=sys.stderr)
        raise SystemExit(1)
