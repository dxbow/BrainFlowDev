#pragma once
// Included after the command/status functions. All ADC/configuration work runs
// in loop(), never inside the Bluetooth stack callback.
static constexpr const char *BLE_SERVICE = "ad0e0001-8b3d-4f54-a687-18e445aa0010";
static constexpr const char *BLE_CONTROL = "ad0e0002-8b3d-4f54-a687-18e445aa0010";
static constexpr const char *BLE_DATA = "ad0e0003-8b3d-4f54-a687-18e445aa0010";

class EEGServerCallbacks : public BLEServerCallbacks {
  void onConnect(BLEServer *server) override { bleConnected = true; }
  void onDisconnect(BLEServer *server) override {
    bleConnected = false;
    if (activeLink() == BLE_LINK) latchFault("BLE_disconnected");
  }
};
class EEGDataCallbacks : public BLECharacteristicCallbacks {
  void onStatus(BLECharacteristic *, Status status, uint32_t code) override {
    if (status == SUCCESS_NOTIFY) return;
    portENTER_CRITICAL(&stateMux);
    if (streamLink == BLE_LINK) {
      bleNotifyStatus = static_cast<int>(status);
      bleNotifyCode = code;
      latchFaultLocked("BLE_notify_failed_or_unsubscribed");
    }
    portEXIT_CRITICAL(&stateMux);
  }
};
class EEGControlCallbacks : public BLECharacteristicCallbacks {
  void onWrite(BLECharacteristic *characteristic) override {
    String value = characteristic->getValue();
    if (!bleCommands || value.length() == 0 || value.length() >= sizeof(BLECommand::text)) return;
    BLECommand command = {};
    value.toCharArray(command.text, sizeof(command.text));
    // An overflowing control queue is not silently accepted: no matching ack
    // will appear, so the client fails its bounded command timeout.
    xQueueSend(bleCommands, &command, 0);
  }
};
static void setupBLE() {
  bleCommands = xQueueCreate(4, sizeof(BLECommand));
  if (!bleCommands) { latchFault("BLE_control_queue_allocation_failed"); return; }
  BLEDevice::init("EEG_BrainFlow_BLE");
  BLEDevice::setMTU(247);
  bleServer = BLEDevice::createServer();
  bleServer->setCallbacks(new EEGServerCallbacks());
  bleServer->advertiseOnDisconnect(true);
  BLEService *service = bleServer->createService(BLE_SERVICE);
  bleControl = service->createCharacteristic(BLE_CONTROL,
    BLECharacteristic::PROPERTY_READ | BLECharacteristic::PROPERTY_WRITE);
  bleControl->setCallbacks(new EEGControlCallbacks());
  bleControl->setValue("{\"id\":\"0\",\"ok\":true}");
  bleData = service->createCharacteristic(BLE_DATA, BLECharacteristic::PROPERTY_NOTIFY);
  bleData->addDescriptor(new BLE2902());
  bleData->setCallbacks(new EEGDataCallbacks());
  service->start();
  BLEAdvertising *advertising = BLEDevice::getAdvertising();
  advertising->addServiceUUID(BLE_SERVICE);
  advertising->setScanResponse(true);
  advertising->setMinPreferred(0x06);
  advertising->setMaxPreferred(0x0c);
  advertising->start();
}
static void serviceBLE() {
  if (!bleCommands || !bleControl) return;
  BLECommand request;
  if (xQueueReceive(bleCommands, &request, 0) != pdPASS) return;
  String raw(request.text);
  int split = raw.indexOf('|');
  if (split < 1 || split > 6) return;
  String id = raw.substring(0, split), command = raw.substring(split + 1);
  for (unsigned i = 0; i < id.length(); ++i) if (!isDigit(id[i])) return;
  bool ok = false;
  String response;
  if (command == "?") {
    bleControl->setValue("{\"id\":\"" + id + "\",\"ok\":true,\"status\":" + statusJson() + "}");
    return;
  } else if (command == "s") {
    stopStream(BLE_LINK); ok = true;
  } else if (command == "b") {
    ok = startStream(BLE_LINK);
  } else {
    ok = configureCommand(command, true, response);
  }
  bleControl->setValue("{\"id\":\"" + id + "\",\"ok\":" + (ok ? "true" : "false") + "}");
}
