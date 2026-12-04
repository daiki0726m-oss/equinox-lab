#!/usr/bin/env python3
"""#184 血統の得意条件 (🧬) の実戦成績。回収率が主、的中率は副 (#111)。

予想キャッシュ (predictions_cache) に保存した blood_buy / blood_fade と、確定着順・実払戻で採点する。
導入前の試験期間 (2026-04〜11) で差が出たのは **単勝60倍以上** の買い該当だけ (この帯は試験期間を
見て見つけた形なので、ここで実戦の記録として確かめる)。オッズ帯 (確定オッズ) に分けて
「同じ帯の🧬なしの馬」と並べる。

- 採点するのは🧬を判定できたレースだけ (blood_buy の欄があるレース)。鍵が無い経路で作り直した
  レースや障害は欄が無く、件数だけ表示する (その馬を『該当なし』の比較群に混ぜないため)。
- 帯は確定オッズで分ける (導入前の検証と同じ)。ダッシュボードは #189 (2026-12-05) から単勝の条件を
  外し、再現・近似の買い該当すべてに🧬を出す (書き出し時点のオッズで60倍以上は「🧬血統穴」、それ未満は
  「🧬血統」)。60倍の境目の馬は表示の呼び名と採点の帯がずれることがある。

    python3 scripts/blood_signal_report.py                 # 導入以降すべて
    python3 scripts/blood_signal_report.py --from 2026-12-05 --to 2026-12-28

※ 大穴は数回の的中で回収率が大きく動く (上位5的中を除いた値も出す)。
  60倍以上の🧬は複勝の的中が5%前後なので、数百走たまるまで結論を出さない。
"""
import argparse
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BANDS = [(0, 10, "10倍未満"), (10, 30, "10-30倍"), (30, 60, "30-60倍"), (60, 1e9, "60倍以上")]


def load(conn, d_from, d_to):
    rows = conn.execute("""
        SELECT p.race_id, r.race_date, p.predictions_json
        FROM predictions_cache p JOIN races r ON r.race_id = p.race_id
        WHERE r.race_date BETWEEN ? AND ?
    """, (d_from, d_to)).fetchall()
    pay = {}
    for rid, bt, comb, amt in conn.execute("""
        SELECT p.race_id, p.bet_type, p.combination, p.payout_amount FROM payouts p
        JOIN races r ON r.race_id = p.race_id
        WHERE r.race_date BETWEEN ? AND ? AND p.bet_type IN ('単勝','複勝')
    """, (d_from, d_to)).fetchall():
        try:
            pay[(rid, bt, int(comb))] = max(pay.get((rid, bt, int(comb)), 0), amt or 0)
        except (TypeError, ValueError):
            continue
    fin = {(rid, hn): (fp or 0, od or 0) for rid, hn, fp, od in conn.execute("""
        SELECT x.race_id, x.horse_number, x.finish_position, x.odds FROM results x
        JOIN races r ON r.race_id = x.race_id WHERE r.race_date BETWEEN ? AND ?
    """, (d_from, d_to)).fetchall()}
    paid_races = {k[0] for k in pay}
    out = []
    skipped = 0
    for rid, date, pj in rows:
        if rid not in paid_races:
            continue                      # 払戻が未収集のレースは採点しない
        try:
            hs = json.loads(pj)
        except Exception:
            continue
        if not any("blood_buy" in h for h in hs):
            skipped += 1                  # 判定できなかったレース (導入前・鍵なし・障害)
            continue
        for h in hs:
            hn = h.get("horse_number")
            fp, od = fin.get((rid, hn), (0, 0))
            if not fp or not od:
                continue                  # 取消・除外・未確定
            out.append(dict(race_id=rid, date=date, odds=float(od), buy=h.get("blood_buy") or "",
                            fade=h.get("blood_fade") or "",
                            win=pay.get((rid, "単勝", hn), 0) / 100.0,
                            place=pay.get((rid, "複勝", hn), 0) / 100.0))
    return out, skipped


def line(tag, g):
    n = len(g)
    if not n:
        return f"  {tag:<22} 0走"
    pl = sorted((x["place"] for x in g), reverse=True)
    ex5 = (sum(pl) - sum(pl[:5])) / max(n, 1) * 100
    hit = sum(1 for x in g if x["place"] > 0) / n * 100
    return (f"  {tag:<22} {n:>5}走 {len({x['race_id'] for x in g}):>4}R  複勝的中{hit:5.1f}%  "
            f"複勝回収{sum(pl)/n*100:6.1f}% (上位5的中を除く{ex5:6.1f}%)  単勝回収{sum(x['win'] for x in g)/n*100:6.1f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="d_from", default="2026-11-30")
    ap.add_argument("--to", dest="d_to", default="2099-12-31")
    a = ap.parse_args()
    conn = sqlite3.connect(os.path.join(ROOT, "keiba.db"))
    data, skipped = load(conn, a.d_from, a.d_to)
    if not data:
        print(f"🧬 対象なし (導入後のレースがまだ無い、または払戻が未収集。判定できなかったレース {skipped}R)")
        return 0
    dates = sorted({x["date"] for x in data})
    print(f"🧬 血統の得意条件 実戦成績 {dates[0]}〜{dates[-1]} ({len(dates)}日、"
          f"採点 {len({x['race_id'] for x in data})}R / 判定できず対象外 {skipped}R)")
    for lo, hi, lab in BANDS:
        band = [x for x in data if lo <= x["odds"] < hi]
        print(f"\n[{lab}]")
        print(line("🧬買い (再現・近似)", [x for x in band if x["buy"] in ("reproduced", "approx")]))
        print(line("🧬買い (本文のみ)", [x for x in band if x["buy"] == "text_only"]))
        print(line("🧬消し", [x for x in band if x["fade"] and not x["buy"]]))
        print(line("該当なし (比較用)", [x for x in band if not x["buy"] and not x["fade"]]))
    # 単日支配チェック (#26)
    ana = [x for x in data if x["odds"] >= 60 and x["buy"] in ("reproduced", "approx")]
    if ana:
        by_day = {}
        for x in ana:
            by_day[x["date"]] = by_day.get(x["date"], 0) + x["place"]
        tot = sum(by_day.values())
        if tot > 0:
            d, v = max(by_day.items(), key=lambda kv: kv[1])
            print(f"\n単日支配: 60倍以上🧬(再現・近似) の複勝払戻のうち最大の日 {d} が {v/tot*100:.0f}%")
    print("\n※ 導入前の値 (このレポートと同じ定義: 平地・確定オッズ60倍以上・🧬買い(再現・近似) vs 該当なし全馬):"
          "\n   試験期間 2026-04〜11  98.9% (783走・的中40) vs 50.1%"
          "\n   書籍の期間より前 2020-01〜05  98.2% (153走・的中9) vs 62.7% (区間はゼロを跨ぐ)"
          "\n   60倍未満は試験期間で差を区別できなかった。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
