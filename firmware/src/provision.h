// Wi-Fi setup over Bluetooth (see docs/protocol.md). Only runs while the node has no Wi-Fi.
#pragma once
#include <ArduinoJson.h>
#include <NimBLEDevice.h>
#include <esp_wifi.h>

#include "crypto.h"

#define BLE_UUID(n) "6f9a000" n "-7b1e-4c1a-9d3e-526f6f737400"

namespace provision {

NimBLECharacteristic *keyChar, *wifiChar, *statusChar;
uint8_t incoming[256];
size_t incomingLen = 0;
volatile int pending = 0;        // 1 = public key arrived, 2 = Wi-Fi details arrived
uint8_t sessionKey[32];
bool haveKey = false;
String id;

int rng(void *, unsigned char *out, size_t len) {
  esp_fill_random(out, len);     // true random while a radio is on
  return 0;
}

// Runs on the Bluetooth task, which has a small stack: copy and leave the work to loop().
class Writes : public NimBLECharacteristicCallbacks {
  void onWrite(NimBLECharacteristic *c) override {
    NimBLEAttValue value = c->getValue();
    if (pending || value.length() > sizeof(incoming)) return;
    statusChar->setValue(std::string("working"));
    memcpy(incoming, value.data(), value.length());
    incomingLen = value.length();
    pending = c == keyChar ? 1 : 2;
  }
} writes;

inline void start(const String &nodeId) {
  id = nodeId;
  NimBLEDevice::init(("roost-" + nodeId).c_str());
  NimBLEDevice::setPower(ESP_PWR_LVL_N0);          // gentle on the power supply
  NimBLEService *service = NimBLEDevice::createServer()->createService(BLE_UUID("1"));
  keyChar = service->createCharacteristic(BLE_UUID("2"), NIMBLE_PROPERTY::READ | NIMBLE_PROPERTY::WRITE);
  wifiChar = service->createCharacteristic(BLE_UUID("3"), NIMBLE_PROPERTY::WRITE);
  statusChar = service->createCharacteristic(BLE_UUID("4"), NIMBLE_PROPERTY::READ);
  keyChar->setCallbacks(&writes);
  wifiChar->setCallbacks(&writes);
  statusChar->setValue(std::string("idle"));
  service->start();
  NimBLEAdvertising *adv = NimBLEDevice::getAdvertising();
  adv->addServiceUUID(BLE_UUID("1"));
  adv->setScanResponse(true);                      // the name goes here
  adv->start();
  Serial.println("Bluetooth setup: waiting for the hub");
}

inline const char *saveWifi() {
  uint8_t plain[200];
  int n = haveKey ? roostOpen(sessionKey, incoming, incomingLen, id.c_str(), plain, sizeof(plain)) : -1;
  if (n < 0) return "error: could not decrypt";
  JsonDocument doc;
  if (deserializeJson(doc, plain, n)) return "error: bad message";
  const char *ssid = doc["ssid"] | "";
  const char *password = doc["password"] | "";
  wifi_config_t config = {};
  if (!strlen(ssid) || strlen(ssid) > sizeof(config.sta.ssid) || strlen(password) > sizeof(config.sta.password))
    return "error: invalid network name or password";
  memcpy(config.sta.ssid, ssid, strlen(ssid));
  memcpy(config.sta.password, password, strlen(password));
  if (esp_wifi_set_storage(WIFI_STORAGE_FLASH) != ESP_OK || esp_wifi_set_mode(WIFI_MODE_STA) != ESP_OK ||
      esp_wifi_set_config(WIFI_IF_STA, &config) != ESP_OK)
    return "error: could not save";
  return "ok";
}

// Call often. Returns true once new Wi-Fi details are saved.
inline bool loop() {
  if (pending == 1) {
    uint8_t ours[65], shared[32];
    haveKey = incomingLen == 65 && roostKeyExchange(incoming, id.c_str(), ours, shared, rng) &&
              roostHmac(shared, (const uint8_t *)"ble-wifi", 8, sessionKey);
    if (haveKey) keyChar->setValue(ours, sizeof(ours));
    statusChar->setValue(std::string(haveKey ? "ready" : "error: key exchange failed"));
    pending = 0;
  } else if (pending == 2) {
    const char *result = saveWifi();
    Serial.printf("Bluetooth setup: %s\n", result);
    statusChar->setValue(std::string(result));
    pending = 0;
    return !strcmp(result, "ok");
  }
  return false;
}

}  // namespace provision
