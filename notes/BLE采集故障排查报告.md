# BLE 采集故障排查报告

日期 2026-12-01。实测设备为 ESP32-S3 EEG 采集板和 Windows 电脑，BLE 采集配置为 16 通道、250 Hz。

## 故障与定位

波形窗口和命令行采集都曾在收到一小段数据后报 `no fresh BrainFlow samples`。板端锁存 `BLE_notify_failed_or_unsubscribed` 后，再次启动会在准备阶段被拒绝。

加入板端诊断字段后，实板复现时发送并保存了 99 点，随后停流。串口回读得到 `ble_notify_status=4`（`ERROR_GATT`）和 `ble_notify_code=6`（`BLE_HS_ENOMEM`）。这证实该次发送失败发生在 NimBLE 提交通知时，协议栈报告内存不足。具体耗尽的缓冲池尚未定位。 [故障时的板端状态](../recordings/20261201_001548_65f8689e/ble_board_status.json)

## 处置

固件按协商的 ATT MTU 合并 1 至 3 组样本。实测 MTU 为 247，每条 BLE 通知由 1 组（66 字节）改为 3 组（198 字节），通知频率从约 250 次/秒降为约 83 次/秒，采样率仍为 250 Hz。电脑转接层逐组核对包号和帧格式，再将原始 OpenBCI 数据转发给 BrainFlow。合并仅用于 BLE。 [固件与协议说明](../FIRMWARE_BRAINFLOW.md)

## 改动文件

| 文件 | 改动用途 |
| --- | --- |
| [EEG_LINK_BRAINFLOW.ino](../firmware/EEG_LINK_BRAINFLOW/EEG_LINK_BRAINFLOW.ino) | 按 MTU 合并发送 BLE 样本，并在板端状态中提供通知计数和原始错误码。 |
| [ble_transport.h](../firmware/EEG_LINK_BRAINFLOW/ble_transport.h) | 在 BLE 通知失败回调中保存原始 `status` 和 `code`。 |
| [ble_bridge.py](../ble_bridge.py) | 让电脑端接收、校验并转发包含 1 至 3 组样本的 BLE 通知。 |
| [test_ble_bridge.py](../tests/test_ble_bridge.py) | 验证多组通知的包号连续性、异常拒绝和 BrainFlow 录制回读。 |

## 实板结果

| BLE 测试 | 板端通知数 | 板端发送与电脑转接层收到的样本数 | 磁盘回读样本数 |
| --- | ---: | ---: | ---: |
| [30 秒](../recordings/20261201_002322_52dd68e3/acceptance_report.json) | 2,509 | 7,527 | 7,488 |
| [90 秒](../recordings/20261201_002424_934277cc/acceptance_report.json) | 7,514 | 22,542 | 22,515 |

两轮均正常停止，回读样本包号连续，均未复现 `BLE_HS_ENOMEM`。录制分别比转接层收到的样本少 39 点和 27 点，与 BrainFlow 先退出接收线程、再通知板端停止的顺序一致。BLE 波形窗口直接关窗后成功回读 1,032 点，USB 125 Hz 短时回归也通过。本轮连续采集验证最长为 90 秒。 [构建与实测记录](../firmware/compiled_8MB/build_manifest.json)

若 BLE 再次停流，先运行 [09_读取板子状态.cmd](../09_读取板子状态.cmd)，保存 `last_fault`、`ble_notify_status`、`ble_notify_code` 和发送计数，再复位或启动 USB 采集。USB 采集初始化会清除故障锁存。
