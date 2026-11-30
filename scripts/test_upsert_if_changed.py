#!/usr/bin/env python3
"""収集系の書き手が「値が同じなら行を書き換えない」こと (#185) の検査。

一時ディレクトリに本番と同じスキーマの DB (database.init_db) を作り、
database.upsert_if_changed と、それを使う scraper.save_race_to_db / save_workouts_to_db を
ネットに出ずに動かす (本番の keiba.db には触らない。数秒で終わる)。
    python3 scripts/test_upsert_if_changed.py

確かめること
  - 同じ値で2回保存しても、行の rowid・id・created_at を含めて何も変わらない
    (= scripts/db_same_as_head.py の比較で「同じ」になる)
  - 値が1つでも違えば、その行だけをその場で書き換える (rowid・created_at は残す)
  - 保存される値は旧 INSERT OR REPLACE と同じ (違うのは rowid・id・created_at だけ)
  - 空の天候・馬場で既存の値を消さない (#169 keep_existing_race_meta) / 着順の保全 (#52) /
    取消の目印 (#171) が従来どおり
"""
import os
import random
import sqlite3
import sys
import tempfile
import shutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import database  # noqa: E402

FAILS = []


def check(name, cond):
    print(("  ✅ " if cond else "  ❌ ") + name)
    if not cond:
        FAILS.append(name)


def snapshot(path, tables=("races", "results", "payouts", "workouts", "horses")):
    """表ごとに rowid 込みの全行 (db_same_as_head と同じく rowid も比べる側)。"""
    c = sqlite3.connect(path)
    out = {}
    for t in tables:
        out[t] = sorted(c.execute(f'SELECT rowid, * FROM "{t}"').fetchall(), key=repr)
    c.close()
    return out


def race_data(**over):
    d = {
        "race_id": "202605050811", "race_date": "2026-11-29", "venue": "東京",
        "race_number": 11, "race_name": "テストS", "grade": "G3", "distance": 1600,
        "surface": "芝", "direction": "左", "weather": "晴", "track_condition": "良",
        "start_time": "15:40",
        "results": [
            {"horse_id": f"2023100{i:03d}", "horse_name": f"テストウマ{i}", "sex": "牡",
             "jockey_id": f"0{i:04d}", "trainer_id": f"0{i:04d}", "post_position": (i + 1) // 2,
             "horse_number": i, "odds": round(1.5 + i, 1), "popularity": i,
             "finish_position": i, "finish_time": f"1:3{i % 10}.{i}",
             "finish_time_seconds": 90 + i, "margin": "クビ", "last_3f": 33.5 + i / 10,
             "passing_order": f"{i}-{i}", "weight": 480 + i, "weight_change": 2, "impost": 57,
             "finish_status": ""}
            for i in range(1, 9)
        ],
        "payouts": [
            {"bet_type": "単勝", "combination": "1", "payout_amount": 250, "popularity": 1},
            {"bet_type": "複勝", "combination": "1", "payout_amount": 120, "popularity": 1},
            {"bet_type": "三連複", "combination": "1-2-3", "payout_amount": 1580, "popularity": 4},
        ],
    }
    d.update(over)
    return d


def main():
    td = tempfile.mkdtemp(prefix="test_upsert_if_changed_")
    old_path = database.DB_PATH
    try:
        db = os.path.join(td, "keiba.db")
        database.DB_PATH = db
        database.init_db()
        from scraper import NetkeibaScraper
        s = NetkeibaScraper()

        print("■ upsert_if_changed の基本")
        with database.get_db() as c:
            n_new = database.upsert_if_changed(c, "races", ("race_id",), {
                "race_id": "X1", "race_date": "2026-11-29", "venue": "東京", "race_number": 1,
                "distance": 1200, "surface": "ダート"})
            c.execute("UPDATE races SET created_at = '2000-01-01 00:00:00' WHERE race_id='X1'")
        check("新しい行は INSERT (1 行)", n_new == 1)
        before = snapshot(db, ("races",))
        with database.get_db() as c:
            n_same = database.upsert_if_changed(c, "races", ("race_id",), {
                "race_id": "X1", "race_date": "2026-11-29", "venue": "東京",
                "race_number": "1", "distance": "1200", "surface": "ダート"})   # 型親和性で同じ値
        check("同じ値 ('1' と 1 のような渡し方の違いを含む) なら 0 行・何も変わらない",
              n_same == 0 and snapshot(db, ("races",)) == before)
        with database.get_db() as c:
            n_chg = database.upsert_if_changed(c, "races", ("race_id",), {
                "race_id": "X1", "race_date": "2026-11-29", "venue": "東京", "race_number": 1,
                "distance": 1400, "surface": "ダート"})
            row = c.execute("SELECT rowid, distance, created_at FROM races WHERE race_id='X1'").fetchone()
        check("値が違えばその場で書き換える (rowid・created_at は残す)",
              n_chg == 1 and row[1] == 1400 and row[2] == "2000-01-01 00:00:00"
              and row[0] == before["races"][0][0])
        with database.get_db() as c:
            database.upsert_if_changed(c, "races", ("race_id",), {
                "race_id": "X1", "race_date": "2026-11-29", "venue": "東京", "race_number": 1,
                "distance": 1400, "surface": "ダート", "weather": ""})
            w1 = c.execute("SELECT weather FROM races WHERE race_id='X1'").fetchone()[0]
            database.upsert_if_changed(c, "races", ("race_id",), {
                "race_id": "X1", "race_date": "2026-11-29", "venue": "東京", "race_number": 1,
                "distance": 1400, "surface": "ダート", "weather": None})
            w2 = c.execute("SELECT weather FROM races WHERE race_id='X1'").fetchone()[0]
        check("NULL と空文字は別の値として書き換える (IS で比べる)", w1 == "" and w2 is None)
        try:
            with database.get_db() as c:
                database.upsert_if_changed(c, "races", ("race_id",), {"venue": "東京"})
            check("キー列が無ければ例外", False)
        except ValueError:
            check("キー列が無ければ例外", True)

        print("■ 旧 INSERT OR REPLACE と同じ値を書く (違うのは rowid・id・created_at だけ)")
        rnd = random.Random(184)
        ref = sqlite3.connect(":memory:")
        # 本番と同じスキーマを複製して REPLACE を流し、upsert_if_changed の結果と値を突き合わせる
        src = sqlite3.connect(db)
        for (sql,) in src.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                                  "AND name IN ('payouts') AND sql IS NOT NULL"):
            ref.execute(sql)
        src.close()
        with database.get_db() as c:   # payouts.race_id は races への外部キー (本番の接続は foreign_keys=ON)
            for i in range(6):
                database.upsert_if_changed(c, "races", ("race_id",), {
                    "race_id": f"R{i}", "race_date": "2026-11-29", "venue": "東京",
                    "race_number": i + 1, "distance": 1600, "surface": "芝"})
        for _ in range(300):
            row = {"race_id": f"R{rnd.randint(0, 5)}", "bet_type": rnd.choice(["単勝", "馬連"]),
                   "combination": rnd.choice(["1", "1-2", "3-4"]),
                   "payout_amount": rnd.choice([100, 250, 1580]),
                   "popularity": rnd.choice([0, 1, 2, None])}
            ref.execute("INSERT OR REPLACE INTO payouts (race_id, bet_type, combination, payout_amount, popularity) "
                        "VALUES (?,?,?,?,?)", [row[k] for k in ("race_id", "bet_type", "combination",
                                                               "payout_amount", "popularity")])
            with database.get_db() as c:
                database.upsert_if_changed(c, "payouts", ("race_id", "bet_type", "combination"), row)
        q = ("SELECT race_id, bet_type, combination, payout_amount, popularity FROM payouts "
             "WHERE race_id LIKE 'R_' ORDER BY 1, 2, 3")
        with database.get_db() as c:
            got = [tuple(r) for r in c.execute(q)]
        exp = [tuple(r) for r in ref.execute(q)]
        check(f"payouts 300 回のランダム保存で値が REPLACE と一致 ({len(exp)} 行)", got == exp)

        print("■ predictions_cache の最初の保存 (predict) は rowid を保ち、値は旧 REPLACE と同じ")
        with database.get_db() as c:
            cols = tuple(r[1] for r in c.execute("PRAGMA table_info(predictions_cache)"))
        check("predictions_cache の列が想定どおり (列を足したら PRED_CACHE_PLACEHOLDER_SQL を見直す)",
              cols == database.PRED_CACHE_COLUMNS)
        full = ("P1", '[{"a":1}]', '{"x":[]}', "S", "理由", 1, "OK", "2000-01-01 00:00:00",
                "2000-01-01 01:00:00", '{"m":1}')
        ref = sqlite3.connect(":memory:")
        with database.get_db() as c:
            ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='predictions_cache'").fetchone()[0]
            c.execute(f"INSERT INTO predictions_cache ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", full)
            rid0 = c.execute("SELECT rowid FROM predictions_cache WHERE race_id='P1'").fetchone()[0]
            c.execute(database.PRED_CACHE_PLACEHOLDER_SQL, ("P1", '[{"a":2}]'))
            got = c.execute("SELECT rowid, * FROM predictions_cache WHERE race_id='P1'").fetchone()
        ref.execute(ddl)
        ref.execute(f"INSERT INTO predictions_cache ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", full)
        ref.execute("INSERT OR REPLACE INTO predictions_cache (race_id, predictions_json, all_bets_json, "
                    "confidence, should_bet, created_at) VALUES (?, ?, '{}', 'C', 0, datetime('now'))",
                    ("P1", '[{"a":2}]'))
        exp = ref.execute("SELECT * FROM predictions_cache WHERE race_id='P1'").fetchone()
        ci = cols.index("created_at")
        same_vals = all(got[1 + i] == exp[i] for i in range(len(cols)) if i != ci)
        check("rowid は前の版のまま・created_at は今の時刻・他の列は REPLACE と同じ (posted_at 等は NULL)",
              got[0] == rid0 and same_vals and got[1 + ci] != "2000-01-01 00:00:00")
        with database.get_db() as c:
            c.execute(database.PRED_CACHE_PLACEHOLDER_SQL, ("P2", "[]"))
            n = c.execute("SELECT count(*) FROM predictions_cache WHERE race_id='P2' AND all_bets_json='{}' "
                          "AND confidence='C' AND should_bet=0 AND created_at IS NOT NULL").fetchone()[0]
        check("無い行は INSERT される", n == 1)

        print("■ save_race_to_db (結果ページ) を2回")
        s.save_race_to_db(race_data())
        with database.get_db() as c:   # 古い時刻にしておく (同じ秒の中では created_at の変化が見えないため)
            for t in ("races", "results", "payouts"):
                c.execute(f"UPDATE {t} SET created_at = '2000-01-01 00:00:00'")
        a = snapshot(db)
        s.save_race_to_db(race_data())
        b = snapshot(db)
        check("同じ結果をもう一度保存しても races/results/payouts/horses が rowid・created_at まで同じ", a == b)
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import db_same_as_head as dsh
        shutil.copy(db, db + ".a")
        s.save_race_to_db(race_data())
        check("db_same_as_head.compare でも「同じ」", dsh.compare(db, db + ".a") is None)
        rd = race_data()
        rd["payouts"][2]["payout_amount"] = 1590
        s.save_race_to_db(rd)
        why = dsh.compare(db, db + ".a")
        with database.get_db() as c:
            p = c.execute("SELECT payout_amount, created_at FROM payouts WHERE bet_type='三連複'").fetchone()
        check("配当が1つ変われば「違う」になり、その行だけ書き換わる (created_at は残す)",
              why is not None and "payouts" in why and p[0] == 1590 and p[1] == "2000-01-01 00:00:00")
        s.save_race_to_db(race_data(weather="", track_condition=""))
        with database.get_db() as c:
            w = c.execute("SELECT weather, track_condition FROM races WHERE race_id='202605050811'").fetchone()
        check("空の天候・馬場では既存の値を消さない (#169)", tuple(w) == ("晴", "良"))
        s.save_race_to_db(race_data(weather="曇", track_condition="稍"))
        with database.get_db() as c:
            w = c.execute("SELECT weather, track_condition, created_at FROM races "
                          "WHERE race_id='202605050811'").fetchone()
        check("新しい天候・馬場が取れれば書き換える (created_at は残す)",
              tuple(w) == ("曇", "稍", "2000-01-01 00:00:00"))

        print("■ save_race_to_db (出馬表) を2回 / 取消の目印")
        ent = race_data(race_id="202605050812", race_number=12, start_time="16:15")
        ent["entries"] = [dict(r, odds=0, popularity=0, finish_position=0, finish_time="",
                               finish_time_seconds=0, margin="", last_3f=0, passing_order="",
                               weight=0, weight_change=0) for r in ent.pop("results")]
        ent["payouts"] = []
        s.save_race_to_db(ent)
        with database.get_db() as c:
            c.execute("UPDATE races SET created_at = '2000-01-01 00:00:00' WHERE race_id='202605050812'")
            c.execute("UPDATE results SET odds = 3.4, popularity = 2 WHERE race_id='202605050812' "
                      "AND horse_number = 2")   # refresh_odds が入れたオッズ
        a = snapshot(db)
        s.save_race_to_db(ent)
        b = snapshot(db)
        check("同じ出馬表をもう一度保存しても何も変わらない (既存のオッズも残る #52)", a == b)
        sc = dict(ent)
        sc["entries"] = [dict(e) for e in ent["entries"]]
        sc["entries"][3].update(odds=999.9, popularity=9999, scratched=True, _cancel_checked=True)
        s.save_race_to_db(sc)
        with database.get_db() as c:
            r4 = c.execute("SELECT odds, popularity FROM results WHERE race_id='202605050812' "
                           "AND horse_number = 4").fetchone()
        check("出馬表の取消の目印 (999.9倍・人気9999) は保存される (#171)", tuple(r4) == (999.9, 9999))

        print("■ save_workouts_to_db を2回")
        ws = [{"race_id": "202605050812", "horse_id": f"2023100{i:03d}", "horse_number": i,
               "evaluation_grade": "AB"[i % 2], "evaluation_text": "気配上々",
               "comment": None if i % 3 else "動き良し"} for i in range(1, 9)]
        s.save_workouts_to_db(ws)
        with database.get_db() as c:
            c.execute("UPDATE workouts SET created_at = '2000-01-01 00:00:00'")
        a = snapshot(db, ("workouts",))
        with database.get_db() as c:
            wid = c.execute("SELECT id FROM workouts WHERE horse_id = '2023100001'").fetchone()[0]
        s.save_workouts_to_db(ws)
        check("同じ追い切りをもう一度保存しても id・created_at まで同じ", snapshot(db, ("workouts",)) == a)
        ws[0]["evaluation_grade"] = "D"
        s.save_workouts_to_db(ws)
        with database.get_db() as c:
            w = c.execute("SELECT id, evaluation_grade, created_at FROM workouts "
                          "WHERE horse_id = '2023100001'").fetchone()
        check("評価が変われば、その行だけ同じ id のまま書き換える",
              w[1] == "D" and w[2] == "2000-01-01 00:00:00" and w[0] == wid)
    finally:
        database.DB_PATH = old_path
        shutil.rmtree(td, ignore_errors=True)
    print()
    if FAILS:
        print(f"❌ {len(FAILS)} 件失敗")
        for f in FAILS:
            print("   - " + f)
        return 1
    print("✅ すべて通過 (#185)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
