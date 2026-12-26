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

## Run at boot (systemd)
Edit the user and paths in `deploy/roost.service` if needed, then:

```sh
sudo cp deploy/roost.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now roost
journalctl -u roost -f      # logs; Ctrl+C to leave
```

After `git pull`: `sudo systemctl restart roost`.

## BACnet
Turn on **Settings → BACnet/IP**, then tick points on the **BACnet** page. The hub becomes one
read-only BACnet/IP device (UDP 47808): readings are Analog Inputs and each node's online state is a
Binary Input. Points of an offline node report a fault. Change-of-value subscriptions work.
Instance numbers are saved in `hub/roost_bacnet.json` and never reused; forgetting a node removes
its points. BACnet has no authentication, so keep it on a trusted network.

## Bluetooth setup
New nodes within Bluetooth range show up as **wifi setup**. The hub needs Bluetooth enabled and its
user in the `bluetooth` group (`sudo usermod -aG bluetooth dietpi`). "Remember on the hub" stores the
Wi-Fi password in plain text in `hub/roost_wifi.json`, readable only by that user. The dashboard has
no login, so anyone on your network can use a remembered password to set up a node.

## Settings
The **Settings** page picks display units. **Edit** on a node sets its location and calibration
offsets. The hub applies these, so nodes keep sending metric values and need no update.

## Firmware updates
The hub checks this repo's latest GitHub release every 15 minutes and marks any node whose
version differs with an arrow. Click it to install the release over Wi-Fi (signed releases only;
see [firmware/README.md](firmware/README.md)). Set `ROOST_REPO=owner/name` for a fork, and
`GITHUB_TOKEN` (read access) if the repo is private.

## Notes
- Hub and nodes must be on the same network segment (mDNS). In Docker, use host networking.
- The web page has **no login**. Keep it on a trusted network; never expose it to the internet.
- `hub/roost_nodes.json` holds node keys. It is git-ignored; back it up.

## Layout
`hub/` Python app, `firmware/` ESP32 code, `tools/` fake node, `docs/` protocol.
