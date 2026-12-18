import io
import json
import os
import random
import sqlite3
import tempfile
import time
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

        self.assertEqual(st["weights"]["t1"], 128.88)
        self.assertEqual(st["weights"]["t3"], 75.0)
        self.assertEqual(st["weights"]["t4"], 105.0)
        self.assertGreater(st["tag_scores"].get("genre:dj_dance", 0.0), st["tag_scores"].get("genre:rock", 0.0))

        conn = nss.open_navidrome_db(self.db_path, readonly=True)
        r1 = conn.execute("SELECT play_count, rating, starred FROM annotation WHERE user_id='u1' AND item_id='t1'").fetchone()
        r2 = conn.execute("SELECT rating FROM annotation WHERE user_id='u1' AND item_id='t2'").fetchone()
        conn.close()
        self.assertEqual((r1[0], r1[1], r1[2]), (2, 4, 1))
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

    def test_offline_scrobbles_paused_resume_retry_dedup_and_same_second_order(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        log_lines = [
            # 1) >900s paused resume: NP at 08:00, Scrobbled 1 hour later
            'time="2026-12-18T08:00:00Z" level=info msg="Now Playing" artist=ArtistE title=Song5 player=MyCarApp user=alice',
            'time="2026-12-18T09:00:00Z" level=info msg=Scrobbled artist=ArtistE title=Song5 timestamp="2026-12-18 09:00:00.000 +0000 UTC" user=alice',
            # 2) Offline batch scrobbles without prior NP, uploaded in same second
            'time="2026-12-18T09:05:00Z" level=info msg=Scrobbled artist=ArtistG title=Song7 timestamp="2026-12-14 01:02:03.825 +0000 UTC" user=alice',
            'time="2026-12-18T09:05:00Z" level=info msg=Scrobbled artist=ArtistH title=Song8 timestamp="2026-12-14 02:05:10.100 +0000 UTC" user=alice',
            # 3) Network-retry duplicate scrobble 68s later with identical timestamp
            'time="2026-12-18T09:06:08Z" level=info msg=Scrobbled artist=ArtistG title=Song7 timestamp="2026-12-14 01:02:03.825 +0000 UTC" user=alice',
            # 4) Same-second Scrobbled then NP (must preserve file order -> Song9 completes, Song10 starts)
            'time="2026-12-18T09:10:00Z" level=info msg="Now Playing" artist=ArtistI title=Song9 player=MyCarApp user=alice',
            'time="2026-12-18T09:15:00Z" level=info msg=Scrobbled artist=ArtistI title=Song9 timestamp="2026-12-18 09:15:00.000 +0000 UTC" user=alice',
            'time="2026-12-18T09:15:00Z" level=info msg="Now Playing" artist=ArtistJ title=Song10 player=MyCarApp user=alice',
            # 5) Excluded player NP + empty-player Scrobble must be ignored when player_filter is set
            'time="2026-12-18T09:20:00Z" level=info msg="Now Playing" artist=ArtistF title=Song6 player=WebBrowser user=alice',
            'time="2026-12-18T09:23:00Z" level=info msg=Scrobbled artist=ArtistF title=Song6 timestamp="2026-12-18 09:23:00.000 +0000 UTC" user=alice',
        ]
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write("\n".join(log_lines) + "\n")

        now = datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc)
        res = nss.run_engine(self.cfg, now_utc=now)
        self.assertEqual(res["status"], "updated")
        with open(self.state_path, "r", encoding="utf-8") as f:
            st = json.load(f)

        self.assertEqual(res["feedback_actions"], 4)  # t5, t7 (deduped), t8, t9; excluded player t6 ignored
        self.assertEqual(st["weights"]["t5"], 115.0)
        self.assertEqual(st["weights"]["t7"], 115.0)  # Deduped: +15 once, not +30
        self.assertEqual(st["weights"]["t8"], 115.0)
        self.assertEqual(st["weights"]["t9"], 115.0)
        self.assertEqual(st["weights"]["t6"], 115.0)  # t6 has play_count=1 bootstrap (115.0), excluded player ignored

    def test_preload_flash_duplicate_np_async_scrobble_rollback_and_player_normalization(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        cfg = dict(self.cfg, player_filter="Primuse")
        log_lines = [
            # Player string drift: Primuse [Primuse] -> Primuse []
            'time="2026-12-18T08:00:00Z" level=info msg="Now Playing" artist=ArtistE title=Song5 player="Primuse [Primuse]" user=alice',
            # <1.5s preload flash -> must NOT penalize Song5
            'time="2026-12-18T08:00:01Z" level=info msg="Now Playing" artist=ArtistG title=Song7 player="Primuse []" user=alice',
            # Duplicate same-track NP -> must NOT penalize Song7
            'time="2026-12-18T08:00:10Z" level=info msg="Now Playing" artist=ArtistG title=Song7 player="Primuse [Primuse]" user=alice',
            # Async out-of-order: Song8 NP arrives at 08:03:00 (20s after Song7 NP, would look like skip_med),
            # then Song7 Scrobbled arrives 2s later at 08:03:02 -> must roll back skip_med and award scrobble!
            'time="2026-12-18T08:00:12Z" level=info msg="Now Playing" artist=ArtistH title=Song8 player="Primuse []" user=alice',
            'time="2026-12-18T08:00:14Z" level=info msg=Scrobbled artist=ArtistG title=Song7 timestamp="2026-12-18 08:00:11.000 +0000 UTC" user=alice',
            # Repeat-one scrobbles in same batch: diminishing returns (1.0 / 0.5 / 0.2)
            'time="2026-12-18T08:05:00Z" level=info msg=Scrobbled artist=ArtistI title=Song9 timestamp="2026-12-18 08:05:00 +0000 UTC" user=alice',
            'time="2026-12-18T08:09:00Z" level=info msg=Scrobbled artist=ArtistI title=Song9 timestamp="2026-12-18 08:09:00 +0000 UTC" user=alice',
            'time="2026-12-18T08:13:00Z" level=info msg=Scrobbled artist=ArtistI title=Song9 timestamp="2026-12-18 08:13:00 +0000 UTC" user=alice',
        ]
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write("\n".join(log_lines) + "\n")

        nss.run_engine(cfg, now_utc=datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc))
        with open(self.state_path, "r", encoding="utf-8") as f:
            st = json.load(f)

        self.assertEqual(st["weights"]["t5"], 100.0)
        self.assertEqual(st["weights"]["t7"], 115.0)
        # Repeat-one: 100 + 15 + 7.5*(200-115)/200 + 3.0*(200-118.1875)/200
        self.assertLess(st["weights"]["t9"], 130.0)
        self.assertGreater(st["weights"]["t9"], 120.0)

    def test_preserve_manual_ratings_tracks_synced_and_detects_user_override(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        # Pre-existing manual 2★ on t2; t4 has play_count=1 and rating=0
        conn = nss.open_navidrome_db(self.db_path, readonly=False)
        conn.execute("UPDATE annotation SET rating=2 WHERE user_id='u1' AND item_id='t2'")
        conn.commit()
        conn.close()

        t0 = datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc)
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write(
                f'time="{t0.isoformat().replace("+00:00", "Z")}" level=info msg=Scrobbled artist=ArtistD title=Song4 user=alice\n'
            )
        nss.run_engine(self.cfg, now_utc=t0 + timedelta(minutes=5))

        conn = nss.open_navidrome_db(self.db_path, readonly=True)
        r_t4 = conn.execute("SELECT rating FROM annotation WHERE user_id='u1' AND item_id='t4'").fetchone()[0]
        conn.close()
        self.assertEqual(r_t4, 3)  # 100 + 15 = 115.0 -> 3★ (play_count=1 already covered by log_completes)

        # Run 2: t4 gets 4 more scrobbles in one batch -> crosses 4★ (>=122), proving it is NOT frozen!
        for i in range(1, 5):
            ts = t0 + timedelta(hours=i)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(
                    f'time="{ts.isoformat().replace("+00:00", "Z")}" level=info msg=Scrobbled artist=ArtistD title=Song4 timestamp="{ts.strftime("%Y-%m-%d %H:%M:%S +0000 UTC")}" user=alice\n'
                )
        nss.run_engine(self.cfg, now_utc=t0 + timedelta(hours=6))

        conn = nss.open_navidrome_db(self.db_path, readonly=True)
        r_t4_after = conn.execute("SELECT rating FROM annotation WHERE user_id='u1' AND item_id='t4'").fetchone()[0]
        r_t2_after = conn.execute("SELECT rating FROM annotation WHERE user_id='u1' AND item_id='t2'").fetchone()[0]
        conn.close()
        self.assertEqual(r_t4_after, 4)
        self.assertEqual(r_t2_after, 2)

        # User manually overrides t4 to 1★ in Navidrome -> engine must detect & preserve it
        conn = nss.open_navidrome_db(self.db_path, readonly=False)
        conn.execute("UPDATE annotation SET rating=1 WHERE user_id='u1' AND item_id='t4'")
        conn.commit()
        conn.close()

        ts2 = t0 + timedelta(hours=8)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(
                f'time="{ts2.isoformat().replace("+00:00", "Z")}" level=info msg=Scrobbled artist=ArtistD title=Song4 timestamp="{ts2.strftime("%Y-%m-%d %H:%M:%S +0000 UTC")}" user=alice\n'
            )
        nss.run_engine(self.cfg, now_utc=ts2 + timedelta(minutes=10))
        conn = nss.open_navidrome_db(self.db_path, readonly=True)
        r_t4_override = conn.execute("SELECT rating FROM annotation WHERE user_id='u1' AND item_id='t4'").fetchone()[0]
        conn.close()
        self.assertEqual(r_t4_override, 1)

    def test_rate_unplayed_false_and_hysteresis_deadband(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write(
                'time="2026-12-18T08:00:00Z" level=info msg="Now Playing" artist=ArtistC title=Song3 player=MyCarApp user=alice\n'
                'time="2026-12-18T08:00:10Z" level=info msg="Now Playing" artist=ArtistE title=Song5 player=MyCarApp user=alice\n'
            )
        nss.run_engine(self.cfg, now_utc=datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc))
        conn = nss.open_navidrome_db(self.db_path, readonly=True)
        # t7 was unplayed & untouched -> stays 0 when rate_unplayed=False; t3 was fast-skipped -> rated 2★
        r_t7 = conn.execute("SELECT rating FROM annotation WHERE user_id='u1' AND item_id='t7'").fetchone()
        r_t3 = conn.execute("SELECT rating FROM annotation WHERE user_id='u1' AND item_id='t3'").fetchone()[0]
        conn.close()
        self.assertIsNone(r_t7)
        self.assertEqual(r_t3, 2)

        # Hysteresis deadband checks
        self.assertEqual(nss.weight_to_stars(122.0, 3), 4)
        self.assertEqual(nss.weight_to_stars(112.0, 4), 4)  # stays 4 inside [108, 155)
        self.assertEqual(nss.weight_to_stars(107.9, 4), 3)  # drops below 108
        self.assertEqual(nss.weight_to_stars(155.0, 4), 5)

    def test_bidirectional_elapsed_day_decay_and_diminishing_upside(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        t0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write(
                f'time="{t0.isoformat().replace("+00:00", "Z")}" level=info msg="Now Playing" artist=ArtistC title=Song3 player=MyCarApp user=alice\n'
                f'time="{(t0 + timedelta(seconds=8)).isoformat().replace("+00:00", "Z")}" level=info msg="Now Playing" artist=ArtistA title=Song1 player=MyCarApp user=alice\n'
            )
        nss.run_engine(self.cfg, now_utc=t0 + timedelta(minutes=10))
        with open(self.state_path, "r", encoding="utf-8") as f:
            st1 = json.load(f)
        w_t3_day0 = st1["weights"]["t3"]   # 75.0
        w_t1_day0 = st1["weights"]["t1"]   # > 100.0

        # 14 days later (vacation): t3 recovers +14, t1 decays toward 100 by 0.992**14
        nss.run_engine(self.cfg, force=True, now_utc=t0 + timedelta(days=14, minutes=10))
        with open(self.state_path, "r", encoding="utf-8") as f:
            st2 = json.load(f)
        self.assertAlmostEqual(st2["weights"]["t3"], min(100.0, w_t3_day0 + 14.0), places=2)
        expected_t1 = round(100.0 + (w_t1_day0 - 100.0) * (0.992 ** 14), 2)
        self.assertAlmostEqual(st2["weights"]["t1"], expected_t1, places=2)

        # Running --force again 1 hour later must NOT double-decay
        nss.run_engine(self.cfg, force=True, now_utc=t0 + timedelta(days=14, hours=1, minutes=10))
        with open(self.state_path, "r", encoding="utf-8") as f:
            st3 = json.load(f)
        self.assertEqual(st3["weights"]["t3"], st2["weights"]["t3"])
        self.assertEqual(st3["weights"]["t1"], st2["weights"]["t1"])

    def test_bayesian_ema_exposure_normalization_and_v1_state_migration(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        # Seed a legacy v1 state.json (no tag_ema_sum, no synced_ratings, last_recovery_date=None)
        v1_state = {
            "last_processed_ts": "2026-12-17T08:00:00Z",
            "last_ts_fingerprints": [],
            "last_recovery_date": None,
            "weights": {"t1": 115.0},
            "tag_scores": {"genre:dj_dance": 10.0},
        }
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(v1_state, f)

        # 6 scrobbles + 6 fast skips for neutral genre:western_pop (t6), 4 scrobbles for genre:dj_dance (t7)
        lines = []
        t0 = datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc)
        for i in range(6):
            ts = t0 + timedelta(minutes=10 * i)
            lines.append(
                f'time="{ts.isoformat().replace("+00:00", "Z")}" level=info msg=Scrobbled artist=ArtistF title=Song6 timestamp="{ts.strftime("%Y-%m-%d %H:%M:%S +0000 UTC")}" user=alice'
            )
            ts_np = ts + timedelta(minutes=4)
            ts_sk = ts_np + timedelta(seconds=5)
            lines.append(
                f'time="{ts_np.isoformat().replace("+00:00", "Z")}" level=info msg="Now Playing" artist=ArtistF title=Song6 player=MyCarApp user=alice'
            )
            lines.append(
                f'time="{ts_sk.isoformat().replace("+00:00", "Z")}" level=info msg="Now Playing" artist=ArtistG title=Song7 player=MyCarApp user=alice'
            )
        for i in range(4):
            ts = t0 + timedelta(hours=2, minutes=10 * i)
            lines.append(
                f'time="{ts.isoformat().replace("+00:00", "Z")}" level=info msg=Scrobbled artist=ArtistG title=Song7 timestamp="{ts.strftime("%Y-%m-%d %H:%M:%S +0000 UTC")}" user=alice'
            )
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        res = nss.run_engine(self.cfg, now_utc=t0 + timedelta(hours=4))
        self.assertEqual(res["status"], "updated")
        self.assertGreater(res["tag_scores"].get("genre:dj_dance", 0.0), 5.0)
        self.assertLess(res["tag_scores"].get("genre:western_pop", 0.0), res["tag_scores"]["genre:dj_dance"])

    def test_missing_profile_dims_and_bad_energy_resilience(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        with open(self.profiles_path, "r", encoding="utf-8") as f:
            profs = json.load(f)
        profs["t1"] = {"energy": "high"}  # missing genre/era/lang/vocal + non-numeric energy
        profs["t2"] = {"genre": None, "energy": None, "era": "2000s"}
        with open(self.profiles_path, "w", encoding="utf-8") as f:
            json.dump(profs, f)

        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write('time="2026-12-18T08:00:00Z" level=info msg=Scrobbled artist=ArtistA title=Song1 user=alice\n')
        res = nss.run_engine(self.cfg, now_utc=datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(res["status"], "updated")
        self.assertEqual(res["track_count"], 10)

    def test_two_zone_dominant_artist_collab_split_and_never_empty_explore(self):
        dom_db = os.path.join(self.tmp.name, "dom.db")
        conn = sqlite3.connect(dom_db)
        conn.executescript(
            """
            CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT NOT NULL, is_admin INTEGER DEFAULT 0);
            CREATE TABLE media_file (
                id TEXT PRIMARY KEY, path TEXT NOT NULL, artist TEXT NOT NULL, title TEXT NOT NULL,
                album TEXT DEFAULT '', genre TEXT DEFAULT '', year INTEGER DEFAULT 0,
                library_id INTEGER DEFAULT 1, missing INTEGER DEFAULT 0
            );
            CREATE TABLE annotation (
                user_id TEXT NOT NULL, item_id TEXT NOT NULL, item_type TEXT NOT NULL,
                play_count INTEGER DEFAULT 0, play_date TEXT, rating INTEGER DEFAULT 0,
                rated_at TEXT, starred INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, item_id, item_type)
            );
            """
        )
        conn.execute("INSERT INTO user VALUES ('u1', 'alice', 1)")
        for i in range(60):
            if i < 24:
                artist = "DomStar、GuestA" if i % 4 == 0 else "DomStar"
            else:
                artist = f"Other_{i}"
            tid = f"d{i}"
            conn.execute(
                "INSERT INTO media_file VALUES (?, ?, ?, ?, ?, 'Pop', 2020, 1, 0)",
                (tid, f"/m/{tid}.mp3", artist, f"T{i}", f"Alb{i % 6}"),
            )
            # Half recent (safe_pool), half old (tier2_rediscover), all play_count=1
            pd = "2026-12-10 00:00:00+00:00" if i % 2 == 0 else "2026-10-01 00:00:00+00:00"
            conn.execute(
                "INSERT INTO annotation VALUES ('u1', ?, 'media_file', 1, ?, 0, NULL, 0)",
                (tid, pd),
            )
        conn.commit()
        conn.close()

        cfg = dict(self.cfg, db_path=dom_db, sync_ratings=False)
        res = nss.run_engine(cfg, force=True, now_utc=datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(res["track_count"], 60)
        # Every 5th position (idx=4 in 0-based) must use revisit when Tier-1 explore is empty
        self.assertEqual(res["ordered_preview"][4]["mode"], "revisit")
        # Top-20 must respect collab splitting (no consecutive DomStar / DomStar、GuestA)
        top20_artists = [nss.split_artists(x["artist"]) for x in res["ordered_preview"]]
        for i in range(len(top20_artists) - 1):
            self.assertFalse("DomStar" in top20_artists[i] and "DomStar" in top20_artists[i + 1])

    def test_unknown_artist_title_resolution_tombstones_starred_and_empty_log_fps(self):
        tagger.build_profiles(self.cfg, use_llm=False)
        # [Unknown Artist] + "ArtistA - Song1" must resolve to t1
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write(
                'time="2026-12-18T08:00:00Z" level=info msg=Scrobbled artist="[Unknown Artist]" title="ArtistA - Song1" user=alice\n'
                'time="2026-12-18T08:01:00Z" level=info msg="Now Playing" artist=ArtistA title=Song1 player=MyCarApp user=alice\n'
                'time="2026-12-18T08:01:05Z" level=info msg="Now Playing" artist=ArtistB title=Song2 player=MyCarApp user=alice\n'
            )
        nss.run_engine(self.cfg, now_utc=datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc))
        with open(self.state_path, "r", encoding="utf-8") as f:
            st1 = json.load(f)
        # t1 is starred=1, so even after fast_skip it stays >= 90.0
        self.assertGreaterEqual(st1["weights"]["t1"], 90.0)
        self.assertTrue(len(st1["last_ts_fingerprints"]) > 0)
        fps_before = list(st1["last_ts_fingerprints"])

        # Mark t5 as missing=1 -> weight moved to weight_tombstones; empty log preserves last_ts_fingerprints
        conn = nss.open_navidrome_db(self.db_path, readonly=False)
        conn.execute("UPDATE media_file SET missing=1 WHERE id='t5'")
        conn.commit()
        conn.close()
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write("")

        nss.run_engine(self.cfg, force=True, now_utc=datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc))
        with open(self.state_path, "r", encoding="utf-8") as f:
            st2 = json.load(f)
        self.assertEqual(st2["last_ts_fingerprints"], fps_before)

        # Bring t5 back -> weight restored
        conn = nss.open_navidrome_db(self.db_path, readonly=False)
        conn.execute("UPDATE media_file SET missing=0 WHERE id='t5'")
        conn.commit()
        conn.close()
        res_back = nss.run_engine(self.cfg, force=True, now_utc=datetime(2026, 12, 18, 11, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(res_back["track_count"], 10)

    def test_large_library_ranking_performance(self):
        big_db = os.path.join(self.tmp.name, "big.db")
        conn = sqlite3.connect(big_db)
        conn.executescript(
            """
            CREATE TABLE user (id TEXT PRIMARY KEY, user_name TEXT NOT NULL, is_admin INTEGER DEFAULT 0);
            CREATE TABLE media_file (
                id TEXT PRIMARY KEY, path TEXT NOT NULL, artist TEXT NOT NULL, title TEXT NOT NULL,
                album TEXT DEFAULT '', genre TEXT DEFAULT '', year INTEGER DEFAULT 0,
                duration REAL DEFAULT 210.0, library_id INTEGER DEFAULT 1, missing INTEGER DEFAULT 0
            );
            CREATE TABLE annotation (
                user_id TEXT NOT NULL, item_id TEXT NOT NULL, item_type TEXT NOT NULL,
                play_count INTEGER DEFAULT 0, play_date TEXT, rating INTEGER DEFAULT 0,
                rated_at TEXT, starred INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, item_id, item_type)
            );
            """
        )
        conn.execute("INSERT INTO user VALUES ('u1', 'alice', 1)")
        rows = [
            (f"b{i}", f"/music/b{i}.mp3", f"Artist_{i % 250}", f"Title_{i}", f"Alb_{i % 400}", "Pop", 2000 + (i % 25), 210.0, 1, 0)
            for i in range(2000)
        ]
        conn.executemany("INSERT INTO media_file VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
        conn.close()

        cfg = dict(self.cfg, db_path=big_db, sync_ratings=False)
        t_start = time.perf_counter()
        res = nss.run_engine(cfg, force=True, now_utc=datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc))
        elapsed = time.perf_counter() - t_start
        self.assertEqual(res["track_count"], 2000)
        self.assertLess(elapsed, 3.0)


if __name__ == "__main__":
    unittest.main()
