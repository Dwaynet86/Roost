# Roost protocol, version 1

## Discovery (mDNS)
Each node advertises `_roost._tcp.local.` with TXT records:

| Key | Value |
|---|---|
| `id` | unique node ID (letters, digits, `-`; up to 32) |
| `claimed` | `0` or `1` |
| `proto` | `1` |

The node updates the advertisement when `claimed` changes.

## Transport
The node is a TCP server, the hub is the client. One JSON object per line, UTF-8,
maximum 1024 bytes per line. One hub connection at a time.

## Messages
| Message | Direction | Fields |
|---|---|---|
| `hello` | node to hub, on connect | `id`, `fw`, `proto`, `claimed` |
| `adopt` | hub to node | `token` (only accepted if unclaimed) |
| `auth` | hub to node | `token` |
| `config` | hub to node | `name`, `interval_s` |
| `data` | node to hub | `readings` (object), `rssi`, `uptime_s` |
| `ack` | node to hub | `for` (message type) |
| `error` | node to hub | `for`, `reason` |
| `ping` / `pong` | hub / node | none |
| `forget` | hub to node | none (erases token and config) |

## Rules
- Until `adopt` or `auth` succeeds, the node ignores everything else.
- The hub pings every 5 s. Either side closes after 15 s of silence.
- The node saves token and config to flash before sending `ack`.
- Physical reset (hold BOOT while running) erases token and config.

## Security
The token travels in plain text. It prevents casual or accidental control, not
someone capturing network traffic. Add encryption before controlling locks or mains relays.
