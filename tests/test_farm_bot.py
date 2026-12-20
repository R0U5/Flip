"""Tests for Flip's pure helpers, OAuth token picker, and FarmBot replies.

Run from the repo root:  python3 -m unittest discover -s tests -v
No network or Twitch credentials are required.
"""

import base64
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import farm_bot as fb
import get_citrus_auth as auth


def make_jwt(exp, payload=None):
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "none", "typ": "JWT"}).encode()
    ).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(
        json.dumps(payload if payload is not None else {"exp": exp}).encode()
    ).rstrip(b"=").decode()
    return f"{header}.{body}.signature"


class HarvestParsingTests(unittest.TestCase):
    def test_comma_count(self):
        self.assertEqual(fb.parse_harvest_count("harvested 86,751 oranges🍊!"), 86751)

    def test_plain_count(self):
        self.assertEqual(fb.parse_harvest_count("You harvested 1,234 oranges"), 1234)

    def test_zero(self):
        self.assertEqual(fb.parse_harvest_count("gathered 0 oranges"), 0)

    def test_no_harvest(self):
        self.assertIsNone(fb.parse_harvest_count("not a harvest"))

    def test_durations(self):
        self.assertEqual(fb.parse_duration("ready in 4m 59s"), 299)
        self.assertEqual(fb.parse_duration("4h"), 14400)
        self.assertEqual(fb.parse_duration("30s"), 30)
        self.assertIsNone(fb.parse_duration("no time"))

    def test_format_duration(self):
        self.assertEqual(fb.format_duration(3661), "1h 1m 1s")
        self.assertEqual(fb.format_duration(0), "0s")
        self.assertEqual(fb.format_duration(90), "1m 30s")

    def test_visible_width(self):
        self.assertEqual(fb.visible_width("a🍊b"), 4)
        self.assertEqual(fb.visible_width("\x1b[32mok\x1b[0m"), 2)


class TokenPickerTests(unittest.TestCase):
    def test_picks_unexpired_furthest_expiry_and_dedupes(self):
        soon = make_jwt(int(time.time()) + 100)
        later = make_jwt(int(time.time()) + 1000)
        expired = make_jwt(int(time.time()) - 100)
        text = f"{soon} {later} {expired} {soon}"
        self.assertEqual(auth.pick_tokens(text), [later, soon])

    def test_no_usable_token(self):
        expired = make_jwt(int(time.time()) - 10)
        self.assertEqual(auth.pick_tokens(expired), [])
        self.assertIsNone(auth.pick_token(expired))

    def test_finish_skips_rejected_and_saves_valid(self):
        rejected = make_jwt(int(time.time()) + 2000)
        good = make_jwt(int(time.time()) + 1000)
        text = f"{rejected} {good}"
        with mock.patch.object(auth, "verify", side_effect=[False, True]) as verify, \
                mock.patch.object(auth, "save") as save:
            auth.finish(text)
        verify.assert_has_calls([mock.call(rejected), mock.call(good)])
        save.assert_called_once_with(good)

    def test_finish_saves_best_when_unverified(self):
        first = make_jwt(int(time.time()) + 1000)
        second = make_jwt(int(time.time()) + 2000)
        with mock.patch.object(auth, "verify", return_value=None), \
                mock.patch.object(auth, "save") as save, \
                contextlib.redirect_stdout(io.StringIO()):
            auth.finish(f"{first} {second}")
        save.assert_called_once_with(second)

    def test_finish_exits_when_all_rejected(self):
        tokens = " ".join(make_jwt(int(time.time()) + 1000 + i)
                         for i in range(2))
        with mock.patch.object(auth, "verify", return_value=False), \
                mock.patch.object(auth, "save") as save, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                auth.finish(tokens)
        save.assert_not_called()


class TokenCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cache = fb.TOKEN_CACHE_FILE
        self.cfg = fb.DEFAULT_CONFIG.copy()
        self.cfg.update(client_id="x", client_secret="y", refresh_token="z")

    def tearDown(self):
        fb.TOKEN_CACHE_FILE = self.old_cache
        self.tmp.cleanup()

    def test_creates_parent_and_writes_token(self):
        fb.TOKEN_CACHE_FILE = os.path.join(self.tmp.name, "a", "b", "token_cache.json")
        tm = fb.TokenManager(self.cfg)
        self.assertTrue(tm.save_tokens("abc"))
        with open(fb.TOKEN_CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["access_token"], "abc")

    def test_returns_false_when_parent_impossible(self):
        blocker = os.path.join(self.tmp.name, "blocker")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("x")
        fb.TOKEN_CACHE_FILE = os.path.join(blocker, "token_cache.json")
        tm = fb.TokenManager(self.cfg)
        self.assertFalse(tm.save_tokens("abc"))


class FarmBotReplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = fb.DEFAULT_CONFIG.copy()
        self.cfg.update({
            "channel": "testchannel",
            "alert_bot": "alert",
            "farm_command": "!farm",
            "harvest_command": "!harvest",
            "dry_run": True,
            "require_live": False,
            "max_wait_seconds": 3600,
            "log_file": os.path.join(self.tmp.name, "log.csv"),
        })
        self.bot = fb.FarmBot(self.cfg)
        self.bot.irc = type("I", (), {
            "send_chat": lambda self, text: None,
            "total_sent": 0,
        })()
        self.bot.citrus = type("C", (), {
            "ensure_powerups": lambda self, dry_run=False: [],
            "ensure_upgrades": lambda self, dry_run=False: [],
        })()

    def tearDown(self):
        self.tmp.cleanup()

    def _reset(self, awaiting=None, cycle=None):
        self.bot.awaiting = awaiting
        self.bot.cycle = cycle if cycle is not None else {}
        self.bot.next_send = None

    def test_ready_without_awaiting_schedules_harvest(self):
        self._reset()
        self.bot.handle_reply("Harvest is ready")
        self.assertEqual(self.bot.next_send["kind"], "harvest")

    def test_no_farm_phrase_schedules_farm(self):
        self._reset(awaiting={"kind": "farm", "deadline": time.time() + 100},
                    cycle={"farm_sent": time.time()})
        self.bot.handle_reply("not growing anything")
        self.assertEqual(self.bot.next_send["kind"], "farm")

    def test_harvest_count_logs_cycle_and_schedules_farm(self):
        self._reset(awaiting={"kind": "harvest", "deadline": time.time() + 100},
                    cycle={"farm_sent": time.time() - 10, "reported_wait": 10})
        self.bot.handle_reply("Harvested 5 oranges🍊!")
        self.assertEqual(self.bot._total_harvested, 5)
        self.assertEqual(self.bot.next_send["kind"], "farm")
        with open(self.cfg["log_file"], encoding="utf-8") as f:
            rows = f.read().strip().splitlines()
        self.assertEqual(rows[0],
                         "farm_sent_at,reported_wait_s,harvest_sent_at,"
                         "observed_cycle_s,result")
        self.assertEqual(len(rows), 2)

    def test_growing_resyncs_harvest_time(self):
        self._reset(awaiting={"kind": "harvest", "deadline": time.time() + 100},
                    cycle={"farm_sent": time.time() - 10, "reported_wait": 30})
        self.bot.handle_reply("Your crop is ready in 4m 59s")
        self.assertEqual(self.bot.next_send["kind"], "harvest")
        delay = self.bot.next_send["at"] - time.time()
        self.assertGreater(delay, 280)
        self.assertLess(delay, 320)
        self.assertEqual(self.bot.cycle["reported_wait"], 299)


if __name__ == "__main__":
    unittest.main()