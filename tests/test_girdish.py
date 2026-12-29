"""Unit tests for probe parsing and the room rule. Run: python -m unittest discover tests"""

import shutil
import sys
import unittest
import unittest.mock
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


# Recorded answers, as the probe sends them. Nvidia: a GTX 1050 Ti on Ubuntu 26.04.
NVIDIA = "gpu_nvidia=NVIDIA GeForce GTX 1050 Ti, 0, 35, 4096, 28\n"
# An RX 580, from the recorded sysfs files in the tests of github.com/ilya-zlobintsev/amdgpu-sysfs-rs.
AMD_FILES = {"gpu_busy_percent": "11\n", "mem_info_vram_used": "536870912\n",
             "mem_info_vram_total": "4294967296\n", "hwmon/hwmon4/temp1_input": "44000\n"}
AMD = "".join(f"gpu_amd=/sys/class/drm/card0/device/{file}:{value}" for file, value in AMD_FILES.items())
AMD_GPU = {"name": "AMD GPU", "util_pct": 11, "mem_used_gb": 0.5, "mem_total_gb": 4.0, "temp_c": 44}
# ioreg on a MacBook Pro with macOS 27.
IOREG = """      "PerformanceStatistics" = {"In use system memory (driver)"=0,"Alloc system memory"=5403836416,\
"Tiler Utilization %"=8,"recoveryCount"=0,"lastRecoveryTime"=0,"Renderer Utilization %"=8,\
"TiledSceneBytes"=589824,"Device Utilization %"=8,"SplitSceneCount"=0,"Allocated PB Size"=167247872,\
"In use system memory"=1484521472}
      "model" = "Apple M3 Pro"
"""
APPLE = "".join(f"gpu_apple={line.strip()}\n" for line in IOREG.splitlines())
APPLE_GPU = {"name": "Apple M3 Pro", "util_pct": 8, "mem_used_gb": 1.4}


class GraphicsCard(unittest.TestCase):
    def gpu(self, answer):
        parsed = girdish.parse_probe(LINUX + answer)
        self.assertEqual({k: v for k, v in parsed.items() if k != "gpu"}, girdish.parse_probe(LINUX))
        return parsed.get("gpu")

    def test_recorded_answers(self):
        self.assertEqual(self.gpu(NVIDIA), {"name": "NVIDIA GeForce GTX 1050 Ti", "util_pct": 0,
                                            "mem_used_gb": 0.0, "mem_total_gb": 4.0, "temp_c": 28})
        self.assertEqual(self.gpu(AMD), AMD_GPU)
        self.assertEqual(self.gpu(APPLE), APPLE_GPU)

    def test_no_card_no_field(self):
        self.assertNotIn("gpu", girdish.parse_probe(LINUX))

    def test_several_cards_show_the_first_and_the_count(self):
        self.assertEqual(self.gpu(NVIDIA + NVIDIA.replace("28", "60")), {**self.gpu(NVIDIA), "count": 2})
        self.assertEqual(self.gpu(AMD + AMD.replace("card0", "card1")), {**AMD_GPU, "count": 2})

    def test_odd_answers(self):
        # What a card cannot report is left out.
        self.assertEqual(self.gpu("gpu_nvidia=Quadro, [N/A], [N/A], 2048, [N/A]\n"),
                         {"name": "Quadro", "mem_total_gb": 2.0})
        self.assertEqual(self.gpu("gpu_amd=/sys/class/drm/card0/device/gpu_busy_percent:\n"), {"name": "AMD GPU"})
        self.assertEqual(self.gpu('gpu_apple="model" = "Apple M9"\n'), {"name": "Apple M9"})
        # An error is not a card. nvidia-smi prints this one on stdout.
        for answer in ("gpu_nvidia=NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA "
                       "driver. Make sure that the latest NVIDIA driver is installed and running.\n",
                       "gpu_nvidia=\n", "gpu_nvidia=nan, inf\n", "gpu_apple={}\n"):
            self.assertIsNone(self.gpu(answer), answer)


@unittest.skipIf(sys.platform == "win32", "the probe is a POSIX shell script")
class ProbeGraphicsCard(unittest.TestCase):
    """The probe itself, with stand-ins for the vendors' tools and files."""

    def setUp(self):
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.tool("nvidia-smi", "exit 127")

    def tool(self, name, script):
        path = self.folder / name
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    def run_probe(self, system="Linux"):
        import os, subprocess
        self.tool("uname", f'[ "$1" = -s ] && echo {system} || echo host')
        script = girdish.PROBE.replace("/sys/class/drm", str(self.folder / "drm")).replace("KILL 5", "KILL 1")
        env = {**os.environ, "PATH": str(self.folder) + os.pathsep + os.environ["PATH"]}
        out = subprocess.run(["sh", "-s"], input=script.encode(), capture_output=True, env=env, timeout=30)
        parsed = girdish.parse_probe(out.stdout.decode(errors="replace"))
        # Whatever the card does, the probe must reach its end, or the machine looks offline.
        self.assertEqual((out.returncode, parsed["os"]), (0, system), out.stderr)
        self.assertIsNotNone(parsed["disk_free_gb"])
        return parsed.get("gpu")

    def amd_card(self, files):
        for file, value in files.items():
            path = self.folder / "drm/card0/device" / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value)

    def test_no_card(self):
        self.assertIsNone(self.run_probe())

    def test_amd(self):
        self.amd_card(AMD_FILES)
        self.assertEqual(self.run_probe(), AMD_GPU)

    def test_amd_files_that_are_empty_or_missing(self):
        self.amd_card({"gpu_busy_percent": "11\n", "mem_info_vram_used": "", "mem_info_vram_total": "?\n"})
        self.assertEqual(self.run_probe(), {"name": "AMD GPU", "util_pct": 11})

    @unittest.skipUnless(sys.platform == "darwin", "needs the macOS commands of the probe")
    def test_apple(self):
        self.tool("ioreg", f"cat <<'EOF'\n{IOREG}EOF")
        self.assertEqual(self.run_probe("Darwin"), APPLE_GPU)
        self.tool("ioreg", "exit 1")
        self.assertIsNone(self.run_probe("Darwin"))

    @unittest.skipUnless(shutil.which("timeout"), "macOS has no timeout command")
    def test_nvidia(self):
        self.tool("nvidia-smi", f"echo '{NVIDIA.partition('=')[2].strip()}'")
        self.assertEqual(self.run_probe()["name"], "NVIDIA GeForce GTX 1050 Ti")
        self.tool("nvidia-smi", "exec sleep 60")
        self.assertIsNone(self.run_probe())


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


class WatchOnly(unittest.TestCase):
    """This computer and watch-only machines are shown but never picked for work."""

    def setUp(self):
        configured = {"machines": [{"name": "me", "local": True}, {"name": "watched", "address": "w",
                                   "watch_only": True}, {"name": "spare", "address": "s"}],
                      "limits": LIMITS}
        original = girdish.load_config
        girdish.load_config = lambda: configured
        self.addCleanup(setattr, girdish, "load_config", original)

    def test_never_picked(self):
        status = {"machines": [{**machine("me", 16, 0, 32), "local": True},
                               {**machine("watched", 16, 0, 32), "watch_only": True},
                               machine("spare", 2, 0.5, 2)]}
        self.assertEqual(girdish.pick(status)["machine"], "spare")
        alone = girdish.pick({"machines": status["machines"][:2]})
        self.assertIsNone(alone["machine"])
        self.assertIn("no spare machine to hand out", alone["reason"])

    def test_this_computer_is_probed_without_ssh(self):
        m = girdish.probe({"name": "me", "local": True})
        self.assertTrue(m["online"], m.get("error"))
        self.assertTrue(m["local"])
        self.assertGreater(m["cores"], 0)


class AddCommand(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.folder = tempfile.TemporaryDirectory()
        self.saved_path = girdish.CONFIG_PATH
        girdish.CONFIG_PATH = Path(self.folder.name) / "girdish.json"

    def tearDown(self):
        girdish.CONFIG_PATH = self.saved_path
        self.folder.cleanup()

    def run_add(self, *argv):
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            return girdish.main(["add", *argv])

    def test_local_needs_no_address(self):
        self.assertEqual(self.run_add("me", "--local"), 0)
        # The probe is real, so on Windows the saved machine also has "os": "windows".
        saved = girdish.load_config()["machines"]
        self.assertEqual([(m["name"], m.get("local")) for m in saved], [("me", True)])

    def test_adding_again_keeps_watch_only(self):
        with unittest.mock.patch.object(girdish, "probe", return_value={"online": True, "os": "Linux"}):
            self.assertEqual(self.run_add("w", "host", "--watch-only"), 0)
            self.assertEqual(self.run_add("w", "host", "--port", "2222"), 0)
            self.assertEqual(girdish.load_config()["machines"],
                             [{"name": "w", "address": "host", "port": 2222, "watch_only": True}])
            self.assertEqual(self.run_add("w", "host", "--no-watch-only"), 0)
            self.assertEqual(girdish.load_config()["machines"], [{"name": "w", "address": "host"}])

    def test_address_or_local_not_both(self):
        self.assertEqual(self.run_add("me"), 1)
        self.assertEqual(self.run_add("me", "host", "--local"), 1)
        self.assertEqual(self.run_add("me", "--local", "--port", "22"), 1)
        self.assertEqual(girdish.load_config()["machines"], [])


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
