#!/usr/bin/env python3
"""Query a scoreboard SQLite volume for reversal -> voided-archive chains.

This is the command-line companion to the /history page.  It reads the same
SQLite file used by Docker Compose (``/data/scoreboard.db`` in the
``scoreboard-data`` named volume) and answers the referee's question:
"which reversal voided this downstream match, and what archives did it produce?"

It is stdlib-only so it can run with ``python3 -I`` against a volume copy even
when the web image is not available.  Attribution is reconstructed per page
from AUTOINCREMENT entry order when the volume predates the ``decision_id``
link column; consecutive reversals of the same match in the same second are
still split correctly (timestamps are second-resolution and are never used
as the ordering/attribution key).

Examples:
  python3 scripts/history_query.py --db /data/scoreboard.db --voided 决赛
  python3 scripts/history_query.py --voided 7 --json
  python3 scripts/history_query.py --db ./legacy-volume.db --voided 决赛 --page 2
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from typing import Any

DEFAULT_LIMIT = 10


def default_db_path() -> str:
    env = os.environ.get("DATABASE_PATH")
    candidates = [env] if env else []
    candidates += ["/data/scoreboard.db", os.path.join("instance", "scoreboard.db")]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return candidates[0] or "/data/scoreboard.db"


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def resolve_match(conn: sqlite3.Connection, voided: str | None) -> int | None:
    if voided is None or not str(voided).strip():
        return None
    text = str(voided).strip().strip("《》")
    try:
        return int(text)
    except ValueError:
        pass
    # Exact label first ("决赛" must resolve to the Final, not "1/4 决赛 1").
    row = conn.execute(
        "SELECT id FROM matches WHERE label = ? ORDER BY id LIMIT 1", (text,)
    ).fetchone()
    if row:
        return row[0]
    row = conn.execute(
        "SELECT id FROM matches WHERE label LIKE ? ORDER BY id LIMIT 1",
        (f"%{text}%",),
    ).fetchone()
    return row[0] if row else None


def fetch_archive_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    has_link = "decision_id" in table_columns(conn, "attempt_history")
    link_expr = "h.decision_id AS stored_decision_id" if has_link else "NULL AS stored_decision_id"
    return [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT h.id, {link_expr}, h.match_id, h.try_no,
                   h.team1_id, h.team2_id, h.winner_id, h.status_at_end,
                   h.result_note, h.event_type, h.reason,
                   h.caused_by_match_id, h.created_at,
                   m.label AS match_label,
                   t1.name AS team1_name, t2.name AS team2_name,
                   w.name AS winner_name
            FROM attempt_history h
            JOIN matches m ON m.id = h.match_id
            LEFT JOIN teams t1 ON t1.id = h.team1_id
            LEFT JOIN teams t2 ON t2.id = h.team2_id
            LEFT JOIN teams w ON w.id = h.winner_id
            ORDER BY h.id
            """
        ).fetchall()
    ]


def attribute_archives(
    conn: sqlite3.Connection, rows: list[dict[str, Any]]
) -> dict[int, int | None]:
    """Map every attempt_history.id to its decision id.

    Uses the stored decision_id link when present; otherwise reconstructs the
    legacy batch boundaries exactly like app.backfill_decision_links().
    """
    has_link_col = "decision_id" in table_columns(conn, "attempt_history")
    mapping: dict[int, int | None] = {}

    # Exact anchor join: an 'overridden' row shares (match_id, try_no) with
    # the decision that archived that attempt.
    anchor_decision: dict[tuple[int, int], int] = {}
    for r in conn.execute(
        """
        SELECT d.id AS did, d.match_id AS mid, d.try_no AS try_no
        FROM decisions d
        """
    ).fetchall():
        anchor_decision[(r["mid"], r["try_no"])] = r["did"]

    for row in rows:
        stored = row.get("stored_decision_id") if has_link_col else None
        if stored is not None:
            mapping[row["id"]] = stored
        elif row["event_type"] == "overridden":
            mapping[row["id"]] = anchor_decision.get((row["match_id"], row["try_no"]))
        else:
            mapping[row["id"]] = None  # resolved in batch pass below

    # Legacy invalidated batches segmented by the override anchors of the
    # causing match, ordered by history id (entry order, not clock time).
    if not has_link_col or any(v is None for k, v in mapping.items()):
        by_cause: dict[int, list[dict[str, Any]]] = {}
        for row in rows:
            if row["event_type"] == "invalidated" and row["caused_by_match_id"]:
                by_cause.setdefault(row["caused_by_match_id"], []).append(row)

        labels = {
            r["id"]: r["label"]
            for r in conn.execute("SELECT id, label FROM matches").fetchall()
        }
        for cause_id, orphans in by_cause.items():
            label = labels.get(cause_id, "")
            marker = f"《{label}》改判"
            anchors = [
                (r["id"], mapping.get(r["id"]))
                for r in rows
                if r["match_id"] == cause_id and r["event_type"] == "overridden"
            ]
            anchors = [(hid, did) for hid, did in anchors if did is not None]
            for row in orphans:
                if mapping.get(row["id"]) is not None:
                    continue
                if marker not in (row["reason"] or "") or not anchors:
                    continue
                chosen: int | None = None
                for anchor_id, decision_id in anchors:
                    if anchor_id < row["id"]:
                        chosen = decision_id
                    else:
                        break
                if chosen is not None:
                    mapping[row["id"]] = chosen
    return mapping


def build_groups(
    conn: sqlite3.Connection,
    voided_match_id: int | None,
    before: int | None,
    page: int,
    limit: int,
) -> tuple[list[dict[str, Any]], int]:
    conn.row_factory = sqlite3.Row
    decisions = [
        dict(r)
        for r in conn.execute(
            """
            SELECT d.*, m.label AS match_label,
                   o.name AS old_winner_name, n.name AS new_winner_name
            FROM decisions d
            JOIN matches m ON m.id = d.match_id
            LEFT JOIN teams o ON o.id = d.old_winner_id
            LEFT JOIN teams n ON n.id = d.new_winner_id
            ORDER BY d.id DESC
            """
        ).fetchall()
    ]
    archive_rows = fetch_archive_rows(conn)
    link = attribute_archives(conn, archive_rows)

    archives_by_decision: dict[int, list[dict[str, Any]]] = {}
    for row in archive_rows:
        did = link.get(row["id"])
        if did is not None:
            archives_by_decision.setdefault(did, []).append(row)

    def matches_filter(d: dict[str, Any]) -> bool:
        if voided_match_id is None:
            return True
        return any(
            h["event_type"] == "invalidated" and h["match_id"] == voided_match_id
            for h in archives_by_decision.get(d["id"], [])
        )

    filtered = [d for d in decisions if matches_filter(d)]
    total = len(filtered)

    if before is not None:
        page_items = [d for d in filtered if d["id"] < before][:limit]
    else:
        start = max(0, (page - 1) * limit)
        page_items = filtered[start : start + limit]

    groups: list[dict[str, Any]] = []
    for d in page_items:
        linked = archives_by_decision.get(d["id"], [])
        anchor = next((h for h in linked if h["event_type"] == "overridden"), None)
        voided = [h for h in linked if h["event_type"] == "invalidated"]
        groups.append({"decision": d, "anchor": anchor, "voided": voided})
    return groups, total


def archive_path(h: dict[str, Any]) -> str:
    return f"/matches/{h['match_id']}?try={h['try_no']}"


def print_text(groups: list[dict[str, Any]], total: int, voided: int | None) -> None:
    scope = f"被作废场次 id={voided}" if voided is not None else "全部改判"
    print(f"== 改判溯源（{scope}）命中 {total} 笔；本页 {len(groups)} 笔 ==")
    for g in groups:
        d = g["decision"]
        print(
            f"\n[decision #{d['id']}] {d['created_at']} "
            f"《{d['match_label']}》try={d['try_no']}  "
            f"{d['old_winner_name'] or '?'} -> {d['new_winner_name'] or '?'}  "
            f"note={d['note'] or '-'}"
        )
        print(f"  改判页/原存档: {archive_path({'match_id': d['match_id'], 'try_no': d['try_no']})}")
        if g["anchor"]:
            a = g["anchor"]
            print(
                f"  改判前赛果: 《{a['match_label']}》try={a['try_no']} "
                f"{a['team1_name'] or '待定'} vs {a['team2_name'] or '待定'} | "
                f"winner={a['winner_name'] or '无'} | {a['reason'] or '-'} | "
                f"{archive_path(a)}"
            )
        else:
            print("  改判前赛果: （库中无锚点存档）")
        if g["voided"]:
            print(f"  作废下游存档 {len(g['voided'])} 条:")
            for h in g["voided"]:
                print(
                    f"    - 《{h['match_label']}》try={h['try_no']} "
                    f"{h['team1_name'] or '待定'} vs {h['team2_name'] or '待定'} | "
                    f"winner={h['winner_name'] or '无'} | {h['created_at']} | "
                    f"{archive_path(h)}"
                )
        else:
            print("  作废下游存档: 无（下游对阵未变或已处于冻结态）")


def print_json(groups: list[dict[str, Any]], total: int) -> None:
    def clean(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: clean(v) for k, v in obj.items() if not k.startswith("_")}
        if isinstance(obj, list):
            return [clean(v) for v in obj]
        return obj

    print(json.dumps({"total": total, "groups": clean(groups)}, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=default_db_path(), help="SQLite volume path (default: $DATABASE_PATH or /data/scoreboard.db)")
    parser.add_argument("--voided", help="被作废的下游场次：match id（如 7）或场次名（如 决赛 / 1/4 决赛 2）")
    parser.add_argument("--before", type=int, help="游标：只取 decision id 小于该值的更早一页")
    parser.add_argument("--page", type=int, default=1, help="页码（无 --before 时按 OFFSET 分页，默认 1）")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"每页最多笔数（默认 {DEFAULT_LIMIT}）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    if not os.path.exists(args.db):
        print(f"数据库文件不存在: {args.db}", file=sys.stderr)
        return 2
    conn = sqlite3.connect(args.db)
    try:
        voided_id = resolve_match(conn, args.voided)
        if args.voided and voided_id is None:
            print(f"找不到场次: {args.voided!r}", file=sys.stderr)
            return 2
        groups, total = build_groups(
            conn, voided_id, args.before, max(1, args.page), max(1, args.limit)
        )
    finally:
        conn.close()

    if args.json:
        print_json(groups, total)
    else:
        print_text(groups, total, voided_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
