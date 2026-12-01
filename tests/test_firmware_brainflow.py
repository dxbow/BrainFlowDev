"""Host-compiled tests of the exact packet builder used by the ESP32 sketch.

No board is connected. An available native C++ compiler is required for these
tests; firmware compilation and physical ADC/transport validation are separate.
"""
from pathlib import Path
import os
import shutil
import struct
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKETCH = ROOT / "firmware" / "EEG_LINK_BRAINFLOW"


def signed24(data):
    word = int.from_bytes(data, "big")
    return word - (1 << 24) if word & 0x800000 else word


def decode_pair(raw):
    if len(raw) != 66:
        raise AssertionError("expected two 33-byte packets")
    result = []
    for offset in (0, 33):
        packet = raw[offset:offset + 33]
        if packet[0] != 0xA0 or packet[-1] != 0xC0:
            raise AssertionError("invalid standard OpenBCI frame")
        result.append((packet[1], [signed24(packet[2 + 3*i:5 + 3*i])
                                   for i in range(8)], packet[26:32]))
    return result


class FirmwarePacketTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = os.environ.get("CXX") or shutil.which("g++")
        if not compiler:
            raise unittest.SkipTest("native g++ compiler unavailable; cannot run firmware header tests")
        cls.temp = tempfile.TemporaryDirectory(prefix="brainflow_firmware_test_")
        folder = Path(cls.temp.name)
        source = folder / "packet_test.cpp"
        cls.program = folder / ("packet_test.exe" if os.name == "nt" else "packet_test")
        source.write_text(r"""
#include "openbci_wire.h"
#include <cstdio>
#include <cstdlib>
#include <cstring>
int main(int argc, char **argv) {
  if (argc==2 && std::strcmp(argv[1],"arm")==0) {
    eeg_brainflow::InitialPairSync sync;
    sync.reset(35000);
    const bool mixed=sync.try_arm(10,40000,9,36010,1000);
    const bool paired=sync.try_arm(10,40000,10,40010,1000);
    std::printf("%d %d %u %u",mixed,paired,sync.count0,sync.count1);
    sync.reset(41000);
    const bool pre_start=sync.try_arm(10,40000,10,40010,1000);
    std::printf(" %d",pre_start);
    return 0;
  }
  if (argc < 19) return 2;
  int32_t counts[16], second[16], averaged[16];
  uint8_t raw[66];
  for (unsigned i=0;i<16;++i) counts[i]=static_cast<int32_t>(std::strtol(argv[i+3],nullptr,10));
  if (std::strcmp(argv[1],"mean")==0 || std::strcmp(argv[1],"ble_mean")==0) {
    if (argc!=35) return 3;
    for (unsigned i=0;i<16;++i) second[i]=static_cast<int32_t>(std::strtol(argv[i+19],nullptr,10));
    eeg_brainflow::TwoSampleMean mean;
    if (mean.push(counts,averaged)) return 4;
    if (!mean.push(second,averaged)) return 5;
    const auto id = static_cast<uint8_t>(std::atoi(argv[2]));
    if (std::strcmp(argv[1],"ble_mean")==0)
      eeg_brainflow::wifi_pair(raw,id,averaged);
    else
      eeg_brainflow::serial_pair(raw,id,averaged);
  } else if (std::strcmp(argv[1],"serial")==0) {
    eeg_brainflow::serial_pair(raw,static_cast<uint8_t>(std::atoi(argv[2])),counts);
  } else if (std::strcmp(argv[1],"wifi")==0) {
    eeg_brainflow::wifi_pair(raw,static_cast<uint8_t>(std::atoi(argv[2])),counts);
  } else return 6;
  for (unsigned i=0;i<66;++i) std::printf("%02x",raw[i]);
  return 0;
}
""", encoding="utf-8")
        completed = subprocess.run([compiler, "-std=c++11", "-Wall", "-Wextra",
                                    "-pedantic", "-I", str(SKETCH), str(source),
                                    "-o", str(cls.program)], capture_output=True, text=True)
        if completed.returncode:
            raise RuntimeError(f"firmware packet header compile failed:\n{completed.stdout}\n{completed.stderr}")

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "temp"):
            cls.temp.cleanup()

    def emit(self, mode, sample_id, first, second=None):
        command = [str(self.program), mode, str(sample_id), *map(str, first)]
        if second is not None:
            command.extend(map(str, second))
        completed = subprocess.run(command, capture_output=True, text=True, check=True)
        return bytes.fromhex(completed.stdout)

    def test_serial_even_daisy_then_odd_cyton_from_same_group(self):
        counts = [100 + i for i in range(16)]
        first, second = decode_pair(self.emit("serial", 0, counts))
        self.assertEqual(first[:2], (0, counts[8:]))
        self.assertEqual(second[:2], (1, counts[:8]))
        # Reconstruct exactly as BrainFlow 5.23.0 CytonDaisy read_thread().
        reconstructed = second[1] + first[1]
        self.assertEqual(reconstructed, counts)

    def test_wifi_repeated_id_cyton_then_daisy_from_same_group(self):
        counts = [-100 - i for i in range(16)]
        first, second = decode_pair(self.emit("wifi", 37, counts))
        self.assertEqual(first[:2], (37, counts[:8]))
        self.assertEqual(second[:2], (37, counts[8:]))
        self.assertEqual(first[1] + second[1], counts)

    def test_signed_24_bit_extrema_are_big_endian_without_clipping(self):
        counts = [-(1 << 23), -1, 0, 1, (1 << 23) - 1, -500, 500, 70000] * 2
        wire = self.emit("wifi", 255, counts)
        self.assertEqual(wire[2:5], b"\x80\x00\x00")
        self.assertEqual(wire[5:8], b"\xff\xff\xff")
        self.assertEqual(wire[14:17], b"\x7f\xff\xff")
        first, second = decode_pair(wire)
        self.assertEqual(first[1] + second[1], counts)

    def test_standard_aux_bytes_are_zero_no_fabricated_device_clock(self):
        for mode, sample_id in (("serial", 254), ("wifi", 255)):
            first, second = decode_pair(self.emit(mode, sample_id, list(range(16))))
            self.assertEqual(first[2], b"\0" * 6)
            self.assertEqual(second[2], b"\0" * 6)

    def test_usb_wrap_keeps_even_then_odd_pair(self):
        counts = list(range(16))
        self.assertEqual([p[0] for p in decode_pair(self.emit("serial", 254, counts))], [254, 255])
        self.assertEqual([p[0] for p in decode_pair(self.emit("serial", 0, counts))], [0, 1])

    def test_two_complete_16_channel_samples_are_averaged_together(self):
        first = [100 + i for i in range(16)]
        second = [300 + i for i in range(16)]
        first_packet, second_packet = decode_pair(self.emit("mean", 0, first, second))
        reconstructed = second_packet[1] + first_packet[1]
        self.assertEqual(reconstructed, [200 + i for i in range(16)])

    def test_ble_averages_channels_and_keeps_wifi_style_packet_pair(self):
        first = [100 + i for i in range(16)]
        second = [-300 + i for i in range(16)]
        a, b = decode_pair(self.emit("ble_mean", 255, first, second))
        self.assertEqual((a[0], b[0]), (255, 255))
        self.assertEqual(a[1] + b[1], [-100 + i for i in range(16)])

    def test_starting_between_chip_edges_waits_for_a_matching_pair(self):
        result = subprocess.run([str(self.program), "arm"], capture_output=True,
                                text=True, check=True)
        self.assertEqual(result.stdout, "0 1 10 10 0")

    def test_mean_does_not_overflow_signed_24_bit_extrema(self):
        first = [-(1 << 23), (1 << 23) - 1, -1, 0] * 4
        second = [-(1 << 23), (1 << 23) - 1, 0, -1] * 4
        a, b = decode_pair(self.emit("mean", 0, first, second))
        self.assertEqual(b[1] + a[1], [-(1 << 23), (1 << 23) - 1, 0, 0] * 4)

    def test_firmware_acquisition_uses_full_groups_and_latches_faults(self):
        source = (SKETCH / "EEG_LINK_BRAINFLOW.ino").read_text(encoding="utf-8")
        self.assertNotIn("volatile bool dataReady", source)
        self.assertIn("mean.push(sample, averaged)", source)
        self.assertIn("averageGroups = link == USB_LINK || link == BLE_LINK", source)
        self.assertIn("serial_pair(batch.bytes, serialId, averaged)", source)
        self.assertIn("wifi_pair(batch.bytes, wifiId, averageGroups ? averaged : sample)", source)
        self.assertIn('latchFault("output_queue_full")', source)
        self.assertIn('latchFault("missed_ADC_edge")', source)
        self.assertIn('latchFault("ADC_pair_sync_timeout")', source)
        self.assertIn("initialSync.try_arm", source)
        self.assertIn('http.on("/board", HTTP_GET', source)
        self.assertIn("rate == 1000 ? 0x94 : 0x96", source)
        self.assertIn('Serial.begin(115200)', source)
        self.assertIn("MSG_DONTWAIT", source)
        self.assertNotIn("tcp.write(", source)


if __name__ == "__main__":
    unittest.main()
