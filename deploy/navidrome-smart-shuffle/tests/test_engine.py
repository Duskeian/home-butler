import io
import json
import os
import random
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import navidrome_smart_shuffle as nss
import tagger


def create_mock_db(db_path: str, single_user: bool = True, with_multi_library: bool = False):
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE user (
            id TEXT PRIMARY KEY,
            user_name TEXT NOT NULL,
            is_admin INTEGER DEFAULT 0
        );
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            artist TEXT NOT NULL,
            title TEXT NOT NULL,
            album TEXT DEFAULT '',
            genre TEXT DEFAULT '',
            year INTEGER DEFAULT 0,
            library_id INTEGER DEFAULT 1,
            missing INTEGER DEFAULT 0
        );
        CREATE TABLE user_library (
            user_id TEXT NOT NULL,
            library_id INTEGER NOT NULL
        );
        CREATE TABLE annotation (
            user_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            item_type TEXT NOT NULL,
            play_count INTEGER DEFAULT 0,
            play_date TEXT,
            rating INTEGER DEFAULT 0,
            rated_at TEXT,
            starred INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, item_id, item_type)
        );
        """
    )
    cur.execute("INSERT INTO user (id, user_name, is_admin) VALUES ('u1', 'alice', 1)")
    if not single_user:
        cur.execute("INSERT INTO user (id, user_name, is_admin) VALUES ('u2', 'bob', 0)")
        cur.execute("INSERT INTO user_library (user_id, library_id) VALUES ('u2', 1)")

    tracks = [
        ("t1", "ArtistA - Song1.mp3", "ArtistA", "Song1", "Alb1", "Dance", 2020, 1),
        ("t2", "ArtistB - Song2.mp3", "ArtistB", "Song2", "Alb2", "Dance", 2021, 1),
        ("t3", "ArtistC - Song3.mp3", "ArtistC", "Song3", "Alb3", "Rock", 1998, 1),
        ("t4", "ArtistD - Song4.mp3", "ArtistD", "Song4", "Alb4", "Folk", 2018, 1),
        ("t5", "ArtistE - Song5.mp3", "ArtistE", "Song5", "Alb5", "Dance", 2022, 1),
        ("t6", "ArtistF - Song6.mp3", "ArtistF", "Song6", "Alb6", "Pop", 2005, 1),
        ("t7", "ArtistG - Song7.mp3", "ArtistG", "Song7", "Alb7", "DJ", 2023, 1),
        ("t8", "ArtistH - Song8.mp3", "ArtistH", "Song8", "Alb8", "Pop", 2008, 1),
        ("t9", "ArtistI - Song9.mp3", "ArtistI", "Song9", "Alb9", "Pop", 2010, 1),
        ("t10", "ArtistJ - Song10.mp3", "ArtistJ", "Song10", "Alb10", "DJ", 2024, 1),
    ]
    if with_multi_library:
        tracks.append(("t_priv", "Private - SecretSong.mp3", "Private", "SecretSong", "AlbP", "Pop", 2024, 2))

    for tid, path, artist, title, album, genre, year, lib_id in tracks:
        cur.execute(
            "INSERT INTO media_file (id, path, artist, title, album, genre, year, library_id, missing) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (tid, path, artist, title, album, genre, year, lib_id),
        )

    # Pre-existing annotation on t1 with starred=1 and play_count=2
    cur.execute(
        "INSERT INTO annotation (user_id, item_id, item_type, play_count, play_date, rating, starred) VALUES ('u1', 't1', 'media_file', 2, '2026-12-01 10:00:00+00:00', 0, 1)"
    )
    # Give t2, t4, t6 play_count=1 so t3,t5,t7,t8,t9,t10 are in explore pool
    for tid in ("t2", "t4", "t6"):
        cur.execute(
            "INSERT INTO annotation (user_id, item_id, item_type, play_count, rating, starred) VALUES ('u1', ?, 'media_file', 1, 0, 0)",
            (tid,),
        )
    conn.commit()
    conn.close()


class TestSmartShuffle(unittest.TestCase):
    def setUp(self):
        random.seed(42)
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "navidrome.db")
        self.log_path = os.path.join(self.tmp.name, "latest_events.log")
        self.state_path = os.path.join(self.tmp.name, "state.json")
        self.profiles_path = os.path.join(self.tmp.name, "track_profiles.json")
        self.playlist_path = os.path.join(self.tmp.name, "★ Smart Favorites.m3u")
        create_mock_db(self.db_path, single_user=False)

        self.cfg = dict(nss.DEFAULT_CONFIG)
        self.cfg.update(
            {
                "db_path": self.db_path,
                "log_path": self.log_path,
                "state_path": self.state_path,
                "profiles_path": self.profiles_path,
                "playlist_path": self.playlist_path,
                "username": "alice",
                "player_filter": "MyCarApp",
                "sync_ratings": True,
            }
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_tagger_rule_mode_pop_fix_and_user_resolution(self):
        res = tagger.build_profiles(self.cfg, use_llm=False)
        self.assertEqual(res["total"], 10)
        self.assertEqual(res["added"], 10)
        with open(self.profiles_path, "r", encoding="utf-8") as f:
            profs = json.load(f)
        self.assertEqual(profs["t7"]["genre"], "dj_dance")
        self.assertEqual(profs["t3"]["genre"], "rock")
        # L1 regression: "Pop" must not match "op" -> anime_jp
        self.assertEqual(profs["t6"]["genre"], "western_pop")

        single_db = os.path.join(self.tmp.name, "single.db")
        create_mock_db(single_db, single_user=True)
        conn = nss.open_navidrome_db(single_db, readonly=True)
        uid, uname, _ = nss.resolve_user(conn.cursor(), {"username": "", "user_id": ""})
        conn.close()
        self.assertEqual((uid, uname), ("u1", "alice"))

    def test_scoring_user_isolation_unquoted_logfmt_and_manual_rating_preserve(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        # Set manual rating=2 on t2, should be preserved when preserve_manual_ratings=True
        conn = nss.open_navidrome_db(self.db_path, readonly=False)
        conn.execute("UPDATE annotation SET rating=2 WHERE user_id='u1' AND item_id='t2'")
        conn.commit()
        conn.close()

        # Mix quoted & unquoted logfmt fields + another user (bob) event that must be ignored
        log_lines = [
            'time="2026-12-18T08:00:00Z" level=info msg="Now Playing" artist=ArtistA title=Song1 player=MyCarApp user=alice',
            'time="2026-12-18T08:03:20Z" level=info msg=Scrobbled artist=ArtistA title=Song1 user=alice',
            'time="2026-12-18T08:03:25Z" level=info msg="Now Playing" artist=ArtistC title=Song3 player=MyCarApp user=bob',
            'time="2026-12-18T08:03:30Z" level=info msg="Now Playing" artist=ArtistC title=Song3 player=MyCarApp user=alice',
            'time="2026-12-18T08:03:40Z" level=info msg="Now Playing" artist=ArtistD title=Song4 player=MyCarApp user=alice',
            'time="2026-12-18T08:04:10Z" level=info msg="Now Playing" artist=ArtistB title=Song2 player=MyCarApp user=alice',
            'time="2026-12-18T08:07:30Z" level=info msg=Scrobbled artist=ArtistB title=Song2 player=MyCarApp user=alice',
        ]
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write("\n".join(log_lines) + "\n")

        now = datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc)
        res = nss.run_engine(self.cfg, now_utc=now)
        self.assertEqual(res["status"], "updated")

        with open(self.state_path, "r", encoding="utf-8") as f:
            st = json.load(f)

        self.assertEqual(st["weights"]["t1"], 130.0)
        self.assertEqual(st["weights"]["t3"], 75.0)
        self.assertEqual(st["weights"]["t4"], 105.0)
        self.assertGreater(st["tag_scores"].get("genre:dj_dance", 0.0), st["tag_scores"].get("genre:rock", 0.0))

        conn = nss.open_navidrome_db(self.db_path, readonly=True)
        r1 = conn.execute("SELECT play_count, rating, starred FROM annotation WHERE user_id='u1' AND item_id='t1'").fetchone()
        r2 = conn.execute("SELECT rating FROM annotation WHERE user_id='u1' AND item_id='t2'").fetchone()
        conn.close()
        self.assertEqual((r1[0], r1[1], r1[2]), (2, 5, 1))
        self.assertEqual(r2[0], 2)  # Manual rating preserved
        self.assertEqual(res["ordered_preview"][4]["mode"], "explore")

    def test_cross_batch_scrobble_and_dry_run(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        t0 = datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc)
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write(
                f'time="{t0.isoformat().replace("+00:00", "Z")}" level=info msg="Now Playing" artist=ArtistE title=Song5 player=MyCarApp user=alice\n'
            )

        dry = nss.run_engine(self.cfg, dry_run=True, now_utc=t0 + timedelta(minutes=1))
        self.assertEqual(dry["status"], "dry_run")
        self.assertFalse(os.path.exists(self.state_path))

        nss.run_engine(self.cfg, now_utc=t0 + timedelta(minutes=1))
        # Batch 2 arrives with only Scrobbled
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(
                f'time="{(t0 + timedelta(minutes=3)).isoformat().replace("+00:00", "Z")}" level=info msg=Scrobbled artist=ArtistE title=Song5 player=MyCarApp user=alice\n'
            )
        nss.run_engine(self.cfg, now_utc=t0 + timedelta(minutes=20))
        with open(self.state_path, "r", encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["weights"]["t5"], 115.0)

    def test_multi_library_isolation_and_llm_malformed_responses(self):
        lib_db = os.path.join(self.tmp.name, "lib.db")
        create_mock_db(lib_db, single_user=False, with_multi_library=True)
        cfg_bob = dict(self.cfg)
        cfg_bob.update({"db_path": lib_db, "username": "bob"})

        # Bob only has library_id=1, must NOT include t_priv (library_id=2)
        res = tagger.build_profiles(cfg_bob, use_llm=False)
        self.assertEqual(res["total"], 10)
        with open(self.profiles_path, "r", encoding="utf-8") as f:
            profs = json.load(f)
        self.assertNotIn("t_priv", profs)

        # Malformed LLM payloads must fall back gracefully without crashing
        for bad_obj in (
            {"choices": []},
            {"choices": [{"message": {"content": None}}]},
            {"choices": [{"message": {"content": "[]"}}]},
            {"choices": [{"message": {"content": '{"t1":{"genre":[]}}'}}]},
        ):
            with patch.object(
                tagger.urllib.request,
                "urlopen",
                lambda req, timeout, obj=bad_obj: io.BytesIO(json.dumps(obj).encode("utf-8")),
            ):
                stats = tagger.build_profiles(cfg_bob, use_llm=True, api_base="https://example.invalid/v1", overwrite=True)
                self.assertEqual(stats["total"], 10)

    def test_idle_deferral_skip_and_no_double_recovery(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        t0 = datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc)
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write(
                f'time="{t0.isoformat().replace("+00:00", "Z")}" level=info msg="Now Playing" artist=ArtistC title=Song3 player=MyCarApp user=alice\n'
                f'time="{(t0 + timedelta(seconds=10)).isoformat().replace("+00:00", "Z")}" level=info msg="Now Playing" artist=ArtistA title=Song1 player=MyCarApp user=alice\n'
            )

        res_defer = nss.run_engine(self.cfg, idle_minutes=15, now_utc=t0 + timedelta(minutes=5))
        self.assertEqual(res_defer["status"], "deferred")
        self.assertFalse(os.path.exists(self.state_path))

        res_ok = nss.run_engine(self.cfg, idle_minutes=15, now_utc=t0 + timedelta(minutes=20))
        self.assertEqual(res_ok["status"], "updated")

        res_skip = nss.run_engine(self.cfg, idle_minutes=15, now_utc=t0 + timedelta(minutes=25))
        self.assertEqual(res_skip["status"], "skipped")

        with open(self.state_path, "r", encoding="utf-8") as f:
            w_t3_before = json.load(f)["weights"]["t3"]

        t1 = t0 + timedelta(hours=2)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(
                f'time="{t1.isoformat().replace("+00:00", "Z")}" level=info msg="Now Playing" artist=ArtistA title=Song1 player=MyCarApp user=alice\n'
                f'time="{(t1 + timedelta(minutes=3)).isoformat().replace("+00:00", "Z")}" level=info msg=Scrobbled artist=ArtistA title=Song1 player=MyCarApp user=alice\n'
            )
        nss.run_engine(self.cfg, idle_minutes=15, now_utc=t1 + timedelta(minutes=20))
        with open(self.state_path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["weights"]["t3"], w_t3_before)


if __name__ == "__main__":
    unittest.main()
