/*
 * EEG Link BrainFlow -- ESP32-S3 + dual independent-CS ADS1299.
 *
 * Native BrainFlow 5.23.0 OpenBCI drivers, not a renamed V8 decoder:
 *   USB: CYTON_DAISY_BOARD, 115200 baud, 16 channels at 125 Hz.
 *   WiFi: CYTON_DAISY_WIFI_BOARD, HTTP control + reverse TCP stream.
 *         prepare_session requests real 1000 Hz (~4); SDK sets ~6 to 250 Hz
 *         before streaming. Both ADC configurations are implemented honestly.
 *
 * BLE: 125 Hz from averaged 250 Hz ADC groups, Wi-Fi-style OpenBCI pairs,
 *      GATT notify MTU >=69.
 * One exclusive USB/Wi-Fi/BLE stream. No self-test or impedance output.
 * No CRC, start epoch or source timestamp is added to the standard packet.
 * Faults latch and stop the stream; a deliberate reset ('v') is required.
 * Existing GPIO/gain/reference wiring is preserved; no electrical-isolation
 * or shared-hardware-clock claim is made.
 */
#include <Arduino.h>
#include <SPI.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiClient.h>
#include <WebServer.h>
#include <lwip/sockets.h>
#include <BLEDevice.h>
#include <BLEServer.h>
#include <BLE2902.h>
#include "esp_timer.h"
#include "openbci_wire.h"

using eeg_brainflow::PAIR_BYTES;
static constexpr int CS1 = 1, CS2 = 2, CLK = 7, MOSI_PIN = 9, MISO_PIN = 8;
static constexpr int DRDY1 = 3, DRDY2 = 4, START_PIN = 5;
static constexpr uint8_t CMD_RESET = 0x06, CMD_START = 0x08, CMD_STOP = 0x0a;
static constexpr uint8_t CMD_RDATAC = 0x10, CMD_SDATAC = 0x11;
static constexpr uint8_t IDLE = 0, USB_LINK = 1, WIFI_LINK = 2, BLE_LINK = 3;
static constexpr size_t BLE_MAX_PAIRS_PER_NOTIFY = 3;
static constexpr uint16_t BLE_ATT_OVERHEAD = 3;
static constexpr uint16_t BLE_ADC_RATE_HZ = 250;
static constexpr uint16_t BLE_OUTPUT_RATE_HZ = BLE_ADC_RATE_HZ / 2;
static constexpr uint64_t QUEUE_MAX_AGE_US = 50000;
static constexpr uint32_t WIFI_RETRY_MS = 5000;
static const char *CONFIG_NAMESPACE = "eeg_brainflow";

struct Edge { uint32_t count; uint64_t us; };
struct Batch { uint8_t bytes[PAIR_BYTES]; uint32_t generation; uint64_t created; };
static portMUX_TYPE stateMux = portMUX_INITIALIZER_UNLOCKED;
static SemaphoreHandle_t spiMutex = nullptr;
static QueueHandle_t batches = nullptr;
static TaskHandle_t acquisitionHandle = nullptr;
static volatile uint32_t edgeCount[2] = {0, 0};
static volatile uint64_t edgeTime[2] = {0, 0};
static uint8_t streamLink = IDLE;
static uint32_t generation = 0, faultCount = 0, sentPairs = 0;
static uint64_t streamStartedUs = 0;
static uint16_t adcRate = 250;
static bool hardwareReady = false, faultLatched = false;
static const char *lastFault = "";
static int bleNotifyStatus = -1;
static uint32_t bleNotifyCode = 0;
static uint32_t bleSentNotifications = 0;
static WebServer http(80);
static WiFiClient tcp;
static Preferences preferences;
static String wifiSsid, wifiPassword;
static bool wifiEnabled = false, httpStarted = false, tcpConfigured = false;
static IPAddress tcpTarget;
static uint16_t tcpPort = 0;
static uint32_t lastWifiAttempt = 0;
static char serialLine[180];
static size_t serialUsed = 0;
static bool serialLineMode = false, waitingRateDigit = false;
static uint32_t commandStartedMs = 0;
static BLEServer *bleServer = nullptr;
static BLECharacteristic *bleControl = nullptr, *bleData = nullptr;
static volatile bool bleConnected = false;
struct BLECommand { char text[20]; };
static QueueHandle_t bleCommands = nullptr;

static void snapshot(Edge output[2]) {
  portENTER_CRITICAL(&stateMux);
  for (unsigned i = 0; i < 2; ++i) {
    output[i].count = edgeCount[i];
    output[i].us = edgeTime[i];
  }
  portEXIT_CRITICAL(&stateMux);
}
static uint8_t activeLink() {
  portENTER_CRITICAL(&stateMux);
  uint8_t value = streamLink;
  portEXIT_CRITICAL(&stateMux);
  return value;
}
static void stopStream(uint8_t owner = IDLE) {
  portENTER_CRITICAL(&stateMux);
  if (owner == IDLE || streamLink == owner) {
    streamLink = IDLE;
    ++generation;
  }
  portEXIT_CRITICAL(&stateMux);
}
// Callers hold stateMux when recording a fault and its diagnostics.
static void latchFaultLocked(const char *reason) {
  ++faultCount;
  faultLatched = true;
  lastFault = reason;
  streamLink = IDLE;
  ++generation;
}
static void latchFault(const char *reason) {
  portENTER_CRITICAL(&stateMux);
  latchFaultLocked(reason);
  portEXIT_CRITICAL(&stateMux);
}
static void IRAM_ATTR drdyISR(unsigned chip) {
  portENTER_CRITICAL_ISR(&stateMux);
  ++edgeCount[chip];
  edgeTime[chip] = static_cast<uint64_t>(esp_timer_get_time());
  portEXIT_CRITICAL_ISR(&stateMux);
  if (acquisitionHandle) {
    BaseType_t wake = pdFALSE;
    vTaskNotifyGiveFromISR(acquisitionHandle, &wake);
    if (wake) portYIELD_FROM_ISR();
  }
}
static void IRAM_ATTR drdy1() { drdyISR(0); }
static void IRAM_ATTR drdy2() { drdyISR(1); }

static void adcCommand(int cs, uint8_t command) {
  digitalWrite(cs, LOW);
  SPI.transfer(command);
  digitalWrite(cs, HIGH);
  delayMicroseconds(4);
}
static void writeReg(int cs, uint8_t reg, uint8_t value) {
  digitalWrite(cs, LOW);
  SPI.transfer(0x40 | reg); SPI.transfer(0); SPI.transfer(value);
  digitalWrite(cs, HIGH);
  delayMicroseconds(4);
}
static uint8_t readReg(int cs, uint8_t reg) {
  digitalWrite(cs, LOW);
  SPI.transfer(0x20 | reg); SPI.transfer(0);
  delayMicroseconds(4);
  uint8_t value = SPI.transfer(0);
  digitalWrite(cs, HIGH);
  delayMicroseconds(4);
  return value;
}
static bool configureADC(uint16_t rate) {
  if (rate != 250 && rate != 1000) return false;
  if (activeLink() != IDLE || !spiMutex) return false;
  if (xSemaphoreTake(spiMutex, pdMS_TO_TICKS(100)) != pdTRUE) return false;
  SPI.beginTransaction(SPISettings(2000000, MSBFIRST, SPI_MODE1));
  bool ok = true;
  uint8_t config1 = rate == 1000 ? 0x94 : 0x96;
  for (int cs : {CS1, CS2}) {
    adcCommand(cs, CMD_RESET); delay(20);
    adcCommand(cs, CMD_SDATAC); adcCommand(cs, CMD_STOP);
    writeReg(cs, 0x01, config1);
    writeReg(cs, 0x02, 0xc0); writeReg(cs, 0x03, 0xec);
    writeReg(cs, 0x04, 0);  // no lead-off current
    for (uint8_t reg = 0x05; reg <= 0x0c; ++reg) writeReg(cs, reg, 0x60);
    writeReg(cs, 0x0f, 0); writeReg(cs, 0x10, 0); writeReg(cs, 0x11, 0);
    writeReg(cs, 0x15, 0x20);
    ok &= (readReg(cs, 0) & 0x1f) == 0x1e;
    ok &= readReg(cs, 1) == config1;
    for (uint8_t reg = 0x05; reg <= 0x0c; ++reg) ok &= readReg(cs, reg) == 0x60;
  }
  if (ok) {
    // Never assert both CS pins together on the shared MISO bus.
    adcCommand(CS1, CMD_START); adcCommand(CS2, CMD_START);
    adcCommand(CS1, CMD_RDATAC); adcCommand(CS2, CMD_RDATAC);
  }
  SPI.endTransaction();
  xSemaphoreGive(spiMutex);
  portENTER_CRITICAL(&stateMux);
  adcRate = rate;
  hardwareReady = ok;
  ++generation;
  portEXIT_CRITICAL(&stateMux);
  return ok;
}
static bool startStream(uint8_t link) {
  if (!batches) return false;
  bool ready, fault; uint8_t active;
  portENTER_CRITICAL(&stateMux);
  ready = hardwareReady; fault = faultLatched; active = streamLink;
  portEXIT_CRITICAL(&stateMux);
  if (!ready || fault || active != IDLE) return false;
  if (link == USB_LINK && adcRate != 250) return false;
  if (link == WIFI_LINK && (!tcpConfigured || !tcp.connected())) return false;
  if (link == BLE_LINK && (!bleConnected || !bleServer || adcRate != BLE_ADC_RATE_HZ ||
                          bleServer->getPeerMTU(bleServer->getConnId()) < PAIR_BYTES + BLE_ATT_OVERHEAD)) return false;
  xQueueReset(batches);
  portENTER_CRITICAL(&stateMux);
  if (streamLink != IDLE || faultLatched || !hardwareReady) {
    portEXIT_CRITICAL(&stateMux);
    return false;
  }
  ++generation;
  sentPairs = 0;
  bleSentNotifications = 0;
  streamStartedUs = static_cast<uint64_t>(esp_timer_get_time());
  streamLink = link;
  portEXIT_CRITICAL(&stateMux);
  return true;
}
static int32_t signed24(const uint8_t *bytes) {
  uint32_t word = (static_cast<uint32_t>(bytes[0]) << 16) |
                  (static_cast<uint32_t>(bytes[1]) << 8) | bytes[2];
  return word & 0x800000 ? static_cast<int32_t>(word) - 0x1000000 : static_cast<int32_t>(word);
}
static void acquisitionTask(void *) {
  Edge seen[2] = {};
  uint32_t localGeneration = 0;
  uint8_t serialId = 0, wifiId = 0;
  eeg_brainflow::TwoSampleMean mean;
  eeg_brainflow::InitialPairSync initialSync;
  for (;;) {
    ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(10));
    uint8_t link;
    uint32_t gen;
    uint16_t rate;
    bool ready;
    uint64_t started;
    portENTER_CRITICAL(&stateMux);
    link = streamLink; gen = generation; rate = adcRate; ready = hardwareReady;
    started = streamStartedUs;
    portEXIT_CRITICAL(&stateMux);
    Edge before[2]; snapshot(before);
    if (!link || !ready || gen != localGeneration) {
      seen[0] = before[0]; seen[1] = before[1]; localGeneration = gen;
      mean.reset(); serialId = 0; wifiId = 0;
      initialSync.reset(started);
      continue;
    }
    uint64_t maxSkew = rate == 1000 ? 250 : 1000;
    if (!initialSync.armed) {
      if (static_cast<uint64_t>(esp_timer_get_time()) - started > 100000) {
        latchFault("ADC_pair_sync_timeout");
      } else if (initialSync.try_arm(before[0].count, before[0].us,
                                     before[1].count, before[1].us, maxSkew)) {
        seen[0] = before[0]; seen[1] = before[1];
      }
      continue;
    }
    if (before[0].count == seen[0].count || before[1].count == seen[1].count) continue;
    uint64_t skew = before[0].us > before[1].us ? before[0].us - before[1].us : before[1].us - before[0].us;
    uint64_t earliest = min(before[0].us, before[1].us);
    uint64_t maxAge = rate == 1000 ? 500 : 2000;
    if (skew > maxSkew) { latchFault("chip_pair_skew"); continue; }
    if (static_cast<uint32_t>(before[0].count - seen[0].count) != 1 ||
        static_cast<uint32_t>(before[1].count - seen[1].count) != 1) {
      latchFault("missed_ADC_edge"); continue;
    }
    seen[0] = before[0]; seen[1] = before[1];
    if (static_cast<uint64_t>(esp_timer_get_time()) - earliest > maxAge) {
      latchFault("stale_ADC_pair"); continue;
    }
    if (xSemaphoreTake(spiMutex, 0) != pdTRUE) { latchFault("ADC_bus_busy"); continue; }
    uint8_t raw[2][27];
    const int selects[2] = {CS1, CS2};
    SPI.beginTransaction(SPISettings(2000000, MSBFIRST, SPI_MODE1));
    for (unsigned chip = 0; chip < 2; ++chip) {
      digitalWrite(selects[chip], LOW);
      for (unsigned i = 0; i < 27; ++i) raw[chip][i] = SPI.transfer(0);
      digitalWrite(selects[chip], HIGH);
    }
    SPI.endTransaction();
    xSemaphoreGive(spiMutex);
    Edge after[2]; snapshot(after);
    if (after[0].count != before[0].count || after[1].count != before[1].count ||
        (raw[0][0] & 0xf0) != 0xc0 || (raw[1][0] & 0xf0) != 0xc0) {
      latchFault("ADC_changed_during_read_or_bad_status"); continue;
    }
    int32_t sample[16], averaged[16];
    for (unsigned chip = 0; chip < 2; ++chip)
      for (unsigned ch = 0; ch < 8; ++ch)
        sample[chip * 8 + ch] = signed24(raw[chip] + 3 + ch * 3);
    // USB and BLE average consecutive complete 16-channel groups.
    const bool averageGroups = link == USB_LINK || link == BLE_LINK;
    if (averageGroups && !mean.push(sample, averaged)) continue;
    Batch batch;
    batch.generation = gen;
    batch.created = static_cast<uint64_t>(esp_timer_get_time());
    if (link == USB_LINK) {
      eeg_brainflow::serial_pair(batch.bytes, serialId, averaged);
      serialId = static_cast<uint8_t>(serialId + 2);
    } else {
      eeg_brainflow::wifi_pair(batch.bytes, wifiId, averageGroups ? averaged : sample);
      wifiId = static_cast<uint8_t>(wifiId + 1);
    }
    if (xQueueSend(batches, &batch, 0) != pdPASS) latchFault("output_queue_full");
  }
}

static String statusJson() {
  uint8_t link; uint32_t faults, sent; bool latched, hw; uint16_t rate; const char *reason;
  int notifyStatus; uint32_t notifyCode, notifications;
  portENTER_CRITICAL(&stateMux);
  link = streamLink; faults = faultCount; sent = sentPairs; latched = faultLatched;
  hw = hardwareReady; rate = adcRate; reason = lastFault;
  notifyStatus = bleNotifyStatus; notifyCode = bleNotifyCode; notifications = bleSentNotifications;
  portEXIT_CRITICAL(&stateMux);
  String json = "{\"name\":\"EEG_LINK_BRAINFLOW\",\"hardware_ready\":";
  json += hw ? "true" : "false";
  json += ",\"fault_latched\":"; json += latched ? "true" : "false";
  json += ",\"fault_count\":" + String(faults) + ",\"last_fault\":\"" + String(reason) + "\"";
  json += ",\"adc_rate_hz\":" + String(rate) + ",\"usb_effective_rate_hz\":125";
  json += ",\"wifi_effective_rate_hz\":" + String(rate);
  json += ",\"ble_effective_rate_hz\":" + String(BLE_OUTPUT_RATE_HZ);
  json += ",\"ble_protocol\":1,\"ble_mtu\":";
  json += String(bleConnected && bleServer ? bleServer->getPeerMTU(bleServer->getConnId()) : 23);
  json += ",\"ble_notify_status\":";
  json += notifyStatus < 0 ? String("null") : String(notifyStatus);
  json += ",\"ble_notify_code\":";
  json += notifyStatus < 0 ? String("null") : String(notifyCode);
  json += ",\"ble_sent_notifications\":" + String(notifications);
  json += ",\"active_link\":\"" + String(link == USB_LINK ? "usb" : link == WIFI_LINK ? "wifi" : link == BLE_LINK ? "ble" : "idle") + "\"";
  json += ",\"sent_16channel_groups\":" + String(sent) + ",\"ip\":\"" + WiFi.localIP().toString() + "\"}";
  return json;
}
static bool resetDefaults(bool resetFault) {
  stopStream();
  if (batches) xQueueReset(batches);
  if (resetFault) {
    portENTER_CRITICAL(&stateMux);
    faultLatched = false; lastFault = "";
    bleNotifyStatus = -1; bleNotifyCode = 0;
    portEXIT_CRITICAL(&stateMux);
  }
  return configureADC(250);
}
static bool configureCommand(const String &command, bool wifi, String &response) {
  if (command == "s") { stopStream(wifi ? WIFI_LINK : USB_LINK); response = "Stream stopped$$$"; return true; }
  if (command == "b") {
    bool ok = startStream(wifi ? WIFI_LINK : USB_LINK);
    response = ok ? "Stream started$$$" : "Failure: not idle, hardware fault, or TCP missing$$$";
    return ok;
  }
  if (activeLink() != IDLE) { response = "Failure: configuration while streaming$$$"; return false; }
  if (command == "v") {
    bool ok = resetDefaults(true);
    response = ok ? "OpenBCI EEG_LINK_BRAINFLOW ADS1299 16 channels$$$" : "Failure: ADC initialization$$$";
    return ok;
  }
  if (command == "d") {
    bool ok = configureADC(wifi ? adcRate : 250);
    response = ok ? "Default gain 24, normal input, 16 channels$$$" : "Failure: ADC initialization$$$";
    return ok;
  }
  if (command == "~6" || (wifi && command == "~4")) {
    uint16_t rate = command == "~4" ? 1000 : 250;
    bool ok = configureADC(rate);
    response = ok ? "Sample rate set to " + String(rate) + "Hz$$$" : "Failure: ADC configuration$$$";
    return ok;
  }
  if (command == "~~") {
    response = "Sample rate is " + String(adcRate) + "Hz$$$"; return true;
  }
  response = "Failure: unsupported command; only normal gain24 acquisition supported$$$";
  return false;
}
static String jsonText(const String &body, const char *key) {
  String needle = "\"" + String(key) + "\"";
  int keyPos = body.indexOf(needle);
  int colon = keyPos < 0 ? -1 : body.indexOf(':', keyPos + needle.length());
  int first = colon < 0 ? -1 : body.indexOf('\"', colon + 1);
  int last = first < 0 ? -1 : body.indexOf('\"', first + 1);
  return first < 0 || last < 0 ? "" : body.substring(first + 1, last);
}
static int jsonInt(const String &body, const char *key) {
  int keyPos = body.indexOf("\"" + String(key) + "\"");
  int colon = keyPos < 0 ? -1 : body.indexOf(':', keyPos);
  if (colon < 0) return 0;
  return body.substring(colon + 1).toInt();
}
#include "ble_transport.h"
static void setupHttp() {
  http.on("/board", HTTP_GET, [] {
    http.send(200, "application/json",
      "{\"board_connected\":true,\"board_type\":\"daisy\",\"num_channels\":16,\"name\":\"EEG_LINK_BRAINFLOW\"}");
  });
  http.on("/status", HTTP_GET, [] { http.send(200, "application/json", statusJson()); });
  http.on("/all", HTTP_GET, [] { http.send(200, "application/json", statusJson()); });
  http.on("/tcp", HTTP_POST, [] {
    if (activeLink() != IDLE) { http.send(409, "application/json", "{\"error\":\"stream busy\"}"); return; }
    String body = http.arg("plain");
    String ip = jsonText(body, "ip");
    String output = jsonText(body, "output");
    int port = jsonInt(body, "port");
    if (!tcpTarget.fromString(ip) || port < 1 || port > 65535 || output != "raw") {
      http.send(400, "application/json", "{\"error\":\"expected ip, port and raw output\"}"); return;
    }
    tcpPort = static_cast<uint16_t>(port);
    tcp.stop();
    tcpConfigured = tcp.connect(tcpTarget, tcpPort, 200);
    if (tcpConfigured) tcp.setNoDelay(true);
    http.send(tcpConfigured ? 200 : 503, "application/json",
      tcpConfigured ? "{\"connected\":true}" : "{\"error\":\"TCP connect failed\"}");
  });
  http.on("/command", HTTP_POST, [] {
    String response;
    bool ok = configureCommand(jsonText(http.arg("plain"), "command"), true, response);
    http.send(ok ? 200 : 400, "text/plain", response);
  });
  http.on("/stream/start", HTTP_GET, [] {
    bool ok = startStream(WIFI_LINK);
    http.send(ok ? 200 : 409, "application/json",
      ok ? "{\"streaming\":true}" : "{\"error\":\"not idle, fault, or TCP missing\"}");
  });
  http.on("/stream/stop", HTTP_GET, [] {
    stopStream(WIFI_LINK);
    http.send(200, "application/json", "{\"streaming\":false}");
  });
  http.onNotFound([] { http.send(404, "application/json", "{\"error\":\"not found\"}"); });
}
static void startWifi() {
  if (!wifiSsid.length()) return;
  WiFi.mode(WIFI_STA);
  WiFi.begin(wifiSsid.c_str(), wifiPassword.c_str());
  wifiEnabled = true;
  lastWifiAttempt = millis();
}
static void serviceWifi() {
  if (!wifiEnabled) return;
  if (WiFi.status() == WL_CONNECTED) {
    if (!httpStarted) {
      setupHttp(); http.begin(); httpStarted = true;
    }
    http.handleClient();
    if (activeLink() == WIFI_LINK && !tcp.connected()) latchFault("TCP_disconnected");
  } else {
    if (activeLink() == WIFI_LINK) latchFault("WiFi_disconnected");
    if (millis() - lastWifiAttempt >= WIFI_RETRY_MS) {
      lastWifiAttempt = millis(); WiFi.reconnect();
    }
  }
}
static void handleLocalLine(const String &line) {
  if (activeLink() != IDLE) return;
  if (line == "!STATUS") { Serial.println(statusJson()); return; }
  if (line.startsWith("!WIFI ")) {
    int split = line.indexOf('\t', 6);
    if (split < 0 || split - 6 > 63 || line.length() - split - 1 > 63) {
      Serial.println("Failure: !WIFI SSID<TAB>PASSWORD$$$"); return;
    }
    wifiSsid = line.substring(6, split);
    wifiPassword = line.substring(split + 1);
    preferences.begin(CONFIG_NAMESPACE, false);
    preferences.putString("ssid", wifiSsid);
    preferences.putString("password", wifiPassword);
    preferences.end();
    startWifi();
    Serial.println("WiFi settings saved; password not echoed$$$");
  }
}
static void serviceSerial() {
  if ((serialLineMode || waitingRateDigit) && millis() - commandStartedMs > 1000) {
    serialLineMode = false; waitingRateDigit = false; serialUsed = 0;
    if (activeLink() != USB_LINK) Serial.print("Failure: command timeout$$$");
  }
  while (Serial.available()) {
    char c = static_cast<char>(Serial.read());
    if (serialLineMode) {
      if (c == '\n') {
        serialLine[serialUsed] = 0;
        handleLocalLine(String(serialLine));
        serialLineMode = false; serialUsed = 0;
      } else if (c != '\r') {
        if (serialUsed + 1 < sizeof(serialLine)) serialLine[serialUsed++] = c;
        else { serialLineMode = false; serialUsed = 0; }
      }
      continue;
    }
    if (c == '\n' || c == '\r') continue;
    if (c == '!' && activeLink() == IDLE) {
      serialLineMode = true; serialUsed = 1; serialLine[0] = c; commandStartedMs = millis(); continue;
    }
    if (c == '~' && !waitingRateDigit) {
      waitingRateDigit = true; commandStartedMs = millis(); continue;
    }
    String command;
    if (waitingRateDigit) { command = "~" + String(c); waitingRateDigit = false; }
    else command = String(c);
    String response;
    bool ok = configureCommand(command, false, response);
    // Standard b/s are silent. Never insert ASCII into a running USB stream.
    if (command != "b" && command != "s" && activeLink() != USB_LINK) Serial.print(response);
    (void)ok;
  }
}
static void sendBleBatch(uint32_t gen) {
  if (!bleConnected) { latchFault("BLE_disconnected"); return; }
  const uint16_t mtu = bleServer->getPeerMTU(bleServer->getConnId());
  if (mtu < PAIR_BYTES + BLE_ATT_OVERHEAD) {
    latchFault("BLE_MTU_too_small"); return;
  }
  const size_t pairs = min(BLE_MAX_PAIRS_PER_NOTIFY, (mtu - BLE_ATT_OVERHEAD) / PAIR_BYTES);
  if (uxQueueMessagesWaiting(batches) < pairs) return;
  uint8_t payload[BLE_MAX_PAIRS_PER_NOTIFY * PAIR_BYTES];
  for (size_t i = 0; i < pairs; ++i) {
    Batch batch;
    if (xQueueReceive(batches, &batch, 0) != pdPASS || batch.generation != gen) {
      latchFault("BLE_batch_discontinuity"); return;
    }
    memcpy(payload + i * PAIR_BYTES, batch.bytes, PAIR_BYTES);
  }
  if (activeLink() != BLE_LINK) return;
  bleData->setValue(payload, pairs * PAIR_BYTES);
  bleData->notify();
  // onStatus latches local errors before counting the accepted notification.
  portENTER_CRITICAL(&stateMux);
  if (streamLink == BLE_LINK && generation == gen) {
    sentPairs += pairs;
    ++bleSentNotifications;
  }
  portEXIT_CRITICAL(&stateMux);
}
static void sendBatch() {
  uint8_t link; uint32_t gen;
  portENTER_CRITICAL(&stateMux); link = streamLink; gen = generation; portEXIT_CRITICAL(&stateMux);
  if (link == IDLE) return;
  Batch batch;
  if (xQueuePeek(batches, &batch, 0) != pdPASS) return;
  if (batch.generation != gen) { xQueueReceive(batches, &batch, 0); return; }
  if (static_cast<uint64_t>(esp_timer_get_time()) - batch.created > QUEUE_MAX_AGE_US) {
    latchFault("output_backlog"); return;
  }
  if (link == BLE_LINK) { sendBleBatch(gen); return; }
  if (link == USB_LINK && Serial.availableForWrite() < static_cast<int>(PAIR_BYTES)) return;
  if (link == WIFI_LINK && !tcp.connected()) { latchFault("TCP_disconnected"); return; }
  if (xQueueReceive(batches, &batch, 0) != pdPASS) return;
  int written;
  if (link == USB_LINK) {
    written = static_cast<int>(Serial.write(batch.bytes, PAIR_BYTES));
  } else {
    // NetworkClient.write retries with select() and can block the control
    // loop. One nonblocking TCP send keeps HTTP stop and queue checks live.
    written = ::send(tcp.fd(), batch.bytes, PAIR_BYTES, MSG_DONTWAIT);
  }
  if (written != static_cast<int>(PAIR_BYTES)) {
    latchFault("transport_backpressure_or_short_write"); return;
  }
  portENTER_CRITICAL(&stateMux); ++sentPairs; portEXIT_CRITICAL(&stateMux);
}
void setup() {
  Serial.begin(115200);
  Serial.setTxBufferSize(1024);
  pinMode(CS1, OUTPUT); pinMode(CS2, OUTPUT);
  digitalWrite(CS1, HIGH); digitalWrite(CS2, HIGH);
  pinMode(START_PIN, OUTPUT); digitalWrite(START_PIN, LOW);
  pinMode(DRDY1, INPUT); pinMode(DRDY2, INPUT);
  SPI.begin(CLK, MISO_PIN, MOSI_PIN, CS1);
  spiMutex = xSemaphoreCreateMutex();
  batches = xQueueCreate(32, sizeof(Batch));
  if (!spiMutex || !batches) return;
  hardwareReady = configureADC(250);
  preferences.begin(CONFIG_NAMESPACE, true);
  wifiSsid = preferences.getString("ssid", "");
  wifiPassword = preferences.getString("password", "");
  preferences.end();
  setupBLE();
  startWifi();
  xTaskCreatePinnedToCore(acquisitionTask, "brainflow_acq", 4096, nullptr, 4, &acquisitionHandle, 1);
  attachInterrupt(digitalPinToInterrupt(DRDY1), drdy1, FALLING);
  attachInterrupt(digitalPinToInterrupt(DRDY2), drdy2, FALLING);
  // Quiet boot. BrainFlow sends 'v' and reads the welcome response ending $$$.
}
void loop() {
  if (!spiMutex || !batches) { delay(100); return; }
  serviceSerial();
  serviceBLE();
  serviceWifi();
  sendBatch();
  delay(1);
}
