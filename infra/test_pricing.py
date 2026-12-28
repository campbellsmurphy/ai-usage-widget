import importlib.util
import io
import json
import sqlite3
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("collector", Path(__file__).with_name("collector.py"))
collector = importlib.util.module_from_spec(spec)
with TemporaryDirectory(dir=Path(__file__).parent) as state_dir:
    with patch("os.path.expanduser", side_effect=lambda path: str(Path(state_dir) / path[2:])):
        spec.loader.exec_module(collector)


class PricingTests(unittest.TestCase):
    @patch.object(collector, "fx_rate", return_value=(1.0, None, False))
    def test_known_models(self, _fx_rate):
        counts = {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        for model, expected in (("claude-opus-5", 30.0), ("claude-fable-5-1", 60.0),
                                ("claude-sonnet-5", 12.0), ("claude-haiku-4-5", 6.0)):
            with self.subTest(model=model), redirect_stderr(io.StringIO()) as stderr:
                result = collector.price({model: counts})
                self.assertGreater(result["total"], 0)
                self.assertEqual(result["total"], expected)
                self.assertEqual(result["by_model"][0]["cost"], expected)
                self.assertEqual(result["unpriced"], [])
                self.assertEqual(stderr.getvalue(), "")

    @patch.object(collector, "fx_rate", return_value=(1.0, None, False))
    def test_unknown_models_warn(self, _fx_rate):
        counts = {"input_tokens": 100, "output_tokens": 200,
                  "cache_creation_input_tokens": 300, "cache_read_input_tokens": 400}
        models = ["claude-invented-99", "claude-imaginary-99"]
        with redirect_stderr(io.StringIO()) as stderr:
            result = collector.price({model: counts for model in models})
        self.assertEqual(result["unpriced"], models)
        self.assertEqual(stderr.getvalue(), "".join(
            "WARNING: Unpriced model %s (1000 tokens)\n" % model for model in models))

    @patch.object(collector, "fx_rate", return_value=(1.0, None, False))
    def test_x5_generation_prices_from_its_own_row(self, _fx_rate):
        """The rsplit fallback would bill these at their predecessor's higher rate."""
        counts = {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        for model, expected in (("claude-opus-5-5", 24.0), ("claude-sonnet-5-5", 12.0),
                                ("claude-opus-5-6", 24.0), ("claude-sonnet-5-6", 12.0),
                                ("gpt-5.6-sol", 35.0), ("gpt-5.5", 35.0),
                                ("claude-haiku-5-5", 0.6), ("claude-fable-5-2", 48.0),
                                ("gpt-6.2-astra", 48.0), ("gpt-6.3-astra", 48.0),
                                ("gpt-6.2-sol", 12.0), ("gemini-4-neon-high", 18.0),
                                ("gemini-4-argon-high", 12.0)):
            with self.subTest(model=model), redirect_stderr(io.StringIO()) as stderr:
                result = collector.price({model: counts})
                self.assertEqual(result["total"], expected)
                self.assertEqual(result["unpriced"], [])
                self.assertEqual(stderr.getvalue(), "")

    @patch.object(collector, "fx_rate", return_value=(1.0, None, False))
    def test_cache_read_multiplier_per_model(self, _fx_rate):
        counts = {"input_tokens": 0, "output_tokens": 0,
                  "cache_creation_input_tokens": 0,
                  "cache_read_input_tokens": 1_000_000}
        for model, expected in (("claude-opus-5-5", 0.2),      # 0.05x of 4.00
                                ("claude-opus-5-6", 0.2),      # 0.05x of 4.00
                                ("claude-sonnet-5-6", 0.1),    # 0.05x of 2.00
                                ("claude-sonnet-5-5", 0.1),    # 0.05x of 2.00
                                ("claude-fable-5-1", 0.25),    # 0.025x of 10.00
                                ("claude-fable-5-2", 0.2),     # 0.025x of 8.00
                                ("gpt-6.2-astra", 0.4),        # 0.05x of 8.00
                                ("gpt-6.3-astra", 0.4),        # 0.05x of 8.00
                                ("gpt-6.2-sol", 0.1),          # 0.05x of 2.00
                                ("gpt-6.1-sol", 0.1),          # 0.05x of 2.00
                                ("gemini-4-neon-xhigh", 0.15), # 0.05x of 3.00
                                ("gpt-6-astra", 1.0),          # 0.1x of 10.00
                                ("claude-fable-5", 1.0),       # 0.1x of 10.00
                                ("claude-opus-5", 0.5),        # 0.1x of 5.00
                                ("claude-haiku-5-5", 0.01)):   # 0.1x of 0.10
            with self.subTest(model=model):
                result = collector.price({model: counts})
                self.assertEqual(result["total"], expected)
                self.assertEqual(result["by_type"]["cache_read"], expected)

    @patch.object(collector, "fx_rate", return_value=(1.0, None, False))
    def test_one_hour_cache_writes_cost_twice_input(self, _fx_rate):
        counts = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                  "cache_creation_input_tokens": 1_000_000}
        for hour, expected in ((0, 5.0), (1_000_000, 8.0), (500_000, 6.5)):
            with self.subTest(hour=hour):
                c = dict(counts, **({collector.CACHE_1H: hour} if hour else {}))
                self.assertEqual(collector.price({"claude-opus-5-6": c})["total"], expected)

    @patch.object(collector, "fx_rate", return_value=(1.0, None, False))
    def test_dated_snapshot_inherits_base_and_multiplier(self, _fx_rate):
        counts = {"input_tokens": 1_000_000, "output_tokens": 0,
                  "cache_creation_input_tokens": 0,
                  "cache_read_input_tokens": 1_000_000}
        with redirect_stderr(io.StringIO()) as stderr:
            result = collector.price({"claude-opus-5-5-20260401": counts})
        self.assertEqual(result["unpriced"], [])
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(result["by_type"]["input"], 4.0)
        self.assertEqual(result["by_type"]["cache_read"], 0.2)

    @patch.object(collector, "fx_rate", return_value=(1.0, None, False))
    def test_a_new_version_does_not_borrow_its_predecessors_row(self, _fx_rate):
        counts = {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        models = ["claude-fable-5-3", "claude-opus-5-7", "claude-sonnet-5-5-1"]
        with redirect_stderr(io.StringIO()) as stderr:
            result = collector.price({model: counts for model in models})
        self.assertEqual(result["unpriced"], models)
        self.assertEqual(result["total"], 0)
        self.assertEqual(stderr.getvalue().count("WARNING: Unpriced model"), 3)

    @patch.object(collector, "fx_rate", return_value=(1.0, None, False))
    def test_variant_tags_and_dates_still_inherit(self, _fx_rate):
        counts = {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        for model, expected in (("claude-opus-4-6-thinking", 30.0),
                                ("gemini-3.8-flash-high", 4.5),
                                ("claude-haiku-4-5-20251001", 6.0)):
            with self.subTest(model=model), redirect_stderr(io.StringIO()) as stderr:
                result = collector.price({model: counts})
                self.assertEqual(result["total"], expected)
                self.assertEqual(result["unpriced"], [])
                self.assertEqual(stderr.getvalue(), "")

    @patch.object(collector, "fx_rate", return_value=(1.0, None, False))
    def test_a_dated_price_change_leaves_earlier_usage_alone(self, _fx_rate):
        counts = {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 1_000_000}
        old, new = "2026-12-31", "2027-01-01"
        for model in ("gemini-3.6-flash-low", "gemini-3.7-flash-high", "gemini-3.8-flash"):
            with self.subTest(model=model):
                price = lambda *days: collector.price({(model, d): counts for d in days})
                self.assertEqual(price(old)["by_type"],
                                 {"input": 0.75, "output": 3.75, "cache_write": 0, "cache_read": 0.08})
                self.assertEqual(price(new)["by_type"],
                                 {"input": 1.5, "output": 7.5, "cache_write": 0, "cache_read": 0.15})
                both = price(old, new)
                self.assertEqual([r["model"] for r in both["by_model"]], [model])
                self.assertEqual(both["by_type"]["output"], 11.25)
        pro = {("gemini-3.1-pro-high", d): counts for d in (old, new)}
        self.assertEqual(collector.price(pro)["by_type"]["output"], 24.0)


class AgyIndexTests(unittest.TestCase):
    def test_usage_is_priced_on_its_own_day_and_old_index_entries_survive(self):
        def varint(n):
            out = b""
            while n > 127:
                out += bytes([n & 127 | 128]); n >>= 7
            return out + bytes([n])
        def msg(fields):
            return b"".join(varint(k << 3 | 2) + varint(len(v)) + v if isinstance(v, bytes)
                            else varint(k << 3) + varint(v) for k, v in fields.items())
        dec31, jan1 = 1798761599, 1798761600      # 23:59:59 and 00:00:00 UTC
        usage = msg({1: 1318, 2: 1_000_000, 3: 1_000_000})
        with TemporaryDirectory() as d:
            db = str(Path(d, "c.db"))
            con = sqlite3.connect(db)
            con.execute("create table steps (metadata blob)")
            con.executemany("insert into steps values (?)",
                            [(msg({1: msg({1: t}), 9: usage}),) for t in (dec31, jan1)])
            con.commit(); con.close()
            index = Path(d, "index.json")
            v2 = {"key": "v2:0:0", "byday": {}, "calls": 1, "bymodel": {"gemini-3.8-flash-high": {
                "input_tokens": 1_000_000, "output_tokens": 0, "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0, "calls": 1}}}
            index.write_text(json.dumps({db: v2, str(Path(d, "deleted.db")): v2}))
            with patch.object(collector, "AGY_CONVERSATION_DIRS", [d]), \
                 patch.object(collector, "AGY_TOKEN_INDEX", str(index)), \
                 patch.object(collector, "AGY_TOKEN_CACHE", str(Path(d, "cache.json"))), \
                 patch.object(collector, "fx_rate", return_value=(1.0, None, False)):
                data = collector.fetch_agy_tokens()
            self.assertEqual(list(json.loads(index.read_text())[db]["bydaymodel"]),
                             ["2026-12-31", "2027-01-01"])
        self.assertEqual(data["messages"], 3)
        self.assertEqual(data["cost"]["total"], 14.25)      # 4.50 + 9.00, and 0.75 undated


class UnpricedWatchTests(unittest.TestCase):
    def run_watch(self, state, *runs, sends=True):
        sent = []
        def fake_ntfy(title, msg):
            sent.append(title)
            return sends
        with patch.object(collector, "UNPRICED_SEEN", state), \
             patch.object(collector, "_ntfy", fake_ntfy):
            for unpriced in runs:
                collector._watch_unpriced({"tokens": {"cost": {"unpriced": unpriced}}})
        return sent

    def test_first_run_is_silent_then_each_new_model_alerts_once(self):
        with TemporaryDirectory() as d:
            sent = self.run_watch(str(Path(d, "seen.json")),
                                  ["<synthetic>", "old-gap"],
                                  ["<synthetic>", "old-gap", "claude-opus-5-6"],
                                  ["<synthetic>", "old-gap", "claude-opus-5-6"])
        self.assertEqual(sent, ["AI usage: no price for claude-opus-5-6"])

    def test_a_failed_send_is_retried(self):
        with TemporaryDirectory() as d:
            state = str(Path(d, "seen.json"))
            self.run_watch(state, [])
            first = self.run_watch(state, ["claude-opus-5-6"], sends=False)
            second = self.run_watch(state, ["claude-opus-5-6"])
        self.assertEqual((len(first), len(second)), (1, 1))

    def test_a_payload_without_costs_is_fine(self):
        with TemporaryDirectory() as d:
            self.assertEqual(self.run_watch(str(Path(d, "seen.json")), []), [])
            with patch.object(collector, "UNPRICED_SEEN", str(Path(d, "seen.json"))), \
                 patch.object(collector, "_ntfy", lambda *a: True):
                collector._watch_unpriced({"tokens": {"error": "no_sessions"}, "claude": None})


if __name__ == "__main__":
    unittest.main()
