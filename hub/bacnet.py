"""Publish chosen node readings as a read-only BACnet/IP device."""
import asyncio
import ipaddress
import json
import os
import socket
import subprocess
import time

try:
    from bacpypes3.basetypes import EngineeringUnits
    from bacpypes3.errors import ExecutionError
    from bacpypes3.ipv4.app import NormalApplication
    from bacpypes3.local.analog import AnalogInputObject
    from bacpypes3.local.binary import BinaryInputObject
    from bacpypes3.local.device import DeviceObject
    from bacpypes3.pdu import IPv4Address
except ImportError:          # the hub still works without BACnet
    NormalApplication = None

PORT = int(os.environ.get("ROOST_BACNET_PORT", 47808))
DEFAULTS = {"enabled": False, "device_id": 599001, "address": "", "points": {}, "next": {"ai": 1, "bi": 1}}

# reading: (label, default COV increment, {units: (scale, shift)}); the first unit is the default
READINGS = {
    "temp_c": ("Temperature", 0.2, {"degreesCelsius": (1, 0), "degreesFahrenheit": (1.8, 32)}),
    "humidity": ("Humidity", 1, {"percentRelativeHumidity": (1, 0)}),
    "pressure_hpa": ("Pressure", 0.5, {"hectopascals": (1, 0), "kilopascals": (0.1, 0),
                                       "inchesOfMercury": (0.0295299831, 0)}),
    "gas_kohm": ("Gas resistance", 1, {"kilohms": (1, 0)}),
    "lux": ("Light", 5, {"luxes": (1, 0)}),
    "voltage_v": ("Voltage", 0.05, {"volts": (1, 0)}),
    "current_ma": ("Current", 5, {"milliamperes": (1, 0), "amperes": (0.001, 0)}),
    "power_mw": ("Power", 50, {"milliwatts": (1, 0), "watts": (0.001, 0)}),
    **{f"accel_{a}": (f"Accel {a.upper()}", 0.2,
                      {"metersPerSecondPerSecond": (1, 0), "noUnits": (1 / 9.80665, 0)}) for a in "xyz"},
}


def describe(reading):
    """(label, cov, units) for a reading such as temp_c or temp_c_2."""
    if reading == "online":
        return "Online", None, {}
    base, _, number = reading.rpartition("_")
    if not number.isdigit():
        base, number = reading, ""
    label, cov, units = READINGS.get(base, (base, 1, {"noUnits": (1, 0)}))
    return f"{label} {number}".strip(), cov, units


class Config:
    def __init__(self, path):
        self.path = path
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            saved = {}
        self.data = {**json.loads(json.dumps(DEFAULTS)), **saved}

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

    def forget_node(self, node_id):
        points = self.data["points"]
        for key in [k for k in points if k.startswith(node_id + "/")]:
            del points[key]
        self.save()

    def points(self, nodes):
        """Every point that can be published, with its settings filled in."""
        stored, out = self.data["points"], []
        for node in nodes:
            if not node.get("adopted"):
                continue
            prefix = node["id"] + "/"
            readings = list(node.get("readings", {}))
            readings += [k[len(prefix):] for k in stored if k.startswith(prefix)]
            for reading in dict.fromkeys(["online", *readings]):
                key, (label, cov, units) = prefix + reading, describe(reading)
                saved = stored.get(key, {})
                unit = saved.get("units") if saved.get("units") in units else next(iter(units), None)
                scale, shift = units.get(unit, (1, 0))
                value = node.get("readings", {}).get(reading)
                online = node["status"] == "online"
                ok = reading == "online" or (online and isinstance(value, (int, float)))
                if reading == "online":
                    value = online
                elif isinstance(value, (int, float)):
                    value = round(value * scale + shift, 3)
                else:
                    value = None
                out.append({
                    "key": key, "node": node["name"], "reading": label,
                    "kind": "bi" if reading == "online" else "ai",
                    "enabled": saved.get("enabled", False), "instance": saved.get("instance"),
                    "name": saved.get("name", ""), "default_name": f"{node['name']} {label}",
                    "location": node.get("location", ""), "units": unit, "unit_choices": list(units),
                    "cov": saved.get("cov"), "default_cov": None if cov is None else round(cov * scale, 5),
                    "value": value, "ok": ok})
        return out

    def set_point(self, point, enabled, name, instance, units, cov):
        """Save one point's settings. Instance numbers are handed out once and never reused."""
        stored, kind = self.data["points"], point["kind"]
        if units is not None and units not in point["unit_choices"]:
            raise ValueError("those units don't fit this reading")
        others = {k: v for k, v in stored.items() if k != point["key"]}
        taken = {v["instance"] for k, v in others.items() if k.endswith("/online") == (kind == "bi")}
        if instance is None:
            instance = point["instance"]
        if instance is None:
            instance = self.data["next"][kind]
            while instance in taken:
                instance += 1
        if instance in taken:
            raise ValueError(f"instance {instance} is already used")
        if name and any(v.get("name") == name for v in others.values()):
            raise ValueError("that object name is already used")
        self.data["next"][kind] = max(self.data["next"][kind], instance + 1)
        stored[point["key"]] = {"enabled": enabled, "name": name, "instance": instance,
                                "units": units or point["units"], "cov": cov}
        self.save()


def local_address():
    """This machine's main IPv4 address with its prefix, e.g. 192.168.1.20/24."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("10.255.255.255", 1))        # sends nothing, just picks an interface
        ip = s.getsockname()[0]
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, timeout=5, check=True).stdout
        for interface in json.loads(out):
            for info in interface.get("addr_info", []):
                if info.get("local") == ip:
                    return f"{ip}/{info['prefixlen']}"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return f"{ip}/24"


def read_only_app():
    class ReadOnly(NormalApplication):
        async def do_WritePropertyRequest(self, apdu):
            raise ExecutionError(errorClass="property", errorCode="writeAccessDenied")

        async def do_WritePropertyMultipleRequest(self, apdu):
            raise ExecutionError(errorClass="property", errorCode="writeAccessDenied")

    return ReadOnly


class Server:
    def __init__(self, config):
        self.config = config
        self.app = self.running_as = None
        self.objects = {}                   # key -> (shape, object)
        self.status = {"running": False, "error": None, "address": None}

    def stop(self):
        if self.app:
            for _, obj in self.objects.values():
                self.app.delete_object(obj)
            self.app.close()
        self.app = self.running_as = None
        self.objects = {}
        self.status.update(running=False, address=None)

    async def start(self, wanted):
        _, device_id, address = wanted
        address = address or local_address()
        interface = ipaddress.IPv4Interface(address)
        # Fail loudly if the port is taken; the library would only retry quietly.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((str(interface.ip), PORT))
        device = DeviceObject(
            objectIdentifier=("device", device_id), objectName=f"Roost Hub {device_id}",
            vendorIdentifier=999, vendorName="Roost", modelName="Roost Hub", maxApduLengthAccepted=1024,
            segmentationSupported="segmentedBoth", databaseRevision=int(time.time()) % 2**31)
        self.app = read_only_app()(device, IPv4Address(f"{interface.with_prefixlen}:{PORT}"))
        self.running_as = wanted
        self.status.update(running=True, error=None, address=f"{interface.ip}:{PORT}")

    def sync(self, nodes):
        """Make the BACnet objects match the chosen points and their latest values."""
        points = {p["key"]: p for p in self.config.points(nodes) if p["enabled"]}
        changed, names = False, {self.app.device_object.objectName}
        shapes = {}
        for key, p in points.items():
            name = p["name"] or p["default_name"]
            if name in names:
                name = f"{name} ({p['kind'].upper()}{p['instance']})"
            names.add(name)
            cov = p["cov"] if p["cov"] is not None else p["default_cov"]
            shapes[key] = (p["kind"], p["instance"], name, p["units"], cov, p["location"])
        for key, (shape, obj) in list(self.objects.items()):
            if shapes.get(key) != shape:          # remove first, so names and numbers free up
                self.app.delete_object(obj)
                del self.objects[key]
                changed = True
        for key, shape in shapes.items():
            p = points[key]
            if key not in self.objects:
                self.objects[key] = (shape, self.create(shape, p))
                self.app.add_object(self.objects[key][1])
                changed = True
            obj = self.objects[key][1]
            if p["kind"] == "bi":
                value = "active" if p["value"] else "inactive"
            else:
                value = p["value"]                # keep the last value while faulty
            if value is not None and obj.presentValue != value:
                obj.presentValue = value
            fault = [0, 0, 0, 0] if p["ok"] else [0, 1, 0, 0]
            reliability = "noFaultDetected" if p["ok"] else "communicationFailure"
            if list(obj.statusFlags) != fault:
                obj.statusFlags = fault
                obj.reliability = reliability
        if changed:
            self.app.device_object.databaseRevision += 1

    def create(self, shape, p):
        kind, instance, name, units, cov, location = shape
        common = dict(objectName=name, description=location or name, eventState="normal",
                      outOfService=False, statusFlags=[0, 0, 0, 0], reliability="noFaultDetected")
        if kind == "bi":
            return BinaryInputObject(objectIdentifier=("binaryInput", instance), presentValue="inactive",
                                     polarity="normal", activeText="Online", inactiveText="Offline", **common)
        return AnalogInputObject(objectIdentifier=("analogInput", instance), presentValue=p["value"] or 0.0,
                                 units=EngineeringUnits(units), covIncrement=cov, **common)

    async def run(self, get_nodes):
        """Follow the settings and node values once a second."""
        failed = None
        try:
            while True:
                data = self.config.data
                wanted = (True, data["device_id"], data["address"]) if data["enabled"] else None
                try:
                    if wanted != self.running_as:
                        if self.app:
                            self.stop()
                            await asyncio.sleep(0.5)      # let the port close
                        if wanted and not NormalApplication:
                            self.status["error"] = "BACnet support is not installed (pip install bacpypes3)"
                        elif wanted:
                            if failed == wanted:
                                await asyncio.sleep(4)
                            await self.start(wanted)
                        else:
                            self.status["error"] = None
                    if self.app:
                        self.sync(get_nodes())
                    failed = None
                except Exception as error:
                    self.stop()
                    failed = wanted
                    self.status["error"] = f"BACnet stopped: {error or type(error).__name__}"[:200]
                await asyncio.sleep(1)
        finally:
            self.stop()
