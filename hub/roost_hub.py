"""Roost hub: discovers nodes over mDNS, adopts them and serves a status page."""
import argparse
import asyncio
import json
import os
import re
import secrets
import time
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from zeroconf import IPVersion, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

SERVICE = "_roost._tcp.local."
PING_S, TIMEOUT_S = 5, 15
STATIC = Path(__file__).parent / "static"
DB = Path(os.environ.get("ROOST_DB", Path(__file__).parent / "roost_nodes.json"))
VALID_ID = re.compile(r"^[A-Za-z0-9-]{1,32}$")
REPO = os.environ.get("ROOST_REPO", "Dwaynet86/Roost")
RELEASE_CHECK_S = 900       # unauthenticated GitHub allows 60 requests per hour
latest: dict[str, str] = {}        # newest firmware release: version, url

records: dict[str, dict] = {}      # saved: token, name, interval_s, adopted, host, port
seen: dict[str, dict] = {}         # current mDNS adverts
live: dict[str, dict] = {}         # status and last data
tasks: dict[str, asyncio.Task] = {}
writers: dict[str, asyncio.StreamWriter] = {}


def fetch_latest():
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "roost-hub"}
    if token := os.environ.get("GITHUB_TOKEN"):      # only needed for a private repo
        headers["Authorization"] = f"Bearer {token}"
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10) as res:
        release = json.load(res)
    return {"version": release["tag_name"], "url": release["html_url"]}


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


async def send(writer, type_, **fields):
    writer.write((json.dumps({"type": type_, **fields}) + "\n").encode())
    await writer.drain()


async def recv(reader):
    line = await asyncio.wait_for(reader.readline(), TIMEOUT_S)
    if not line:
        raise ConnectionError("node closed the connection")
    msg = json.loads(line)
    if not isinstance(msg, dict):
        raise ValueError("message is not an object")
    return msg


async def expect_ack(reader, for_):
    msg = await recv(reader)
    if msg.get("type") != "ack" or msg.get("for") != for_:
        raise PermissionError(msg.get("reason", f"no ack for {for_}"))


async def ping(writer):
    while True:
        await asyncio.sleep(PING_S)
        await send(writer, "ping")


async def session(node_id):
    """Keep a connection to one node for as long as we hold a record for it."""
    while node_id in records:
        rec, state = records[node_id], live.setdefault(node_id, {})
        writer = pinger = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(rec["host"], rec["port"], limit=4096), 5)
            hello = await recv(reader)
            if hello.get("type") != "hello" or hello.get("id") != node_id:
                raise ValueError("unexpected hello")
            state["fw"] = str(hello.get("fw", ""))[:32]
            if hello.get("claimed"):
                await send(writer, "auth", token=rec["token"])
                await expect_ack(reader, "auth")
            elif not rec["adopted"]:
                await send(writer, "adopt", token=rec["token"])
                await expect_ack(reader, "adopt")
            else:
                state["status"] = "reset"      # wiped since we adopted it
                await asyncio.sleep(PING_S)
                continue
            rec["adopted"] = True
            save()
            await send(writer, "config", name=rec["name"], interval_s=rec["interval_s"])
            await expect_ack(reader, "config")
            writers[node_id] = writer
            state["status"] = "online"
            pinger = asyncio.create_task(ping(writer))
            while True:
                msg = await recv(reader)
                if msg.get("type") == "data" and isinstance(msg.get("readings"), dict):
                    state.update(readings=msg["readings"], rssi=msg.get("rssi"),
                                 uptime_s=msg.get("uptime_s"), last_data=time.time())
        except PermissionError:
            state["status"] = "rejected"
        except (OSError, ValueError, asyncio.TimeoutError):
            state["status"] = "offline"
        finally:
            writers.pop(node_id, None)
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
                     "claimed": props.get("claimed") == "1"}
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
        records.update(json.loads(DB.read_text()))
    for node_id in records:
        start(node_id)
    azc = AsyncZeroconf(ip_version=IPVersion.V4Only)
    browser = AsyncServiceBrowser(azc.zeroconf, SERVICE, handlers=[on_change])
    releases = asyncio.create_task(watch_releases())
    yield
    releases.cancel()
    for node_id in list(tasks):
        stop(node_id)
    await browser.async_cancel()
    await azc.async_close()


app = FastAPI(lifespan=lifespan)


class Settings(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    interval_s: int = Field(ge=1, le=3600)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/nodes")
def nodes():
    out = []
    for node_id in sorted(records.keys() | seen.keys()):
        if rec := records.get(node_id):
            state = live.get(node_id, {})
            age = time.time() - state["last_data"] if "last_data" in state else None
            fw = state.get("fw")
            update = dict(latest) if fw and latest and fw != latest["version"] else None
            out.append({**state, "update": update, "id": node_id, "name": rec["name"],
                        "interval_s": rec["interval_s"], "adopted": True, "host": rec["host"],
                        "status": state.get("status", "offline"), "age_s": age})
        else:
            out.append({"id": node_id, "adopted": False, "host": seen[node_id]["host"],
                        "status": "claimed elsewhere" if seen[node_id]["claimed"] else "new"})
    return out


# PUT and DELETE only for changes: other websites can't send them cross-origin.
@app.put("/api/nodes/{node_id}")
async def put_node(node_id: str, settings: Settings):
    """Adopt a new node, or change the settings of an adopted one."""
    rec, advert = records.get(node_id), seen.get(node_id)
    if not rec and not advert:
        raise HTTPException(404, "unknown node")
    if not rec or live.get(node_id, {}).get("status") == "reset":
        if not advert or advert["claimed"]:
            raise HTTPException(409, "node is not available for adoption")
        stop(node_id)
        rec = records[node_id] = {"token": secrets.token_hex(16), "adopted": False,
                                  "host": advert["host"], "port": advert["port"]}
        live[node_id] = {"status": "adopting"}
    rec.update(settings.model_dump())
    save()
    if writer := writers.get(node_id):
        await send(writer, "config", **settings.model_dump())
    start(node_id)
    return {"ok": True}


@app.delete("/api/nodes/{node_id}")
async def delete_node(node_id: str, force: bool = False):
    if node_id not in records:
        raise HTTPException(404, "unknown node")
    writer = writers.get(node_id)
    if writer:
        await send(writer, "forget")
        await asyncio.sleep(0.2)
        if node_id in seen:
            seen[node_id]["claimed"] = False   # don't wait for the next advert
    elif not force:
        raise HTTPException(409, "node is offline")
    stop(node_id)
    del records[node_id]
    live.pop(node_id, None)
    save()
    return {"ok": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port)
