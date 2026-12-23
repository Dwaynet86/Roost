"""Pretend to be an ESP32 Roost node. Needs the hub's requirements installed."""
import argparse
import asyncio
import json
import random
import socket
import time
from pathlib import Path

from zeroconf import IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

SERVICE = "_roost._tcp.local."
started = time.time()


def local_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("10.255.255.255", 1))   # sends nothing, just picks an interface
        return s.getsockname()[0]


class Node:
    def __init__(self, args):
        self.id, self.ip = args.id, args.ip or local_ip()
        self.file = Path(f"fake_{self.id}.json")     # stands in for flash storage
        if args.reset:
            self.file.unlink(missing_ok=True)
        self.saved = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.busy = False

    def info(self):
        return AsyncServiceInfo(
            SERVICE, f"roost-{self.id}.{SERVICE}", port=self.port,
            addresses=[socket.inet_aton(self.ip)], server=f"roost-{self.id}.local.",
            properties={"id": self.id, "proto": "1",
                        "claimed": "1" if self.saved.get("token") else "0"})

    def store(self):
        self.file.write_text(json.dumps(self.saved))

    async def handle(self, reader, writer):
        if self.busy:
            writer.close()
            return
        self.busy, authed, sender = True, False, None

        async def send(type_, **fields):
            writer.write((json.dumps({"type": type_, **fields}) + "\n").encode())
            await writer.drain()

        async def readings():
            while True:
                await send("data", rssi=random.randint(-70, -40),
                           uptime_s=int(time.time() - started),
                           readings={"temp_c": round(random.uniform(19, 24), 1),
                                     "humidity": random.randint(35, 55)})
                await asyncio.sleep(self.saved.get("interval_s", 10))

        try:
            await send("hello", id=self.id, fw="fake-0.1", proto=1,
                       claimed=bool(self.saved.get("token")))
            while line := await asyncio.wait_for(reader.readline(), 15):
                msg = json.loads(line)
                kind = msg.get("type")
                if kind == "adopt" and not self.saved.get("token"):
                    self.saved = {"token": msg["token"]}
                    self.store()
                    authed = True
                    await send("ack", **{"for": kind})
                    await self.azc.async_update_service(self.info())
                elif kind == "auth" and msg.get("token") == self.saved.get("token"):
                    authed = True
                    await send("ack", **{"for": kind})
                elif kind in ("adopt", "auth"):
                    await send("error", **{"for": kind, "reason": "not allowed"})
                elif not authed:
                    continue
                elif kind == "config":
                    self.saved.update(name=msg["name"], interval_s=msg["interval_s"])
                    self.store()
                    print("config:", msg["name"], msg["interval_s"])
                    await send("ack", **{"for": kind})
                    if sender:
                        sender.cancel()
                    sender = asyncio.create_task(readings())
                elif kind == "ping":
                    await send("pong")
                elif kind == "forget":
                    self.saved = {}
                    self.store()
                    await self.azc.async_update_service(self.info())
                    print("forgotten")
                    break
        except (OSError, ValueError, KeyError, asyncio.TimeoutError):
            pass
        finally:
            if sender:
                sender.cancel()
            writer.close()
            self.busy = False

    async def run(self):
        server = await asyncio.start_server(self.handle, "0.0.0.0", 0, limit=1024)
        self.port = server.sockets[0].getsockname()[1]
        self.azc = AsyncZeroconf(ip_version=IPVersion.V4Only)
        await self.azc.async_register_service(self.info())
        print(f"node {self.id} at {self.ip}:{self.port}")
        try:
            async with server:
                await server.serve_forever()
        finally:
            await self.azc.async_unregister_all_services()
            await self.azc.async_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--id", default="FAKE01")
    parser.add_argument("--ip", help="address to advertise, if auto-detect picks the wrong one")
    parser.add_argument("--reset", action="store_true", help="wipe saved token and config")
    try:
        asyncio.run(Node(parser.parse_args()).run())
    except KeyboardInterrupt:
        pass
