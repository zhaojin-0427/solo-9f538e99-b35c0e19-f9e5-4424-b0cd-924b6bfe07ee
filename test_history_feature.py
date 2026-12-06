"""Tests for the /history reversal-trace feature.

Covers:
- decision groups with the pre-override result and every voided archive;
- clickable original-archive links and the filtered route aliases;
- two reversals of the same match in the same second staying separate
  (both for newly written ``decision_id`` links and for a legacy volume
  migrated + backfilled at startup);
- cursor pagination stability when new reversals are inserted mid-traversal;
- the raw full-table view still rendering.
"""

import os
import re
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import HISTORY_PAGE_SIZE, create_app  # noqa: E402

TEAM_NAMES = ["Alpha", "Bravo", "Charlie", "Delta", "Echo",
              "Foxtrot", "Golf", "Hotel"]
UTC_SAME = "2026-12-06 12:00:00 UTC"


def group_blocks(html: str) -> dict[int, str]:
    """Return {decision_id: inner HTML block} for rendered groups."""
    blocks: dict[int, str] = {}
    for m in re.finditer(
        r'<section class="card decision-group"\s+data-decision-id="(\d+)".*?</section>',
        html,
        re.S,
    ):
        blocks[int(m.group(1))] = m.group(0)
    return blocks


def group_order(html: str) -> list[int]:
    return [int(x) for x in re.findall(r'data-decision-id="(\d+)"', html)]


class HistoryFeatureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, "history.db")
        self.app = create_app(
            {"DATABASE_PATH": self.db_path, "TESTING": True, "SECRET_KEY": "unit"}
        )
        self.client = self.app.test_client()
        r = self.client.post(
            "/setup",
            data={f"team{i}": n for i, n in enumerate(TEAM_NAMES, 1)},
            follow_redirects=True,
        )
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            db = self.app.get_db()
            self.teams = {
                r["seed"]: r["id"]
                for r in db.execute("SELECT id, seed FROM teams").fetchall()
            }
            self.matches = {
                r["label"]: dict(r)
                for r in db.execute("SELECT * FROM matches").fetchall()
            }
        self.q2 = self.matches["1/4 决赛 2"]["id"]
        self.sf1 = self.matches["半决赛 1"]["id"]
        self.final = self.matches["决赛"]["id"]

    # ------------------------------------------------------------- helpers

    def token(self, match_id: int, try_no: int | None = None) -> str:
        urls = [f"/matches/{match_id}"]
        if try_no is not None:
            urls[0] = f"/matches/{match_id}?try={try_no}"
        urls.append(f"/matches/{match_id}/override")
        for url in urls:
            html = self.client.get(url).get_data(as_text=True)
            m = re.search(r'name="pair_token" value="(\d+-\d+)"', html)
            if m:
                return m.group(1)
        raise AssertionError(f"no pair token for match {match_id}")

    def post(self, path: str, **data):
        return self.client.post(path, data=data, follow_redirects=True)

    def db_exec(self, sql: str, params=()):
        with self.app.app_context():
            db = self.app.get_db()
            cur = db.execute(sql, params)
            return cur.fetchall()

    def complete_initial_bracket(self):
        """Play the fixed bracket through the final (Alpha champion)."""
        t = self.teams
        q1 = self.matches["1/4 决赛 1"]["id"]
        q3 = self.matches["1/4 决赛 3"]["id"]
        q4 = self.matches["1/4 决赛 4"]["id"]
        sf2 = self.matches["半决赛 2"]["id"]
        self.post(f"/matches/{q1}/result", try_no=1, winner_id=t[1],
                  pair_token=self.token(q1))
        self.post(f"/matches/{self.q2}/result", try_no=1, winner_id=t[4],
                  pair_token=self.token(self.q2))
        self.post(f"/matches/{q3}/result", try_no=1, winner_id=t[3],
                  pair_token=self.token(q3))
        self.post(f"/matches/{q4}/result", try_no=1, winner_id=t[2],
                  pair_token=self.token(q4))
        self.post(f"/matches/{self.sf1}/start", try_no=1,
                  pair_token=self.token(self.sf1))
        self.post(f"/matches/{self.sf1}/result", try_no=1, winner_id=t[1],
                  pair_token=self.token(self.sf1))
        self.post(f"/matches/{sf2}/result", try_no=1, winner_id=t[2],
                  pair_token=self.token(sf2))
        self.post(f"/matches/{self.final}/start", try_no=1,
                  pair_token=self.token(self.final))
        self.post(f"/matches/{self.final}/result", try_no=1, winner_id=t[1],
                  pair_token=self.token(self.final))

    def override_q2_cycle(self, cycle: int):
        """One QF2 reversal plus the SF1/F replay tail.

        Alternates QF2 winner Delta(seed4) <-> Echo(seed5); after the tail
        both SF1 and the Final are completed again, so the next override
        voids fresh archives of both.  Returns the new decision id.
        """
        t = self.teams
        row = self.db_exec(
            "SELECT try_no, winner_id FROM matches WHERE id = ?", (self.q2,)
        )[0]
        q2_try = row["try_no"]
        current_winner = row["winner_id"]
        new_winner = t[5] if current_winner == t[4] else t[4]
        ov_page = self.client.get(f"/matches/{self.q2}/override").get_data(as_text=True)
        m_try = re.search(r'name="try_no" value="(\d+)"', ov_page)
        m_tok = re.search(r'name="pair_token" value="(\d+-\d+)"', ov_page)
        self.post(
            f"/matches/{self.q2}/override",
            try_no=int(m_try.group(1)),
            new_winner_id=new_winner,
            note=f"第{cycle}次改判",
            pair_token=m_tok.group(1),
        )
        # Reopen/replay SF1 with the new QF2 winner so the Final becomes
        # replayable again.
        sf = self.db_exec(
            "SELECT try_no, team1_id, team2_id, status FROM matches WHERE id = ?",
            (self.sf1,),
        )[0]
        self.assertEqual(sf["status"], "replay", dict(sf))
        tok = f"{sf['team1_id']}-{sf['team2_id']}"
        self.post(f"/matches/{self.sf1}/reopen", try_no=sf["try_no"], pair_token=tok)
        self.post(f"/matches/{self.sf1}/start", try_no=sf["try_no"], pair_token=tok)
        self.post(
            f"/matches/{self.sf1}/result", try_no=sf["try_no"],
            winner_id=new_winner, pair_token=tok,
        )
        # Reopen/replay the Final with Bravo (seed2, untouched SF2 branch).
        fin = self.db_exec(
            "SELECT try_no, team1_id, team2_id, status FROM matches WHERE id = ?",
            (self.final,),
        )[0]
        self.assertEqual(fin["status"], "replay", dict(fin))
        ftok = f"{fin['team1_id']}-{fin['team2_id']}"
        self.post(f"/matches/{self.final}/reopen", try_no=fin["try_no"], pair_token=ftok)
        self.post(f"/matches/{self.final}/start", try_no=fin["try_no"], pair_token=ftok)
        self.post(
            f"/matches/{self.final}/result", try_no=fin["try_no"],
            winner_id=t[2], pair_token=ftok,
        )
        did = self.db_exec(
            "SELECT MAX(id) AS m FROM decisions WHERE match_id = ?", (self.q2,)
        )[0]["m"]
        return did

    # ---------------------------------------------------------------- tests

    def test_group_lists_decision_anchor_and_all_voided_archives(self):
        self.complete_initial_bracket()
        self.override_q2_cycle(1)
        html = self.client.get(f"/history?voided={self.final}").get_data(as_text=True)
        self.assertIn("裁判改判决定", html)
        order = group_order(html)
        self.assertEqual(len(order), 1)
        blocks = group_blocks(html)
        block = blocks[order[0]]
        # Decision header links to the pre-override QF2 attempt archive.
        self.assertIn(f'href="/matches/{self.q2}?try=1"', block)
        # Anchor = QF2 try 1 (Delta -> Echo reversal's pre-result).
        self.assertIn("anchor-link", block)
        self.assertIn(f'data-match-id="{self.q2}"', block)
        self.assertIn(f'data-try="1"', block)
        # Both downstream archives (SF1 try1, Final try1) are listed and linkable.
        self.assertIn(f'href="/matches/{self.sf1}?try=1"', block)
        self.assertIn(f'href="/matches/{self.final}?try=1"', block)
        self.assertIn("原赛果作废", block)
        # Every archive link resolves to a read-only archived page.
        for mid, try_no in [(self.q2, 1), (self.sf1, 1), (self.final, 1)]:
            page = self.client.get(f"/matches/{mid}?try={try_no}")
            self.assertEqual(page.status_code, 200)
            self.assertIn("历史版本", page.get_data(as_text=True))

    def test_filter_alias_and_empty_filter(self):
        self.complete_initial_bracket()
        self.override_q2_cycle(1)
        # Descriptive aliases accepted.
        for query in (
            f"/history?match_id={self.final}",
            f"/history?downstream={self.final}",
            f"/history?voided_match={self.final}",
        ):
            html = self.client.get(query).get_data(as_text=True)
            self.assertEqual(group_order(html), [1], query)
        # SF2 is never touched/voided in this scenario -> no hit.
        sf2 = self.matches["半决赛 2"]["id"]
        html = self.client.get(f"/history?voided={sf2}").get_data(as_text=True)
        self.assertEqual(group_order(html), [])
        self.assertIn("没有改判作废过", html)
        # Unknown id falls back to the unfiltered list rather than crashing.
        html = self.client.get("/history?voided=99999").get_data(as_text=True)
        self.assertEqual(group_order(html), [1])

    def test_two_same_second_overrides_keep_separate_records(self):
        self.complete_initial_bracket()
        d1 = self.override_q2_cycle(1)
        d2 = self.override_q2_cycle(2)
        self.assertEqual((d1, d2), (1, 2))
        # Force the second-resolution clock to collide for both reversals and
        # all their archives, reproducing "same match, same second".
        with self.app.app_context():
            db = self.app.get_db()
            db.execute(
                "UPDATE decisions SET created_at = ? WHERE id IN (?, ?)",
                (UTC_SAME, d1, d2),
            )
            db.execute(
                "UPDATE attempt_history SET created_at = ? "
                "WHERE decision_id IN (?, ?)",
                (UTC_SAME, d1, d2),
            )
        html = self.client.get(f"/history?voided={self.final}").get_data(as_text=True)
        order = group_order(html)
        self.assertEqual(order, [2, 1])  # entry order DESC, not timestamp order
        blocks = group_blocks(html)
        b1, b2 = blocks[1], blocks[2]
        # D1 owns try-1 archives; D2 owns try-2 archives, never mixed.
        self.assertIn(f'/matches/{self.q2}?try=1', b1)
        self.assertIn(f'/matches/{self.sf1}?try=1', b1)
        self.assertIn(f'/matches/{self.final}?try=1', b1)
        self.assertNotIn(f'/matches/{self.final}?try=2', b1)
        self.assertIn(f'/matches/{self.q2}?try=2', b2)
        self.assertIn(f'/matches/{self.sf1}?try=2', b2)
        self.assertIn(f'/matches/{self.final}?try=2', b2)
        self.assertNotIn(f'/matches/{self.final}?try=1', b2)
        # Cursor page starting just below D2 still returns exactly D1.
        older = self.client.get(
            f"/history?voided={self.final}&before={d2}"
        ).get_data(as_text=True)
        self.assertEqual(group_order(older), [1])

    def test_cursor_pagination_is_stable_when_records_insert(self):
        # Seed 12 reversals, each with one Final voided archive (page size 10).
        with self.app.app_context():
            db = self.app.get_db()
            now = "2026-12-06 13:00:00 UTC"
            for k in range(1, 13):
                cur = db.execute(
                    "INSERT INTO decisions "
                    "(match_id, try_no, old_winner_id, new_winner_id, note, created_at) "
                    "VALUES (?, ?, 4, 5, ?, ?)",
                    (self.q2, k, f"seed-{k}", now),
                )
                did = cur.lastrowid
                db.execute(
                    "INSERT INTO attempt_history "
                    "(match_id, try_no, team1_id, team2_id, winner_id, status_at_end, "
                    " event_type, reason, caused_by_match_id, decision_id, created_at) "
                    "VALUES (?, ?, 1, 2, 1, 'completed', 'invalidated', "
                    "?, ?, ?, ?)",
                    (self.final, k,
                     "《1/4 决赛 2》改判，晋级路线重算", self.q2, did, now),
                )
        page1 = self.client.get(f"/history?voided={self.final}").get_data(as_text=True)
        ids1 = group_order(page1)
        self.assertEqual(ids1, list(range(12, 2, -1)))  # 12..3, ten items
        self.assertIn('class="btn primary pagination-next"', page1)
        m = re.search(r'data-next-before="(\d+)"', page1)
        self.assertEqual(int(m.group(1)), 3)
        # Conventional page param on the original 12 records: page 2 = [2, 1].
        page_param = self.client.get(
            f"/history?voided={self.final}&page=2"
        ).get_data(as_text=True)
        self.assertEqual(group_order(page_param), [2, 1])
        # A new reversal is entered while the referee is still on page 1.
        with self.app.app_context():
            db = self.app.get_db()
            cur = db.execute(
                "INSERT INTO decisions "
                "(match_id, try_no, old_winner_id, new_winner_id, note, created_at) "
                "VALUES (?, 13, 5, 4, 'during-paging', ?)",
                (self.q2, "2026-12-06 13:01:00 UTC"),
            )
            new_id = cur.lastrowid
            db.execute(
                "INSERT INTO attempt_history "
                "(match_id, try_no, team1_id, team2_id, winner_id, status_at_end, "
                " event_type, reason, caused_by_match_id, decision_id, created_at) "
                "VALUES (?, 13, 1, 2, 1, 'completed', 'invalidated', "
                "?, ?, ?, ?)",
                (self.final, "《1/4 决赛 2》改判，晋级路线重算",
                 self.q2, new_id, "2026-12-06 13:01:00 UTC"),
            )
        # The old cursor still walks the original older records: no skip/dup.
        page2 = self.client.get(
            f"/history?voided={self.final}&before=3"
        ).get_data(as_text=True)
        self.assertEqual(group_order(page2), [2, 1])
        # Fresh first page now leads with the newly inserted reversal.
        fresh1 = self.client.get(f"/history?voided={self.final}").get_data(as_text=True)
        self.assertEqual(group_order(fresh1), [13] + list(range(12, 3, -1)))
        # Offset page 2 now reflects the inserted head record: [3, 2, 1].
        page_param_after = self.client.get(
            f"/history?voided={self.final}&page=2"
        ).get_data(as_text=True)
        self.assertEqual(group_order(page_param_after), [3, 2, 1])
        # Page size never exceeds ten.
        self.assertLessEqual(len(ids1), HISTORY_PAGE_SIZE)

    def test_history_raw_view_lists_both_tables(self):
        self.complete_initial_bracket()
        self.override_q2_cycle(1)
        r = self.client.get("/history/raw")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("裁判改判决定", html)
        self.assertIn("作废/改判前的赛果存档", html)
        self.assertIn(f"/matches/{self.final}?try=1", html)

    def test_legacy_volume_startup_backfill_splits_same_second(self):
        legacy_path = os.path.join(self.tmp, "legacy-volume.db")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.executescript(LEGACY_SCHEMA)
            for seed, name in enumerate(TEAM_NAMES, start=1):
                conn.execute(
                    "INSERT INTO teams (id, seed, name) VALUES (?, ?, ?)",
                    (seed, seed, name),
                )
            matches = [
                (1, "QF", 1, "1/4 决赛 1", 1, 8, None, None),
                (2, "QF", 2, "1/4 决赛 2", 4, 5, None, None),
                (3, "QF", 3, "1/4 决赛 3", 3, 6, None, None),
                (4, "QF", 4, "1/4 决赛 4", 2, 7, None, None),
                (5, "SF", 1, "半决赛 1", None, None, 1, 2),
                (6, "SF", 2, "半决赛 2", None, None, 3, 4),
                (7, "F", 1, "决赛", None, None, 5, 6),
            ]
            for mid, rnd, slot, label, t1f, t2f, s1, s2 in matches:
                conn.execute(
                    "INSERT INTO matches (id, round, slot, label, fixed_team1_id, "
                    "fixed_team2_id, source1_id, source2_id, status, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'completed', ?)",
                    (mid, rnd, slot, label, t1f, t2f, s1, s2, UTC_SAME),
                )
            # Two QF2 reversals stamped with the SAME second, old schema only
            # has caused_by_match_id (no decision_id link).
            conn.execute(
                "INSERT INTO decisions (id, match_id, try_no, old_winner_id, "
                "new_winner_id, note, created_at) VALUES "
                "(1, 2, 1, 4, 5, '一判', ?), (2, 2, 2, 5, 4, '二判', ?)",
                (UTC_SAME, UTC_SAME),
            )
            legacy_rows = [
                # id, match, try, t1, t2, winner, event, reason, caused_by
                (1, 2, 1, 4, 5, 4, "overridden", "一判", None),
                (2, 5, 1, 1, 4, 1, "invalidated",
                 "《1/4 决赛 2》改判，晋级路线重算", 2),
                (3, 7, 1, 1, 2, 1, "invalidated",
                 "《1/4 决赛 2》改判，晋级路线重算", 2),
                (4, 2, 2, 4, 5, 5, "overridden", "二判", None),
                (5, 5, 2, 1, 5, 5, "invalidated",
                 "《1/4 决赛 2》改判，晋级路线重算", 2),
                (6, 7, 2, 5, 2, 2, "invalidated",
                 "《1/4 决赛 2》改判，晋级路线重算", 2),
            ]
            for hid, mid, try_no, t1, t2, winner, event, reason, caused in legacy_rows:
                conn.execute(
                    "INSERT INTO attempt_history (id, match_id, try_no, team1_id, "
                    "team2_id, winner_id, status_at_end, result_note, event_type, "
                    "reason, caused_by_match_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'completed', NULL, ?, ?, ?, ?)",
                    (hid, mid, try_no, t1, t2, winner, event, reason, caused, UTC_SAME),
                )
            conn.commit()
        finally:
            conn.close()

        # Starting the app against the original volume migrates + organizes it.
        legacy_app = create_app(
            {"DATABASE_PATH": legacy_path, "TESTING": True, "SECRET_KEY": "unit"}
        )
        legacy_client = legacy_app.test_client()
        html = legacy_client.get(f"/history?voided=7").get_data(as_text=True)
        order = group_order(html)
        self.assertEqual(order, [2, 1])
        blocks = group_blocks(html)
        self.assertIn("/matches/7?try=1", blocks[1])
        self.assertIn("/matches/7?try=2", blocks[2])
        self.assertIn("/matches/5?try=1", blocks[1])
        self.assertIn("/matches/5?try=2", blocks[2])
        self.assertIn("/matches/2?try=1", blocks[1])
        self.assertIn("/matches/2?try=2", blocks[2])

        with legacy_app.app_context():
            db = legacy_app.get_db()
            cols = {r["name"] for r in db.execute("PRAGMA table_info(attempt_history)")}
            self.assertIn("decision_id", cols)
            links = {
                r["id"]: r["decision_id"]
                for r in db.execute("SELECT id, decision_id FROM attempt_history ORDER BY id")
            }
        self.assertEqual(links, {1: 1, 2: 1, 3: 1, 4: 2, 5: 2, 6: 2})


LEGACY_SCHEMA = """
CREATE TABLE teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seed INTEGER NOT NULL UNIQUE,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE
);
CREATE TABLE matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round TEXT NOT NULL CHECK (round IN ('QF', 'SF', 'F')),
    slot INTEGER NOT NULL,
    label TEXT NOT NULL,
    source1_id INTEGER REFERENCES matches(id),
    source2_id INTEGER REFERENCES matches(id),
    fixed_team1_id INTEGER REFERENCES teams(id),
    fixed_team2_id INTEGER REFERENCES teams(id),
    team1_id INTEGER REFERENCES teams(id),
    team2_id INTEGER REFERENCES teams(id),
    status TEXT NOT NULL DEFAULT 'pending',
    winner_id INTEGER REFERENCES teams(id),
    try_no INTEGER NOT NULL DEFAULT 1,
    result_note TEXT,
    changed_by_override INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (round, slot)
);
CREATE TABLE attempt_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    try_no INTEGER NOT NULL,
    team1_id INTEGER REFERENCES teams(id),
    team2_id INTEGER REFERENCES teams(id),
    winner_id INTEGER REFERENCES teams(id),
    status_at_end TEXT NOT NULL,
    result_note TEXT,
    event_type TEXT NOT NULL CHECK (event_type IN ('invalidated', 'overridden')),
    reason TEXT,
    caused_by_match_id INTEGER REFERENCES matches(id),
    created_at TEXT NOT NULL
);
CREATE TABLE decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id),
    try_no INTEGER NOT NULL,
    old_winner_id INTEGER REFERENCES teams(id),
    new_winner_id INTEGER REFERENCES teams(id),
    note TEXT,
    created_at TEXT NOT NULL
);
"""


if __name__ == "__main__":
    unittest.main(verbosity=2)
