"""Unit tests for probe parsing and the room rule. Run: python -m unittest discover tests"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import girdish  # noqa: E402

LINUX = """os=Linux
hostname=m3
cores=2
load=0.50 0.20 0.10
mem_total_kb=3880000
mem_available_kb=3250000
uptime_s=731520
temp_c=60
disk_total_kb=57566000
disk_free_kb=26000000
claude_sessions=1
codex_sessions=0
"""

LIMITS = dict(girdish.DEFAULT_LIMITS)


def machine(name, cores, load1, mem_gb, online=True):
    return girdish.add_room({"name": name, "address": name, "online": online, "cores": cores,
                             "load": [load1, 0, 0], "mem_available_gb": mem_gb}, LIMITS)


class ParseProbe(unittest.TestCase):
    def test_linux(self):
        m = girdish.parse_probe(LINUX)
        self.assertEqual(m["cores"], 2)
        self.assertEqual(m["load"], [0.5, 0.2, 0.1])
        self.assertEqual(m["mem_available_gb"], 3.1)
        self.assertEqual(m["temp_c"], 60)
        self.assertEqual(m["uptime_hours"], 203.2)
        self.assertEqual(m["agent_sessions"], {"claude": 1, "codex": 0})

    def test_missing_and_garbled_values_become_none(self):
        m = girdish.parse_probe("os=Darwin\ncores=8\nload=\nmem_total_kb=abc\n")
        self.assertEqual(m["cores"], 8)
        self.assertIsNone(m["load"])
        self.assertIsNone(m["mem_total_gb"])
        self.assertIsNone(m["temp_c"])
        self.assertEqual(m["agent_sessions"], {"claude": 0, "codex": 0})


WINDOWS = """os=Windows
hostname=OLD-LAPTOP
cores=4
load=1.2 1.2 1.2
mem_total_kb=8000000
mem_available_kb=4194304
uptime_s=7200
disk_total_kb=250000000
disk_free_kb=100000000
claude_sessions=0
codex_sessions=1
""".replace("\n", "\r\n")  # PowerShell over SSH ends lines with CRLF


class ParseWindows(unittest.TestCase):
    def test_windows_output_with_crlf(self):
        m = girdish.parse_probe(WINDOWS)
        self.assertEqual(m["os"], "Windows")
        self.assertEqual(m["load"], [1.2, 1.2, 1.2])
        self.assertEqual(m["mem_available_gb"], 4.0)
        self.assertIsNone(m["temp_c"])
        self.assertEqual(m["agent_sessions"], {"claude": 0, "codex": 1})


class Room(unittest.TestCase):
    def test_room_needs_low_load_and_free_memory(self):
        self.assertTrue(machine("a", 4, 1.0, 4)["has_room"])
        self.assertFalse(machine("busy", 4, 3.5, 4)["has_room"])
        self.assertFalse(machine("full", 4, 0.1, 0.5)["has_room"])
        self.assertFalse(machine("off", 4, 0, 4, online=False)["has_room"])
        full_disk = girdish.add_room({"name": "d", "address": "d", "online": True, "cores": 4,
                                      "load": [0, 0, 0], "mem_available_gb": 4, "disk_free_gb": 0.5}, LIMITS)
        self.assertFalse(full_disk["has_room"])

    def test_free_cores_are_the_idle_cores(self):
        self.assertEqual(machine("a", 4, 1.0, 4)["free_cores"], 3.0)
        self.assertEqual(machine("a", 2, 0.0, 4)["free_cores"], 2.0)


class Pick(unittest.TestCase):
    def setUp(self):
        self.status = {"machines": [machine("small", 2, 0.2, 3), machine("big", 8, 1.0, 12),
                                    machine("busy", 8, 7.9, 12)]}
        names = ["small", "big", "busy", "win"]
        configured = {"machines": [{"name": n, "address": n} for n in names], "limits": LIMITS}
        original = girdish.load_config
        girdish.load_config = lambda: configured
        self.addCleanup(setattr, girdish, "load_config", original)

    def test_picks_the_machine_with_most_room(self):
        self.assertEqual(girdish.pick(self.status)["machine"], "big")

    def test_respects_what_the_work_needs(self):
        self.assertEqual(girdish.pick(self.status, cores=1, mem_gb=2)["machine"], "big")
        # An idle 2-core laptop can take work that needs both its cores.
        self.assertEqual(girdish.pick({"machines": [machine("small", 2, 0.0, 3)]}, cores=2)["machine"], "small")
        busy = girdish.pick(self.status, cores=8)
        self.assertIsNone(busy["machine"])
        self.assertIn("none has", busy["reason"])
        too_big = girdish.pick(self.status, cores=10)
        self.assertIn("largest online has 8", too_big["reason"])

    def test_windows_commands_run_in_powershell(self):
        win = {**machine("win", 4, 0.1, 4), "os": "Windows"}
        # SSH server already defaults to PowerShell: the plain ssh command is enough.
        direct = girdish.pick({"machines": [{**win, "ssh_shell": "powershell"}]})
        self.assertTrue(direct["ssh"].endswith("-- win"))
        self.assertNotIn("warning", direct)
        # Still on cmd.exe: start PowerShell and warn.
        via_cmd = girdish.pick({"machines": [{**win, "ssh_shell": "cmd"}]})
        self.assertTrue(via_cmd["ssh"].endswith("powershell -NoProfile -Command"))
        self.assertIn("cmd.exe", via_cmd["warning"])

    def test_only_configured_machines_are_picked(self):
        self.assertIsNone(girdish.pick({"machines": [machine("unknown", 8, 0, 8)]})["machine"])

    def test_copy_command_uses_scps_port_flag(self):
        machine_with_port = {"name": "p", "address": "host", "user": "u", "port": 2222}
        cmd = girdish.scp_template(machine_with_port)
        self.assertIn("-P", cmd)
        self.assertNotIn("-p", cmd)
        self.assertEqual(cmd[-1], "u@host:REMOTE_FOLDER")

    def test_agent_ssh_command_detects_dead_connections(self):
        self.assertIn("ServerAliveInterval=15", girdish.pick(self.status)["ssh"])

    def test_no_room_anywhere(self):
        result = girdish.pick({"machines": [machine("busy", 2, 1.9, 3)]})
        self.assertIsNone(result["machine"])
        self.assertIn("no machine has room", result["reason"])


class Power(unittest.TestCase):
    """The estimated draw follows the load between the idle and full-load watts."""

    DRAW = {"idle_w": 30, "max_w": 90}
    PRICE = {"price_per_kwh": 2.0, "currency": "SEK"}

    def test_draw_follows_load_per_core(self):
        self.assertEqual(girdish.add_power(machine("a", 4, 0.0, 4), self.DRAW, None)["power_w_est"], 30)
        self.assertEqual(girdish.add_power(machine("a", 4, 2.0, 4), self.DRAW, None)["power_w_est"], 60)
        # A load above the core count is still full load, not more.
        self.assertEqual(girdish.add_power(machine("a", 4, 9.0, 4), self.DRAW, None)["power_w_est"], 90)

    def test_cost_needs_a_price(self):
        without = girdish.add_power(machine("a", 4, 0.0, 4), self.DRAW, None)
        self.assertNotIn("cost_per_day_est", without)
        priced = girdish.add_power(machine("a", 4, 0.0, 4), self.DRAW, self.PRICE)
        # 30 W for 24 h is 0.72 kWh, at 2.0 per kWh.
        self.assertEqual(priced["cost_per_day_est"], 1.44)
        self.assertEqual(priced["cost_per_month_est"], 43.2)
        self.assertEqual(priced["currency"], "SEK")

    def test_no_estimate_without_a_draw_or_while_offline(self):
        self.assertNotIn("power_w_est", girdish.add_power(machine("a", 4, 0.0, 4), None, self.PRICE))
        offline = girdish.add_power(machine("off", 4, 0, 4, online=False), self.DRAW, self.PRICE)
        self.assertNotIn("power_w_est", offline)


class PowerCommand(unittest.TestCase):
    """`girdish power` saves only settings that add up."""

    def setUp(self):
        import tempfile
        self.folder = tempfile.TemporaryDirectory()
        self.saved_path = girdish.CONFIG_PATH
        girdish.CONFIG_PATH = Path(self.folder.name) / "girdish.json"
        girdish.save_config({"machines": [{"name": "m", "address": "m"}], "limits": LIMITS})

    def tearDown(self):
        girdish.CONFIG_PATH = self.saved_path
        self.folder.cleanup()

    def run_power(self, *argv):
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            return girdish.main(["power", *argv])

    def test_sets_draw_and_price(self):
        self.assertEqual(self.run_power("m", "--idle-w", "30", "--max-w", "90"), 0)
        self.assertEqual(self.run_power("--price-per-kwh", "2", "--currency", "SEK"), 0)
        config = girdish.load_config()
        self.assertEqual(config["machines"][0]["power"], {"idle_w": 30, "max_w": 90})
        self.assertEqual(config["electricity"], {"price_per_kwh": 2, "currency": "SEK"})
        # One value can change on its own once both are set.
        self.assertEqual(self.run_power("m", "--max-w", "120"), 0)
        self.assertEqual(girdish.load_config()["machines"][0]["power"], {"idle_w": 30, "max_w": 120})
        self.assertEqual(self.run_power("m", "--off"), 0)
        self.assertNotIn("power", girdish.load_config()["machines"][0])

    def test_refuses_what_does_not_add_up(self):
        self.assertEqual(self.run_power("m", "--idle-w", "30"), 1)  # max missing the first time
        self.assertEqual(self.run_power("m", "--idle-w", "90", "--max-w", "30"), 1)
        self.assertEqual(self.run_power("nobody", "--idle-w", "1", "--max-w", "2"), 1)
        self.assertEqual(self.run_power("--idle-w", "1", "--max-w", "2"), 1)  # no machine named
        self.assertEqual(self.run_power("--price-per-kwh", "-1"), 1)
        self.assertNotIn("power", girdish.load_config()["machines"][0])
        self.assertNotIn("electricity", girdish.load_config())

    def test_sets_and_removes_a_price_api(self):
        url = "https://example.com/prices/{date:%Y/%m-%d}_SE3.json"
        self.assertEqual(self.run_power("--price-url", url, "--price-field", "SEK_per_kWh",
                                        "--price-factor", "1.25", "--price-extra", "0.9"), 0)
        self.assertEqual(girdish.load_config()["electricity"], {
            "price_url": url, "price_field": "SEK_per_kWh", "price_factor": 1.25, "price_extra": 0.9})
        self.assertEqual(self.run_power("--price-url", ""), 0)
        self.assertNotIn("price_url", girdish.load_config()["electricity"])

    def test_refuses_an_unusable_price_api(self):
        self.assertEqual(self.run_power("--price-url", "file:///etc/passwd"), 1)
        self.assertEqual(self.run_power("--price-url", "https://example.com/{area}.json"), 1)
        self.assertEqual(self.run_power("--price-url", "https://example.com/x", "--price-factor", "-1"), 1)
        self.assertNotIn("electricity", girdish.load_config())


class PriceFetch(unittest.TestCase):
    """A fetched price turns into what the user pays, is kept for the day, and falls back."""

    def setUp(self):
        import tempfile
        self.folder = Path(tempfile.mkdtemp())
        self.saved = girdish.PRICE_CACHE_PATH
        girdish.PRICE_CACHE_PATH = self.folder / ".girdish-price.json"

    def tearDown(self):
        import shutil
        girdish.PRICE_CACHE_PATH = self.saved
        shutil.rmtree(self.folder, ignore_errors=True)

    def answer(self, data) -> str:
        """A file:// URL with {date:...} in it, for today's file holding data."""
        import datetime, json
        today = datetime.date.today().strftime("%Y-%m-%d")
        (self.folder / f"{today}.json").write_text(json.dumps(data))
        return self.folder.as_uri() + "/{date:%Y-%m-%d}.json"

    def test_a_day_of_prices_is_averaged_then_taxed(self):
        url = self.answer([{"SEK_per_kWh": 1.0}, {"SEK_per_kWh": 2.0}])
        now = girdish.electricity_now({"price_url": url, "price_field": "SEK_per_kWh",
                                       "price_factor": 1.25, "price_extra": 0.5, "price_per_kwh": 9})
        self.assertEqual((now["price_now"], now["price_source"]), (2.375, "fetched"))  # 1.5 * 1.25 + 0.5
        priced = girdish.add_power(machine("a", 4, 0.0, 4), {"idle_w": 30, "max_w": 90}, now)
        self.assertEqual(priced["cost_per_day_est"], round(0.72 * 2.375, 2))

    def test_kept_for_the_day(self):
        url = self.answer({"price": 1.0})
        settings = {"price_url": url, "price_field": "price"}
        self.assertEqual(girdish.electricity_now(settings)["price_now"], 1.0)
        self.answer({"price": 5.0})  # the API changes, but the day's price is already known
        self.assertEqual(girdish.electricity_now(settings)["price_now"], 1.0)

    def test_falls_back_to_the_fixed_price(self):
        missing = self.folder.as_uri() + "/nothing-{date:%Y}.json"
        now = girdish.electricity_now({"price_url": missing, "price_per_kwh": 2.0})
        self.assertEqual((now["price_now"], now["price_source"]), (2.0, "fixed"))
        self.assertIn("could not fetch", now["price_error"])
        unpriced = girdish.electricity_now({"price_url": self.answer({"other": 1}), "price_field": "price"})
        self.assertNotIn("price_now", unpriced)
        self.assertNotIn("cost_per_day_est", girdish.add_power(machine("a", 4, 0.0, 4),
                                                               {"idle_w": 30, "max_w": 90}, unpriced))

    def test_reads_numbers_and_refuses_gaps(self):
        self.assertEqual(girdish.read_price(1.5, None), 1.5)
        self.assertEqual(girdish.read_price({"p": "2.5"}, "p"), 2.5)
        self.assertIsNone(girdish.read_price([{"p": 1}, {"p": None}], "p"))
        self.assertIsNone(girdish.read_price([], "p"))
        self.assertIsNone(girdish.read_price({"p": True}, "p"))


FAMILY = "windows" if sys.platform == "win32" else "unix"


class DashboardPort(unittest.TestCase):
    """A taken or reserved port must not stop the dashboard from starting."""

    def setUp(self):
        import socket
        import tempfile
        self.socket = socket
        self.folder = tempfile.TemporaryDirectory()
        self.saved_path = girdish.PORT_PATH
        girdish.PORT_PATH = Path(self.folder.name) / ".girdish-port"
        self.held = []

    def tearDown(self):
        for s in self.held:
            s.close()
        girdish.PORT_PATH = self.saved_path
        self.folder.cleanup()

    def bind(self, port):
        s = self.socket.socket()
        s.bind(("127.0.0.1", port))
        s.listen()
        self.held.append(s)
        return s

    def free_port(self):
        return self.bind(0).getsockname()[1]

    def test_falls_back_when_the_first_port_is_taken(self):
        taken = self.free_port()  # held, and it answers nothing
        spare = self.free_port()
        self.held.pop().close()  # free it again for the dashboard
        server, port = girdish.bind_dashboard([taken, spare], self.bind)
        self.assertEqual(port, spare)
        self.assertIsNotNone(server)
        self.assertEqual(girdish.PORT_PATH.read_text(), str(spare))

    def test_no_usable_port_raises(self):
        with self.assertRaises(OSError):
            girdish.bind_dashboard([self.free_port()], self.bind)


def run_local_probe():
    """Runs the real probe on this machine, the way a spare machine runs it over SSH."""
    import subprocess
    remote, stdin = girdish.probe_command(FAMILY)
    out = subprocess.run(remote, input=stdin, capture_output=True, check=True)
    return girdish.parse_probe(out.stdout.decode(errors="replace"))


class RealProbe(unittest.TestCase):
    def test_probe_reports_every_field(self):
        m = run_local_probe()
        print("\nprobe on this machine:", m)
        self.assertIn(m["os"], ("Windows",) if FAMILY == "windows" else ("Linux", "Darwin"))
        self.assertGreater(m["cores"], 0)
        self.assertEqual(len(m["load"]), 3)
        self.assertGreaterEqual(m["load"][0], 0)
        self.assertGreater(m["mem_total_gb"], 0)
        self.assertGreater(m["mem_available_gb"], 0)
        self.assertLessEqual(m["mem_available_gb"], m["mem_total_gb"])
        self.assertGreater(m["disk_total_gb"], 0)
        self.assertGreater(m["disk_free_gb"], 0)
        self.assertGreaterEqual(m["uptime_hours"], 0)
        self.assertLess(m["uptime_hours"], 24 * 365 * 5)

    def test_counts_an_agent_process(self):
        import shutil, subprocess, tempfile
        folder = Path(tempfile.mkdtemp())
        if FAMILY == "windows":
            # Any harmless program renamed claude.exe, like a native Claude Code install.
            fake = folder / "claude.exe"
            shutil.copy(shutil.which("ping"), fake)
            command = [str(fake), "-n", "30", "127.0.0.1"]
        else:
            # A script named claude, run as "sh .../claude" like "node .../claude".
            fake = folder / "claude"
            fake.write_text("sleep 30\n")
            command = ["sh", str(fake)]
        before = run_local_probe()["agent_sessions"]["claude"]
        proc = subprocess.Popen(command, stdout=subprocess.DEVNULL)
        try:
            self.assertEqual(run_local_probe()["agent_sessions"]["claude"], before + 1)
        finally:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    unittest.main()
