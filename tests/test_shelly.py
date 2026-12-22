"""Offline driver tests. No GX, network, requests installation or credentials needed."""
from contextlib import nullcontext
import importlib.util
import json
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("driver", ROOT / "dbus-shelly-3em-smartmeter.py")
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)
COUNT = "/Watchdog/DisconnectCount"
STAMP = "/Watchdog/LastMeasurementTime"
DURATION = "/Watchdog/LastOutageSeconds"
FORWARD, REVERSE = driver.TOTALS


def packet():
    sample = ROOT / "docs" / "shelly3em-status-sample.json"
    return json.loads(sample.read_text(encoding="utf-8"))


class Bus(dict):
    def __init__(self, name, register):
        super().__init__()
        self.name = name
        self.auto = register
        self.registered = False

    def add_path(self, key, initial, writeable, gettextcallback=None):
        assert not self.registered and not writeable and key not in self
        self[key] = initial

    def register(self):
        assert not self.registered and not self.auto
        self.registered = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


class DriverTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.ini = self.root / "config.ini"
        self.path = self.root / "energy-baseline.json"
        template = (ROOT / "config.ini").read_text(encoding="utf-8")
        self.ini.write_text(template.replace("Host =", "Host = example.invalid"), encoding="utf-8")
        self.cfg = driver.Settings(self.ini)
        self.bus = driver.make_bus(self.cfg, Bus)
        self.wd = driver.Watchdog(self.bus, driver.Baseline(self.path, self.cfg), 0)
        self.legacy = {"/Connected": 1, "/Serial": "001122334455", "/Mgmt/ProcessVersion": "legacy",
                       FORWARD: 42.375, REVERSE: 1.25}

    def push(self, t, data=None, wall=None):
        data = packet() if data is None else data
        sample = driver.parse_status(data)
        self.wd.tick(t, driver.Result(t, wall if wall is not None else int(1000+t), sample, ""))

    def test_registration_role_and_initial_state(self):
        self.assertTrue(self.bus.registered)
        self.assertEqual(self.bus.name, "com.victronenergy.pvinverter.http_40")
        self.assertTrue(self.bus["/Mgmt/ProcessVersion"].startswith("1.0 watchdog"))
        self.assertEqual(self.bus["/Connected"], 0)
        self.assertIsNone(self.bus[STAMP])
        self.assertTrue(all(self.bus[k] is None for k in driver.AC_PATHS))
        self.assertEqual(len(set(driver.AC_PATHS)), len(driver.AC_PATHS))

    def test_position_and_grid_role(self):
        self.ini.write_text(self.ini.read_text().replace("Position = 0", "Position = 1"))
        cfg = driver.Settings(self.ini)
        self.assertEqual(driver.make_bus(cfg, Bus)["/Position"], 1)
        self.ini.write_text(self.ini.read_text().replace("pvinverter", "grid"))
        cfg = driver.Settings(self.ini)
        self.assertEqual(driver.make_bus(cfg, Bus).name, "com.victronenergy.grid.http_40")

    def test_legacy_config_without_new_keys(self):
        self.ini.write_text("[DEFAULT]\nAccessType=OnPremise\nRole=pvinverter\nPosition=2\n"
                            "DeviceInstance=40\nCustomName=PV\nLogLevel=ERROR\nSignOfLifeLog=1\n"
                            "[ONPREMISE]\nHost=example.invalid\nUsername=admin\nPassword=100%test")
        cfg = driver.Settings(self.ini)
        self.assertFalse(cfg.invert)
        self.assertEqual(cfg.password, "100%test")
        self.assertEqual(cfg.url, "http://example.invalid/rpc/Shelly.GetStatus")
        self.assertEqual(driver.make_bus(cfg, Bus)["/Position"], 2)

    def test_l1_idle_retains_counter_and_can_resume(self):
        self.push(1)
        self.assertEqual(self.bus["/Ac/L1/Power"], 0)
        self.assertEqual(self.bus["/Ac/L1/Energy/Forward"], 200)
        self.assertEqual(self.bus["/Ac/Power"], 1450)
        d = packet()
        d["em:0"].update(a_act_power=100, total_act_power=1550)
        self.push(2, d)
        self.assertEqual(self.bus["/Ac/L1/Power"], 100)
        self.assertEqual(self.bus["/Ac/Power"], 1550)

    def test_hardware_counters_ignore_poll_interval_and_survive_restart(self):
        d = packet()
        d["emdata:0"]["total_act"] = 4500005
        for t in (0, 0.5, 1, 4, 8):
            d["sys"]["uptime"] += 1
            self.push(t, d)
        self.assertEqual(self.bus[FORWARD], 4500.005)
        self.assertEqual(self.bus[REVERSE], 3.5)
        bus = driver.make_bus(self.cfg, Bus)
        restarted = driver.Watchdog(bus, driver.Baseline(self.path, self.cfg), 9)
        restarted.tick(10, driver.Result(10, 2000, driver.parse_status(d), ""))
        self.assertEqual(bus[FORWARD], self.bus[FORWARD])
        self.assertEqual(bus["/Ac/L2/Energy/Forward"], 2900)

    def test_inversion_swaps_counters_and_power(self):
        v = driver.parse_status(packet(), invert=True).values
        self.assertEqual(v["/Ac/Power"], -1450)
        self.assertEqual(v["/Ac/L3/Power"], -500)
        self.assertEqual(v[FORWARD], 3.5)
        self.assertEqual(v[REVERSE], 4500)
        self.assertEqual(v["/Ac/L2/Energy/Forward"], 2.2)
        self.assertEqual(v["/Ac/L2/Energy/Reverse"], 2900)

    def test_frequencies_optional_and_never_stale(self):
        self.push(1)
        self.assertEqual(self.bus["/Ac/Frequency"], 49.99)
        d = packet()
        d["em:0"]["a_freq"] = None
        self.push(2, d)
        self.assertIsNone(self.bus["/Ac/L1/Frequency"])
        self.assertEqual(self.bus["/Ac/Frequency"], 50)
        del d["em:0"]["b_freq"]
        d["em:0"]["c_freq"] = 0
        self.push(3, d)
        self.assertIsNone(self.bus["/Ac/Frequency"])
        self.assertEqual(self.bus["/Connected"], 1)

    def test_invalid_snapshots_never_publish_partial_values(self):
        self.push(1)
        before = dict(self.bus)
        for group, key, value in [
            ("em:0", "b_voltage", None), ("em:0", "a_act_power", float("nan")),
            ("em:0", "total_act_power", True), ("em:0", "errors", ["power_meter_failure"]),
            ("em:0", "c_errors", ["out_of_range:current"]), ("emdata:0", "total_act", -1),
            ("emdata:0", "c_total_act_energy", float("inf")), ("emdata:0", "total_act_ret", None),
        ]:
            with self.subTest(key=key):
                d = packet()
                d["em:0"]["c_act_power"] = 100
                d[group][key] = value
                with self.assertRaises(ValueError):
                    self.push(2, d)
                self.assertEqual(before, self.bus)
        d = packet()
        del d["em:0"]["b_voltage"]
        with self.assertRaises(KeyError):
            self.push(3, d)
        self.assertEqual(before, self.bus)

    def test_timeout_once_recovery_and_second_outage(self):
        self.push(1)
        for t in (2, 4, 5.99):
            self.wd.tick(t, driver.Result(t, 1000, None, "timeout"))
        self.assertEqual(self.bus["/Connected"], 1)
        self.assertEqual(self.bus["/UpdateIndex"], 1)
        for t in (6, 8, 24, 50):
            self.wd.tick(t)
            self.assertEqual(self.bus[COUNT], 1)
            self.assertEqual(self.bus["/Connected"], 0)
            self.assertTrue(all(self.bus[k] is None for k in driver.AC_PATHS))
            self.assertEqual(self.bus[STAMP], 1001)
        fresh = packet()
        fresh["sys"]["uptime"] += 1
        with self.assertLogs("shelly3em", level="INFO") as messages:
            self.push(51.123, fresh, wall=500)
        self.assertIn("45.123 s (outage #1)", messages.output[0])
        self.assertEqual(self.bus[DURATION], 45.123)
        self.assertEqual(self.bus["/Connected"], 1)
        self.assertEqual(self.bus[STAMP], 500)
        self.assertEqual(self.bus["/UpdateIndex"], 2)
        self.wd.tick(60)
        self.push(66.456)
        self.assertEqual(self.bus[COUNT], 2)
        self.assertEqual(self.bus[DURATION], 6.456)

    def test_offline_start_then_valid_zero_power(self):
        self.wd.tick(10)
        d = packet()
        d["em:0"].update(total_act_power=0, b_act_power=0, c_act_power=0)
        self.push(13, d)
        self.assertEqual(self.bus["/Connected"], 1)
        self.assertEqual(self.bus["/Ac/Power"], 0)
        self.assertEqual(self.bus[COUNT], 0)
        self.assertIsNone(self.bus[DURATION])

    def test_duplicate_status_and_rollover(self):
        self.bus["/UpdateIndex"] = 255
        self.push(1)
        self.assertEqual(self.bus["/UpdateIndex"], 0)
        self.push(2)
        self.push(6)
        self.assertEqual(self.bus["/Connected"], 0)
        d = packet()
        d["sys"]["uptime"] += 1
        self.push(7, d)
        self.assertEqual(self.bus["/UpdateIndex"], 1)
        self.assertEqual(self.bus["/Connected"], 1)

    def test_late_packet_and_wrong_meter(self):
        self.push(0)
        d = packet()
        d["sys"]["mac"] = "1234567890AB"
        self.push(3, d)
        self.wd.tick(7, driver.Result(2, 1002, driver.parse_status(packet()), ""))
        self.assertEqual(self.bus["/Connected"], 0)
        self.assertEqual(self.bus[STAMP], 1000)

    def test_existing_totals_continue_after_migration_and_restart(self):
        sample = driver.parse_status(packet())
        driver.prepare_upgrade(self.path, self.cfg, sample, self.legacy.__getitem__)
        with self.assertRaises(FileExistsError):
            driver.prepare_upgrade(self.path, self.cfg, sample, self.legacy.__getitem__)
        initial = driver.Baseline(self.path, self.cfg).apply(sample)
        for key in driver.TOTALS:
            self.assertAlmostEqual(initial[key], self.legacy[key])
        d = packet()
        d["emdata:0"]["total_act"] += 1500
        d["emdata:0"]["total_act_ret"] += 100
        restart = driver.Baseline(self.path, self.cfg).apply(driver.parse_status(d))
        self.assertAlmostEqual(restart[FORWARD], 43.875)
        self.assertAlmostEqual(restart[REVERSE], 1.35)
        self.assertEqual(restart["/Ac/L1/Energy/Forward"], 200)

    def test_migration_refuses_other_device_invalid_totals_and_identity_change(self):
        sample = driver.parse_status(packet())
        for key, invalid in [("/Serial", "000000000001"), (FORWARD, []), ("/Connected", 0)]:
            old = dict(self.legacy)
            old[key] = invalid
            with self.assertRaises(ValueError):
                driver.prepare_upgrade(self.path, self.cfg, sample, old.__getitem__)
            self.assertFalse(self.path.exists())
        driver.prepare_upgrade(self.path, self.cfg, sample, self.legacy.__getitem__)
        with self.assertRaises(ValueError):
            driver.Baseline(self.path, self.cfg).apply(sample._replace(serial="000000000000"))
        self.cfg.invert = True
        with self.assertRaises(ValueError):
            driver.Baseline(self.path, self.cfg)

    def test_http_failure_and_invalid_json(self):
        session = Mock()
        response = Mock(status_code=401)
        session.get.return_value = nullcontext(response)
        with self.assertRaisesRegex(ValueError, "HTTP 401"):
            driver.fetch(session, self.cfg)
        response.status_code = 200
        response.json.side_effect = ValueError("invalid")
        with self.assertRaises(ValueError):
            driver.fetch(session, self.cfg)
        session.get.assert_called_with(self.cfg.url, timeout=(1.5, 2.0), allow_redirects=False)

    def test_missing_counter_reported_by_name(self):
        response = Mock(status_code=200)
        data = packet()
        del data["emdata:0"]["total_act_ret"]
        response.json.return_value = data
        session = Mock()
        session.get.return_value = nullcontext(response)
        with self.assertRaisesRegex(ValueError, "Missing Shelly field: total_act_ret"):
            driver.fetch(session, self.cfg)

    def test_unit_formatting(self):
        values = driver.parse_status(packet()).values
        for key in driver.AC_PATHS:
            self.assertEqual(driver.format_ac(key, None), "---")
            self.assertIn(" ", driver.format_ac(key, values[key]))
        self.assertEqual(driver.format_ac(FORWARD, 42.375), "42.375 kWh")
        self.assertEqual(driver.format_ac("/Ac/Frequency", 49.99), "49.99 Hz")

    def test_preview_reads_once_without_writes_or_dbus(self):
        session = Mock()
        response = Mock(status_code=200)
        response.json.return_value = packet()
        session.get.return_value = nullcontext(response)
        with patch.object(driver, "request_session", return_value=nullcontext(session)), \
                patch.object(driver, "gx_dependencies", side_effect=AssertionError), \
                patch.object(driver.sys, "argv", ["driver", "--config", str(self.ini), "--check"]), \
                patch("builtins.print") as output:
            driver.main()
            output.assert_any_call("Hardware", FORWARD, 4500.0, "kWh")
        session.get.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [self.ini])

    def test_preflight_has_no_network_or_service_side_effects(self):
        session = Mock()
        with patch.object(driver, "request_session", return_value=nullcontext(session)), \
                patch.object(driver, "gx_dependencies") as deps, \
                patch.object(driver.sys, "argv", ["driver", "--config", str(self.ini), "--verify-install"]):
            driver.main()
        deps.assert_called_once()
        session.get.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [self.ini])

    def test_stalled_worker_is_independent_of_watchdog(self):
        self.push(0)
        entered, release, stop = threading.Event(), threading.Event(), threading.Event()
        results = queue.Queue(maxsize=1)

        def get(session, cfg):
            entered.set()
            release.wait(3)
            raise TimeoutError()

        with patch.object(driver, "request_session", return_value=nullcontext(None)), \
                patch.object(driver, "fetch", side_effect=get):
            worker = threading.Thread(target=driver.poll_http, args=(self.cfg, results, stop))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.wd.tick(5)
                self.assertTrue(worker.is_alive())
                self.assertEqual(self.bus["/Connected"], 0)
                self.assertEqual(self.bus[COUNT], 1)
            finally:
                stop.set()
                release.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results.get_nowait().error, "TimeoutError")


if __name__ == "__main__":
    unittest.main()
