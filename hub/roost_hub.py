"""Roost hub: discovers nodes over mDNS, adopts them, updates them and serves a status page."""
import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import time
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from zeroconf import IPVersion, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

import bacnet
import provision

SERVICE = "_roost._tcp.local."
PING_S, TIMEOUT_S = 5, 15
PROTO = 2
UPDATE_TIMEOUT_S = 180
APP_ASSET = "roost-node-firmware.bin"
MAX_FIRMWARE = 0x1E0000     # one app slot
STATIC = Path(__file__).parent / "static"
DB = Path(os.environ.get("ROOST_DB", Path(__file__).parent / "roost_nodes.json"))
SETTINGS = DB.with_name("roost_settings.json")
WIFI = DB.with_name("roost_wifi.json")     # only written if "remember" is ticked
VALID_ID = re.compile(r"^[A-Za-z0-9-]{1,32}$")
REPO = os.environ.get("ROOST_REPO", "Dwaynet86/Roost")
RELEASE_CHECK_S = 900       # unauthenticated GitHub allows 60 requests per hour
latest: dict[str, str] = {}        # newest firmware release: version, url

records: dict[str, dict] = {}      # saved: key, name, interval_s, adopted, host, port
seen: dict[str, dict] = {}         # current mDNS adverts
live: dict[str, dict] = {}         # status and last data
tasks: dict[str, asyncio.Task] = {}
links: dict[str, "Link"] = {}      # authenticated connections
firmware: dict[str, tuple] = {}    # version -> (image, signature)
web_port = int(os.environ.get("ROOST_PORT", 8000))
bac = bacnet.Server(bacnet.Config(DB.with_name("roost_bacnet.json")))


def fetch_latest():
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "roost-hub"}
    if token := os.environ.get("GITHUB_TOKEN"):      # only needed for a private repo
        headers["Authorization"] = f"Bearer {token}"
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10) as res:
        release = json.load(res)
    assets = {a["name"]: a["browser_download_url"] for a in release.get("assets", [])}
    return {"version": release["tag_name"], "url": release["html_url"],
            "bin": assets.get(APP_ASSET), "sig": assets.get(APP_ASSET + ".sig")}


def download(url, limit):
    request = urllib.request.Request(url, headers={"User-Agent": "roost-hub"})
    with urllib.request.urlopen(request, timeout=60) as res:
        data = res.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("unexpected file size")
    return data


async def watch_releases():
    while True:
        try:
            latest.update(await asyncio.to_thread(fetch_latest))
        except (OSError, ValueError, KeyError) as error:     # keep the last answer
            print("release check failed:", error)
        await asyncio.sleep(RELEASE_CHECK_S)


def save():
    tmp = DB.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(records, indent=2))
    tmp.replace(DB)


def mac(key, text):
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


class Link:
    """One node connection. After authentication every line carries a MAC."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.key = None
        self.sent = self.received = 0

    async def send(self, type_, **fields):
        body = json.dumps({"type": type_, **fields})
        if self.key:
            body = mac(self.key, f"h:{self.sent}:{body}") + " " + body
            self.sent += 1
        self.writer.write((body + "\n").encode())
        await self.writer.drain()

    async def recv(self):
        line = await asyncio.wait_for(self.reader.readline(), TIMEOUT_S)
        if not line:
            raise ConnectionError("node closed the connection")
        body = line.decode().rstrip("\n")
        if self.key:
            tag, _, body = body.partition(" ")
            if not hmac.compare_digest(tag.encode(), mac(self.key, f"n:{self.received}:{body}").encode()):
                raise ConnectionError("bad message signature")
            self.received += 1
        msg = json.loads(body)
        if not isinstance(msg, dict):
            raise ValueError("message is not an object")
        return msg

    async def expect_ack(self, for_):
        msg = await self.recv()
        if msg.get("type") != "ack" or msg.get("for") != for_:
            raise PermissionError(str(msg.get("reason", f"no ack for {for_}")))
        return msg


async def adopt(link, node_id, rec):
    """Agree on a key with ECDH; the key itself never crosses the network."""
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    await link.send("adopt", pub=public.hex())
    reply = await link.expect_ack("adopt")
    peer = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), bytes.fromhex(str(reply.get("pub", ""))))
    shared = private.exchange(ec.ECDH(), peer)
    rec["key"] = hashlib.sha256(shared + b"roost-v2" + node_id.encode()).hexdigest()
    save()


async def authenticate(link, node_id, key, node_nonce):
    nonce = secrets.token_hex(16)
    transcript = f"{node_id}:{node_nonce}:{nonce}"
    await link.send("auth", nonce=nonce, mac=mac(key, "hub:" + transcript))
    reply = await link.expect_ack("auth")
    if not hmac.compare_digest(str(reply.get("mac", "")).encode(), mac(key, "node:" + transcript).encode()):
        raise PermissionError("node could not prove it has the key")
    link.key = hmac.new(key, f"session:{node_nonce}:{nonce}".encode(), hashlib.sha256).digest()


async def ping(link):
    while True:
        await asyncio.sleep(PING_S)
        await link.send("ping")


def finish_update(state, error=None):
    state.pop("updating", None)
    if error:
        state["update_error"] = error
    else:
        state.pop("update_error", None)


async def session(node_id):
    """Keep a connection to one node for as long as we hold a record for it."""
    while node_id in records:
        rec, state = records[node_id], live.setdefault(node_id, {})
        writer = pinger = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(rec["host"], rec["port"], limit=4096), 5)
            link = Link(reader, writer)
            hello = await link.recv()
            if hello.get("type") != "hello" or hello.get("id") != node_id:
                raise ValueError("unexpected hello")
            state["fw"] = str(hello.get("fw", ""))[:32]
            if hello.get("proto") != PROTO:
                state["status"] = "needs USB update"
                await asyncio.sleep(PING_S)
                continue
            if not hello.get("claimed"):
                if rec["adopted"]:
                    state["status"] = "reset"      # wiped since we adopted it
                    await asyncio.sleep(PING_S)
                    continue
                await adopt(link, node_id, rec)
            if not rec.get("key"):
                raise PermissionError("claimed by another hub")
            await authenticate(link, node_id, bytes.fromhex(rec["key"]), str(hello.get("nonce", "")))
            rec["adopted"] = True
            save()
            if update := state.get("updating"):
                # A new connection means the node rebooted or dropped out.
                finish_update(state, None if state["fw"] == update["version"]
                              else f"update did not take; still on {state['fw']}")
            await link.send("config", name=rec["name"], interval_s=rec["interval_s"])
            await link.expect_ack("config")
            links[node_id] = link
            state["status"] = "online"
            pinger = asyncio.create_task(ping(link))
            while True:
                msg = await link.recv()
                if msg.get("type") == "data" and isinstance(msg.get("readings"), dict):
                    found = msg.get("sensors")
                    state.update(readings=msg["readings"], rssi=msg.get("rssi"),
                                 sensors=[str(x)[:20] for x in found[:8]] if isinstance(found, list) else [],
                                 uptime_s=msg.get("uptime_s"), last_data=time.time())
                elif msg.get("type") == "error" and msg.get("for") == "update":
                    finish_update(state, str(msg.get("reason", "update failed"))[:100])
        except PermissionError:
            state["status"] = "rejected"
        except (OSError, ValueError, asyncio.TimeoutError):
            state["status"] = "offline"
        finally:
            links.pop(node_id, None)
            if pinger:
                pinger.cancel()
            if writer:
                writer.close()
        await asyncio.sleep(3)


def start(node_id):
    if node_id not in tasks or tasks[node_id].done():
        tasks[node_id] = asyncio.create_task(session(node_id))


def stop(node_id):
    if task := tasks.pop(node_id, None):
        task.cancel()


async def resolve(zc, name, delay=0):
    # After an update, the old record stays cached for about a second.
    await asyncio.sleep(delay)
    info = AsyncServiceInfo(SERVICE, name)
    if not await info.async_request(zc, 3000):
        return
    props = {k.decode(errors="replace"): (v or b"").decode(errors="replace")
             for k, v in info.properties.items()}
    node_id = props.get("id", "")
    addresses = info.parsed_addresses(IPVersion.V4Only)
    if not VALID_ID.match(node_id) or not addresses:
        return
    seen[node_id] = {"service": name, "host": addresses[0], "port": info.port,
                     "claimed": props.get("claimed") == "1",
                     "current": props.get("proto") == str(PROTO)}
    if rec := records.get(node_id):
        if (rec["host"], rec["port"]) != (addresses[0], info.port):
            rec.update(host=addresses[0], port=info.port)
            save()


background: set[asyncio.Task] = set()


def on_change(zeroconf, service_type, name, state_change):
    if state_change is ServiceStateChange.Removed:
        for node_id in [i for i, s in seen.items() if s["service"] == name]:
            del seen[node_id]
        return
    delay = 1.5 if state_change is ServiceStateChange.Updated else 0
    task = asyncio.ensure_future(resolve(zeroconf, name, delay))
    background.add(task)
    task.add_done_callback(background.discard)


@asynccontextmanager
async def lifespan(app):
    if DB.exists():
        # Records from protocol v1 have no key; those nodes must be adopted again.
        records.update({k: v for k, v in json.loads(DB.read_text()).items() if "token" not in v})
    for node_id in records:
        start(node_id)
    azc = AsyncZeroconf(ip_version=IPVersion.V4Only)
    browser = AsyncServiceBrowser(azc.zeroconf, SERVICE, handlers=[on_change])
    releases = asyncio.create_task(watch_releases())
    bluetooth = asyncio.create_task(provision.watch())
    bacnet_task = asyncio.create_task(bac.run(nodes))
    yield
    releases.cancel()
    bluetooth.cancel()
    bacnet_task.cancel()
    await asyncio.gather(bacnet_task, return_exceptions=True)
    for node_id in list(tasks):
        stop(node_id)
    await browser.async_cancel()
    await azc.async_close()


app = FastAPI(lifespan=lifespan)


class Settings(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    interval_s: int = Field(ge=1, le=3600)
    # Kept by the hub only; None leaves the saved value alone.
    location: str | None = Field(None, max_length=40)
    offsets: dict[Annotated[str, Field(pattern=r"^[a-z0-9_]{1,24}$")],
                  Annotated[float, Field(ge=-100000, le=100000, allow_inf_nan=False)]] | None = Field(
        None, max_length=32)


class Units(BaseModel):
    temperature: Literal["C", "F"] = "C"
    pressure: Literal["hPa", "inHg"] = "hPa"
    acceleration: Literal["m/s2", "g"] = "m/s2"


def calibrate(readings, offsets):
    """Add per-reading offsets (metric units) to numeric readings."""
    out = {}
    for key, value in readings.items():
        number = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        out[key] = round(value + offsets[key], 2) if number and key in offsets else value
    return out


@app.get("/api/settings")
def get_settings():
    try:
        return Units(**json.loads(SETTINGS.read_text()))
    except (OSError, ValueError, TypeError):
        return Units()


@app.put("/api/settings")
def put_settings(units: Units):
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.write_text(units.model_dump_json(indent=2))
    tmp.replace(SETTINGS)
    return units


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/nodes")
def nodes():
    out = []
    waiting = provision.nearby()          # asking for Wi-Fi over Bluetooth
    for node_id in sorted(records.keys() | seen.keys() | waiting.keys()):
        if rec := records.get(node_id):
            state = live.get(node_id, {})
            age = time.time() - state["last_data"] if "last_data" in state else None
            if (job := state.get("updating")) and time.time() - job["since"] > UPDATE_TIMEOUT_S:
                finish_update(state, "update timed out")
            fw = state.get("fw")
            update = dict(latest) if fw and latest and fw != latest["version"] else None
            offsets = rec.get("offsets", {})
            out.append({**state, "readings": calibrate(state.get("readings", {}), offsets),
                        "location": rec.get("location", ""), "offsets": offsets,
                        "update": update, "id": node_id, "name": rec["name"],
                        "interval_s": rec["interval_s"], "adopted": True, "host": rec["host"],
                        "status": "updating" if "updating" in state else state.get("status", "offline"),
                        "age_s": age})
            if node_id in waiting and out[-1]["status"] != "online":
                out[-1]["status"] = "wifi setup"
        elif node_id in waiting:
            out.append({"id": node_id, "adopted": False, "status": "wifi setup",
                        "rssi": waiting[node_id]["rssi"]})
        else:
            advert = seen[node_id]
            status = ("needs USB update" if not advert["current"]
                      else "claimed elsewhere" if advert["claimed"] else "new")
            out.append({"id": node_id, "adopted": False, "host": advert["host"], "status": status})
    return out


# PUT and DELETE only for changes: other websites can't send them cross-origin.
@app.put("/api/nodes/{node_id}")
async def put_node(node_id: str, settings: Settings):
    """Adopt a new node, or change the settings of an adopted one."""
    rec, advert = records.get(node_id), seen.get(node_id)
    if not rec and not advert:
        raise HTTPException(404, "unknown node")
    if not rec or live.get(node_id, {}).get("status") == "reset":
        if not advert or advert["claimed"] or not advert["current"]:
            raise HTTPException(409, "node is not available for adoption")
        stop(node_id)
        rec = records[node_id] = {"key": None, "adopted": False,
                                  "host": advert["host"], "port": advert["port"]}
        live[node_id] = {"status": "adopting"}
    changes = settings.model_dump(exclude_none=True)
    if "offsets" in changes:
        changes["offsets"] = {k: v for k, v in changes["offsets"].items() if v}
    rec.update(changes)
    save()
    if link := links.get(node_id):
        await link.send("config", name=rec["name"], interval_s=rec["interval_s"])
    start(node_id)
    return {"ok": True}


@app.delete("/api/nodes/{node_id}")
async def delete_node(node_id: str, force: bool = False):
    if node_id not in records:
        raise HTTPException(404, "unknown node")
    link = links.get(node_id)
    if link:
        await link.send("forget")
        await asyncio.sleep(0.2)
        if node_id in seen:
            seen[node_id]["claimed"] = False   # don't wait for the next advert
    elif not force:
        raise HTTPException(409, "node is offline")
    stop(node_id)
    del records[node_id]
    bac.config.forget_node(node_id)
    live.pop(node_id, None)
    save()
    return {"ok": True}


class Wifi(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    password: str | None = Field(None, max_length=64)    # None: use the remembered one
    remember: bool = False


def saved_wifi():
    try:
        return json.loads(WIFI.read_text())
    except (OSError, ValueError):
        return {}


@app.get("/api/setup")
def setup_info():
    """Never returns the password."""
    return {"error": provision.status["error"], "saved_ssid": saved_wifi().get("ssid")}


@app.put("/api/setup/{node_id}")
async def setup_node(node_id: str, wifi: Wifi):
    """Send Wi-Fi details to a node over Bluetooth."""
    password = wifi.password
    if password is None:
        saved = saved_wifi()
        if saved.get("ssid") != wifi.ssid:
            raise HTTPException(422, "enter the password for this network")
        password = saved["password"]
    # The firmware limits are in bytes.
    if len(wifi.ssid.encode()) > 32 or len(password.encode()) > 64:
        raise HTTPException(422, "network name or password is too long")
    try:
        await provision.send_wifi(node_id, wifi.ssid, password)
    except Exception as error:
        raise HTTPException(502, f"setup failed: {error or type(error).__name__}"[:200])
    if wifi.remember:
        WIFI.touch(mode=0o600)
        WIFI.chmod(0o600)
        WIFI.write_text(json.dumps({"ssid": wifi.ssid, "password": password}))
    return {"ok": True}


@app.delete("/api/setup")
def forget_wifi():
    WIFI.unlink(missing_ok=True)
    return {"ok": True}


class BacnetSettings(BaseModel):
    enabled: bool
    device_id: int = Field(ge=0, le=4194302)
    address: str = Field("", max_length=18)        # "" = detect


class BacnetPoint(BaseModel):
    key: str = Field(max_length=64)
    enabled: bool
    name: str = Field("", max_length=64)
    instance: int | None = Field(None, ge=0, le=4194302)
    units: str | None = Field(None, max_length=40)
    cov: float | None = Field(None, ge=0, le=100000, allow_inf_nan=False)


@app.get("/api/bacnet")
async def bacnet_info():
    data = bac.config.data
    return {"config": {k: data[k] for k in ("enabled", "device_id", "address")},
            "status": bac.status, "points": bac.config.points(nodes())}


@app.put("/api/bacnet")
async def put_bacnet(settings: BacnetSettings):
    address = settings.address.strip()
    if address:
        try:
            if "/" not in address:
                raise ValueError
            ipaddress.IPv4Interface(address)
        except ValueError:
            raise HTTPException(422, "enter the address like 192.168.1.20/24, or leave it blank")
    bac.config.data.update(enabled=settings.enabled, device_id=settings.device_id, address=address)
    bac.config.save()
    return {"ok": True}


@app.put("/api/bacnet/point")
async def put_bacnet_point(change: BacnetPoint):
    point = next((p for p in bac.config.points(nodes()) if p["key"] == change.key), None)
    if not point:
        raise HTTPException(404, "unknown point")
    try:
        bac.config.set_point(point, change.enabled, change.name.strip(), change.instance,
                             change.units, change.cov)
    except ValueError as error:
        raise HTTPException(409, str(error))
    return {"ok": True}


@app.put("/api/nodes/{node_id}/update")
async def update_node(node_id: str):
    """Tell a node to install the latest release."""
    link, state, release = links.get(node_id), live.get(node_id, {}), dict(latest)
    if not link:
        raise HTTPException(409, "node is not online")
    if "updating" in state:
        raise HTTPException(409, "already updating")
    if not release.get("bin") or not release.get("sig"):
        raise HTTPException(409, "the latest release has no signed firmware")
    version = release["version"]
    state["updating"] = {"version": version, "since": time.time()}
    state.pop("update_error", None)
    try:
        if version not in firmware:
            firmware[version] = (await asyncio.to_thread(download, release["bin"], MAX_FIRMWARE),
                                 await asyncio.to_thread(download, release["sig"], 80))
        image, signature = firmware[version]
        await link.send("update", version=version, size=len(image), sig=signature.hex(), port=web_port)
    except (OSError, ValueError) as error:
        finish_update(state, "could not send update")
        raise HTTPException(502, f"could not send update: {error}")
    return {"ok": True}


@app.get("/firmware/{version}")
def get_firmware(version: str):
    if version not in firmware:
        raise HTTPException(404, "unknown firmware")
    return Response(firmware[version][0], media_type="application/octet-stream")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    web_port = args.port
    uvicorn.run(app, host=args.host, port=args.port)
