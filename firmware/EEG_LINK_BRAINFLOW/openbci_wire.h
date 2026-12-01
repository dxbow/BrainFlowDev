#pragma once
#include <stdint.h>
#include <stddef.h>

// This header is shared by the ESP32 firmware and native host protocol tests.
// The standard 33-byte OpenBCI packet has no CRC or V8 source-clock fields.
namespace eeg_brainflow {
static constexpr size_t PACKET_BYTES = 33;
static constexpr size_t PAIR_BYTES = 66;

inline void write_s24_be(uint8_t *out, int32_t value) {
  const uint32_t word = static_cast<uint32_t>(value) & 0x00ffffffU;
  out[0] = static_cast<uint8_t>(word >> 16);
  out[1] = static_cast<uint8_t>(word >> 8);
  out[2] = static_cast<uint8_t>(word);
}

inline void packet(uint8_t *out, uint8_t id, const int32_t *eight) {
  out[0] = 0xa0;
  out[1] = id;
  for (unsigned i = 0; i < 8; ++i) write_s24_be(out + 2 + i * 3, eight[i]);
  // No accelerometer is present. Do not pretend these six bytes are V8 time.
  for (unsigned i = 26; i < 32; ++i) out[i] = 0;
  out[32] = 0xc0;
}

inline void serial_pair(uint8_t out[PAIR_BYTES], uint8_t even_id,
                        const int32_t sixteen[16]) {
  // BrainFlow 5.23.0 CYTON_DAISY_BOARD:
  // even first -> Daisy ch9..16; odd second -> Cyton ch1..8, then commit.
  packet(out, even_id, sixteen + 8);
  packet(out + PACKET_BYTES, static_cast<uint8_t>(even_id + 1), sixteen);
}

inline void wifi_pair(uint8_t out[PAIR_BYTES], uint8_t id,
                      const int32_t sixteen[16]) {
  // BrainFlow 5.23.0 CYTON_DAISY_WIFI_BOARD:
  // SAME id for both packets; Cyton ch1..8 first, Daisy ch9..16 second.
  packet(out, id, sixteen);
  packet(out + PACKET_BYTES, id, sixteen + 8);
}

struct TwoSampleMean {
  bool have_first = false;
  int32_t first[16] = {};
  void reset() { have_first = false; }
  bool push(const int32_t sample[16], int32_t output[16]) {
    if (!have_first) {
      for (unsigned i = 0; i < 16; ++i) first[i] = sample[i];
      have_first = true;
      return false;
    }
    for (unsigned i = 0; i < 16; ++i)
      output[i] = static_cast<int32_t>((static_cast<int64_t>(first[i]) + sample[i]) / 2);
    have_first = false;
    return true;
  }
};

// A stream can start between the two chips' edges. Do not treat that mixed
// snapshot (chip1[k], chip2[k-1]) as the continuity baseline.
struct InitialPairSync {
  bool armed = false;
  uint64_t started_us = 0;
  uint32_t count0 = 0, count1 = 0;
  void reset(uint64_t start) { armed = false; started_us = start; }
  bool try_arm(uint32_t c0, uint64_t t0, uint32_t c1, uint64_t t1,
               uint64_t max_skew_us) {
    if (t0 < started_us || t1 < started_us) return false;
    const uint64_t skew = t0 > t1 ? t0 - t1 : t1 - t0;
    if (skew > max_skew_us) return false;
    count0 = c0; count1 = c1; armed = true;
    return true;
  }
};
}  // namespace eeg_brainflow
