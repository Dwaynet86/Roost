"""Pretend to be an ESP32 Roost node. Needs the hub's requirements installed."""
import argparse
import asyncio
import hashlib
import hmac
import json
import random
import re
import secrets
import socket
import time
import urllib.request
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from zeroconf import IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

SERVICE = "_roost._tcp.local."
started = time.time()
HEADER = Path(__file__).resolve().parent.parent / "firmware" / "src" / "signing_key.h"


def mac(key, text):
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


def signing_public_key(path):
    if path:
        return Path(path).read_text()
    return "".join(re.findall(r'"([^"]*)"', HEADER.read_text())).replace("\\n", "\n")


def fetch(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=15) as res:
        return res.read()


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
        self.fw = args.fw
        self.saved = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.busy = False
        self.public = signing_public_key(args.pubkey)

    def info(self):
        return AsyncServiceInfo(
            SERVICE, f"roost-{self.id}.{SERVICE}", port=self.port,
            addresses=[socket.inet_aton(self.ip)], server=f"roost-{self.id}.local.",
            properties={"id": self.id, "proto": "2",
                        "claimed": "1" if self.saved.get("key") else "0"})

    def store(self):
        self.file.write_text(json.dumps(self.saved))

    def install(self, peer, msg):
        """Download and verify like the real node, then just remember the version."""
        if not self.public:
            raise ValueError("no signing key in this build")
        image = fetch(f"http://{peer}:{int(msg['port'])}/firmware/{msg['version']}")
        if len(image) != msg["size"]:
            raise ValueError("download failed")
        public = serialization.load_pem_public_key(self.public.encode())
        try:
            public.verify(bytes.fromhex(msg["sig"]), image, ec.ECDSA(hashes.SHA256()))
        except Exception:
            raise ValueError("bad signature")
        self.saved["fw"] = msg["version"]
        self.store()

    async def handle(self, reader, writer):
        if self.busy:
            writer.close()
            return
        self.busy, sender = True, None
        session, sent, received = None, 0, 0
        nonce = secrets.token_hex(16)

        async def send(type_, **fields):
            nonlocal sent
            body = json.dumps({"type": type_, **fields})
            if session:
                body = mac(session, f"n:{sent}:{body}") + " " + body
                sent += 1
            writer.write((body + "\n").encode())
            await writer.drain()

        async def readings():
            while True:
                await send("data", sensors=["FAKE@0x00"], rssi=random.randint(-70, -40),
                           uptime_s=int(time.time() - started),
                           readings={"temp_c": round(random.uniform(19, 24), 1),
                                     "humidity": random.randint(35, 55)})
                await asyncio.sleep(self.saved.get("interval_s", 10))

        try:
            await send("hello", id=self.id, fw=self.saved.get("fw", self.fw), proto=2,
                       claimed=bool(self.saved.get("key")), nonce=nonce)
            while line := await asyncio.wait_for(reader.readline(), 15):
                body = line.decode().rstrip("\n")
                if session:
                    tag, _, body = body.partition(" ")
                    if not hmac.compare_digest(tag, mac(session, f"h:{received}:{body}")):
                        break
                    received += 1
                msg = json.loads(body)
                kind = msg.get("type")
                key = bytes.fromhex(self.saved.get("key", ""))
                if not session and kind == "adopt":
                    if key:
                        await send("error", **{"for": kind, "reason": "not allowed"})
                        continue
                    private = ec.generate_private_key(ec.SECP256R1())
                    peer = ec.EllipticCurvePublicKey.from_encoded_point(
                        ec.SECP256R1(), bytes.fromhex(msg["pub"]))
                    shared = private.exchange(ec.ECDH(), peer)
                    self.saved["key"] = hashlib.sha256(
                        shared + b"roost-v2" + self.id.encode()).hexdigest()
                    self.store()
                    public = private.public_key().public_bytes(
                        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
                    await send("ack", **{"for": kind, "pub": public.hex()})
                    await self.azc.async_update_service(self.info())
                elif not session and kind == "auth":
                    transcript = f"{self.id}:{nonce}:{msg.get('nonce')}"
                    if not key or not hmac.compare_digest(str(msg.get("mac")), mac(key, "hub:" + transcript)):
                        await send("error", **{"for": kind, "reason": "not allowed"})
                        continue
                    await send("ack", **{"for": kind, "mac": mac(key, "node:" + transcript)})
                    session = hmac.new(key, f"session:{nonce}:{msg['nonce']}".encode(),
                                       hashlib.sha256).digest()
                elif not session:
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
                elif kind == "update":
                    await send("ack", **{"for": kind})
                    try:
                        peer = writer.get_extra_info("peername")[0]
                        await asyncio.to_thread(self.install, peer, msg)
                    except (OSError, ValueError) as error:
                        await send("error", **{"for": kind, "reason": str(error)})
                        continue
                    print("updated to", msg["version"])
                    break                      # "reboot"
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
    parser.add_argument("--fw", default="fake-0.2", help="version to report")
    parser.add_argument("--pubkey", help="PEM public key for updates (default: signing_key.h)")
    parser.add_argument("--reset", action="store_true", help="wipe saved key and config")
    try:
        asyncio.run(Node(parser.parse_args()).run())
    except KeyboardInterrupt:
        pass
