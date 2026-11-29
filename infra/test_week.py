import datetime
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("collector", Path(__file__).with_name("collector.py"))
collector = importlib.util.module_from_spec(spec)
with TemporaryDirectory(dir=Path(__file__).parent) as state_dir:
    with patch("os.path.expanduser", side_effect=lambda path: str(Path(state_dir) / path[2:])):
        spec.loader.exec_module(collector)

UTC = datetime.timezone.utc


def counts(inp=0, out=0, write=0, read=0):
    return {"input_tokens": inp, "output_tokens": out,
            "cache_creation_input_tokens": write, "cache_read_input_tokens": read}


class WeekStartTests(unittest.TestCase):
    def start(self, reading, now):
        with TemporaryDirectory() as d, patch.object(collector, "STATE_DIR", d):
            if reading is not None:
                Path(d, "claude.json").write_text(json.dumps(reading))
            return collector._week_start(now)

    def reading(self, resets_at):
        return {"limits": {"weekly_all": {"resets_at": resets_at}}}

    def test_window_opens_seven_days_before_the_reset(self):
        got = self.start(self.reading("2026-12-05T14:59:59.661754+00:00"),
                         datetime.datetime(2026, 11, 29, 8, 0, tzinfo=UTC))
        self.assertEqual(got, "2026-11-28T14:59:59")

    def test_a_reset_already_past_is_the_new_window_start(self):
        got = self.start(self.reading("2026-12-05T14:59:59+00:00"),
                         datetime.datetime(2026, 12, 5, 15, 30, tzinfo=UTC))
        self.assertEqual(got, "2026-12-05T14:59:59")

    def test_no_reading_means_no_window(self):
        now = datetime.datetime(2026, 11, 29, tzinfo=UTC)
        self.assertIsNone(self.start(None, now))
        self.assertIsNone(self.start({"limits": {}}, now))


class WeekSplitTests(unittest.TestCase):
    START = "2026-11-28T14:59:59"

    def test_shares_follow_list_price_not_token_count(self):
        # Opus 5 output is 25 USD/M and Sonnet 5 is 10: equal tokens, unequal shares.
        week = {("aaaaaaaa-1", "claude-opus-5"): counts(out=1_000_000),
                ("bbbbbbbb-2", "claude-sonnet-5"): counts(out=1_000_000),
                ("bbbbbbbb-2", "claude-opus-5"): counts(out=2_000_000)}
        info = {"aaaaaaaa-1": {"label": "home (interactive)", "title": "Chat about bikes"},
                "bbbbbbbb-2": {"label": "code: thing", "prompt": "Fix the build"}}
        got = collector._week_split(week, info, self.START)
        self.assertEqual(got["start"], "2026-11-28T14:59:59Z")
        self.assertEqual(got["by_model"], [{"name": "claude-opus-5", "share": 0.8824},
                                           {"name": "claude-sonnet-5", "share": 0.1176}])
        self.assertEqual(got["by_activity"], [{"name": "code: thing", "share": 0.7059},
                                              {"name": "home (interactive)", "share": 0.2941}])
        self.assertEqual(got["sessions"], [
            {"id": "bbbbbbbb", "share": 0.7059, "activity": "code: thing", "name": "Fix the build"},
            {"id": "aaaaaaaa", "share": 0.2941, "activity": "home (interactive)",
             "name": "Chat about bikes"}])

    def test_unpriced_models_are_named_not_dropped(self):
        week = {("a", "claude-invented-99"): counts(inp=1, out=5_000_000, write=10, read=999),
                ("b", "claude-invented-99"): counts(out=100),
                ("a", "<synthetic>"): counts(),
                ("a", "claude-opus-5"): counts(out=1_000_000)}
        got = collector._week_split(week, {"a": {"label": "vault"}}, self.START)
        self.assertEqual(got["by_model"], [{"name": "claude-opus-5", "share": 1.0}])
        # Billed tokens: cache reads excluded, as everywhere else in the app.
        self.assertEqual(got["unpriced"], [{"name": "claude-invented-99", "tokens": 5_000_111}])

    def test_a_week_of_only_unpriced_models_still_names_them(self):
        got = collector._week_split({("a", "claude-opus-5-6"): counts(out=7)},
                                    {"a": {"label": "vault"}}, self.START)
        self.assertEqual(got["by_model"], [])
        self.assertEqual(got["unpriced"], [{"name": "claude-opus-5-6", "tokens": 7}])

    def test_an_empty_week_has_no_rows(self):
        got = collector._week_split({}, {}, self.START)
        self.assertEqual((got["by_model"], got["by_activity"], got["sessions"], got["unpriced"]),
                         ([], [], [], []))


class SessionKindTests(unittest.TestCase):
    def test_a_skill_or_slash_command_names_the_activity(self):
        for prompt, want in (
                ("Base directory for this skill: /Users/x/.claude/skills/vault-lint\n\n# Lint",
                 "skill: vault-lint"),
                ("Run /process-inbox as an autonomous run", "skill: process-inbox"),
                ("/code-review high", "skill: code-review"),
                ("<command-message>x</command-message><command-name>/session-end</command-name>",
                 "skill: session-end"),
                ("Why is the build slow?", "home (interactive)"),
                (None, "home (interactive)")):
            with self.subTest(prompt=prompt):
                self.assertEqual(collector._session_kind(prompt, "home (interactive)"), want)

    def test_config_rules_win_and_see_the_directory_too(self):
        rules = [["research loop|loop-work", "research loop"]]
        with patch.object(collector, "ACTIVITY_RULES", rules):
            self.assertEqual(collector._session_kind("Run the Research Loop. /x", "home"),
                             "research loop")
            self.assertEqual(collector._session_kind("hello", "home: loop-work-17"),
                             "research loop")
            self.assertEqual(collector._session_kind("hello", "vault"), "vault")


class NoteSessionTests(unittest.TestCase):
    def note(self, *records):
        info = {}
        return [collector._note_session(json.dumps(r), info) for r in records], info

    def test_first_real_prompt_and_latest_title_are_kept(self):
        user = lambda content, **kw: {"type": "user", "sessionId": "s1",
                                      "message": {"role": "user", "content": content}, **kw}
        found, info = self.note(
            user("<system-reminder>noise</system-reminder>"),
            user([{"type": "tool_result", "content": "x"}]),
            user("subagent brief", isSidechain=True),
            user([{"type": "text", "text": "  Plan the trip  "}]),
            user("A later message"),
            {"type": "custom-title", "sessionId": "s1", "customTitle": "Draft"},
            {"type": "custom-title", "sessionId": "s1", "customTitle": "Trip plan"})
        self.assertEqual(found, [False, False, False, True, True, False, False])
        self.assertEqual(info, {"s1": {"prompt": "Plan the trip", "title": "Trip plan"}})

    def test_a_pasted_image_note_is_not_the_prompt(self):
        found, info = self.note({"type": "user", "sessionId": "s2", "message": {
            "content": "[Image: original 2600x1475, displayed at 2568x1456.] What is this?"}})
        self.assertEqual(info, {"s2": {"prompt": "What is this?"}})

    def test_garbage_is_ignored(self):
        info = {}
        self.assertFalse(collector._note_session("{not json", info))
        self.assertFalse(collector._note_session('{"type":"user"}', info))
        self.assertEqual(info, {})


if __name__ == "__main__":
    unittest.main()
