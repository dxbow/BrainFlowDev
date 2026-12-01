"""Create this package's Python environment from the bundled offline wheels."""
from __future__ import annotations

import argparse
import importlib.metadata
from pathlib import Path
import struct
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
PYTHON = ENV / "Scripts" / "python.exe"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="check an installed environment only")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12) or struct.calcsize("P") != 8:
        raise SystemExit(
            "需要 Windows 64 位 Python 3.12。安装 Python 3.12 x64 后重新运行本文件；"
            "不要复制另一台电脑的 .venv。"
        )
    if args.check:
        if not PYTHON.exists():
            raise SystemExit("尚未安装本包环境，请先运行 01_安装环境.cmd。")
    else:
        wheels = ROOT / "wheels"
        requirements = ROOT / "requirements_handoff.txt"
        if not requirements.is_file() or not wheels.is_dir() or not list(wheels.glob("*.whl")):
            raise SystemExit("离线依赖不完整。请完整解压交接包，保留 wheels 与 requirements 文件。")
        print("安装位置：" + str(ENV), flush=True)
        if not PYTHON.exists():
            venv.EnvBuilder(with_pip=True).create(ENV)
        else:
            subprocess.run([
                str(PYTHON), "-c",
                "import sys,struct; assert sys.version_info[:2]==(3,12) and struct.calcsize('P')==8",
            ], check=True)
        subprocess.run([
            str(PYTHON), "-m", "pip", "install", "--no-index",
            "--find-links", str(wheels), "-r", str(requirements),
        ], cwd=ROOT, check=True)
    check = (
        "import importlib.metadata as m,struct,sys;"
        "from brainflow.board_shim import BoardShim,BoardIds;"
        "import numpy,serial,bleak,esptool;"
        "assert sys.version_info[:2]==(3,12) and struct.calcsize('P')==8;"
        "expected={'brainflow':'5.23.0','numpy':'2.5.4','pyserial':'3.5','bleak':'3.0.2','esptool':'4.12.0'};"
        "assert all(m.version(k)==v for k,v in expected.items()),expected;"
        "print('Python:',sys.version.split()[0]);"
        "print('Packages:',{k:m.version(k) for k in expected});"
        "print('BrainFlow USB native rate:',BoardShim.get_sampling_rate(BoardIds.CYTON_DAISY_BOARD.value));"
        "print('Environment OK; no device was opened.')"
    )
    subprocess.run([str(PYTHON), "-B", "-X", "utf8", "-c", check], cwd=ROOT, check=True)
    print("环境检查通过。可运行 02_检测串口.cmd 或 04_无设备演示.cmd。", flush=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        print(f"安装或检查失败，退出码 {error.returncode}。请保留上方错误信息。", file=sys.stderr)
        raise SystemExit(error.returncode)
