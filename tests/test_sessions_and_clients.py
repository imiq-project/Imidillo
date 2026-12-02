"""Session snapshot file, rate-limit identity and backup pruning."""
import importlib.util
import json
import os
import pathlib
import tempfile
import time
import unittest

from services.client_identity import is_proxy_address, rate_limit_key
from services.session_store import SessionStore, hash_token

ROOT = pathlib.Path(__file__).resolve().parents[1]


class SessionSnapshot(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "sub", "sessions.json")
        self.store = SessionStore(self.path, ttl_seconds=1800)

    def state(self, age=0.0):
        now = time.time()
        return dict(
            last_active={"live": now - age, "idle": now - 5000},
            histories={"live": [{"role": "user", "content": "Where is the Mensa?"}], "idle": [{"role": "user", "content": "x"}]},
            tokens={"live": hash_token("secret-live"), "idle": hash_token("secret-idle")},
            pinned={"live": [{"name": "Mensa Uni", "lat": 52.14, "lon": 11.647, "kind": "place"}]},
        )

    def test_round_trip_keeps_live_sessions_only(self):
        self.assertTrue(self.store.save(**self.state()))
        back = self.store.load()
        self.assertEqual(set(back["tokens"]), {"live"})
        self.assertEqual(back["histories"]["live"][0]["content"], "Where is the Mensa?")
        self.assertEqual(back["pinned"]["live"][0]["name"], "Mensa Uni")

    def test_the_token_itself_is_never_on_disk(self):
        self.store.save(**self.state())
        raw = pathlib.Path(self.path).read_text(encoding="utf-8")
        self.assertNotIn("secret-live", raw)
        self.assertIn(hash_token("secret-live"), raw)

    def test_a_session_that_expired_while_the_server_was_down_is_dropped(self):
        self.store.save(**self.state(age=1700))
        payload = json.loads(pathlib.Path(self.path).read_text(encoding="utf-8"))
        payload["last_active"]["live"] -= 200           # now idle for longer than the timeout
        pathlib.Path(self.path).write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(self.store.load()["tokens"], {})

    def test_missing_or_broken_file_means_empty(self):
        self.assertEqual(self.store.load()["tokens"], {})
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        pathlib.Path(self.path).write_text("{ not json", encoding="utf-8")
        self.assertEqual(self.store.load()["tokens"], {})

    def test_disabled_store_writes_nothing(self):
        off = SessionStore("", ttl_seconds=1800)
        self.assertFalse(off.enabled)
        self.assertFalse(off.save(**self.state()))
        self.assertEqual(off.load()["tokens"], {})


class RateLimitIdentity(unittest.TestCase):
    def test_what_counts_as_a_proxy(self):
        for host in ("127.0.0.1", "10.0.0.7", "172.18.0.1", "192.168.1.5", "::1"):
            self.assertTrue(is_proxy_address(host), host)
        for host in ("141.44.1.9", "8.8.8.8", "unknown"):
            self.assertFalse(is_proxy_address(host), host)

    def test_a_public_client_cannot_choose_its_bucket(self):
        self.assertEqual(rate_limit_key("93.184.216.34", {"x-forwarded-for": "1.2.3.4"}), "93.184.216.34")

    def test_behind_a_proxy_the_forwarded_client_counts(self):
        self.assertEqual(rate_limit_key("172.18.0.1", {"x-forwarded-for": "141.44.1.9"}, "s1"), "141.44.1.9")
        self.assertEqual(rate_limit_key("127.0.0.1", {"x-real-ip": "141.44.1.9"}, "s1"), "141.44.1.9")

    def test_a_forged_first_entry_is_ignored(self):
        # the client sent "8.8.8.8"; the proxy appended the address it really saw
        self.assertEqual(rate_limit_key("127.0.0.1", {"x-forwarded-for": "8.8.8.8, 141.44.1.9"}, "s1"), "141.44.1.9")

    def test_a_chain_of_proxies(self):
        self.assertEqual(rate_limit_key("10.0.0.2", {"x-forwarded-for": "141.44.1.9, 10.0.0.7"}, "s1"), "141.44.1.9")

    def test_a_proxy_that_forwards_nothing_counts_per_conversation(self):
        self.assertEqual(rate_limit_key("127.0.0.1", {}, "abc"), "127.0.0.1|abc")
        self.assertEqual(rate_limit_key("127.0.0.1", {}), "127.0.0.1")
        self.assertEqual(rate_limit_key("127.0.0.1", {"x-forwarded-for": "not-an-ip"}, "s1"), "127.0.0.1|s1")


class BackupPruning(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("dump_backup", ROOT / "ingestion" / "loaders" / "dump_backup.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.dir = pathlib.Path(tempfile.mkdtemp())

    def dump(self, tag, stamp):
        for kind in ("nodes", "relationships", "counts"):
            (self.dir / (f"{kind}_{tag}_{stamp}.json" if tag else f"{kind}_{stamp}.json")).write_text("{}")

    def test_only_old_dumps_of_the_same_tag_go(self):
        for stamp in ("2026-11-01T0330", "2026-11-08T0330", "2026-11-15T0330"):
            self.dump("weekly", stamp)
        self.dump("", "2026-12-01T1651")
        self.dump("before-graph-fixes", "2026-12-02T0959")
        removed = self.module.prune_old_dumps(self.dir, "weekly", 2)
        self.assertEqual(len(removed), 3)
        self.assertTrue(all("2026-11-01T0330" in name for name in removed))
        left = {p.name for p in self.dir.iterdir()}
        self.assertIn("nodes_2026-12-01T1651.json", left)
        self.assertIn("nodes_before-graph-fixes_2026-12-02T0959.json", left)
        self.assertIn("nodes_weekly_2026-11-15T0330.json", left)

    def test_untagged_pruning_leaves_tagged_dumps_alone(self):
        self.dump("weekly", "2026-11-01T0330")
        self.dump("", "2026-12-01T1651")
        self.assertEqual(self.module.prune_old_dumps(self.dir, "", 1), [])


if __name__ == "__main__":
    unittest.main()
