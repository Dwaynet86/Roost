// Roost node, protocol v2 (see docs/protocol.md). Readings come from auto-detected I2C sensors.
#include <Arduino.h>
#include <ArduinoJson.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <Update.h>
#include <WiFi.h>
#include <WiFiManager.h>
#include <mbedtls/sha256.h>

#include "crypto.h"
#include "provision.h"
#include "sensors.h"
#include "signing_key.h"

#ifndef FW_VERSION              // normally set by version.py
#define FW_VERSION "dev"
#endif

constexpr char PORTAL_PASSWORD[] = "roost-setup";
constexpr uint16_t PORT = 6055;
constexpr int BUTTON = 0;                  // BOOT button
constexpr uint32_t RESET_HOLD_MS = 5000;
constexpr uint32_t SILENCE_MS = 15000;
constexpr size_t MAX_LINE = 1024;
// Lower power means smaller current spikes (fewer brownouts) and less range.
constexpr wifi_power_t TX_POWER = WIFI_POWER_8_5dBm;

Preferences prefs;
WiFiManager wm;
WiFiServer server(PORT);
WiFiClient client;

String nodeId, nodeName, line;
uint8_t key[32], sessionKey[32];          // key: shared with the hub at adoption
bool claimed = false;
String nonce;
uint32_t seqIn = 0, seqOut = 0;

// Update in progress
HTTPClient http;
WiFiClient download;
mbedtls_sha256_context sha;
bool updating = false;
size_t updateSize = 0, updateDone = 0, sigLen = 0;
uint8_t sig[80];
uint32_t lastChunk = 0;
uint32_t intervalS = 10;
bool authed = false, configured = false;
uint32_t lastRx = 0, lastData = 0;

int rng(void *, unsigned char *out, size_t len) {
  esp_fill_random(out, len);               // hardware RNG, seeded by the radio
  return 0;
}

String toHex(const uint8_t *data, size_t len) {
  static const char digits[] = "0123456789abcdef";
  String out;
  out.reserve(len * 2);
  for (size_t i = 0; i < len; i++) {
    out += digits[data[i] >> 4];
    out += digits[data[i] & 15];
  }
  return out;
}

// Returns the number of bytes, or 0 if the text isn't valid hex or doesn't fit.
size_t fromHex(const String &text, uint8_t *out, size_t max) {
  if (text.length() % 2 || text.length() / 2 > max) return 0;
  for (size_t i = 0; i < text.length(); i++)
    if (!isxdigit((unsigned char)text[i])) return 0;
  for (size_t i = 0; i < text.length() / 2; i++)
    out[i] = strtoul(text.substring(i * 2, i * 2 + 2).c_str(), nullptr, 16);
  return text.length() / 2;
}

String hmacHex(const uint8_t *k, const String &text) {
  uint8_t mac[32];
  roostHmac(k, (const uint8_t *)text.c_str(), text.length(), mac);
  return toHex(mac, 32);
}

// Compares without leaking where the first difference is.
bool sameText(const String &a, const String &b) {
  if (a.length() != b.length()) return false;
  uint8_t diff = 0;
  for (size_t i = 0; i < a.length(); i++) diff |= a[i] ^ b[i];
  return diff == 0;
}

void advertiseClaimed() {
  MDNS.addServiceTxt("roost", "tcp", "claimed", claimed ? "1" : "0");
}

// After authentication every line is "<mac> <json>".
void sendJson(const JsonDocument &doc) {
  String out;
  serializeJson(doc, out);
  if (authed) out = hmacHex(sessionKey, "n:" + String(seqOut++) + ":" + out) + " " + out;
  out += '\n';
  client.print(out);
}

void reply(const char *type, const char *forType, const char *reason = nullptr) {
  JsonDocument doc;
  doc["type"] = type;
  doc["for"] = forType;
  if (reason) doc["reason"] = reason;
  sendJson(doc);
}

void sendData() {
  JsonDocument doc;
  doc["type"] = "data";
  doc["rssi"] = WiFi.RSSI();
  doc["uptime_s"] = millis() / 1000;
  JsonObject readings = doc["readings"].to<JsonObject>();
  readSensors(readings, doc["sensors"].to<JsonArray>());
  sendJson(doc);
  lastData = millis();
}

void stopUpdate(const char *reason) {
  if (!updating) return;
  updating = false;
  Update.abort();
  mbedtls_sha256_free(&sha);
  http.end();
  Serial.printf("update failed: %s\n", reason);
  if (client.connected() && authed) reply("error", "update", reason);
}

void dropClient() {
  stopUpdate("hub disconnected");
  client.stop();
  line = "";
  authed = configured = false;
}

void adopt(const JsonDocument &msg) {
  if (claimed) return reply("error", "adopt", "not allowed");
  uint8_t peer[65], ours[65], fresh[32];
  if (fromHex(msg["pub"] | "", peer, sizeof(peer)) != sizeof(peer) ||
      !roostKeyExchange(peer, nodeId.c_str(), ours, fresh, rng))
    return reply("error", "adopt", "key exchange failed");
  if (prefs.putBytes("key", fresh, 32) != 32) return reply("error", "adopt", "flash write failed");
  memcpy(key, fresh, 32);
  claimed = true;
  advertiseClaimed();
  lastRx = millis();

  JsonDocument doc;
  doc["type"] = "ack";
  doc["for"] = "adopt";
  doc["pub"] = toHex(ours, sizeof(ours));
  sendJson(doc);
}

// Both sides prove they hold the key without sending it.
void authenticate(const JsonDocument &msg) {
  String hubNonce = msg["nonce"] | "";
  String proof = msg["mac"] | "";
  String transcript = nodeId + ":" + nonce + ":" + hubNonce;
  if (!claimed || hubNonce.length() != 32 || !sameText(proof, hmacHex(key, "hub:" + transcript)))
    return reply("error", "auth", "not allowed");

  String session = "session:" + nonce + ":" + hubNonce;
  roostHmac(key, (const uint8_t *)session.c_str(), session.length(), sessionKey);

  JsonDocument doc;
  doc["type"] = "ack";
  doc["for"] = "auth";
  doc["mac"] = hmacHex(key, "node:" + transcript);
  sendJson(doc);                           // still unframed
  authed = true;
  seqIn = seqOut = 0;
  lastRx = millis();
}

void startUpdate(const JsonDocument &msg) {
  if (updating) return;
  if (!strlen(SIGNING_PUBLIC_KEY)) return reply("error", "update", "no signing key in this build");
  String version = msg["version"] | "";
  long size = msg["size"] | 0L;
  long port = msg["port"] | 0L;
  sigLen = fromHex(msg["sig"] | "", sig, sizeof(sig));
  if (!version.length() || version.length() > 32 || version.indexOf('/') >= 0 || size <= 0 ||
      port <= 0 || port > 65535 || !sigLen)
    return reply("error", "update", "invalid request");

  // Always fetch from the hub we're talking to.
  String url = "http://" + client.remoteIP().toString() + ":" + String(port) + "/firmware/" + version;
  http.setConnectTimeout(5000);
  http.setTimeout(5000);
  if (!http.begin(download, url)) return reply("error", "update", "bad URL");
  if (http.GET() != HTTP_CODE_OK || http.getSize() != size) {
    http.end();
    return reply("error", "update", "download failed");
  }
  if (!Update.begin(size)) {
    http.end();
    return reply("error", "update", "not enough space");
  }
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts_ret(&sha, 0);
  updateSize = size;
  updateDone = 0;
  updating = true;
  lastChunk = lastRx = millis();
  reply("ack", "update");
}

// Downloads a piece per loop, so pings keep being answered.
void continueUpdate() {
  if (!updating) return;
  static uint8_t buf[4096];
  WiFiClient *stream = http.getStreamPtr();
  size_t n = min((size_t)stream->available(), min(sizeof(buf), updateSize - updateDone));
  if (n) {
    n = stream->read(buf, n);
    if (Update.write(buf, n) != n) return stopUpdate("flash write failed");
    mbedtls_sha256_update_ret(&sha, buf, n);
    updateDone += n;
    lastChunk = millis();
  } else if (millis() - lastChunk > 15000) {
    return stopUpdate("download stalled");
  }
  if (updateDone < updateSize) return;

  uint8_t hash[32];
  mbedtls_sha256_finish_ret(&sha, hash);
  // The boot partition only changes in Update.end(), after the signature checks out.
  if (!roostVerify(SIGNING_PUBLIC_KEY, hash, sig, sigLen)) return stopUpdate("bad signature");
  if (!Update.end()) return stopUpdate("could not finish");
  Serial.println("update installed, restarting");
  client.stop();
  delay(200);
  ESP.restart();
}

// Returns false if the connection should be closed.
bool handle(const String &text) {
  String body = text;
  if (authed) {
    int space = text.indexOf(' ');
    if (space != 64) return false;
    body = text.substring(space + 1);
    if (!sameText(text.substring(0, space), hmacHex(sessionKey, "h:" + String(seqIn++) + ":" + body)))
      return false;                        // forged, replayed or out of order
  }
  JsonDocument msg;
  if (deserializeJson(msg, body)) return false;
  String type = msg["type"] | "";

  if (!authed) {                           // ignore everything else
    if (type == "adopt") adopt(msg);
    else if (type == "auth") authenticate(msg);
    return true;
  }
  lastRx = millis();

  if (type == "config") {
    String name = msg["name"] | "";
    long interval = msg["interval_s"] | 0L;
    if (!name.length() || name.length() > 160 || interval < 1 || interval > 3600) {
      reply("error", "config", "invalid config");
      return true;
    }
    nodeName = name;
    intervalS = interval;
    prefs.putString("name", nodeName);
    prefs.putUInt("interval", intervalS);
    Serial.printf("config: %s every %lu s\n", nodeName.c_str(), (unsigned long)intervalS);
    reply("ack", "config");
    configured = true;
    sendData();
  } else if (type == "ping") {
    JsonDocument doc;
    doc["type"] = "pong";
    sendJson(doc);
  } else if (type == "update") {
    startUpdate(msg);
  } else if (type == "forget") {
    prefs.clear();                        // keeps Wi-Fi details
    claimed = false;
    memset(key, 0, sizeof(key));
    nodeName = "";
    intervalS = 10;
    advertiseClaimed();
    Serial.println("forgotten");
    return false;
  }
  return true;
}

void acceptClient() {
  WiFiClient incoming = server.available();
  if (!incoming) return;
  if (client.connected()) {               // one hub at a time
    incoming.stop();
    return;
  }
  dropClient();
  client = incoming;
  lastRx = millis();
  uint8_t random16[16];
  esp_fill_random(random16, sizeof(random16));
  nonce = toHex(random16, sizeof(random16));

  JsonDocument doc;
  doc["type"] = "hello";
  doc["id"] = nodeId;
  doc["fw"] = FW_VERSION;
  doc["proto"] = 2;
  doc["claimed"] = claimed;
  doc["nonce"] = nonce;
  sendJson(doc);
}

void serveClient() {
  if (!client) return;
  if (!client.connected() || millis() - lastRx > SILENCE_MS) {
    dropClient();
    return;
  }
  while (client.available()) {
    char c = client.read();
    if (c == '\n') {
      bool keep = handle(line);
      line = "";
      if (!keep) {
        dropClient();
        return;
      }
    } else if (line.length() < MAX_LINE) {
      line += c;
    } else {
      dropClient();
      return;
    }
  }
  if (configured && millis() - lastData >= intervalS * 1000UL) sendData();
}

// Hold BOOT for 5 s while running: erases adoption, config and Wi-Fi.
void checkButton() {
  static uint32_t pressedAt = 0;
  if (digitalRead(BUTTON) == HIGH) {
    pressedAt = 0;
    return;
  }
  if (!pressedAt) pressedAt = millis();
  if (millis() - pressedAt < RESET_HOLD_MS) return;

  Serial.println("factory reset: release BOOT");
  prefs.clear();
  wm.resetSettings();
  while (digitalRead(BUTTON) == LOW) delay(50);   // don't reboot with BOOT held
  ESP.restart();
}

// No usable Wi-Fi: accept details over Bluetooth or the phone setup page for 3 minutes,
// then restart and try the saved network again.
void setupMode() {
  provision::start(nodeId);
  uint32_t started = millis();
  while (millis() - started < 180000) {
    if (wm.process()) break;               // saved through the phone page
    if (provision::loop()) {
      delay(2000);                         // let the hub read the result
      break;
    }
    checkButton();
    delay(10);
  }
  ESP.restart();                           // also shuts Bluetooth down cleanly
}

void setup() {
  setCpuFrequencyMhz(80);                  // draws less, plenty for this job
  Serial.begin(115200);
  pinMode(BUTTON, INPUT_PULLUP);
  logBusLines();
  Wire.begin();                            // SDA 21, SCL 22
  Wire.setTimeOut(50);

  prefs.begin("roost");
  claimed = prefs.getBytesLength("key") == 32 && prefs.getBytes("key", key, 32) == 32;
  nodeName = prefs.getString("name", "");
  intervalS = prefs.getUInt("interval", 10);

  Serial.println("starting radio");
  WiFi.mode(WIFI_STA);
  WiFi.setTxPower(TX_POWER);               // only works once the radio has started
  Serial.println("radio started, connecting");
  uint8_t mac[6];
  WiFi.macAddress(mac);
  char id[7];
  snprintf(id, sizeof(id), "%02X%02X%02X", mac[3], mac[4], mac[5]);
  nodeId = id;
  String hostname = "roost-" + nodeId;
  WiFi.setHostname(hostname.c_str());

  // Uses saved Wi-Fi, or opens a setup access point if that fails.
  wm.setConfigPortalBlocking(false);
  wm.setAPCallback([](WiFiManager *) { WiFi.setTxPower(TX_POWER); });
  if (!wm.autoConnect(hostname.c_str(), PORTAL_PASSWORD)) setupMode();
  WiFi.setTxPower(TX_POWER);               // in case connecting reset it
  WiFi.setSleep(false);                    // more reliable discovery

  server.begin();
  if (!MDNS.begin(hostname.c_str())) {
    Serial.println("mDNS failed, restarting");
    delay(2000);
    ESP.restart();
  }
  MDNS.addService("roost", "tcp", PORT);
  MDNS.addServiceTxt("roost", "tcp", "id", nodeId.c_str());
  MDNS.addServiceTxt("roost", "tcp", "proto", "2");
  advertiseClaimed();

  Serial.printf("node %s at %s:%u\n", id, WiFi.localIP().toString().c_str(), PORT);
}

void loop() {
  static uint32_t lastOnline = 0;
  checkButton();
  if (WiFi.status() == WL_CONNECTED) lastOnline = millis();
  else if (millis() - lastOnline > 60000) ESP.restart();
  acceptClient();
  serveClient();
  continueUpdate();
  static uint32_t lastScan = 0;
  if (!updating && millis() - lastScan >= 5000) {
    lastScan = millis();
    if (scanSensors() && configured) sendData();   // show changes right away
  }
  delay(updating ? 1 : 10);
}
