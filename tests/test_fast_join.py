import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mdjoin.api import Client
from mdjoin.runtime import Context
from mdjoin.salt import _confirm
from mdjoin.service import UNIT, defer_start, stop_for_join


class FastJoin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = Context(Path(tmp.name))
        self.ctx.run = Mock()
        self.ctx.log = Mock()
        self.units = self.ctx.root / "run/systemd/system"

    def test_mask_removed_after_error(self):
        path = self.units / UNIT
        with self.assertRaises(ValueError):
            with defer_start(self.ctx):
                self.assertTrue(path.is_symlink())
                self.assertEqual(path.resolve(), Path("/dev/null"))
                raise ValueError()
        self.assertFalse(path.is_symlink())

    def test_existing_mask_preserved(self):
        self.units.mkdir(parents=True)
        path = self.units / UNIT
        path.symlink_to("/dev/null")
        with self.assertRaises(RuntimeError), defer_start(self.ctx):
            self.fail("Existing mask overwritten")
        self.assertTrue(path.is_symlink())

    def test_inactive_skips_stop(self):
        self.ctx.run.return_value.stdout = "inactive"
        stop_for_join(self.ctx)
        self.assertEqual(self.ctx.run.call_count, 1)

    def test_timeout_removed_even_on_failure(self):
        def run(args):
            if "stop" in args:
                path, = self.units.glob("*.d/*.conf")
                self.assertIn("TimeoutStopSec=15s", path.read_text())
                raise subprocess.CalledProcessError(1, args)
            return Mock(stdout="15s" if "TimeoutStopUSec" in args else "active")
        self.ctx.run.side_effect = run
        with self.assertRaises(subprocess.CalledProcessError):
            stop_for_join(self.ctx)
        self.assertFalse(list(self.units.glob("*.d/*.conf")))
        self.ctx.run.assert_called_with(["systemctl", "daemon-reload"])

    @patch("mdjoin.salt.time.sleep")
    def test_connected_no_sleep_or_restart(self, sleep):
        self.ctx.run.return_value = Mock(stdout="local: True", returncode=0)
        self.assertTrue(_confirm(self.ctx, "192.0.2.1"))
        sleep.assert_not_called()
        self.assertTrue(all("restart" not in c.args[0] for c in self.ctx.run.call_args_list))

    @patch("mdjoin.api.time.sleep")
    def test_pending_then_confirm(self, sleep):
        client = Client(self.ctx, "192.0.2.1")
        client._request = Mock(side_effect=[(400, {}, b"unable to accept minion"), (200, {}, b"")])
        connected = Mock(return_value=True)
        client.salt_accept("00000000-0000-0000-0000-000000000001", connected)
        connected.assert_called_once()
        sleep.assert_called_once_with(1)

    def test_existing_key_is_not_proof(self):
        client = Client(self.ctx, "192.0.2.1")
        client._request = Mock(return_value=(400, {}, b"minion already exists"))
        with self.assertRaisesRegex(RuntimeError, "not confirmed"):
            client.salt_accept("00000000-0000-0000-0000-000000000001", lambda: False)

    @patch("mdjoin.runtime.time.monotonic_ns", side_effect=[0, 1234000, 2000000])
    def test_profile_includes_failure(self, clock):
        self.ctx.profile = True
        self.ctx.phase("preflight")
        self.ctx.phase("rollback")
        with patch("sys.stderr", new_callable=io.StringIO) as output:
            self.ctx.report("join", False)
        data = json.loads(output.getvalue().split(" ", 1)[1])
        self.assertFalse(data["success"])
        self.assertEqual(data["total_ms"], 2)
        self.assertEqual(data["steps"][0]["ms"], 1.234)

    @patch("mdjoin.__main__.execute", side_effect=[RuntimeError("Missing: dig"), 0])
    @patch("builtins.input", side_effect=["2", "1", "7"])
    def test_menu_offers_install_without_automatic_join(self, answer, run):
        from mdjoin.__main__ import main
        self.assertEqual(main(["--lang", "ru"]), 0)
        self.assertEqual([call.args[1] for call in run.call_args_list], ["join", "install"])

    @patch("mdjoin.__main__.execute", side_effect=RuntimeError("Missing: dig"))
    @patch("builtins.input", side_effect=["2", "", "7"])
    def test_menu_default_declines_install(self, answer, run):
        from mdjoin.__main__ import main
        self.assertEqual(main(["--lang", "ru"]), 1)
        self.assertEqual(run.call_count, 1)
