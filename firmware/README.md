# Firmware

One image for every ESP-WROOM-32 board.

## Sensors
Wire to **3V3, GND, SDA = GPIO 21, SCL = GPIO 22**. Power off while wiring. Detected automatically:

| Sensor | Address |
|---|---|
| BME280, BME680, BMP280 | 0x76, 0x77 |
| BH1750 | 0x23, 0x5C |
| ADXL345 | 0x53, 0x1D |
| LIS3DH | 0x18, 0x19 |
| INA219, INA260 | 0x40–0x4F |

Up to 8 at once, each on its own address.

Not showing up? Open the serial monitor at 115200 baud, press **EN**, and read the `I2C:` lines.

## One-time setup: signing key
Nodes only install updates signed with your key. On your own computer:

    pip install cryptography
    python tools/make_signing_key.py

Then add the contents of `roost_signing_key.pem` as the repository secret `ROOST_SIGNING_KEY`
(**Settings → Secrets and variables → Actions**), commit `firmware/src/signing_key.h`, and back up
the `.pem`. Do this **before** flashing: a build without the key refuses updates.

## Get it
- **Released versions:** the repo's **Releases** page.
- **Any other build:** **Actions → Build firmware →** a run **→ Artifacts → roost-node**, then unzip.

To publish a signed release, push a version tag:

    git tag v0.2.0 && git push origin v0.2.0

## Flash over USB (once per board)
    pip install "esptool<5"
    esptool.py --chip esp32 write_flash 0x0 roost-node-full.bin

This erases adoption and Wi-Fi. After this, update from the hub with the **↑** button.

## First boot
**From the hub (Bluetooth):** power the board near the hub. It appears as **wifi setup**; click
**Set up** and enter your network. **Or use your phone:**

1. On your phone, join the Wi-Fi network `roost-XXXXXX` (password `roost-setup`).
2. In the setup page (or http://192.168.4.1), pick your 2.4 GHz network and enter its password.
3. The node joins and shows up in the hub as **new**.

Do this somewhere you trust: the setup password is public and the page is not encrypted beyond it.

## Reset
While running, hold **BOOT** for 5 s, then release. Erases adoption, config and Wi-Fi.
Flashing `roost-node-full.bin` at `0x0` also erases them.

## If an update goes wrong
A failed or unsigned download leaves the old firmware running. There is no automatic rollback,
so a signed build that crashes on boot has to be fixed over USB.
