#!/usr/bin/env python3
"""Live web verification for the optimized /history page.

Drives a running scoreboard (the same gunicorn entry used by the Docker
image: ``gunicorn --workers 2 --threads 4 'app:create_app()'``) over real
HTTP with cookies and forms, then opens the SQLite volume directly to
deterministically reproduce the "same match, same second" condition.

Scenario (Chinese team names, fresh volume):
  * complete the fixed bracket;
  * run 12 reversal cycles on QF2 (each cycle alternates the winner and
    replays SF1 + Final so every reversal owns fresh SF/F void archives);
  * equalize decision/archive timestamps of reversals #1 and #2 to one
    second in the original SQLite volume;
  * page the filtered /history (10 per page, cursor links);
  * insert reversal #13 through the web while on page 1, then walk the OLD
    cursor and prove no original record is skipped or duplicated;
  * assert every archive link opens its read-only original archive;
  * exercise scripts/history_query.py against the volume.

Usage: python3 verify_history_web.py [BASE_URL] [DB_PATH]
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
DB_PATH = sys.argv[2] if len(sys.argv) > 2 else "/tmp/gsb-volume/scoreboard.db"
REPO = os.path.dirname(os.path.abspath(__file__))

TEAMS = ["赤狐", "蓝雀", "绿猫", "白鸮", "黑蝠", "金鱼", "银狼", "棕熊"]
SAME_SECOND = "2026-12-06 10:00:00 UTC"

checks: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    checks.append((name, bool(condition), detail))
    print(f"{'PASS' if condition else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        raise AssertionError(name + (f": {detail}" if detail else ""))


class Client:
    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def get(self, path: str) -> tuple[int, str]:
        with self.opener.open(BASE + path, timeout=30) as r:
            return r.status, r.read().decode("utf-8")

    def post(self, path: str, data: dict) -> tuple[int, str]:
        body = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(BASE + path, data=body, method="POST")
        with self.opener.open(req, timeout=30) as r:
            return r.status, r.read().decode("utf-8")


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def team_ids() -> dict[int, int]:
    with db() as conn:
        return {r["seed"]: r["id"] for r in conn.execute("SELECT id, seed FROM teams")}


def match_id_by_label(label: str) -> int:
    with db() as conn:
        row = conn.execute("SELECT id FROM matches WHERE label=?", (label,)).fetchone()
    assert row is not None, label
    return row["id"]


def group_order(html: str) -> list[int]:
    return [int(x) for x in re.findall(r'data-decision-id="(\d+)"', html)]


def group_block(html: str, did: int) -> str:
    m = re.search(
        rf'<section class="card decision-group"\s+data-decision-id="{did}".*?</section>',
        html, re.S,
    )
    assert m, f"group {did} not found"
    return m.group(0)


def first_form_fields(html: str) -> tuple[str, str]:
    try_no = re.search(r'name="try_no" value="(\d+)"', html)
    token = re.search(r'name="pair_token" value="([^"]+)"', html)
    assert try_no and token, "form fields missing"
    return try_no.group(1), token.group(1)


def detail_fields(c: Client, mid: int) -> tuple[str, str]:
    _, html = c.get(f"/matches/{mid}")
    return first_form_fields(html)


def override_fields(c: Client, mid: int) -> tuple[str, str]:
    _, html = c.get(f"/matches/{mid}/override")
    return first_form_fields(html)


def bracket_ids(c: Client) -> dict[str, int]:
    _, html = c.get("/")
    out = {}
    for _cls, mid, inner in re.findall(
        r'<article class="match-card ([^"]*)" id="match-(\d+)">(.*?)</article>',
        html, re.S,
    ):
        label = re.search(r'<span class="label">([^<]+)</span>', inner).group(1)
        out[label] = int(mid)
    return out


def play_initial_bracket(c: Client, t: dict[int, int], ids: dict[str, int]) -> None:
    q1, q2, q3, q4 = (ids[f"1/4 决赛 {i}"] for i in range(1, 5))
    sf1, sf2 = ids["半决赛 1"], ids["半决赛 2"]
    fin = ids["决赛"]
    tn, tk = detail_fields(c, q1)
    c.post(f"/matches/{q1}/result", {"try_no": tn, "winner_id": t[1], "pair_token": tk})
    tn, tk = detail_fields(c, q2)
    c.post(f"/matches/{q2}/result", {"try_no": tn, "winner_id": t[4], "pair_token": tk})
    tn, tk = detail_fields(c, q3)
    c.post(f"/matches/{q3}/result", {"try_no": tn, "winner_id": t[3], "pair_token": tk})
    tn, tk = detail_fields(c, q4)
    c.post(f"/matches/{q4}/result", {"try_no": tn, "winner_id": t[2], "pair_token": tk})

    tn, tk = detail_fields(c, sf1)
    c.post(f"/matches/{sf1}/start", {"try_no": tn, "pair_token": tk})
    c.post(f"/matches/{sf1}/result", {"try_no": tn, "winner_id": t[1], "pair_token": tk})

    tn, tk = detail_fields(c, sf2)
    c.post(f"/matches/{sf2}/result", {"try_no": tn, "winner_id": t[2], "pair_token": tk})

    tn, tk = detail_fields(c, fin)
    c.post(f"/matches/{fin}/start", {"try_no": tn, "pair_token": tk})
    c.post(f"/matches/{fin}/result", {"try_no": tn, "winner_id": t[1], "pair_token": tk})
    print("ok initial bracket completed via web")


def reversal_cycle(c: Client, t: dict[int, int], q2: int, sf1: int, fin: int,
                   cycle: int) -> int:
    """One QF2 override + SF1/F replay tail; returns decision id."""
    with db() as conn:
        q2_row = conn.execute(
            "SELECT winner_id FROM matches WHERE id=?", (q2,)
        ).fetchone()
    current_winner = q2_row["winner_id"]
    new_winner = t[5] if current_winner == t[4] else t[4]

    try_no, token = override_fields(c, q2)
    status, body = c.post(
        f"/matches/{q2}/override",
        {"try_no": try_no, "new_winner_id": new_winner,
         "note": f"网页验证第{cycle}笔改判", "pair_token": token},
    )
    assert status == 200
    assert "已改判" in body, body[:500]

    # The override may have archived SF1/F and bumped their try numbers;
    # re-read the frozen rows from the volume before reopening.
    with db() as conn:
        sf_row = conn.execute(
            "SELECT try_no, team1_id, team2_id, status FROM matches WHERE id=?", (sf1,)
        ).fetchone()
        fin_row = conn.execute(
            "SELECT try_no, team1_id, team2_id, status FROM matches WHERE id=?", (fin,)
        ).fetchone()
    assert sf_row["status"] == "replay", dict(sf_row)
    sf_token = f"{sf_row['team1_id']}-{sf_row['team2_id']}"
    c.post(f"/matches/{sf1}/reopen",
           {"try_no": sf_row["try_no"], "pair_token": sf_token})
    c.post(f"/matches/{sf1}/start",
           {"try_no": sf_row["try_no"], "pair_token": sf_token})
    c.post(f"/matches/{sf1}/result",
           {"try_no": sf_row["try_no"], "winner_id": new_winner,
            "pair_token": sf_token})

    # SF replay refreshes the Final pairing; it should now be replayable.
    with db() as conn:
        fin_row = conn.execute(
            "SELECT try_no, team1_id, team2_id, status FROM matches WHERE id=?", (fin,)
        ).fetchone()
    assert fin_row["status"] == "replay", dict(fin_row)
    fin_token = f"{fin_row['team1_id']}-{fin_row['team2_id']}"
    c.post(f"/matches/{fin}/reopen",
           {"try_no": fin_row["try_no"], "pair_token": fin_token})
    c.post(f"/matches/{fin}/start",
           {"try_no": fin_row["try_no"], "pair_token": fin_token})
    c.post(f"/matches/{fin}/result",
           {"try_no": fin_row["try_no"], "winner_id": t[2], "pair_token": fin_token})

    with db() as conn:
        did = conn.execute(
            "SELECT MAX(id) AS m FROM decisions WHERE match_id=?", (q2,)
        ).fetchone()["m"]
    print(f"ok cycle {cycle}: decision #{did}, QF2 winner -> "
          f"{'黑蝠' if new_winner == t[5] else '白鸮'}")
    return did


def collect_archive_links(html: str) -> list[str]:
    return sorted(set(re.findall(r'href="(/matches/\d+\?try=\d+)"', html)))


def main() -> int:
    # Wait for server health.
    for _ in range(60):
        try:
            with urllib.request.urlopen(BASE + "/healthz", timeout=5) as r:
                if r.status == 200:
                    break
        except OSError:
            pass
        import time
        time.sleep(0.5)
    else:
        raise RuntimeError(f"server not reachable at {BASE}")
    print("server healthy:", BASE)

    c = Client()
    # Fresh tournament setup over the web.
    status, body = c.post(
        "/setup", {f"team{i+1}": name for i, name in enumerate(TEAMS)}
    )
    check("setup 8 Chinese teams over HTTP", status == 200 and "签表" in body,
          f"status={status}")

    t = team_ids()
    ids = bracket_ids(c)
    q2, sf1, fin = ids["1/4 决赛 2"], ids["半决赛 1"], ids["决赛"]
    check("fixed bracket ids parsed from web",
          all(k in ids for k in ("1/4 决赛 2", "半决赛 1", "决赛")), str(ids))

    play_initial_bracket(c, t, ids)

    # 12 reversal cycles -> 12 decisions all voiding the Final archive.
    decision_ids = []
    for cycle in range(1, 13):
        decision_ids.append(reversal_cycle(c, t, q2, sf1, fin, cycle))
    check("12 reversal cycles booked", decision_ids == list(range(1, 13)),
          str(decision_ids))

    # Deterministically reproduce same-second double reversal on QF2 (#1/#2).
    with db() as conn:
        conn.execute("UPDATE decisions SET created_at=? WHERE id IN (1,2)", (SAME_SECOND,))
        conn.execute(
            "UPDATE attempt_history SET created_at=? WHERE decision_id IN (1,2)",
            (SAME_SECOND,),
        )
    print("ok equalized decision/archive timestamps of #1/#2 to", SAME_SECOND)

    # ---- First filtered page BEFORE inserting a new record.
    q = urllib.parse.urlencode({"voided": fin})
    status, page1 = c.get(f"/history?{q}")
    check("filtered history page 200", status == 200)
    ids_page1 = group_order(page1)
    check("page 1 shows newest 10 decisions in id DESC",
          ids_page1 == list(range(12, 2, -1)), str(ids_page1))
    m_next = re.search(r'class="btn primary pagination-next"[^>]*href="([^"]+)"', page1)
    m_before = re.search(r'data-next-before="(\d+)"', page1)
    check("cursor link points before id 3", m_before and m_before.group(1) == "3",
          m_before.group(0) if m_before else "missing")
    old_next_href = m_next.group(1).replace("&amp;", "&") if m_next else None
    check("pagination next href present", bool(old_next_href), old_next_href or "")

    # ---- Insert a new reversal (#13) through the web while paging.
    d13 = reversal_cycle(c, t, q2, sf1, fin, 13)
    check("new reversal #13 booked during pagination", d13 == 13, str(d13))

    # ---- Walk the OLD cursor (captured before insertion).
    status, old_page2 = c.get(old_next_href)
    check("old cursor page 200", status == 200)
    ids_old_page2 = group_order(old_page2)
    check("old cursor yields original oldest records [2,1] (no new #13)",
          ids_old_page2 == [2, 1], str(ids_old_page2))

    # Same-second separation on the cursor page containing #1/#2.
    b1, b2 = group_block(old_page2, 1), group_block(old_page2, 2)
    check("D1 block owns QF2/SF1/Final try=1 archives",
          all(f"/matches/{m}?try=1" in b1 for m in (q2, sf1, fin))
          and f"/matches/{fin}?try=2" not in b1)
    check("D2 block owns QF2/SF1/Final try=2 archives",
          all(f"/matches/{m}?try=2" in b2 for m in (q2, sf1, fin))
          and f"/matches/{fin}?try=1" not in b2)
    check("same-second timestamps rendered for both",
          b1.count(SAME_SECOND) >= 1 and b2.count(SAME_SECOND) >= 1)
    check("both groups carry clickable original-archive links",
          'class="archive-item anchor-link"' in b1 and 'void-archive-link' in b1
          and 'class="archive-item anchor-link"' in b2 and 'void-archive-link' in b2)

    # Full traversal of the ORIGINAL set via the snapshot page-1 + cursor chain.
    seen = list(ids_page1) + list(ids_old_page2)
    # old_page2 is the last cursor page ([2,1]); assert no further next link.
    check("original traversal covers ids 1..12 exactly once",
          sorted(seen) == list(range(1, 13)) and len(seen) == len(set(seen)),
          f"seen={seen}")
    check("old cursor page has no further older link",
          "pagination-next" not in old_page2)

    # ---- Fresh first page now includes #13 at the head; walk its cursor.
    _, fresh1 = c.get(f"/history?{q}")
    ids_fresh1 = group_order(fresh1)
    check("fresh page 1 leads with #13 then #12..#4",
          ids_fresh1 == [13] + list(range(12, 3, -1)), str(ids_fresh1))
    m_fresh_before = re.search(r'data-next-before="(\d+)"', fresh1)
    _, fresh2 = c.get(f"/history?voided={fin}&before={m_fresh_before.group(1)}")
    check("fresh cursor page yields [3,2,1]", group_order(fresh2) == [3, 2, 1],
          str(group_order(fresh2)))

    # ---- Label filter (Chinese match name) and default view.
    _, by_label = c.get("/history?" + urllib.parse.urlencode({"voided": "决赛"}))
    check("filter accepts Chinese label 决赛", group_order(by_label)[0] == 13)
    _, default_hist = c.get("/history")
    check("default /history renders decision heading + void labels",
          "裁判改判决定" in default_hist and "原赛果作废" in default_hist
          and len(group_order(default_hist)) == 10)
    _, raw = c.get("/history/raw")
    check("/history/raw full tables 200 with both headings",
          "裁判改判决定" in raw and "作废/改判前的赛果存档" in raw)

    # ---- Every archive link on the rendered pages opens the read-only archive.
    link_pages = [page1, old_page2, fresh1, fresh2, by_label, default_hist]
    links = set()
    for p in link_pages:
        links.update(collect_archive_links(p))
    bad = []
    for href in sorted(links):
        st, html = c.get(href)
        if st != 200 or "历史版本" not in html:
            bad.append((href, st))
    check(f"all {len(links)} archive links open read-only original pages",
          not bad, f"bad={bad[:5]}")

    # ---- Empty filter target (SF2 never voided).
    sf2 = ids["半决赛 2"]
    _, empty = c.get(f"/history?voided={sf2}")
    check("unvoided SF2 filter shows empty state",
          group_order(empty) == [] and "没有改判作废过" in empty)

    # ---- CLI against the live SQLite volume (same original volume).
    cli = subprocess.run(
        [sys.executable, os.path.join(REPO, "scripts", "history_query.py"),
         "--db", DB_PATH, "--voided", "决赛", "--limit", "10", "--json"],
        capture_output=True, text=True, timeout=60,
    )
    check("CLI history_query.py exits 0 on volume", cli.returncode == 0,
          cli.stderr[-300:])
    try:
        report = json.loads(cli.stdout)
        cli_ids = [g["decision"]["id"] for g in report["groups"]]
        check("CLI first page ids [13..4] with anchor+voided",
              cli_ids == [13] + list(range(12, 3, -1))
              and all(g["anchor"] and len(g["voided"]) == 2 for g in report["groups"]),
              str(cli_ids))
    except json.JSONDecodeError as exc:
        check("CLI emits JSON", False, f"{exc}; stdout={cli.stdout[:200]}")

    # ---- Summary.
    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\nWEB VERIFICATION: {passed}/{len(checks)} checks passed")
    if passed != len(checks):
        sys.exit(1)
    print("ALL WEB CHECKS PASSED")


if __name__ == "__main__":
    main()
