#!/usr/bin/env python3
"""Shelly Pro 3EM for Venus OS, based on funkmaster86 and fabian-lauer."""

import argparse
import configparser
import json
import logging
from logging.handlers import RotatingFileHandler
import math
from pathlib import Path
import queue
import re
import sys
import threading
import time
from typing import NamedTuple

VERSION = "1.0"
ROOT = Path(__file__).resolve().parent
VELIB = "/opt/victronenergy/dbus-systemcalc-py/ext/velib_python"
LOG_DIR = Path("/var/log/dbus-shelly-pro-3em-smartmeter")
TIMEOUT = 5.0
INTERVAL = 0.5
LOG = logging.getLogger("shelly3em")
DIRECTIONS = ("Forward", "Reverse")
TOTALS = tuple("/Ac/Energy/" + d for d in DIRECTIONS)
PHASES = tuple(zip("abc", ("L1", "L2", "L3")))
PHASE_FIELDS = ("Voltage", "Current", "Power", "Frequency", "Energy/Forward", "Energy/Reverse")
AC_PATHS = ("/Ac/Power", "/Ac/Frequency") + TOTALS + tuple(
    "/Ac/" + line + "/" + field for _, line in PHASES for field in PHASE_FIELDS
)


class Settings:
    def __init__(self, path):
        ini = configparser.ConfigParser(interpolation=None)
        with path.open(encoding="utf-8-sig") as src:
            ini.read_file(src)
        cfg, local = ini["DEFAULT"], ini["ONPREMISE"]
        if cfg.get("AccessType", "OnPremise") != "OnPremise":
            raise ValueError("AccessType must be OnPremise")
        self.role = cfg.get("Role", "pvinverter").lower()
        self.instance = cfg.getint("DeviceInstance", 40)
        self.position = cfg.getint("Position", 0)
        if self.role not in ("pvinverter", "grid") or self.position not in (0, 1, 2):
            raise ValueError("Check Role and Position")
        if not 0 <= self.instance <= 255:
            raise ValueError("Check DeviceInstance")
        self.name = cfg.get("CustomName", "Shelly Pro 3EM")
        self.service = "com.victronenergy.%s.http_%02d" % (self.role, self.instance)
        self.invert = cfg.getboolean("InvertPower", False)
        self.loglevel = cfg.get("LogLevel", "INFO").upper()
        if self.loglevel not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ValueError("Check LogLevel")
        self.heartbeat = cfg.getint("SignOfLifeLog", 0)
        host = local.get("Host", "")
        if not re.fullmatch(r"[a-zA-Z0-9._-]+(?::[0-9]{1,5})?", host):
            raise ValueError("Set Host to the local Shelly IP or hostname in config.ini")
        self.url = "http://" + host + "/rpc/Shelly.GetStatus"
        self.user = local.get("Username") or "admin"
        self.password = local.get("Password", "")


class Sample(NamedTuple):
    serial: str
    uptime: object
    values: dict


def number(value, name, minimum=None):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or (minimum is not None and value < minimum)):
        raise ValueError("Invalid " + name)
    return float(value)


def serial(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{12}", value):
        raise ValueError("Invalid Shelly serial")
    return value.upper()


def parse_status(status, invert=False):
    """Validate a whole three-phase snapshot before any D-Bus update."""
    sysinfo, em, energy = status["sys"], status["em:0"], status["emdata:0"]
    mac = serial(sysinfo["mac"])
    if "code" in status or energy.get("errors"):
        raise ValueError("Shelly RPC or energy counter error")
    faults = em.get("errors") or []
    if any(f != "phase_sequence" for f in faults):
        raise ValueError("Shelly metering fault")
    sign = -1 if invert else 1
    values = {"/Ac/Power": sign * number(em["total_act_power"], "total_act_power")}

    def counters(prefix, forward, reverse):
        keys = (reverse, forward) if invert else (forward, reverse)
        for direction, key in zip(DIRECTIONS, keys):
            values[prefix + "/Energy/" + direction] = number(energy[key], key, 0) / 1000.0

    counters("/Ac", "total_act", "total_act_ret")
    frequencies = []
    for phase, line in PHASES:
        if em.get(phase + "_errors"):
            raise ValueError("Shelly channel error on " + line)
        prefix = "/Ac/" + line
        values[prefix + "/Voltage"] = number(em[phase + "_voltage"], line + " voltage", 0)
        values[prefix + "/Current"] = number(em[phase + "_current"], line + " current", 0)
        values[prefix + "/Power"] = sign * number(em[phase + "_act_power"], line + " power")
        counters(prefix, phase + "_total_act_energy", phase + "_total_act_ret_energy")
        hz = em.get(phase + "_freq")
        hz = float(hz) if type(hz) in (float, int) and 40 <= hz <= 70 else None
        values[prefix + "/Frequency"] = hz
        if hz is not None:
            frequencies.append(hz)
    # First available phase in L1, L2, L3 order. Never synthesize a nominal 50 Hz.
    values["/Ac/Frequency"] = frequencies[0] if frequencies else None
    return Sample(mac, sysinfo.get("uptime"), values)


def request_session(cfg):
    import requests
    from requests.auth import HTTPDigestAuth

    session = requests.Session()
    session.trust_env = False
    if cfg.password:
        session.auth = HTTPDigestAuth(cfg.user, cfg.password)
    return session


def fetch(session, cfg):
    with session.get(cfg.url, timeout=(1.5, 2.0), allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError("HTTP %d" % response.status_code)
        try:
            return parse_status(response.json(), cfg.invert)
        except KeyError as exc:
            raise ValueError("Missing Shelly field: " + str(exc.args[0])) from exc


class Result(NamedTuple):
    received: float
    wall: int
    sample: object
    error: str


def poll_http(cfg, results, stop):
    """One HTTP request at a time. Never call D-Bus or GLib from this thread."""
    with request_session(cfg) as session:
        while not stop.is_set():
            start = time.monotonic()
            try:
                sample = fetch(session, cfg)
                if time.monotonic() - start >= TIMEOUT:
                    raise TimeoutError("Late response")
                reason = ""
            except Exception as exc:
                # A bad device response must not terminate the worker. Never log the body.
                sample = None
                reason = type(exc).__name__
                if type(exc) is ValueError and str(exc).startswith(("HTTP ", "Missing Shelly", "Invalid ", "Shelly ")):
                    reason = str(exc)
            result = Result(time.monotonic(), int(time.time()), sample, reason)
            try:
                results.put(result, timeout=INTERVAL)
            except queue.Full:
                pass  # The main loop rejects old samples if it falls behind.
            stop.wait(max(0.1, INTERVAL - (time.monotonic() - start)))


class Baseline:
    """Optional one-time bridge from the old process counters to hardware deltas."""

    def __init__(self, path, cfg):
        self.mac = None
        self.offset = {}
        if path.exists():
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["service"] != cfg.service or record["invert"] != cfg.invert:
                raise ValueError("Energy baseline does not match Role, DeviceInstance or InvertPower")
            self.mac = serial(record["serial"])
            self.offset = {key: number(record["offset"][key], key) for key in TOTALS}

    def apply(self, sample):
        if self.mac is not None and sample.serial != self.mac:
            raise ValueError("Unexpected meter for energy baseline")
        values = sample.values.copy()
        for key, offset in self.offset.items():
            value = values[key] + offset
            if value < -1e-8:
                raise ValueError("Hardware counter below migration baseline")
            values[key] = max(0.0, value)
        return values


def prepare_upgrade(path, cfg, sample, read):
    """Capture only the two legacy totals while the old service still runs."""
    if cfg.invert or read("/Connected") != 1 or serial(str(read("/Serial"))) != sample.serial:
        raise ValueError("Need the same connected meter and original polarity")
    if str(read("/Mgmt/ProcessVersion")).startswith("1.0 watchdog"):
        raise ValueError("Already running watchdog 1.0")
    offset = {}
    for key in TOTALS:
        value = read(key)
        if isinstance(value, (bool, str)) or not isinstance(value, (int, float)):
            raise ValueError("Cannot read legacy total")
        offset[key] = number(float(value), key, 0) - sample.values[key]
    record = dict(service=cfg.service, serial=sample.serial, invert=cfg.invert, offset=offset)
    with path.open("x", encoding="utf-8") as dest:
        json.dump(record, dest, indent=2)
        dest.write("\n")
    print("Saved baseline. Keep energy-baseline.json with config.ini across upgrades.")


def format_ac(path, value):
    if value is None:
        return "---"
    formats = {"Power": "%.1f W", "Voltage": "%.1f V", "Current": "%.3f A",
               "Frequency": "%.2f Hz", "Forward": "%.3f kWh", "Reverse": "%.3f kWh"}
    return formats[path.rsplit("/", 1)[-1]] % value


def make_bus(cfg, factory):
    bus = factory(cfg.service, register=False)
    metadata = {
        "/Mgmt/ProcessName": str(Path(__file__).resolve()),
        "/Mgmt/ProcessVersion": VERSION + " watchdog, Python " + sys.version.split()[0],
        "/Mgmt/Connection": "Shelly Pro 3EM HTTP",
        "/DeviceInstance": cfg.instance,
        "/ProductId": 0xA144 if cfg.role == "pvinverter" else 45069,
        "/DeviceType": 345, "/ProductName": "Shelly 3EM", "/CustomName": cfg.name,
        "/HardwareVersion": 0, "/FirmwareVersion": 0, "/Serial": None,
        "/Connected": 0, "/Role": cfg.role, "/Position": cfg.position,
        "/PositionIsAdjustable": 0, "/IsGenericEnergyMeter": 1, "/UpdateIndex": 0,
        "/Watchdog/DisconnectCount": 0, "/Watchdog/LastMeasurementTime": None,
        "/Watchdog/LastOutageSeconds": None,
        "/Ac/Voltage": None, "/Ac/Current": None, "/Latency": None,
    }
    for key, value in metadata.items():
        bus.add_path(key, value, writeable=False)
    for key in AC_PATHS:
        bus.add_path(key, None, writeable=False, gettextcallback=format_ac)
    bus.register()
    return bus


class Watchdog:
    def __init__(self, bus, baseline, start):
        self.bus = bus
        self.baseline = baseline
        self.last = None
        self.deadline = start + TIMEOUT
        self.offline_since = None
        self.count = 0
        self.reason = "waiting for first sample"

    def expire(self, now):
        if now < self.deadline or self.offline_since is not None:
            return
        if self.last is not None:
            self.count += 1
        self.offline_since = now
        LOG.warning("Shelly offline after %.0f s without fresh data (%s)", TIMEOUT, self.reason)
        self.invalidate()

    def invalidate(self):
        with self.bus as out:
            out["/Connected"] = 0
            out["/Watchdog/DisconnectCount"] = self.count
            for key in AC_PATHS:
                out[key] = None

    def tick(self, now, result=None):
        if result is None or now - result.received >= TIMEOUT:
            self.expire(now)
            return
        sample = result.sample
        if sample is None:
            self.reason = result.error
        elif self.last is not None and sample.serial != self.last.serial:
            self.reason = "meter identity changed"
        elif sample.uptime is not None and sample == self.last:
            # One-second uptime resolution. Constant watts with advancing uptime are valid.
            self.reason = "repeated status"
        else:
            try:
                values = self.baseline.apply(sample)
            except ValueError as exc:
                self.reason = str(exc)
            else:
                self.expire(result.received)
                self.publish(result, values)
                return
        self.expire(now)

    def publish(self, result, values):
        recovered = self.offline_since is not None and self.last is not None
        if recovered:
            duration = round(max(0, result.received - self.offline_since), 3)
        with self.bus as out:
            out["/Serial"] = result.sample.serial
            for key, value in values.items():
                out[key] = value
            out["/Watchdog/LastMeasurementTime"] = result.wall
            if recovered:
                out["/Watchdog/LastOutageSeconds"] = duration
            out["/UpdateIndex"] = (out["/UpdateIndex"] + 1) % 256
            out["/Connected"] = 1
        if recovered:
            LOG.info("Shelly connection restored after %.3f s (outage #%d)", duration, self.count)
        elif self.last is None:
            LOG.info("First Shelly measurement received")
        self.last = result.sample
        self.deadline = result.received + TIMEOUT
        self.offline_since = None
        self.reason = "no reply"


def gx_dependencies():
    import inspect
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib
    sys.path.insert(0, VELIB)
    from vedbus import VeDbusService

    if ("register" not in inspect.signature(VeDbusService).parameters
            or not hasattr(VeDbusService, "__enter__") or not hasattr(VeDbusService, "register")):
        raise ValueError("Update Venus OS: missing delayed registration or grouped D-Bus updates")
    return DBusGMainLoop, GLib, VeDbusService


def run_service(cfg, baseline):
    DBusGMainLoop, GLib, VeDbusService = gx_dependencies()
    DBusGMainLoop(set_as_default=True)
    bus = make_bus(cfg, VeDbusService)
    watchdog = Watchdog(bus, baseline, time.monotonic())
    loop = GLib.MainLoop()
    stop = threading.Event()
    results = queue.Queue(maxsize=1)
    worker = threading.Thread(target=poll_http, args=(cfg, results, stop), daemon=True)

    def tick():
        try:
            try:
                result = results.get_nowait()
            except queue.Empty:
                result = None
            watchdog.tick(time.monotonic(), result)
            if not worker.is_alive():
                raise RuntimeError("HTTP worker stopped")
        except Exception:
            # A callback exception must not leave a registered but permanently frozen service.
            LOG.exception("Stopping Shelly service for supervised restart")
            loop.quit()
            return False
        return True

    def heartbeat():
        LOG.info("Shelly connected=%s outages=%d index=%d",
                 bus["/Connected"], watchdog.count, bus["/UpdateIndex"])
        return True

    GLib.timeout_add(100, tick)
    if cfg.heartbeat > 0:
        GLib.timeout_add_seconds(60 * cfg.heartbeat, heartbeat)
    LOG.info("Shelly watchdog %s started as %s, position %d", VERSION, cfg.service, cfg.position)
    worker.start()
    try:
        loop.run()
    finally:
        stop.set()
        watchdog.invalidate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Read one sample without publishing")
    mode.add_argument("--verify-install", action="store_true", help="Check GX libraries and config offline")
    mode.add_argument("--prepare-upgrade", action="store_true", help="Bridge the old totals once")
    parser.add_argument("--config", type=Path, default=ROOT / "config.ini")
    args = parser.parse_args()
    cfg = Settings(args.config)
    path = args.config.parent / "energy-baseline.json"
    if args.verify_install:
        Baseline(path, cfg)
        gx_dependencies()
        with request_session(cfg):
            pass
        print("Shelly", VERSION, "configuration and libraries OK:", cfg.service)
        return
    if args.check or args.prepare_upgrade:
        with request_session(cfg) as session:
            sample = fetch(session, cfg)
        if args.check:
            values = Baseline(path, cfg).apply(sample)
            print("Watchdog", VERSION, cfg.service, "position", cfg.position)
            for key in TOTALS:
                print("Hardware", key, sample.values[key], "kWh")
            for key in sorted(values):
                print(key, values[key])
        else:
            import dbus
            bus = dbus.SystemBus()

            def read(key):
                proxy = bus.get_object(cfg.service, key, introspect=False)
                return proxy.GetValue(dbus_interface="com.victronenergy.BusItem", timeout=3)

            prepare_upgrade(path, cfg, sample, read)
        return

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = RotatingFileHandler(str(LOG_DIR / "current.log"), maxBytes=200000, backupCount=5)
    logging.basicConfig(level=cfg.loglevel, format="%(asctime)s - %(levelname)s - %(message)s",
                        handlers=[log, logging.StreamHandler()])
    run_service(cfg, Baseline(path, cfg))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Never echo config lines or request URLs that might contain credentials.
        message = str(error) if type(error) is ValueError else type(error).__name__
        if isinstance(error, ModuleNotFoundError):
            message = "Python module missing: " + str(error.name)
        LOG.error("Shelly driver stopped: %s", message)
        sys.exit(1)
