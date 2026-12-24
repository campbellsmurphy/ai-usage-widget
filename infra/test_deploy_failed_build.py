"""deploy-to-iphone.sh run as shipped in a sandbox repo, with stub xcodebuild and xcrun. No phone is touched."""
import json, os, shutil, subprocess, unittest
from pathlib import Path
from tempfile import TemporaryDirectory

SCRIPT = Path(__file__).resolve().parent.parent / "deploy-to-iphone.sh"
APP = ".build/Build/Products/Debug-iphoneos/AIUsage.app"
PHONE = {"result": {"devices": [{"identifier": "UDID1",
                                 "hardwareProperties": {"platform": "iOS", "deviceType": "iPhone"},
                                 "connectionProperties": {"pairingState": "paired"}}]}}


def deploy(build_output, build_rc):
    """Run the script with an app left over from an earlier build. Returns (exit code, install commands)."""
    with TemporaryDirectory() as box:
        repo, bin_dir = Path(box, "repo"), Path(box, "bin")
        Path(repo, APP).mkdir(parents=True)
        bin_dir.mkdir()
        shutil.copy(SCRIPT, repo)
        calls = Path(box, "installs")
        stubs = {
            "xcodebuild": f"echo '{build_output}'\nexit {build_rc}\n",
            "xcrun": f"if [ \"$2\" = list ]; then echo '{json.dumps(PHONE)}'; else echo \"$*\" >> '{calls}'; fi\n",
        }
        for name, body in stubs.items():
            stub = bin_dir / name
            stub.write_text("#!/bin/sh\n" + body)
            stub.chmod(0o755)
        env = dict(os.environ, HOME=box, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        rc = subprocess.run(["/bin/bash", str(repo / SCRIPT.name), "TEAM123"],
                            env=env, capture_output=True, text=True).returncode
        return rc, calls.read_text().splitlines() if calls.exists() else []


class DeployFailedBuildTests(unittest.TestCase):
    def test_a_failed_build_does_not_install_the_stale_app(self):
        rc, installs = deploy("** BUILD FAILED **", 65)
        self.assertEqual(installs, [])
        self.assertNotEqual(rc, 0)

    def test_a_good_build_installs(self):
        rc, installs = deploy("** BUILD SUCCEEDED **", 0)
        self.assertEqual(installs, [f"devicectl device install app --device UDID1 {APP}"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
