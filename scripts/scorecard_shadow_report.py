#!/usr/bin/env python3
"""回収型の点数表 (#175) と 3着内の点数表を、同じレースの回収率で並べ続ける。

2026-11-18 に印 (◎○▲△△) を回収型 (models/scorecard_roi.pkl) に切り替え、11-30 に旧 (base) に
戻した (#186)。予想のたびに使わなかった方の点数表でも印を選び「影の印」(mark_shadow) として
残している (predict.py)。
このスクリプトは、確定したレースについて

  - 回収型の印 (roi) と 3着内の印 (base) のそれぞれから組む7つの買い方
    (単勝◎ / 複勝◎ / ワイド◎-4頭 / 馬連◎-4頭 / 三連複◎軸6点 / 三連複5頭BOX / 三連単◎1着12点)
  - 各買い方を1レース100円に揃えた等額の「7種平均」(切り替えを決めた検証と同じ物差し)

の回収率を出し、レース単位のブートストラップで差の誤差の幅を付ける。どちらが印に使われて
いたかに関係なく「roi − base」で並べるので、base に戻した後も比較は続く。

切り替えの基準 (#187、2026-11-30 に #175 の「戻す基準」を作り直したもの):
  - 確定レースが 300 未満、または開催日が 10 日未満: 判定しない
  - z = 7種平均の差 (roi − base) ÷ 標準誤差。標準誤差は「開催日ごとにまとめた値」と「レースごとの値」
    の大きい方 (同じ日のレースは馬場などを共有して差が揃いやすく、レースごとの値だと約15%小さく出る)
  - いま印に使っていない方が z で 1.645 以上 (片側95%) 上回る: 🔀 切り替え
    → 終了コード 10 (weekly_retrain が Issue にする)。切り替えるのは人が config の flag を変える
  - いま印に使っている方が 1.645 以上上回る: 確認できた (対応不要) / それ以外: 継続
  向きを問わず同じ基準。比較は roi − base の累計なので、どちらを印に使っていても途切れない。
  #175 の基準 (印が roi の時だけ、300R 以上で 99.5% 上限<0 なら base に戻す) をやめた理由:
  (1) 一方向だけだった — base に戻した後は、回収型の方が良くても何も知らせない。
  (2) 「差が無いのに切り替える」誤りは回収率を1円も減らさない (どちらも同じ回収率だから) のに、それを
      極端に抑えるために「本当に差がある時に切り替えない」誤り (毎レース差の分だけ損) を大きくしていた。
  開催日をまとめて再抽出するシミュレーション (1レースの差の SD 150、週2開催日 = 約62R、2年、
  python3 scripts/sim_switch_rule.py --sd 150 [--flip]。範囲は借りた差の歪みの向き2通り):
    印が base の時 (今)   良い方が+5pt: 1年以内に切替 / 2年で失う | +10pt: 切替まで | 差なしで切替 | 印の方が5pt良いのに切替
      #175 の基準             0%        /  5.00pt/レース        |  切り替えない    |    0%        |   0%
      この基準             70〜72%     /  1.77〜1.85pt/レース    |  中央値9〜10週   |  26〜31%     |  3.6〜6.3%
    印が roi の時         良い方が+5pt: 1年以内に切替 / 2年で失う | +10pt: 切替まで | 差なしで切替 | 印の方が5pt良いのに切替
      #175 の基準          32〜43%     /  2.99〜3.46pt/レース    |  中央値19〜23週  |   3〜9%      |  0.1〜0.7%
      この基準             69〜74%     /  1.70〜1.93pt/レース    |  中央値9〜10週   |  24〜32%     |  3.9〜6.6%
  基準は同じでも、誤りの率は差の歪みの向きで変わる (歪んでいる側から離れる切り替えの方が起きやすい)。
  実戦の roi − base 132R の歪度は −0.33 で向きは決められないので、範囲で読む。SD 130/180 でも同じ傾向。
  差を頭打ちにして判定しない (人気薄を選ぶ回収型が不利になる)。

  点数表のファイル (models/scorecard.pkl / scorecard_roi.pkl) を作り直したら、別物の比較なので混ぜない。
  予想のたびに各馬に sc_ver (2つのファイルの sha1 先頭12桁、ml.scorecard.files_version()) を残し、
  今のファイルと同じ版で選んだレースだけを数える。sc_ver が無い この変更より前 (〜11/30) の予想は LEGACY_VERSION
  (旧 10/27・回収型 11/18 から変わっていないことを git の blob で確認済み) とみなす。

材料: docs/data/predictions_YYYYMMDD.json (全レース、mark / mark_shadow / sc_model) と
keiba.db の payouts (確定払戻)。投稿したレースだけの数字は posted_marks_YYYYMMDD.json の
"shadow" (投稿時点で凍結) から別に出す。

使い方: python3 scripts/scorecard_shadow_report.py [--output docs/data/scorecard_shadow.json]
  終了コード 0 = 継続 / 判定保留 / 材料なし / 印に使っている方が上、10 = 切り替えの基準に当たった、
            11 = 影の印が欠けている (比較の材料が貯まっていない)、3 = 例外で落ちた
  (Python 自体が返す 1/2 と重ならない番号にしてある — 落ちた時に「切り替え」と取り違えない)
"""
import argparse
import glob
import json
import os
import random
import re
import sys
from itertools import combinations

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from weekly_scorecard import db, payouts_of, _key   # noqa: E402  同じ払戻の照合 (#95 の数値ソート)
REFUND = ("scratched", "excluded")    # 走っていない = その馬を含む買い目は返還 (export の unplaced_status)

SYMS = ["◎", "○", "▲", "△", "△"]
BASKET = ["tan1", "fuku1", "wide4", "umaren4", "trio_axis6", "trio_box10", "trifecta12"]
LABEL = {"tan1": "単勝◎", "fuku1": "複勝◎", "wide4": "ワイド◎-4頭", "umaren4": "馬連◎-4頭",
         "trio_axis6": "三連複◎軸6点", "trio_box10": "三連複5頭BOX", "trifecta12": "三連単◎1着12点"}
MIN_JUDGE = 300       # 確定レース
MIN_DAYS = 10         # 開催日 (日ごとの標準誤差は日数が少ないと当てにならない)
Z_SWITCH = 1.645      # 片側95%
# sc_ver を記録し始める前 (〜2026-11-30) の予想に使われていた点数表ファイルの版。
# 旧 = 2026-10-27 (#168)、回収型 = 2026-11-18 (#175) から変わっていない (git の blob 9fcc086 / 736f97c で照合)
LEGACY_VERSION = "45bd19058f68/4434ccb656f1"


def current_version():
    """今の点数表ファイルの版 ("base12/roi12")。比較はこれと同じ版で選んだレースだけ。"""
    from ml.scorecard import files_version
    return files_version()


def _ver(v):
    return v or LEGACY_VERSION


def _combos(name, m):
    a = m[0]
    if name == "tan1":
        return "単勝", [[a]]
    if name == "fuku1":
        return "複勝", [[a]]
    if name == "wide4":
        return "ワイド", [[a, x] for x in m[1:5]]
    if name == "umaren4":
        return "馬連", [[a, x] for x in m[1:5]]
    if name == "trio_axis6":
        return "三連複", [[a] + list(c) for c in combinations(m[1:5], 2)]
    if name == "trio_box10":
        return "三連複", [list(c) for c in combinations(m[:5], 3)]
    if name == "trifecta12":
        return "三連単", [[a, x, y] for x in m[1:5] for y in m[1:5] if x != y]
    raise KeyError(name)


def race_returns(pay, m, gone=frozenset()):
    """各買い方の払戻 (1レース100円に揃えた額)。m = [◎,○,▲,△,△] の馬番。
    gone = 予想の後に取消・除外になった馬 (その馬を含む組み合わせは返還 = 100円戻る)。"""
    out = {}
    for s in BASKET:
        bt, cs = _combos(s, m)
        out[s] = sum(100 if gone.intersection(c) else pay.get((bt, _key(bt, c)), 0) for c in cs) / len(cs)
    out["basket"] = sum(out[s] for s in BASKET) / len(BASKET)
    return out


def _order(entries):
    """[(mark, horse_number)] → 印の順の馬番 (△2頭は馬番順)。5頭そろわなければ None。"""
    hs = []
    for sym in ("◎", "○", "▲"):
        x = [h for mk, h in entries if mk == sym]
        if len(x) != 1:
            return None
        hs.append(int(x[0]))
    tri = sorted(int(h) for mk, h in entries if mk == "△")
    if len(tri) != 2:
        return None
    return hs + tri


COVERAGE = {}     # {"all": (印がそろったレース, 影の印もそろったレース)} — 今の版のレースだけ
OTHER_VERSION = {}  # {"all"/"posted": 別の版の点数表で選んだので数えなかったレース数}
FIRST_DAY = {}    # {"all": 今の版で印がそろった最初の開催日} — 影の印や確定の有無に関係なく (Issue の抑止の基準)


def collect_all_races(version=None):
    """predictions JSON から {race_id: (date, sc_model, live_marks, shadow_marks)}。
    version (省略時は今の点数表ファイルの版) と同じ版で選んだレースだけ。影の印が欠けているかの
    点検 (COVERAGE) も同じレースで数える (作り直した直後に影の印が出ない事故を、過去の分で薄めない)。"""
    version = version or current_version()
    pat = re.compile(r"^predictions_(\d{8})\.json$")
    out = {}
    n_live = set()
    other = set()
    first = None
    for p in sorted(glob.glob(os.path.join(ROOT, "docs", "data", "predictions_*.json"))):
        mm = pat.match(os.path.basename(p))
        if not mm:
            continue
        try:
            d = json.load(open(p, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for _v, rs in (d.get("venues") or {}).items():
            for r in rs:
                hs = r.get("horses") or []
                model = next((h.get("sc_model") for h in hs if h.get("sc_model")), "")
                if model not in ("roi", "base"):
                    continue
                if _ver(next((h.get("sc_ver") for h in hs if h.get("sc_ver")), "")) != version:
                    other.add(r["race_id"])
                    continue
                live = _order([(h.get("mark"), h.get("horse_number")) for h in hs])
                shadow = _order([(h.get("mark_shadow"), h.get("horse_number")) for h in hs])
                if live:
                    n_live.add(r["race_id"])
                    first = mm.group(1) if first is None else min(first, mm.group(1))
                if live and shadow:
                    out[r["race_id"]] = (mm.group(1), model, live, shadow)
    COVERAGE["all"] = (len(n_live), len(out))
    OTHER_VERSION["all"] = len(other - set(out))
    FIRST_DAY["all"] = first
    return out


def collect_posted_races(version=None):
    """posted_marks の投稿時点の印 (races) と影の印 (shadow) から同じ形を作る (今の版だけ)。"""
    version = version or current_version()
    pat = re.compile(r"^posted_marks_(\d{8})\.json$")
    out = {}
    other = 0
    for p in sorted(glob.glob(os.path.join(ROOT, "docs", "data", "posted_marks_*.json"))):
        mm = pat.match(os.path.basename(p))
        if not mm:
            continue
        try:
            d = json.load(open(p, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for rid, sh in (d.get("shadow") or {}).items():
            model = sh.get("sc_model")
            if model not in ("roi", "base"):
                continue
            if _ver(sh.get("sc_ver")) != version:
                other += 1
                continue
            live = _order([(x.get("mark"), x.get("horse_number")) for x in (d.get("races") or {}).get(rid, [])])
            shadow = _order([(x.get("mark"), x.get("horse_number")) for x in sh.get("marks") or []])
            if live and shadow:
                out[rid] = (mm.group(1), model, live, shadow)
    OTHER_VERSION["posted"] = other
    return out


def score(races):
    """確定したレースだけ採点。roi 側と base 側の返りを並べた行のリスト。"""
    import sqlite3
    from export_predictions import unplaced_status_map
    rows = []
    with db() as c:
        c.row_factory = sqlite3.Row
        for rid, (day, model, live, shadow) in sorted(races.items()):
            pay = {(r[0], r[1]): r[2] for r in c.execute(
                "SELECT bet_type, combination, payout_amount FROM payouts WHERE race_id=?", (str(rid),))}
            if not any(bt == "単勝" for bt, _ in pay):
                continue          # 未確定・払戻なし
            gone = frozenset(hn for hn, st in unplaced_status_map(c, rid).items() if st in REFUND)
            roi_m, base_m = (live, shadow) if model == "roi" else (shadow, live)
            rows.append({"race_id": rid, "day": day, "live": model,
                         "roi": race_returns(pay, roi_m, gone), "base": race_returns(pay, base_m, gone),
                         "same_axis": roi_m[0] == base_m[0], "refund": bool(gone & set(roi_m + base_m))})
    return rows


def boot_delta(rows, key, n_boot=4000, seed=175):
    """(平均の差, 95%下限, 95%上限)。レース単位のブートストラップ (表示用。判定は z_stat)。"""
    d = [r["roi"][key] - r["base"][key] for r in rows]
    n = len(d)
    mean = sum(d) / n
    rnd = random.Random(seed)
    bs = sorted(sum(d[rnd.randrange(n)] for _ in range(n)) / n for _ in range(n_boot))
    return mean, bs[int(0.025 * n_boot)], bs[int(0.975 * n_boot) - 1]


def z_stat(rows, key="basket"):
    """切り替えの判定に使う z (roi − base の向き)。標準誤差は開催日ごとにまとめた値と
    レースごとの値の大きい方。返り値: (平均の差, 標準誤差, z, レースごとのSE, 日ごとのSE, 日数)。"""
    d = [r["roi"][key] - r["base"][key] for r in rows]
    n = len(d)
    mean = sum(d) / n
    se_race = (sum((x - mean) ** 2 for x in d) / (n - 1) / n) ** 0.5 if n > 1 else float("inf")
    by_day = {}
    for r, x in zip(rows, d):
        s, k = by_day.get(r["day"], (0.0, 0))
        by_day[r["day"]] = (s + x, k + 1)
    g = len(by_day)
    if g > 1:
        se_day = (sum((s - k * mean) ** 2 for s, k in by_day.values()) * g / (g - 1)) ** 0.5 / n
    else:
        se_day = float("inf")
    se = max(se_race, se_day)
    return mean, se, (mean / se if se > 0 else 0.0), se_race, se_day, g


def summarize(rows):
    if not rows:
        return None
    n = len(rows)
    res = {"races": n, "days": len({r["day"] for r in rows}),
           "from": min(r["day"] for r in rows), "to": max(r["day"] for r in rows),
           "same_axis_share": round(sum(r["same_axis"] for r in rows) / n, 4), "by": {}}
    for k in ["basket"] + BASKET:
        roi = sum(r["roi"][k] for r in rows) / n
        base = sum(r["base"][k] for r in rows) / n
        dm, lo, hi = boot_delta(rows, k) if n >= 20 else (roi - base, None, None)
        res["by"][k] = {"roi": round(roi, 1), "base": round(base, 1), "delta": round(dm, 2),
                        "ci": [round(lo, 2), round(hi, 2)] if lo is not None else None}
    if n >= 2:
        import math
        _m, se, z, se_race, se_day, _g = z_stat(rows)
        fin = math.isfinite(se) and se > 0      # 開催日が1日だけ等で標準誤差が出せない時は判定しない (z=None)
        res["by"]["basket"].update({"se": round(se, 3) if fin else None, "z": round(z, 3) if fin else None,
                                    "se_race": round(se_race, 3) if math.isfinite(se_race) else None,
                                    "se_day": round(se_day, 3) if math.isfinite(se_day) else None})
    res["refunded_races"] = sum(1 for r in rows if r.get("refund"))
    # 1日支配 (#26): 差の合計のうち最大の日が占める割合
    by_day = {}
    for r in rows:
        by_day[r["day"]] = by_day.get(r["day"], 0) + r["roi"]["basket"] - r["base"]["basket"]
    tot = sum(by_day.values())
    if by_day and tot:
        top = max(by_day, key=lambda k: abs(by_day[k]))
        res["top_day"] = {"day": top, "share_of_delta": round(by_day[top] / tot, 3)}
    return res


NAME = {"roi": "回収型 (roi)", "base": "旧点数表 (base)"}


def verdict(s, live=None, coverage=None):
    """切り替えの判定 (#187)。live = いま印に使われている点数表 (None なら config から)。
    向きを問わず同じ基準: 印に使っていない方が z で Z_SWITCH 以上上回れば切り替え。"""
    if live is None:
        try:
            from ml.scorecard import live_model_name
            live = live_model_name()
        except Exception:
            live = "base"
    if coverage and coverage[0] and coverage[1] < 0.9 * coverage[0]:
        return "degraded", (f"⚠️ 影の印が欠けている: 印がそろった {coverage[0]}R のうち影の印もそろったのは "
                            f"{coverage[1]}R — predict の影の点数表 (models/scorecard.pkl / scorecard_roi.pkl) を確認")
    if not s:
        return "no_data", "確定した比較レースがまだ無い"
    b = s["by"]["basket"]
    n, g = s["races"], s["days"]
    if n < MIN_JUDGE or g < MIN_DAYS or b.get("z") is None:
        return "pending", (f"確定 {n}R・{g}日 (判定は {MIN_JUDGE}R・{MIN_DAYS}日から)。"
                           f"差 (回収型−旧) {b['delta']:+.1f}pt は参考")
    z, delta = b["z"], b["delta"]
    better = "roi" if z > 0 else "base"
    other = "base" if live == "roi" else "roi"
    ci = f"95%の幅 [{b['ci'][0]:+.1f},{b['ci'][1]:+.1f}]" if b.get("ci") else ""
    head = f"7種平均の差 (回収型−旧) {delta:+.1f}pt、z={z:+.2f} ({ci}、{n}R・{g}日)"
    if abs(z) >= Z_SWITCH and better == other:
        return "switch", (f"🔀 切り替えの基準に該当: 印に使っていない{NAME[other]}の方が上 — {head}。"
                          f"config/prediction_flags.yml の MARKS_SCORECARD_MODEL を \"{other}\" にするか検討")
    if abs(z) >= Z_SWITCH:
        return "live_better", f"✅ 印に使っている{NAME[live]}の方が上 — {head}。対応不要"
    return "continue", f"継続: {head} は判定できる差ではない (基準は |z|≥{Z_SWITCH})"


def _md(title, s):
    if not s:
        return f"### {title}\n確定した比較レースなし\n"
    lines = [f"### {title} ({s['from']}〜{s['to']}、{s['days']}日・{s['races']}R、◎が同じ {s['same_axis_share']*100:.0f}%)",
             "| 買い方 | 回収型 | 旧点数表 | 差 (95%の幅) |", "|---|---|---|---|"]
    for k in ["basket"] + BASKET:
        v = s["by"][k]
        ci = f" [{v['ci'][0]:+.1f}, {v['ci'][1]:+.1f}]" if v["ci"] else ""
        lines.append(f"| {'7種平均' if k == 'basket' else LABEL[k]} | {v['roi']:.1f}% | {v['base']:.1f}% | "
                     f"{v['delta']:+.1f}{ci} |")
    if s.get("top_day"):
        lines.append(f"\n差が最も大きく動いた日: {s['top_day']['day']} (差の合計の {s['top_day']['share_of_delta']*100:.0f}%)")
    if s.get("refunded_races"):
        lines.append(f"取消・除外で返還があったレース: {s['refunded_races']}R (返還は100円戻りとして計算)")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=None, help="JSON の書き出し先 (例 docs/data/scorecard_shadow.json)")
    a = ap.parse_args()
    ver = current_version()
    all_rows = score(collect_all_races(ver))
    posted_rows = score(collect_posted_races(ver))
    s_all, s_posted = summarize(all_rows), summarize(posted_rows)
    cov = COVERAGE.get("all")
    try:
        from ml.scorecard import live_model_name
        live = live_model_name()
    except Exception:
        live = "base"
    v, msg = verdict(s_all, live=live, coverage=cov)
    print("## 回収型の点数表 vs 旧点数表 (#175/#187、同じレースの回収率)\n")
    print(msg + "\n")
    if OTHER_VERSION.get("all"):
        print(f"点数表のファイルの版 {ver} で選んだレースだけを比べている "
              f"(別の版で選んだ {OTHER_VERSION['all']}R は数えない)\n")
    if cov:
        print(f"影の印がそろったレース: {cov[1]} / 印がそろったレース {cov[0]} (今の版のレース)\n")
    print(_md("全レース (予想した全レース)", s_all))
    print(_md("投稿したレース (投稿時点で凍結した印)", s_posted))
    if a.output:
        os.makedirs(os.path.dirname(os.path.abspath(a.output)), exist_ok=True)
        with open(a.output, "w", encoding="utf-8") as f:
            json.dump({"verdict": v, "message": msg, "live": live,
                       # weekly_retrain の Issue の題名に向きを入れる (切り替え先)
                       "switch_to": ("base" if live == "roi" else "roi") if v == "switch" else None,
                       "rule": {"min_judge": MIN_JUDGE, "min_days": MIN_DAYS, "z_switch": Z_SWITCH,
                                "switch": "印に使っていない方が7種平均で z≥1.645 (片側95%、標準誤差は日ごととレースごとの大きい方) 上回る",
                                "ref": "CLAUDE.md #187"},
                       # 比較に入れた点数表ファイルの版と、その版で印がそろった最初の開催日 (影の印・確定の有無を
                       # 問わない)。閉じた Issue の抑止はこの日より後に閉じたものだけ (作り直した後は抑止しない)
                       "models": {"version": ver, "legacy_version": LEGACY_VERSION,
                                  "compare_from": FIRST_DAY.get("all"),
                                  "other_version_races": dict(OTHER_VERSION)},
                       "coverage": {"live": cov[0], "paired": cov[1]} if cov else None,
                       "all": s_all, "posted": s_posted}, f, ensure_ascii=False, indent=1, allow_nan=False)
    return {"switch": 10, "degraded": 11}.get(v, 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        print("⚠️ 比較スクリプトが例外で落ちた (切り替えの判定ではない)")
        traceback.print_exc(file=sys.stdout)
        sys.exit(3)
