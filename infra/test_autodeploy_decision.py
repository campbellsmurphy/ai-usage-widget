"""The deploy decision embedded in auto-deploy.sh, run as shipped against fake profiles."""
import datetime, json, os, plistlib, re, stat, subprocess, sys, time, unittest
from pathlib import Path
from tempfile import TemporaryDirectory

SCRIPT = Path(__file__).resolve().parent.parent / "auto-deploy.sh"
CODE = re.search(r"^DECISION=\$\(python3 - .*?<<'PY'\n(.*?)^PY$", SCRIPT.read_text(), re.S | re.M).group(1)
TEAM, BUNDLE = "TEAM123", "com.example.app"


def decide(gap_h, hours_left, deployed_hash, current_hash):
    with TemporaryDirectory() as home:
        profiles = Path(home, "Library/Developer/Xcode/UserData/Provisioning Profiles")
        profiles.mkdir(parents=True)
        expiry = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
                  + datetime.timedelta(hours=hours_left))
        for i, appid in enumerate((f"{TEAM}.{BUNDLE}", f"{TEAM}.{BUNDLE}.Widget")):
            Path(profiles, f"{i}.mobileprovision").write_bytes(plistlib.dumps(
                {"Entitlements": {"application-identifier": appid}, "ExpirationDate": expiry}))
        # `security cms -D -i <file>` unwraps a signed profile; the fakes are bare plists.
        stub = Path(home, "bin", "security")
        stub.parent.mkdir()
        stub.write_text('#!/bin/sh\ncat "$4"\n')
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        state = Path(home, "state.json")
        state.write_text(json.dumps({"last_attempt_at": time.time() - gap_h * 3600,
                                     "src_hash": deployed_hash}))
        env = dict(os.environ, HOME=home, PATH=f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
        out = subprocess.run([sys.executable, "-", str(state), "72", "5", "4", TEAM, BUNDLE, current_hash],
                             input=CODE, capture_output=True, text=True, env=env, check=True).stdout
        return json.loads(out)


class DeployDecisionTests(unittest.TestCase):
    def test_an_edit_held_by_the_gap_is_reported_as_pending(self):
        d = decide(gap_h=1, hours_left=100, deployed_hash="aaaa", current_hash="bbbb")
        self.assertFalse(d["go"])
        self.assertRegex(d["reason"], r"^edit pending: .*\(aaaa -> bbbb\).*deploys after \d\d:\d\d$")

    def test_an_edit_deploys_once_the_gap_has_passed(self):
        d = decide(gap_h=5, hours_left=100, deployed_hash="aaaa", current_hash="bbbb")
        self.assertTrue(d["go"])
        self.assertIn("source changed since last deploy", d["reason"])

    def test_no_edit_means_no_pending_claim(self):
        d = decide(gap_h=1, hours_left=100, deployed_hash="aaaa", current_hash="aaaa")
        self.assertFalse(d["go"])
        self.assertNotIn("edit pending", d["reason"])
        self.assertIn("profile has", d["reason"])

    def test_an_expired_profile_still_deploys_inside_the_gap(self):
        d = decide(gap_h=1, hours_left=-2, deployed_hash="aaaa", current_hash="bbbb")
        self.assertTrue(d["go"])
        self.assertEqual(d["reason"], "profile expired")


if __name__ == "__main__":
    unittest.main()
