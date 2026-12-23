# Roost

Our nodes go out around the house and report back to one home base.

Plug-and-play ESP32 sensor nodes with a small Python hub.

Nodes advertise themselves over mDNS. You adopt them from the hub's web page, and
the hub keeps a TCP connection to each one. See [docs/protocol.md](docs/protocol.md).

## Try it (no hardware needed)

Needs Python 3.10+.

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r hub/requirements.txt
python hub/roost_hub.py                 # http://<server>:8000
python tools/fake_node.py --id FAKE01   # second terminal, same venv
```

Click **Adopt**, and fake readings start arriving.

## Notes
- Hub and nodes must be on the same network segment (mDNS). In Docker, use host networking.
- The web page has **no login**. Keep it on a trusted network; never expose it to the internet.
- `hub/roost_nodes.json` holds node tokens. It is git-ignored; back it up.

## Layout
`hub/` Python app, `firmware/` ESP32 code (next), `tools/` fake node, `docs/` protocol.
