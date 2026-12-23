# Firmware

One image for every ESP-WROOM-32 board. Sends fake readings for now.

## Get it
GitHub **Actions → Firmware →** latest run **→ Artifacts → roost-node**, then unzip.

## Flash
Write `roost-node.bin` at address `0x0`:

    pip install "esptool<5"
    esptool.py --chip esp32 write_flash 0x0 roost-node.bin

Or build and flash over USB: `pio run -d firmware -t upload`

## First boot
1. On your phone, join the Wi-Fi network `roost-XXXXXX` (password `roost-setup`).
2. In the setup page (or http://192.168.4.1), pick your 2.4 GHz network and enter its password.
3. The node joins and shows up in the hub as **new**.

Do this somewhere you trust: the setup password is public and the page is not encrypted beyond it.

## Reset
While running, hold **BOOT** for 5 s, then release. Erases adoption, config and Wi-Fi.
Flashing `roost-node.bin` at `0x0` also erases them.
