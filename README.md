# BrainFlow USB / Wi-Fi / BLE 1.1.0

先阅读 [00_交接说明.md](00_交接说明.md)，新电脑运行 `01_安装环境.cmd`。

USB 为 16 通道 125 Hz，Wi-Fi 默认为 16 通道 250 Hz。实验固件的 BLE 为 16 通道 125 Hz，由板端对相邻两组 250 Hz 数据逐通道取均值后发送。每次选择一种连接，共用官方 BrainFlow 解码、实时 API 和本地保存。电脑端也能识别原固件的 250 Hz BLE 流。

本版固件编译和软件测试通过，尚未进行新固件三路实板验收，不能将历史 USB 记录当作本版验收。

- `02_开发接口说明.md`：应用开发、数据字段、实时窗口、保存回读。
- `FIRMWARE_BRAINFLOW.md`：固件、协议、升级、连接与验收命令。
- `VALIDATION.md`：测试范围及限制。
- `firmware/compiled_8MB/build_manifest.json`：新固件哈希、编译与烧录偏移。
- `SHA256SUMS.txt`：交接文件完整性校验。

Windows 10/11、Python 3.12 x64；离线 wheels 已附，Python 解释器未附。
