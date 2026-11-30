#!/usr/bin/env python3
"""#184 🧬 の本番判定 (blood_signal.flags_for_race、レースごとに出走馬の履歴だけを引く) を、
検証と同じ組み方 (DB 全体の出走を一度に並べて前走・頭数を取る) の出走表から出した判定と突き合わせる。

本番と検証で同じ名前に別物を入れない (#137) ための見張り。鍵 (BOOK_RULES_KEY) がある時だけ動く。

    BOOK_RULES_KEY="$(cat ~/keiba-backup/blood_rules/BOOK_RULES_KEY)" python3 scripts/verify_blood_signal.py
    ... python3 scripts/verify_blood_signal.py --dates 2026-11-29,2026-11-30

exit 0 = 一致 / 1 = 不一致あり / 2 = 判定できない (鍵なし・対象なし)
"""
import argparse
import os
import sqlite3
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import blood_signal as B            # noqa: E402
from race_utils import is_jump_race  # noqa: E402


def full_table(conn, until_date):
    """検証の出走表と同じ: 2019-06 以降の JRA 芝・ダートの全出走、頭数はレースの行数。"""
    df = pd.read_sql_query("""
        SELECT r.race_id, r.race_date, r.venue, r.surface, r.distance, r.direction, r.track_condition,
               r.grade, r.race_name,
               x.horse_id, x.post_position, x.horse_number, x.odds, x.popularity, x.finish_position,
               x.weight, x.passing_order,
               h.sex, h.birth_year, h.sire, h.damsire
        FROM results x JOIN races r ON r.race_id = x.race_id
        LEFT JOIN horses h ON h.horse_id = x.horse_id
        WHERE r.race_date >= ? AND r.race_date <= ? AND r.surface IN ('芝','ダート')
          AND CAST(substr(r.race_id,5,2) AS INT) BETWEEN 1 AND 10
    """, conn, params=(B.HISTORY_FROM, until_date))
    df["field_size"] = df.groupby("race_id")["horse_id"].transform("count")
    return B.add_features(df)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dates", default="", help="YYYY-MM-DD をカンマ区切り (既定: 直近の開催日5日)")
    a = ap.parse_args()
    payload = B._load_payload()
    if not payload:
        print("⏭️ 鍵が無いので照合しない")
        return 2
    conn = sqlite3.connect(os.path.join(ROOT, "keiba.db"))
    if a.dates:
        dates = [d.strip() for d in a.dates.split(",") if d.strip()]
    else:
        dates = [r[0] for r in conn.execute(
            "SELECT DISTINCT race_date FROM races WHERE race_date <= date('now','+9 hours') "
            "AND CAST(substr(race_id,5,2) AS INT) BETWEEN 1 AND 10 ORDER BY race_date DESC LIMIT 5")]
    if not dates:
        print("⏭️ 対象の開催日なし")
        return 2
    full = full_table(conn, max(dates))
    names = dict(conn.execute("SELECT race_id, race_name FROM races").fetchall())
    total = mism = flagged = 0
    examples = []
    for d in sorted(dates):
        day = full[full["race_date"] == d]
        ref = B.apply_rules(day, payload)
        for rid in day["race_id"].unique():
            if is_jump_race(names.get(rid, "")):
                continue                       # 本番は障害を判定しない
            got = B.flags_for_race(conn, rid) or {}
            rows = day[day["race_id"] == rid]
            for idx, hn in zip(rows.index, rows["horse_number"]):
                want = ref.get(idx, {"blood_buy": "", "blood_fade": ""})
                have = got.get(int(hn), {"blood_buy": "", "blood_fade": ""})
                total += 1
                flagged += bool(want["blood_buy"] or want["blood_fade"])
                if want != have:
                    mism += 1
                    if len(examples) < 10:
                        examples.append((d, rid, int(hn), want, have))
    print(f"🧬 照合 {len(dates)}日 / {total}頭 (検証側で該当 {flagged}頭) / 不一致 {mism}")
    for e in examples:
        print("   ", e)
    return 1 if mism else 0


if __name__ == "__main__":
    sys.exit(main())
