#!/usr/bin/env python3
"""印の点数表の切り替え基準 (#187) の性質をシミュレーションで確かめる。

問い: 回収型 (roi) と旧点数表 (base) の本当の差 δ = roi − base (7種平均、pt/レース) が
  0 / ±3 / ±5 / ±10 のとき、毎週の判定で
  - 差が無いのに何回切り替えるか (回収率は減らないが印の性格が変わる)
  - 良い方に何週で切り替わるか / 悪い方へ誤って切り替える確率
  - 2年間に悪い方を使って失う回収率 (pt/レース)
を、開始時の印が base の場合と roi の場合の両方で出す。比べる基準は2つ:
  - #175 (廃止): 印が roi の時だけ、7種平均の差の 99.5% 上限<0 で base に戻す (一方向)。
    本番はレースごとのブートストラップの百分位だった。ここではレースごとの標準誤差の z≤−2.807 で近似
  - #187: 向きを問わず、印に使っていない方が z≥1.645 で上回ったら切り替える。標準誤差は本番
    (scorecard_shadow_report.z_stat) と同じ「開催日ごと と レースごと の大きい方」、300R・10日以上

ノイズ: 1レースの差の形は「配信した印 vs 人気上位5頭」の7種平均の差 (docs/data の予想 JSON と
keiba.db の払戻から作る。2026-06〜11 で約1,600R・51日、右に歪む) を借り、開催日を丸ごと再抽出する
(同じ日のレースの相関を残す)。回収型と旧点数表の実戦132R の SD は 139、#175 の検証から逆算した
SD は 162 なので、SD を 130 / 150 / 180 に揃えて試す。1週 = 2開催日 (約62R)、2年 = 104週。
借りた差は右に歪んでいる (尖度約23) ので z は左に歪み、この置き方では「z≤−1.645 で roi から base へ」
の方が起きやすく出る。実戦の roi − base 132R の歪度は −0.33 で、どちら向きに歪むかは決められない。
--flip で借りた差の符号を反対にすると、誤りが起きやすい向きが入れ替わる (起きやすい側と起きにくい側の
2通りとして読む)。--variants で、採らなかった案 (レースごとの標準誤差のまま 1.645 / z=1.28) も出す。

使い方: python3 scripts/sim_switch_rule.py [--runs 3000] [--sd 130 150 180] [--flip] [--variants]
"""
import argparse
import collections
import glob
import json
import os
import re
import sqlite3
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]

# (z の閾値, 最少レース, 最少開催日, 標準誤差, 切り替える向き)
RULES = {"#175 (廃止・roi→base のみ)": (2.807, 300, 1, "race", "to_base_only"),
         "#187 (両方向・片側95%)": (1.645, 300, 10, "max", "both")}
VARIANTS = {"案: レースごとの標準誤差のまま 1.645": (1.645, 300, 10, "race", "both"),
            "案: 片側90% (z=1.28)": (1.282, 300, 10, "max", "both")}
WEEKS, DAYS_PER_WEEK = 104, 2


def proxy_days(lo="20260601", hi="20261115"):
    """開催日ごとの1レースの差 (配信した印 − 人気上位5頭 の7種平均) のリスト。"""
    import scorecard_shadow_report as ssr
    from export_predictions import unplaced_status_map

    def order(entries):
        hs = []
        for s in ("◎", "○", "▲"):
            x = [h for mk, h in entries if mk == s]
            if len(x) != 1:
                return None
            hs.append(int(x[0]))
        rest = sorted(int(h) for mk, h in entries if mk in ("△", "×"))
        return hs + rest if len(rest) == 2 else None

    con = sqlite3.connect(os.path.join(ROOT, "keiba.db"))
    con.row_factory = sqlite3.Row
    by = collections.defaultdict(list)
    for p in sorted(glob.glob(os.path.join(ROOT, "docs", "data", "predictions_2*.json"))):
        day = re.search(r"(\d{8})", os.path.basename(p)).group(1)
        if not (lo <= day <= hi):
            continue
        d = json.load(open(p, encoding="utf-8"))
        for rs in (d.get("venues") or {}).values():
            for r in rs:
                hs = r.get("horses") or []
                live = order([(h.get("mark"), h.get("horse_number")) for h in hs])
                pops = sorted([h for h in hs if (h.get("popularity") or 0) > 0], key=lambda h: h["popularity"])
                if not live or len(pops) < 5:
                    continue
                mkt = [int(h["horse_number"]) for h in pops[:3]] + sorted(int(h["horse_number"]) for h in pops[3:5])
                rid = str(r["race_id"])
                pay = {(x[0], x[1]): x[2] for x in con.execute(
                    "SELECT bet_type, combination, payout_amount FROM payouts WHERE race_id=?", (rid,))}
                if not any(bt == "単勝" for bt, _ in pay):
                    continue
                gone = frozenset(hn for hn, st in unplaced_status_map(con, rid).items() if st in ssr.REFUND)
                by[day].append(ssr.race_returns(pay, live, gone)["basket"] - ssr.race_returns(pay, mkt, gone)["basket"])
    return [np.array(v) for v in by.values()]


def simulate(days, sd, delta, runs, zs, nmin, mindays, se_mode, directions, start, seed):
    """start = 開始時の印 (0 = base, 1 = roi)。返り値: switches = 2年間の平均切り替え回数、
    any_switch = 1回でも切り替えた割合、within_52w = 52週以内に最初の切り替えがあった割合、
    median_weeks = 最初の切り替えまでの週数の中央値 (切り替えなし = 999)、lost = 失う回収率 (pt/レース)。"""
    allx = np.concatenate(days)
    mu, sc = allx.mean(), sd / allx.std(ddof=1)
    dn = np.array([len(d) for d in days])
    dsum = np.array([(d - mu).sum() for d in days]) * sc
    dsq = np.array([((d - mu) ** 2).sum() for d in days]) * sc * sc
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(days), size=(runs, WEEKS * DAYS_PER_WEEK))
    n_d = dn[idx]
    s_d = dsum[idx] + delta * n_d
    q_d = dsq[idx] + 2 * delta * dsum[idx] + delta ** 2 * n_d
    N, S1, S2 = np.cumsum(n_d, 1), np.cumsum(s_d, 1), np.cumsum(q_d, 1)
    mean = S1 / N
    se_race = np.sqrt((S2 - N * mean ** 2) / (N - 1) / N)
    A, B, C = np.cumsum(s_d ** 2, 1), np.cumsum(s_d * n_d, 1), np.cumsum(n_d ** 2, 1)
    G = np.arange(1, WEEKS * DAYS_PER_WEEK + 1)[None, :]
    se_day = np.sqrt(np.maximum(A - 2 * mean * B + mean ** 2 * C, 0) * G / np.maximum(G - 1, 1)) / N
    w = slice(DAYS_PER_WEEK - 1, None, DAYS_PER_WEEK)
    se = se_race[:, w] if se_mode == "race" else np.maximum(se_day[:, w], se_race[:, w])
    z = mean[:, w] / se
    z = np.where((N[:, w] >= nmin) & (G[:, w] >= mindays), z, 0.0)
    state = np.full(runs, start, int)        # 0 = base, 1 = roi
    live = np.zeros((runs, WEEKS), int)
    switches = np.zeros(runs, int)
    first = np.full(runs, -1)
    for t in range(WEEKS):
        live[:, t] = state
        to_roi = (state == 0) & (z[:, t] >= zs) if directions == "both" else np.zeros(runs, bool)
        to_base = (state == 1) & (z[:, t] <= -zs)
        moved = to_roi | to_base
        switches += moved
        first = np.where((first < 0) & moved, t + 1, first)
        state = np.where(to_roi, 1, np.where(to_base, 0, state))
    worse = 0 if delta > 0 else (1 if delta < 0 else None)
    lost = abs(delta) * float((live == worse).mean()) if worse is not None else 0.0
    return dict(switches=float(switches.mean()), any_switch=float((switches > 0).mean()),
                within_52w=float(((first > 0) & (first <= 52)).mean()),
                median_weeks=float(np.median(np.where(first > 0, first, 999))), lost=lost)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3000)
    ap.add_argument("--sd", type=float, nargs="*", default=[130, 150, 180])
    ap.add_argument("--flip", action="store_true", help="借りた差の符号を反対にする (歪みの向きを入れ替える)")
    ap.add_argument("--variants", action="store_true", help="採らなかった案も出す")
    a = ap.parse_args()
    days = proxy_days()
    if a.flip:
        days = [-d for d in days]
    rules = dict(RULES, **(VARIANTS if a.variants else {}))
    x = np.concatenate(days)
    print(f"ノイズの元: {len(x)}R・{len(days)}日 (SD {x.std(ddof=1):.0f}{'、符号を反対' if a.flip else ''})。"
          f"δ = roi − base (pt/レース)\n")
    for sd in a.sd:
        print(f"=== 1レースの差の SD {sd:.0f} ===")
        for start, sname in ((0, "base"), (1, "roi")):
            print(f" -- 開始時の印 = {sname} --")
            for name, (zs, nmin, mind, se_mode, dirs) in rules.items():
                print(f"  {name}")
                for delta in (-10, -5, -3, 0, 3, 5, 10):
                    r = simulate(days, sd, delta, a.runs, zs, nmin, mind, se_mode, dirs, start,
                                 seed=int(1000 * sd) + 10 * delta + 7 + 100000 * start)
                    good = (delta > 0 and start == 0) or (delta < 0 and start == 1)
                    bad = (delta < 0 and start == 0) or (delta > 0 and start == 1)
                    if good:
                        extra = f"良い方へ 52週以内 {r['within_52w']*100:3.0f}% (中央値 {r['median_weeks']:.0f}週)"
                    elif bad:
                        extra = f"誤って切替 {r['any_switch']*100:4.1f}%"
                    else:
                        extra = f"1回でも切替 {r['any_switch']*100:3.0f}% (平均 {r['switches']:.2f}回)"
                    print(f"    δ={delta:+3d}: {extra:34s} | 2年で失う回収率 {r['lost']:.2f}pt/レース")


if __name__ == "__main__":
    main()
