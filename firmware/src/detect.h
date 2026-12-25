// Works out which sensor is at an I2C address. No Arduino code, so it can be tested on a PC.
#pragma once
#include <stdint.h>

enum class Kind { None, BME280, BME680, BH1750, ADXL345, LIS3DH, INA219, INA260, BMP280 };

inline const char *kindName(Kind k) {
  static const char *names[] = {"", "BME280", "BME680", "BH1750", "ADXL345", "LIS3DH", "INA219", "INA260", "BMP280"};
  return names[(int)k];
}

constexpr uint8_t SENSOR_ADDRESSES[] = {0x18, 0x19, 0x1D, 0x23, 0x40, 0x41, 0x42, 0x43, 0x44, 0x45, 0x46, 0x47,
                                        0x48, 0x49, 0x4A, 0x4B, 0x4C, 0x4D, 0x4E, 0x4F, 0x53, 0x5C, 0x76, 0x77};

// read(addr, reg, bytes) returns the register value, or -1 if the read fails.
template <typename Read>
Kind identify(uint8_t addr, Read read) {
  if (addr == 0x76 || addr == 0x77) {
    int id = read(addr, 0xD0, 1);
    if (id >= 0x56 && id <= 0x58) return Kind::BMP280;      // no humidity
    return id == 0x60 ? Kind::BME280 : id == 0x61 ? Kind::BME680 : Kind::None;
  }
  if (addr == 0x23 || addr == 0x5C) return Kind::BH1750;   // has no ID register
  if (addr == 0x53 || addr == 0x1D) return read(addr, 0x00, 1) == 0xE5 ? Kind::ADXL345 : Kind::None;
  if (addr == 0x18 || addr == 0x19) return read(addr, 0x0F, 1) == 0x33 ? Kind::LIS3DH : Kind::None;
  if (addr >= 0x40 && addr <= 0x4F) {
    if (read(addr, 0xFE, 2) == 0x5449 && (read(addr, 0xFF, 2) & 0xFFF0) == 0x2270) return Kind::INA260;
    // INA219 has no ID. Its config is 0x399F at power-on and after our driver sets it up.
    return read(addr, 0x00, 2) == 0x399F ? Kind::INA219 : Kind::None;
  }
  return Kind::None;
}
