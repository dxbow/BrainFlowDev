# 验证记录：BrainFlow 三连接版 1.1.0

日期：2026-10-28。

## 已完成

- ESP32-S3 新固件编译成功：程序1166937字节，RAM49076字节；app bin1167088字节；8 MB分区，编译产物哈希见 build_manifest.json。
- Windows x64、Python3.12.14，从随包wheels使用 --no-index 安装 BrainFlow5.23.0、NumPy2.5.4、Bleak3.0.2、pySerial3.5、esptool4.12.0及其依赖。
- 65项软件测试通过、无跳过：原39项SDK测试、9项共享固件协议C++测试、3项真实BrainFlow原生Wi-Fi解码测试、14项新增BLE测试。
- BLE端到端测试仅模拟无线设备：真实BLE转接代码 → 本机HTTP/TCP → 官方BrainFlow DLL → 统一API → 保存 → 回读。验证16通道值和顺序、单位、包号回绕、独立读取游标、选通道窗口与磁盘数据一致。
- 检查BLE坏帧、丢首点、跳号、重复、乱序、接收队列满、MTU不足、错误固件、硬件故障、服务端口冲突、拒绝启动及断连；失败可传递给公开接口并完成清理，不把失败会话标成成功。

运行软件测试：

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
```

9项C++测试另需本机g++；未安装时会跳过。原生网络测试需要本机127.0.0.1:80空闲，冲突时会跳过。测试人员须核对最后的skip数，不只看OK。

## 尚未完成

**本版新固件尚未烧录到实板。USB、Wi-Fi、BLE的新固件实板采集均待验收。** 编译和模拟无线设备测试不能证明实际BLE吞吐、射频距离、Windows适配器兼容性、Wi-Fi网络质量或加入BLE后的板端调度表现。

历史2026-10-25的3752点USB实测属于旧固件，单独保存于 validation/历史_20261025_*。不作为本版新固件实板验收。

尚未进行长时采集、三种连接依次切换的实板验收、真人脑电质量评估。接手后按FIRMWARE_BRAINFLOW.md使用tools/check_capture.py分别验收并保留报告。

实采数据、原Flash/NVS备份、个人网络配置、原电脑虚拟环境不随包分发。测试使用的模拟数据与真实板输入分开标注。
