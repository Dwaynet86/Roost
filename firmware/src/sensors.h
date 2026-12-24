// I2C sensors: scanned every few seconds, no configuration needed.
#pragma once
#include <Adafruit_ADXL345_U.h>
#include <Adafruit_BME280.h>
#include <Adafruit_BME680.h>
#include <Adafruit_INA219.h>
#include <Adafruit_INA260.h>
#include <Adafruit_LIS3DH.h>
#include <ArduinoJson.h>
#include <BH1750.h>
#include <Wire.h>

#include "detect.h"

constexpr size_t MAX_SENSORS = 8;

struct Sensor {
  uint8_t addr = 0;
  Kind kind = Kind::None;
  bool present = false;
  void *driver = nullptr;    // created once, started again if the sensor is re-plugged
};
Sensor sensors[sizeof(SENSOR_ADDRESSES)];   // one per address, so order is stable

inline int readRegister(uint8_t addr, uint8_t reg, uint8_t bytes) {
  Wire.beginTransmission(addr);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return -1;
  if (Wire.requestFrom(addr, bytes) != bytes) return -1;
  int value = 0;
  for (uint8_t i = 0; i < bytes; i++) value = (value << 8) | Wire.read();
  return value;
}

inline bool answers(uint8_t addr) {
  Wire.beginTransmission(addr);
  return Wire.endTransmission() == 0;
}

template <typename T, typename... Args>
T *driverFor(Sensor &s, Args... args) {
  if (!s.driver) s.driver = new T(args...);
  return static_cast<T *>(s.driver);
}

inline bool startSensor(Sensor &s) {
  switch (s.kind) {
    case Kind::BME280: return driverFor<Adafruit_BME280>(s)->begin(s.addr, &Wire);
    case Kind::BME680: return driverFor<Adafruit_BME680>(s, &Wire)->begin(s.addr);
    case Kind::BH1750:
      return driverFor<BH1750>(s, s.addr)->begin(BH1750::CONTINUOUS_HIGH_RES_MODE, s.addr, &Wire);
    case Kind::ADXL345: return driverFor<Adafruit_ADXL345_Unified>(s, 1)->begin(s.addr);
    case Kind::LIS3DH: return driverFor<Adafruit_LIS3DH>(s, &Wire)->begin(s.addr);
    case Kind::INA219: return driverFor<Adafruit_INA219>(s, s.addr)->begin(&Wire);
    case Kind::INA260: return driverFor<Adafruit_INA260>(s)->begin(s.addr, &Wire);
    default: return false;
  }
}

// Returns true if a sensor appeared or disappeared.
inline bool scanSensors() {
  bool changed = false;
  size_t count = 0;
  for (const Sensor &s : sensors) count += s.present;

  for (size_t i = 0; i < sizeof(SENSOR_ADDRESSES); i++) {
    Sensor &s = sensors[i];
    s.addr = SENSOR_ADDRESSES[i];
    bool there = answers(s.addr);
    if (s.present && !there) {
      Serial.printf("%s at 0x%02X removed\n", kindName(s.kind), s.addr);
      s.present = false;
      count--;
      changed = true;
    } else if (!s.present && there && count < MAX_SENSORS) {
      Kind kind = identify(s.addr, readRegister);
      if (kind == Kind::None) continue;
      // A different chip on a reused address gets a new driver. The old one is left
      // allocated: these libraries don't all clean up safely.
      if (kind != s.kind) s.driver = nullptr;
      s.kind = kind;
      if (!startSensor(s)) continue;
      Serial.printf("found %s at 0x%02X\n", kindName(kind), s.addr);
      s.present = true;
      count++;
      changed = true;
    }
  }
  return changed;
}

// Adds a reading; a second sensor with the same measurement becomes name_2, name_3...
inline void add(JsonObject out, const char *name, float value) {
  if (isnan(value)) return;
  String key = name;
  for (int n = 2; !out[key].isNull(); n++) key = String(name) + "_" + n;
  out[key] = roundf(value * 100) / 100;
}

inline void addAccel(JsonObject out, const sensors_event_t &e) {
  add(out, "accel_x", e.acceleration.x);
  add(out, "accel_y", e.acceleration.y);
  add(out, "accel_z", e.acceleration.z);
}

inline void readSensors(JsonObject readings, JsonArray found) {
  for (Sensor &s : sensors) {
    if (!s.present) continue;
    char label[20];
    snprintf(label, sizeof(label), "%s@0x%02X", kindName(s.kind), s.addr);
    found.add(label);

    switch (s.kind) {
      case Kind::BME280: {
        auto *d = static_cast<Adafruit_BME280 *>(s.driver);
        add(readings, "temp_c", d->readTemperature());
        add(readings, "humidity", d->readHumidity());
        add(readings, "pressure_hpa", d->readPressure() / 100.0f);
        break;
      }
      case Kind::BME680: {
        auto *d = static_cast<Adafruit_BME680 *>(s.driver);
        if (!d->performReading()) break;
        add(readings, "temp_c", d->temperature);
        add(readings, "humidity", d->humidity);
        add(readings, "pressure_hpa", d->pressure / 100.0f);
        add(readings, "gas_kohm", d->gas_resistance / 1000.0f);
        break;
      }
      case Kind::BH1750: {
        float lux = static_cast<BH1750 *>(s.driver)->readLightLevel();
        if (lux >= 0) add(readings, "lux", lux);
        break;
      }
      case Kind::ADXL345: {
        sensors_event_t e;
        if (static_cast<Adafruit_ADXL345_Unified *>(s.driver)->getEvent(&e)) addAccel(readings, e);
        break;
      }
      case Kind::LIS3DH: {
        sensors_event_t e;
        static_cast<Adafruit_LIS3DH *>(s.driver)->getEvent(&e);
        addAccel(readings, e);
        break;
      }
      case Kind::INA219: {
        auto *d = static_cast<Adafruit_INA219 *>(s.driver);
        add(readings, "voltage_v", d->getBusVoltage_V());
        add(readings, "current_ma", d->getCurrent_mA());
        add(readings, "power_mw", d->getPower_mW());
        break;
      }
      case Kind::INA260: {
        auto *d = static_cast<Adafruit_INA260 *>(s.driver);
        add(readings, "voltage_v", d->readBusVoltage() / 1000.0f);
        add(readings, "current_ma", d->readCurrent());
        add(readings, "power_mw", d->readPower());
        break;
      }
      default: break;
    }
  }
}
