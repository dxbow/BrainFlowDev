# 三连接固件与维护说明

版本 1.1.0，2026-10-28。适配 ESP32-S3、8 MB Flash、两个独立 CS 的 ADS1299。

## 接线与参数

CS1=GPIO1、CS2=GPIO2、SCLK=7、MOSI=9、MISO=8、DRDY1=3、DRDY2=4、START=5。增益 24、参考电压按 4.5 V 换算、正常电极输入。不提供阻抗测量、自检模式、原始 ADC 整数 API 或板端时间戳。

沿用原板接线。不同硬件不能仅凭主控同名就直接烧录。正常终端输出的 uV 换算由官方 BrainFlow 完成。

## 升级

当前编译包的实板验证状态见 `firmware/compiled_8MB/build_manifest.json`。确认硬件一致后运行 `08_烧录三连接固件.cmd`，选择实际 COM 口，确认后烧录。工具使用包内 esptool 4.12.0，校验 SHA-256 后按以下偏移写入，并由 esptool 校验写入数据。

| 偏移 | 文件 |
| --- | --- |
| 0x0 | EEG_LINK_BRAINFLOW.ino.bootloader.bin |
| 0x8000 | EEG_LINK_BRAINFLOW.ino.partitions.bin |
| 0xe000 | boot_app0.bin |
| 0x10000 | EEG_LINK_BRAINFLOW.ino.bin |

不执行整片擦除；配置保存在 NVS。旧板若有既存网络配置，可能被继续使用。完整旧 Flash 备份不在交接包中。

校验而不打开设备：

```powershell
.\.venv\Scripts\python.exe tools/flash_firmware.py --check
```

编译配置：Arduino CLI 1.5.1、ESP32 core 3.3.10-cn；所用 BLE 库为 core 内置库。FQBN：

```text
esp32:esp32:esp32s3:USBMode=hwcdc,CDCOnBoot=cdc,FlashSize=8M,PartitionScheme=default_8MB
```

源码在 `firmware/EEG_LINK_BRAINFLOW/`，只需编辑这里后重新编译；修改源码会使旧编译包哈希不匹配，须同时更新编译产物和 manifest，不能只改源码后仍烧录旧 bin。完整编译工具链未打包，已编译 bin 与维护源码均包含。

## USB / Wi-Fi 协议

标准 OpenBCI 单包 33 字节：`A0 | ID | 8×有符号24位大端ADC | 6字节零AUX | C0`。

USB 115200：每两个完整 250 Hz 的 16 通道组取均值后输出一个 125 Hz 点。偶数 ID 先发芯片2（ch9..ch16），下一个奇数 ID 发芯片1（ch1..ch8）；符合本包 BrainFlow 5.23.0 Cyton Daisy 原生驱动。完整点包号步长2。

Wi-Fi：每点两包使用相同 ID，先 ch1..ch8，再 ch9..ch16，完整点包号步长1。HTTP 80 端口提供 `/board`、`/tcp`、`/command`、`/stream/start`、`/stream/stop` 与 `/status`。由板子反向 TCP 连接电脑接收端口。BrainFlow prepare 发送 `~4` 时真正配置 ADC 1000 Hz，SDK 在启动前显式发送 `~6` 恢复 250 Hz，避免静态板型采样率误标。USB 始终125 Hz。

## BLE GATT 协议

设备名：`EEG_BrainFlow_BLE`。三项 UUID：

| 服务/特征 | UUID | 功能 |
| --- | --- | --- |
| Service | ad0e0001-8b3d-4f54-a687-18e445aa0010 | 广播的采集服务 |
| Control | ad0e0002-8b3d-4f54-a687-18e445aa0010 | Write with response + Read |
| Data | ad0e0003-8b3d-4f54-a687-18e445aa0010 | Notify |

Control 请求为 ASCII `请求号|命令`，请求号1..6位十进制，整个请求少于20字节。写确认表示栈已接收，业务完成须继续读 Control，直至 JSON 返回匹配的 `id` 与 `ok`。示例：`12|~6` → `{"id":"12","ok":true}`。`?` 返回 `status`，包含 `ble_protocol=1`、`ble_effective_rate_hz`、`ble_mtu`、硬件状态及故障信息。命令在主循环执行，蓝牙回调不直接执行 ADC 配置。

支持 `?`、`v`、`d`、`~4`、`~6`、`~~`、`b`、`s`。`b` 仅在 ADC=250 Hz、MTU>=69、空闲、硬件正常且 BLE 已连接时启动；`s` 只停止 BLE 所拥有的流。`v` 在空闲时恢复250 Hz并清除故障；其他连接正在采集时拒绝配置。

实验固件在 ADC 250 Hz 下对相邻两个完整的 16 通道采样组逐通道取均值，输出 125 Hz。每个输出点占 66 字节，由两个标准 OpenBCI 包组成，格式与 Wi-Fi 相同。BLE 按协商的 ATT MTU 每次通知发送 1 至 3 个完整点。MTU 为 247 时每次发送 198 字节，通知频率约 42 次/秒。第一个输出点 ID=0，之后每点 +1，255 后回绕。

电脑验证通知的长度、帧头尾、配对 ID 和连续性，再原样送入官方 BrainFlow 原生解码器。驱动的 `~6` 对应 250 Hz ADC 设置。应用的实时窗口、缓冲区和录制使用板端通告的 `ble_effective_rate_hz`。转接层同时识别通告 250 Hz 的旧固件，支持单点和多点通知。

BLE 转接在本机 `127.0.0.1:80` 提供 BrainFlow 所需控制接口，动态选择本机 TCP 数据端口。端口80被占用就失败；不关闭其他服务，不监听外网。BLE 当前未增加应用层身份认证或加密功能。

## 故障与停止

任意时刻只有一个流。DRDY漏沿、读取时变化、双芯片偏差超限、板端队列积压、短写、BLE栈发送失败或断连会锁存故障并停流。Notify本地成功仅说明进入BLE栈，不是接收端确认；电脑还独立检查连续性、队列容量与数据新鲜度。

BLE 通知失败时，状态 JSON 中的 `ble_notify_status` 和 `ble_notify_code` 保存 BLE 库 `onStatus` 回调的原始数值。运行 `09_读取板子状态.cmd` 后，保留这两个字段和 `last_fault`、`sent_16channel_groups`。这两个值保留在板端内存中，未发生此类故障时为 `null`，执行 `v` 或板子重启后清空。请在启动 USB 采集之前读取故障，USB 初始化会发送 `v`。

`ble_sent_notifications` 是本次会话被 BLE 栈接受的通知数，`sent_16channel_groups` 是对应的完整采样点数。正常停止时，板端可能还有最多两个点在等待凑满一条通知，另有已发送的数据可能仍在途中。

标准8位包号无法证明任意长时间内绝对无丢点，恰好整圈丢失可能不可见。标准OpenBCI不含本项目V8的CRC32、设备时钟、起始epoch；本版不伪造这些字段。停止边界可能存在已发送但仍在途的点，不能宣称从ADC到磁盘绝对无损。

出错先读取状态再复位。停止所有采集程序后运行09，或串口发送 `!STATUS\n`。`v` 会清除锁存故障，先保存故障证据；显式恢复命令：

```powershell
.\.venv\Scripts\python.exe tools/connection.py reset --port 实际COM口
```

## 接手后的实板验收

确认硬件及供电，先USB，后Wi-Fi，最后BLE；每项停止后再开始下一项。以下以显式30秒验收为例，时间可由测试者修改；它不是应用算法的窗口要求。

```powershell
.\.venv\Scripts\python.exe tools/check_capture.py --connection serial --serial-port 实际COM口 --seconds 30
.\.venv\Scripts\python.exe tools/check_capture.py --connection wifi --ip-address 板子IP --seconds 30
.\.venv\Scripts\python.exe tools/check_capture.py --connection ble --ble-address 实际BLE地址 --seconds 30
```

工具比对实时读取前缀与保存回读是否完全一致、收取/保存计数，并在会话目录生成 acceptance_report.json。后续应补充更长时间、实际距离、不同适配器和供电条件下的验收。电脑时间间隔不等于板端采样间隔；生理脑电质量需要接入正确电极后另行验证。

技术依据：[BrainFlow 5.23.0 源码](https://github.com/brainflow-dev/brainflow/tree/5.23.0)、[乐鑫 BLE 库](https://docs.espressif.com/projects/arduino-esp32/en/latest/api/ble.html)、[Bleak API](https://bleak.readthedocs.io/en/stable/api/client.html)。包内 reference/ 保留对应 BrainFlow 原生解码器源文件与许可证。
