# Roost protocol, version 2

## Discovery (mDNS)
Each node advertises `_roost._tcp.local.` with TXT records:

| Key | Value |
|---|---|
| `id` | unique node ID (letters, digits, `-`; up to 32) |
| `claimed` | `0` or `1` |
| `proto` | `2` |

The node updates the advertisement when `claimed` changes.

## Transport
The node is a TCP server, the hub is the client. One JSON object per line, UTF-8,
maximum 1024 bytes per line. One hub connection at a time.

## Messages
| Message | Direction | Fields |
|---|---|---|
| `hello` | node to hub, on connect | `id`, `fw`, `proto`, `claimed`, `nonce` (16 random bytes, hex) |
| `adopt` | hub to node | `pub` (hub's ephemeral P-256 key, 65 bytes, hex); only if unclaimed |
| `auth` | hub to node | `nonce`, `mac` |
| `config` | hub to node | `name`, `interval_s` |
| `data` | node to hub | `readings` (object), `sensors` (e.g. `BME280@0x76`), `rssi`, `uptime_s` |
| `update` | hub to node | `version`, `size`, `sig` (hex), `port` |
| `ack` | node to hub | `for`; plus `pub` for `adopt`, `mac` for `auth` |
| `error` | node to hub | `for`, `reason` |
| `ping` / `pong` | hub / node | none |
| `forget` | hub to node | none (erases key and config) |

## Keys and authentication
All MACs are HMAC-SHA256, written as lowercase hex.

1. **Adopt:** ECDH on P-256. Both sides compute `K = SHA256(shared_x || "roost-v2" || id)`.
2. **Auth:** with `t = id:node_nonce:hub_nonce`, the hub sends `HMAC(K, "hub:" + t)` and the
   node answers `HMAC(K, "node:" + t)`.
3. **Session key:** `S = HMAC(K, "session:" + node_nonce + ":" + hub_nonce)`.
4. After the auth `ack`, every line is `<mac> <json>`, where `mac = HMAC(S, dir:seq:json)`,
   `dir` is `h` or `n`, and `seq` counts from 0 in each direction. A bad MAC closes the connection.

## Updates
The node downloads `http://<hub>:<port>/firmware/<version>`, where `<hub>` is the address of the
authenticated connection. It switches to the new image only if `sig` (ECDSA P-256 over SHA-256)
matches the public key built into its firmware. It restarts and reports the new `fw`.

## Readings
`temp_c`, `humidity`, `pressure_hpa`, `gas_kohm`, `lux`, `accel_x/y/z` (m/s²), `voltage_v`,
`current_ma`, `power_mw`. A second sensor with the same measurement adds `_2`, `_3`...

## Rules
- Until authentication succeeds, the node only accepts `adopt` and `auth`.
- The hub pings every 5 s. Either side closes after 15 s of silence.
- The node saves the key to flash before acknowledging `adopt`.
- Physical reset (hold BOOT while running) erases key, config and Wi-Fi.

## Bluetooth Wi-Fi setup
A node with no usable Wi-Fi advertises as `roost-<id>` with service
`6f9a0001-7b1e-4c1a-9d3e-526f6f737400`. Characteristics share that UUID, ending `...0002` to `...0004` in
the first group:

| UUID | Name | Use |
|---|---|---|
| `6f9a0002` | key | hub writes its P-256 public key, then reads the node's |
| `6f9a0003` | wifi | hub writes IV (12) + ciphertext + tag (16) |
| `6f9a0004` | status | `idle`, `working`, `ready`, `ok` or `error: ...` |

`K = SHA256(shared_x || "roost-v2" || id)`, key = `HMAC(K, "ble-wifi")`. The payload is
`{"ssid":..., "password":...}` under AES-256-GCM with the node ID as additional data.

Neither side is authenticated: a fake device posing as a new node could receive the password
if you click **Set up** on it.

## Limits
- Messages are authenticated, **not encrypted**: readings and names are visible on the network.
- Adoption is not authenticated: an attacker actively impersonating a device at that moment
  could intercept it.
- Signing does not stop installing an older signed release.
