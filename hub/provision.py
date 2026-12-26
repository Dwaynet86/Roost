"""Find new nodes over Bluetooth and send them Wi-Fi details, encrypted."""
import asyncio
import hashlib
import hmac
import json
import os
import re
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

try:
    from bleak import BleakClient, BleakScanner
except ImportError:          # the hub still works without Bluetooth
    BleakClient = BleakScanner = None

SERVICE, KEY, WIFI, STATUS = (f"6f9a000{n}-7b1e-4c1a-9d3e-526f6f737400" for n in range(1, 5))
NAME = re.compile(r"^roost-([0-9A-F]{6})$")
SCAN_S, PAUSE_S, KEEP_S = 5, 10, 40     # pauses leave the shared radio free for Wi-Fi

devices: dict[str, dict] = {}           # id -> device, rssi, seen
status = {"error": None}
lock = asyncio.Lock()                   # scan or connect, never both


async def scan_once():
    found = await BleakScanner.discover(timeout=SCAN_S, return_adv=True, service_uuids=[SERVICE])
    for device, advert in found.values():
        match = NAME.match(advert.local_name or device.name or "")
        if match and SERVICE in advert.service_uuids:
            devices[match[1]] = {"device": device, "rssi": advert.rssi, "seen": time.time()}


async def watch():
    if not BleakScanner:
        status["error"] = "Bluetooth support is not installed (pip install bleak)"
        return
    while True:
        try:
            async with lock:
                await scan_once()
            status["error"] = None
        except Exception as error:      # no adapter, BlueZ stopped, no permission...
            status["error"] = f"Bluetooth unavailable: {error}"[:200]
        await asyncio.sleep(PAUSE_S)


def nearby():
    for node_id in [i for i, d in devices.items() if time.time() - d["seen"] > KEEP_S]:
        del devices[node_id]
    return devices


async def wait_status(client, wanted):
    for _ in range(40):
        value = bytes(await client.read_gatt_char(STATUS)).decode(errors="replace")
        if value == wanted:
            return
        if value.startswith("error"):
            raise ValueError(value)
        await asyncio.sleep(0.25)
    raise ValueError("the node did not answer")


async def exchange(client, node_id, ssid, password):
    """ECDH, then the Wi-Fi details under AES-GCM."""
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    await client.write_gatt_char(KEY, public, response=True)
    await wait_status(client, "ready")
    peer = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), bytes(await client.read_gatt_char(KEY)))
    shared = hashlib.sha256(private.exchange(ec.ECDH(), peer) + b"roost-v2" + node_id.encode()).digest()
    key = hmac.new(shared, b"ble-wifi", hashlib.sha256).digest()
    iv = os.urandom(12)
    message = json.dumps({"ssid": ssid, "password": password}, ensure_ascii=False).encode()
    await client.write_gatt_char(WIFI, iv + AESGCM(key).encrypt(iv, message, node_id.encode()), response=True)
    await wait_status(client, "ok")


async def send_wifi(node_id, ssid, password):
    async with lock:
        entry = nearby().get(node_id)
        if not entry:
            raise ValueError("node is no longer in Bluetooth range")
        async with BleakClient(entry["device"], timeout=20) as client:
            await exchange(client, node_id, ssid, password)
        devices.pop(node_id, None)
