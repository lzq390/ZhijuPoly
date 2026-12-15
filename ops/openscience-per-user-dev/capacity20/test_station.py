"""Offline station lifecycle tests. No writes outside the private test directory."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import station as s


class Lifecycle(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        for k in ("HERE", "FORWARD", "LIVE"):
            patcher = patch.object(s, k, self.tmp if k == "HERE" else self.tmp/k)
            patcher.start()
            self.addCleanup(patcher.stop)
        for key in ("run", "ctl", "confirm", "await_portal", "pins", "disk_uuid"):
            patcher = patch.object(s, key)
            setattr(self, key, patcher.start())
            self.addCleanup(patcher.stop)
        self.pins.return_value = {"a", "b"}
        self.disk_uuid.return_value = "uuid"

    def test_guard_start_adopts_both_live_without_launching_new_holder(self):
        self.run.side_effect = ["a\nb\nc", "a\nb", '{"registered":21}']
        s.guard_start()
        self.assertEqual(self.run.call_args_list[-1], call(*s.REG, "register-quota-direct", "--manifest", s.MANIFEST, "--reattach"))
        self.assertTrue(all("start" not in c.args for c in self.run.call_args_list))
        self.confirm.assert_called_once()

    def test_cold_guard_start_does_not_prepare(self):
        self.run.side_effect = ["c", "", '{"registered":21}']
        s.guard_start()
        self.assertEqual(self.run.call_args_list[1], call(*s.VOLUMES, "start", "--root", s.DISK))
        self.assertEqual(self.run.call_args_list[-1], call(*s.REG, "register-quota-direct", "--manifest", s.MANIFEST, "--reattach"))
        self.assertTrue(all("prepare" not in c.args for c in self.run.call_args_list))
        self.confirm.assert_called_once()

    def test_partial_guard_does_not_delete_or_start(self):
        self.run.side_effect = ["a\nb", "b"]
        with self.assertRaisesRegex(RuntimeError, "Partial"):
            s.guard_start()
        self.assertEqual(self.run.call_count, 2)
        self.assertTrue(all(c.args[0] == "docker" and c.args[1] == "ps" for c in self.run.call_args_list))

    def test_water_timeout_then_success_with_initial_prewarm_paused(self):
        state = {"workspaces": {str(i):{"group_gate":"open"} for i in range(21)}, "state": "normal",
                 "write_allowed": True, "low_bytes": 32768 * 1024**2, "recover_bytes": 36864 * 1024**2,
                 "filesystem_uuid": "uuid"}
        self.run.side_effect = [subprocess.TimeoutExpired("sample", 10), json.dumps(state)]
        with patch.object(s.time, "sleep"), patch.object(Path, "is_socket", return_value=True):
            s.ready()
        self.assertEqual(json.loads((self.tmp/"direct-water.json").read_text()), state)
        self.assertEqual(self.run.call_args_list[0], self.run.call_args_list[1])
        self.ctl.assert_not_called()

    def test_reboot_prewarm_after_forward(self):
        s.FORWARD.write_text(json.dumps({"target_workspace_count":21, "target_group_open_count":21}))
        self.run.return_value = json.dumps({"prepared": list(range(20))})
        with patch.object(s, "water") as water:
            s.ready()
        water.assert_called_once()
        self.run.assert_called_once_with(*s.PREPARE, "--hold-seconds", "900", timeout=850)
        self.ctl.assert_called_once_with("start", "--no-block", s.TIMER)

    def test_external_launch_drops_cpu_env(self):
        with patch.dict(s.os.environ, {"OPENSCIENCE_M4_LOCAL_CPUS":"0", "OPENSCIENCE_M4_PUBLIC_PREFIX":"1",
                                       "OPENSCIENCE_M4_LOCAL_INSTRUCT_GPU":"gpu"}):
            with patch.object(s, "command", return_value=["python3", "--m4-deepseek-config", "/private"]), \
                    patch.object(s.os, "execv") as execute, patch.object(s.os, "chdir"):
                s.launch()
                execute.assert_called_once()
                self.assertFalse(any(name in s.os.environ for name in
                                 ("OPENSCIENCE_M4_LOCAL_CPUS","OPENSCIENCE_M4_PUBLIC_PREFIX","OPENSCIENCE_M4_LOCAL_INSTRUCT_GPU")))

    def test_dry_install_validates_live_override(self):
        def info(unit, key):
            commands = {"ExecStart":"launch", "ExecStartPost":"ready", "ExecStop":"release"}
            if key in commands:
                return f"{{ argv[]=/usr/bin/python3 -B {s.SCRIPT} {commands[key]} ; }}"
            return {"ActiveState":"inactive", "DropInPaths":str(s.UNITS/(unit+".d")/s.DROP),
                    "Requires":f"{s.GUARD} {s.STORE} {s.ONCALL}", "FragmentPath":str(s.UNITS/s.GUARD)}[key]
        target = self.tmp/"default.target.wants"
        target.mkdir()
        (target/s.APP).symlink_to("../"+s.APP)
        with patch.object(s, "UNITS", self.tmp), patch.object(s, "command"), patch.object(s, "prop", side_effect=info):
            s.install()
            self.ctl.assert_called_once_with("daemon-reload")
            for name, content in s.units().items():
                self.assertEqual((self.tmp/name).read_text(), content)
            s.install(remove=True)
            for name in s.units():
                self.assertFalse((self.tmp/name).exists())


if __name__ == "__main__":
    unittest.main()
