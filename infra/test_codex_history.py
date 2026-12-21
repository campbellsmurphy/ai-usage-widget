"""Codex compresses idle rollouts to .jsonl.zst. From mid-October to 22 Dec 2026 the scan
matched .jsonl only, so 14,062 of 14,070 sessions silently left the history."""
import json, os, sys, tempfile, unittest
from unittest.mock import patch

try:
    from compression import zstd
except ImportError:
    zstd = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collector


def rollout(out):
    return "\n".join([
        '{"type":"session_meta","payload":{"cwd":"/x/proj"}}',
        '{"type":"turn_context","payload":{"model":"gpt-6.2-sol"}}',
        json.dumps({"payload": {"info": {"total_token_usage": {
            "input_tokens": 100, "cached_input_tokens": 40, "output_tokens": out}}}})]) + "\n"


@unittest.skipIf(zstd is None, "needs python 3.14+")
class CodexHistoryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.sessions = os.path.join(self.dir, "sessions")
        os.makedirs(self.sessions)
        self.path = os.path.join(self.sessions, "rollout-2026-12-01T00-00-00-a.jsonl")

    def scan(self):
        with patch.object(collector, "CODEX_SESSIONS", self.sessions), \
             patch.object(collector, "CODEX_TOKEN_INDEX", os.path.join(self.dir, "index.json")), \
             patch.object(collector, "CODEX_TOKEN_CACHE", os.path.join(self.dir, "none", "c.json")), \
             patch.object(collector, "fx_rate", return_value=(1.0, None, False)):
            return collector.fetch_codex_tokens()

    def compress(self):
        with zstd.open(self.path + ".zst", "wt") as f:
            f.write(open(self.path).read())
        os.remove(self.path)

    def test_a_session_counts_once_before_and_after_compression(self):
        open(self.path, "w").write(rollout(7))
        self.assertEqual((self.scan()["api_messages"], self.scan()["billed"]), (1, 67))
        self.compress()
        got = self.scan()
        self.assertEqual((got["api_messages"], got["billed"]), (1, 67))
        self.assertEqual(got["models"], {"gpt-6.2-sol": 1})

    def test_a_pruned_log_stays_in_the_history(self):
        open(self.path, "w").write(rollout(7))
        self.scan()
        os.remove(self.path)
        self.assertEqual(self.scan()["billed"], 67)


if __name__ == "__main__":
    unittest.main()
