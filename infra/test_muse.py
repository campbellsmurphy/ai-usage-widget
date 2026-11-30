"""fetch_muse reads `muse usage --json`; it must never call `security` (Keychain prompts)."""
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location("collector", Path(__file__).with_name("collector.py"))
collector = importlib.util.module_from_spec(spec)
with TemporaryDirectory(dir=Path(__file__).parent) as state_dir:
    with patch("os.path.expanduser", side_effect=lambda path: str(Path(state_dir) / path[2:])):
        spec.loader.exec_module(collector)

IDLE = {"schemaVersion": 1, "allowance": None, "reason": "server_sent_no_usage"}
WEB = [{"label": "5-hour", "percent": 0, "resets_at": None},
       {"label": "weekly", "percent": 34.7, "resets_at": "2026-12-07T00:00:00Z"}]


def cli(reply):
    out = MagicMock(returncode=0, stdout=reply if isinstance(reply, str) else json.dumps(reply))
    return patch.object(collector.subprocess, "run", return_value=out)


class FetchMuseTest(unittest.TestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        cache = patch.object(collector, "MUSE_CACHE", str(Path(self.dir.name) / "muse.json"))
        cache.start()
        self.addCleanup(cache.stop)

    def test_calls_the_cli_and_not_security(self):
        with cli(IDLE) as run, patch.object(collector, "_muse_web", return_value=(WEB, None)):
            collector.fetch_muse()
        argv = run.call_args.args[0]
        self.assertEqual(argv[1:], ["usage", "--json"])
        self.assertNotIn("security", argv[0])
        self.assertEqual(run.call_args.kwargs["env"]["MUSE_NO_AUTO_UPDATE"], "1")

    def test_active_window_camel_case(self):
        reply = {"schemaVersion": 1, "allowance": {
            "tier": "Muse Code Everyday Usage",
            "window": {"usedPercent": 8, "resetsAtMs": 1796000000000},
            "weekly": {"usedPercent": 36.5, "resetsAtMs": 1796600000000}}}
        with cli(reply):
            out = collector.fetch_muse()
        self.assertEqual(out["source"], "login")
        self.assertEqual(out["plan"], "Muse Code Everyday Usage")
        self.assertEqual([w["percent"] for w in out["windows"]], [8, 36.5])
        self.assertEqual(out["windows"][0]["resets_at"], "2026-11-30T00:53:20Z")

    def test_active_window_snake_case(self):
        reply = {"allowance": {"tier": "T", "window": {"used_percent": 8, "resets_at_ms": 1796000000000},
                               "weekly": {"used_percent": 2, "resets_at_ms": 1796600000000}}}
        with cli(reply):
            out = collector.fetch_muse()
        self.assertEqual([w["percent"] for w in out["windows"]], [8, 2])

    def test_idle_uses_the_web_quota_and_the_cached_plan(self):
        json.dump({"at": 1, "plan": "Cached Plan", "source": "web", "windows": WEB},
                  open(collector.MUSE_CACHE, "w"))
        with cli(IDLE), patch.object(collector, "_muse_web", return_value=(WEB, None)) as web:
            out = collector.fetch_muse()
        web.assert_called_once_with("Cached Plan")
        self.assertEqual((out["source"], out["plan"], out["windows"]), ("web", "Cached Plan", WEB))

    def test_unknown_allowance_shape_keeps_the_last_reading(self):
        json.dump({"at": 1, "plan": "P", "source": "web", "windows": WEB}, open(collector.MUSE_CACHE, "w"))
        with cli({"allowance": {"tier": "T", "window": {"pct": 8}, "weekly": {"pct": 2}}}):
            out = collector.fetch_muse()
        self.assertEqual((out["error"], out["windows"]), ("cli_bad_shape", WEB))

    def test_not_logged_in_reports_the_reason(self):
        with cli("not logged in: run `muse login` first"):
            self.assertEqual(collector.fetch_muse(), {"error": "cli_exit_0"})

    def test_missing_cli(self):
        with patch.object(collector.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(collector.fetch_muse(), {"error": "no_cli"})


if __name__ == "__main__":
    unittest.main()
