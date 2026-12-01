# BrainFlow / OpenBCI 兼容性核对

核对日期：2026-10-25。锁定 BrainFlow 5.23.0，官方提交
7994b54b4ee23898456d96446dc7e51ebfa18840。源码下载地址及 SHA-256 见
source_manifest.json；没有以非官方项目的实现推断兼容行为。

## 原生元数据

已用本项目隔离环境中的真实 BrainFlow DLL 查询：

| 项目 | CYTON_DAISY_BOARD，ID=2 | CYTON_DAISY_WIFI_BOARD，ID=6 |
| --- | --- | --- |
| 静态采样率 | 125 Hz | 1000 Hz |
| 原生数据矩阵 | 32 行 × N 点 | 32 行 × N 点 |
| EEG 行 | 1～16，16 路 | 1～16，16 路 |
| 包序号行 | 0 | 0 |
| 时间戳行 | 30 | 30 |
| marker 行 | 31 | 31 |
| EEG 单位 | 已换算的 μV | 已换算的 μV |

SDK 可转置 EEG 行为 N×16 给应用。不能再次乘以 ADC 换算系数，否则会缩小
数值。原生 BoardShim 矩阵没有独立的 24 位 ADC 原始计数行。

官方元数据源码：
https://github.com/brainflow-dev/brainflow/blob/5.23.0/src/board_controller/brainflow_boards.cpp

## USB 与 Wi-Fi 的打包次序不同

两种后端都使用 33 字节的 OpenBCI 包：

    A0 | 8位包号 | 8路有符号24位大端ADC | 6字节辅助数据 | C0

USB：

- 默认 115200 baud。
- 偶数 ID 的首包放入芯片2的通道，原生矩阵 EEG 行9～16。
- 随后的奇数 ID 包放入芯片1的通道，原生矩阵 EEG 行1～8，之后提交完整点。
- 输出矩阵第0行保留偶数 ID，因此每个完整16路点的包号应递增2，模256回绕。
- 250个33字节包/秒对应125个完整16通道点/秒。
- 固件必须用同一组/同一窗口的16路值组成这两包，不能在后续 DRDY 到来时
  随意取另一颗芯片的数据而造成通道跨时刻组合。

Wi-Fi：

- 芯片1首包和芯片2第二包使用相同 ID，例如0,0,1,1,2,2。
- 首包放 EEG 行1～8，第二包放 EEG 行9～16，之后提交完整点。
- 每个完整16路点的包号递增1，模256回绕。
- 不能直接复用USB逐包递增ID的方案，否则原生Wi-Fi驱动不能正确提交16路数据。

官方读取器：
https://github.com/brainflow-dev/brainflow/blob/5.23.0/src/board_controller/openbci/cyton_daisy.cpp

https://github.com/brainflow-dev/brainflow/blob/5.23.0/src/board_controller/openbci/cyton_daisy_wifi.cpp

## 握手与采样率

USB准备过程为：打开串口、发送v、接收连续三个美元符号、发送d恢复默认配置；
开始发送b，停止发送s。该后端默认按125 Hz提供完整16通道数据。

Wi-Fi原生驱动固定访问HTTP端口80。准备过程依次为：

1. GET /board。
2. POST /tcp，JSON含电脑IP、TCP端口、output=raw、delimiter=true、latency=10000。
3. 采集板作为TCP客户端回连电脑的监听端口。
4. POST /command，command=~4，选择1000 Hz。
5. POST /command，command=d，恢复默认通道配置。
6. 应用需要250 Hz时，再明确config_board("~6")。
7. GET /stream/start 开始，GET /stream/stop 停止。

BrainFlow 5.23.0 的 IpProtocolTypes.TCP 值为2，UDP为1；显式设置时应使用
枚举值，不能把1误认为TCP。真实native驱动会拒绝UDP设置。

真实DLL已验证：Wi-Fi config_board("~6")后，实例
board.get_board_sampling_rate()返回250；静态BoardShim.get_sampling_rate(6)
仍返回1000。记录文件必须保存本次有效采样率。

特别注意：5.23.0的采样率跟踪器对USB Daisy的~6命令也直接记录250，没有
折算串口的两包合并。USB模式不应发送~6后就把完整16路数据误标为250 Hz；
本接口应保持USB默认125 Hz，只对Wi-Fi显式配置~6。

官方初始化与采样率跟踪：
https://github.com/brainflow-dev/brainflow/blob/5.23.0/src/board_controller/openbci/openbci_wifi_shield_board.cpp

https://github.com/brainflow-dev/brainflow/blob/5.23.0/src/board_controller/openbci/openbci_serial_board.cpp

https://github.com/brainflow-dev/brainflow/blob/5.23.0/src/board_controller/openbci/inc/openbci_sampling_tracker.h

## 时间、记录及完整性边界

上述两个native读取器都在提交完整16通道点时调用主机get_timestamp()写入
第30行。这是Unix秒，并不是采集板的DRDY微秒时刻。原生结果不能继续假称
具有V8包中的设备微秒、CRC32、启动epoch、芯片时差或故障计数。

序号连续性可以检查USB步长2、Wi-Fi步长1。标准C0包本身没有V8的CRC32，
所以不能宣称对任意电压载荷位错误都有检测能力。

BrainFlow本身支持：

    board.start_stream(buffer_size, "file://绝对路径:w")

它持续保存已解码的BrainFlow矩阵。文件可用DataFilter.read_file()读回；这不是
串口/TCP原始字节，也不是ADC原始计数。DataFilter.write_file()可写内存矩阵，
但不等于后台持续记录；持续记录优先使用native file streamer。

## 已执行的真实native驱动验证

tests/test_native_brainflow.py用仅监听127.0.0.1:80的假Wi-Fi Shield设备，
与真正BoardShim及其DLL通信；没有替换、mock或重写BoardShim。

三项测试已通过：元数据；完整prepare/config/start/read/stop/release、
两包配对、16通道数值与单位、序号、主机时间戳及native文件streamer回读；
实际BrainFlowEEG接口使用默认BoardShim完成回环取数、窗口读取、全部32行
落盘及load_recording逐位一致性验证。没有使用接口的测试factory替换BoardShim。

这是协议软件验证，不是物理USB、Wi-Fi射频或真实电极数据验证。若本机80端口
被其他服务占用，测试会跳过，不会停止该服务或绑定外部网络接口。

## 2026-10-28 BLE 转接补充

BLE 使用与 Wi-Fi 相同的成对包格式，将原始字节经本机适配层送入上述官方驱动；并未改变官方支持板型或编写替代 EEG 解码器。新增测试见 tests/test_ble_bridge.py，实板无线验证仍待完成。
