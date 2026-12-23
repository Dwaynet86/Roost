// Roost node, protocol v1 (see docs/protocol.md). Readings are fake for now.
#include <Arduino.h>
#include <ArduinoJson.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiManager.h>

#ifndef FW_VERSION              // normally set by version.py
#define FW_VERSION "dev"
#endif

constexpr char PORTAL_PASSWORD[] = "roost-setup";
constexpr uint16_t PORT = 6055;
constexpr int BUTTON = 0;                  // BOOT button
constexpr uint32_t RESET_HOLD_MS = 5000;
constexpr uint32_t SILENCE_MS = 15000;
constexpr size_t MAX_LINE = 1024;

Preferences prefs;
WiFiManager wm;
WiFiServer server(PORT);
WiFiClient client;

String nodeId, token, nodeName, line;
uint32_t intervalS = 10;
bool authed = false, configured = false;
uint32_t lastRx = 0, lastData = 0;

void advertiseClaimed() {
  MDNS.addServiceTxt("roost", "tcp", "claimed", token.length() ? "1" : "0");
}

void sendJson(const JsonDocument &doc) {
  String out;
  serializeJson(doc, out);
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
  readings["temp_c"] = random(190, 240) / 10.0;   // fake
  readings["humidity"] = random(35, 56);          // fake
  sendJson(doc);
  lastData = millis();
}

void dropClient() {
  client.stop();
  line = "";
  authed = configured = false;
}

// Returns false if the connection should be closed.
bool handle(const String &text) {
  JsonDocument msg;
  if (deserializeJson(msg, text)) return false;
  String type = msg["type"] | "";

  if (type == "adopt" || type == "auth") {
    String offered = msg["token"] | "";
    bool ok = offered.length() > 0 && offered.length() <= 64 &&
              (type == "adopt" ? token.length() == 0 : offered == token);
    if (!ok) {
      reply("error", type.c_str(), "not allowed");
      return true;
    }
    if (type == "adopt") {
      if (!prefs.putString("token", offered)) {
        reply("error", "adopt", "flash write failed");
        return true;
      }
      token = offered;
      advertiseClaimed();
    }
    authed = true;
    lastRx = millis();
    reply("ack", type.c_str());
    return true;
  }

  if (!authed) return true;               // ignore everything else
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
  } else if (type == "forget") {
    prefs.clear();                        // keeps Wi-Fi details
    token = nodeName = "";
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

  JsonDocument doc;
  doc["type"] = "hello";
  doc["id"] = nodeId;
  doc["fw"] = FW_VERSION;
  doc["proto"] = 1;
  doc["claimed"] = token.length() > 0;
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

void setup() {
  Serial.begin(115200);
  pinMode(BUTTON, INPUT_PULLUP);

  prefs.begin("roost");
  token = prefs.getString("token", "");
  nodeName = prefs.getString("name", "");
  intervalS = prefs.getUInt("interval", 10);

  WiFi.mode(WIFI_STA);
  uint8_t mac[6];
  WiFi.macAddress(mac);
  char id[7];
  snprintf(id, sizeof(id), "%02X%02X%02X", mac[3], mac[4], mac[5]);
  nodeId = id;
  String hostname = "roost-" + nodeId;
  WiFi.setHostname(hostname.c_str());

  // Uses saved Wi-Fi, or opens a setup access point if that fails.
  wm.setConfigPortalTimeout(180);
  if (!wm.autoConnect(hostname.c_str(), PORTAL_PASSWORD)) ESP.restart();
  WiFi.setSleep(false);                    // more reliable discovery

  server.begin();
  if (!MDNS.begin(hostname.c_str())) {
    Serial.println("mDNS failed, restarting");
    delay(2000);
    ESP.restart();
  }
  MDNS.addService("roost", "tcp", PORT);
  MDNS.addServiceTxt("roost", "tcp", "id", nodeId.c_str());
  MDNS.addServiceTxt("roost", "tcp", "proto", "1");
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
  delay(10);
}
