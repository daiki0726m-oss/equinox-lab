"""血統の得意条件シグナル (#184)。

種牡馬ごとの「買い / 消し」条件 (市販の血統書籍から抽出し、こちらの DB で成績を照合したもの)
を当日の出走馬に当てはめ、馬ごとに条件の確度を返す。

    blood_buy  : 'reproduced' | 'approx' | 'text_only' | ''   (買い条件のうち最も確度の高いもの)
    blood_fade : 同上                                          (消し条件)

確度の意味:
    reproduced = 書籍に印字された成績を、こちらの DB で再現できた条件
    approx     = ほぼ同じ形で当てはめた条件
    text_only  = 解説文から読み取った条件 (成績表の裏付けなし)

■ 使い道は「表示だけ」。印・買い目・信頼度には一切使わない (#111 の役割分担)。
  事前登録した試験期間 (2026-04〜11) で、買い条件は同じ種牡馬の残りより複勝回収率が高かった。
  ただし差は単勝60倍以上に集中し、60倍未満では区別できない。この『60倍以上』は試験期間を見て
  見つけた形なので、まだ確定した事実ではなく、実戦の記録で確かめる仮説として扱う
  (書籍の集計期間より前の 2020-01〜05 でも同じ向きだったが、走数が少なく区間はゼロを跨ぐ)。
  本番の注と入れ替えて得になるとも言えない (差の95%区間がゼロを跨ぐ) ので、注は変えずに別枠で見せる。

■ 障害レースには付けない。書籍の条件は平地のもので、障害は ML の対象外 (#123)。
  試験期間の60倍以上・再現/近似の買いでも障害の18走は複勝0本だった。
  (前走などの履歴側は検証と同じく障害を除いた芝・ダートの JRA 平地から取る)

■ flags_for_race は「判定できなかった」(鍵なし・復号失敗・例外・障害) を None で返し、
  「判定して該当なし」(空の dict) と区別する。predict.py は判定できたレースだけに
  blood_buy / blood_fade の欄を書き、実戦の成績表は欄のあるレースだけを数える
  (鍵の無い経路で作り直したレースの馬が『該当なし』の比較群に紛れないように)。

■ 条件データは著作物由来のため、平文ではリポジトリに置かない。
  data/blood_rules.enc (AES-256-CBC + PBKDF2, base64) を環境変数 BOOK_RULES_KEY で復号する。
  鍵が無い・復号に失敗した環境では空の結果を返し、予想そのものは止めない。

■ 特徴量の定義は、検証に使った出走表 (1行 = 1頭の1走) と同じにする (#137 の教訓:
  学習/検証と本番で同じ名前に別物を入れない)。scripts/verify_blood_signal.py が、DB 全体から
  作る検証側と同じ組み方の出走表と、この per-race の判定を突き合わせる (鍵がある時だけ動く)。
"""
import json
import os
import re
import subprocess
import unicodedata
from pathlib import Path

import numpy as np
import pandas as pd

ENC_PATH = Path(__file__).resolve().parent / "data" / "blood_rules.enc"
LEVEL_RANK = {"reproduced": 3, "approx": 2, "text_only": 1}
HISTORY_FROM = "2019-06-01"        # 検証の出走表と同じ始点 (前走の取り方を揃える)

_PAYLOAD = None                    # 復号結果のキャッシュ (False = 復号できない)


# ── 復号 ───────────────────────────────────────────────────────────

def _warn(msg):
    """GitHub Actions では annotation (::warning::) にする。鍵の不在で🧬が消えても run は
    success のままなので (#155: 冗長な層の死は見えない)、少なくとも run の画面に出す。"""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title=血統の得意条件 (#184)::{msg}")
    else:
        print(f"  ℹ️ 血統の得意条件: {msg}")


def _load_payload():
    """暗号化された条件データを復号して返す。使えない時は None (理由は1回だけ表示)。"""
    global _PAYLOAD
    if _PAYLOAD is not None:
        return _PAYLOAD or None
    key = os.environ.get("BOOK_RULES_KEY", "")
    if not key:
        _warn("BOOK_RULES_KEY が無いので🧬を付けない (予想は通常どおり)")
        _PAYLOAD = False
        return None
    if not ENC_PATH.exists():
        _warn(f"{ENC_PATH.name} が無いので🧬を付けない")
        _PAYLOAD = False
        return None
    try:
        r = subprocess.run(
            ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
             "-base64", "-A", "-pass", "env:BOOK_RULES_KEY", "-in", str(ENC_PATH)],
            capture_output=True, timeout=60, env=os.environ)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "replace").strip()[:200] or "openssl failed")
        data = json.loads(r.stdout.decode("utf-8"))
        if not isinstance(data.get("rules"), dict):
            raise ValueError("rules がない")
        _PAYLOAD = data
        return data
    except Exception as e:
        _warn(f"復号できないので🧬を付けない ({type(e).__name__})")
        _PAYLOAD = False
        return None


# ── 判定エンジン (検証で使ったものと同じ) ─────────────────────────────

def norm_name(s):
    """馬名の照合用正規化: 全角半角・空白・NBSP・末尾の国名・カナ名の後ろの英字を落とす。"""
    if not isinstance(s, str):
        return ""
    s = unicodedata.normalize("NFKC", s).replace("\xa0", " ").strip()
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s)
    m = re.match(r"^([ァ-ヴー・]+)[A-Za-z].*$", s)
    if m:
        s = m.group(1)
    return re.sub(r"\s+", " ", s).lower()


KNOWN = {"surface", "dist_min", "dist_max", "dist_change", "dist_change_min_m", "track", "venues", "direction",
         "classes", "ages", "sex", "months", "prev_surface", "surface_change", "prev_finish_min", "prev_finish_max",
         "prev_popularity_min", "prev_popularity_max", "rest_days_min", "rest_days_max", "popularity_min",
         "popularity_max", "field_size_min", "field_size_max", "frame", "horse_number_min", "horse_number_max",
         "damsire_kokubetsu", "damsire_shokeitou", "damsire_name", "career_runs_max", "other_unparsed",
         "prev_weight_min", "prev_weight_max", "recent_front", "mixed_age", "age_limited", "long_stretch",
         "short_stretch", "kongan", "damsire_kokubetsu_not", "father_kokubetsu", "father_kokubetsu_not",
         "father_name", "or_groups", "unreproducible"}


def _cls_ok(cls, wanted):
    ok = np.zeros(len(cls), bool)
    for w in wanted:
        w = str(w)
        if w == "重賞":
            ok |= cls.isin(["G1", "G2", "G3"]).values
        elif w in ("OP", "L", "オープン"):
            ok |= cls.isin(["OP"]).values
        elif w in ("1勝", "2勝", "3勝", "新馬", "未勝利", "G1", "G2", "G3"):
            ok |= (cls == w).values
        elif w in ("条件戦", "下級条件"):
            ok |= cls.isin(["新馬", "未勝利", "1勝", "2勝", "3勝"]).values
        else:
            return None
    return ok


def match(df, cond, ks_map=None):
    """条件に当たる行の真偽配列と、表せなかった条件のリスト。"""
    m = np.ones(len(df), bool)
    bad = []
    for k, v in (cond or {}).items():
        if v in (None, "", [], {}):
            continue
        if k not in KNOWN:
            bad.append(f"unknown:{k}")
            continue
        if k == "surface":
            m &= (df["surface"] == v).values
        elif k == "dist_min":
            m &= (df["distance"] >= float(v)).values
        elif k == "dist_max":
            m &= (df["distance"] <= float(v)).values
        elif k == "dist_change":
            dm = float(cond.get("dist_change_min_m") or 0)
            if v == "延長":
                m &= (df["dist_change_m"] > max(dm - 1, 0)).values
            elif v == "短縮":
                m &= (df["dist_change_m"] < -max(dm - 1, 0)).values
            elif v == "同距離":
                m &= (df["dist_change_m"] == 0).values
            else:
                bad.append(f"dist_change={v}")
        elif k == "dist_change_min_m":
            continue
        elif k == "track":
            sets = {"良": ["良"], "稍重以上": ["稍重", "重", "不良"], "重以上": ["重", "不良"], "稍重": ["稍重"],
                    "重": ["重"], "不良": ["不良"], "道悪": ["稍重", "重", "不良"]}
            if v not in sets:
                bad.append(f"track={v}")
                continue
            m &= df["track"].isin(sets[v]).values
        elif k == "venues":
            m &= df["venue"].isin(list(v)).values
        elif k == "direction":
            m &= (df["direction"] == v).values
        elif k == "classes":
            ok = _cls_ok(df["cls"], v)
            if ok is None:
                bad.append(f"classes={v}")
                continue
            m &= ok
        elif k == "ages":
            m &= df["age"].isin([int(a) for a in v]).values
        elif k == "sex":
            want = {"牡": ["牡"], "牝": ["牝"], "牡セ": ["牡", "セ"], "セ": ["セ"]}.get(v)
            if not want:
                bad.append(f"sex={v}")
                continue
            m &= df["sex"].isin(want).values
        elif k == "months":
            m &= df["month"].isin([int(x) for x in v]).values
        elif k == "prev_surface":
            m &= (df["prev_surface"] == v).values
        elif k == "surface_change":
            a, b = {"芝→ダート": ("芝", "ダート"), "ダート→芝": ("ダート", "芝")}.get(v, (None, None))
            if not a:
                bad.append(f"surface_change={v}")
                continue
            m &= ((df["prev_surface"] == a) & (df["surface"] == b)).values
        elif k in ("prev_finish_min", "prev_finish_max", "prev_popularity_min", "prev_popularity_max",
                   "rest_days_min", "rest_days_max", "popularity_min", "popularity_max", "field_size_min",
                   "field_size_max", "horse_number_min", "horse_number_max", "career_runs_max"):
            col = k.rsplit("_", 1)[0]
            x = pd.to_numeric(df[col], errors="coerce")
            m &= ((x >= float(v)) if k.endswith("_min") else (x <= float(v))).fillna(False).values
        elif k == "frame":
            pp = pd.to_numeric(df["post_position"], errors="coerce")
            m &= ((pp <= 4) if v == "内" else (pp >= 5)).fillna(False).values
        elif k == "damsire_name":
            m &= (df["damsire_n"] == norm_name(v)).values
        elif k == "damsire_shokeitou":
            bad.append("damsire_shokeitou")
            continue
        elif k in ("prev_weight_min", "prev_weight_max"):
            x = pd.to_numeric(df["prev_weight"], errors="coerce")
            m &= ((x >= float(v)) if k.endswith("_min") else (x <= float(v))).fillna(False).values
        elif k in ("recent_front", "mixed_age", "age_limited", "long_stretch", "short_stretch", "kongan"):
            want = v if isinstance(v, bool) else str(v).lower() in ("true", "1", "yes")
            m &= (df[k].fillna(False).astype(bool) == want).values
        elif k in ("damsire_kokubetsu", "damsire_kokubetsu_not", "father_kokubetsu", "father_kokubetsu_not"):
            if ks_map is None:
                bad.append("no_ks_map")
                continue
            col = "damsire_n" if k.startswith("damsire") else "sire_n"
            vals = v if isinstance(v, list) else [v]
            t = df[col].map(ks_map)
            hit = t.isin(vals).values
            if k.endswith("_not"):
                hit = (~t.isin(vals) & t.notna()).values   # 型が分からない馬は「〜以外」にも入れない
            m &= hit
        elif k == "father_name":
            m &= (df["sire_n"] == norm_name(v)).values
        elif k == "or_groups":
            anyhit = np.zeros(len(df), bool)
            for sub in v:
                mm, bb = match(df, sub, ks_map)
                bad += [f"or:{b}" for b in bb]
                anyhit |= mm
            m &= anyhit
        elif k == "unreproducible":
            bad.append("unreproducible")
        elif k == "other_unparsed":
            bad.append("unparsed")
    return m, bad


def usable(bad):
    """検証と同じ基準: 『読み取れなかった補足』以外の表せない条件が残る規則は使わない。"""
    return not any(b for b in bad if b != "unparsed" and not b.startswith("or:unparsed"))


# ── 出走表 (検証の build_eval_table と同じ定義) ───────────────────────

_TRACK = {"良": "良", "稍": "稍重", "稍重": "稍重", "重": "重", "不": "不良", "不良": "不良"}
_Z2H = str.maketrans("１２３", "123")
_OUTER = {("京都", 1600), ("京都", 1800), ("京都", 2200), ("京都", 2400), ("京都", 3000), ("京都", 3200),
          ("阪神", 1600), ("阪神", 1800), ("阪神", 2400), ("阪神", 2600)}


def _cls(g, name):
    g = (g or "").translate(_Z2H)
    if g in ("G1", "G2", "G3", "OP", "新馬", "未勝利"):
        return g
    if g in ("1勝クラス", "2勝クラス", "3勝クラス"):
        return g[0] + "勝"
    if g == "L":
        return "OP"
    n = (name or "").translate(_Z2H)
    for k in ("新馬", "未勝利"):
        if k in n:
            return k
    for k in ("1勝", "2勝", "3勝"):
        if k in n:
            return k
    return "OP"


def _first_pos(po):
    try:
        return float(str(po).split("-")[0])
    except Exception:
        return float("nan")


def build_table(conn, horse_ids, until_date):
    """horse_ids の HISTORY_FROM〜until_date の全出走を、検証と同じ列で返す。

    対象は JRA の場コード 01〜10 で surface が芝・ダートの行 (検証の出走表と同じ条件)。
    DB は障害を surface='芝' で持つため、履歴側には障害も混ざる (検証も同じ。前走の取り方を揃える)。
    当日のレースが障害かどうかは flags_for_race 側で見て除外する。
    """
    horse_ids = [h for h in dict.fromkeys(horse_ids) if h]
    if not horse_ids:
        return pd.DataFrame()
    ph = ",".join("?" * len(horse_ids))
    rows = conn.execute(f"""
        SELECT r.race_id, r.race_date, r.venue, r.surface, r.distance, r.direction, r.track_condition,
               r.grade, r.race_name,
               x.horse_id, x.post_position, x.horse_number, x.odds, x.popularity, x.finish_position,
               x.weight, x.passing_order,
               h.sex, h.birth_year, h.sire, h.damsire
        FROM results x JOIN races r ON r.race_id = x.race_id
        LEFT JOIN horses h ON h.horse_id = x.horse_id
        WHERE x.horse_id IN ({ph}) AND r.race_date >= ? AND r.race_date <= ?
          AND r.surface IN ('芝','ダート')
          AND CAST(substr(r.race_id,5,2) AS INT) BETWEEN 1 AND 10
    """, (*horse_ids, HISTORY_FROM, until_date)).fetchall()
    cols = ["race_id", "race_date", "venue", "surface", "distance", "direction", "track_condition", "grade",
            "race_name", "horse_id", "post_position", "horse_number", "odds", "popularity", "finish_position",
            "weight", "passing_order", "sex", "birth_year", "sire", "damsire"]
    df = pd.DataFrame([tuple(r) for r in rows], columns=cols)
    if df.empty:
        return df
    # 頭数 = そのレースの出走表の行数 (検証と同じく取消を含む)。過去レースの位置取り比率に使う
    rids = df["race_id"].unique().tolist()
    fs = {}
    for i in range(0, len(rids), 500):
        chunk = rids[i:i + 500]
        q = ",".join("?" * len(chunk))
        for rid, n in conn.execute(f"SELECT race_id, COUNT(*) FROM results WHERE race_id IN ({q}) GROUP BY race_id",
                                   chunk).fetchall():
            fs[rid] = n
    df["field_size"] = df["race_id"].map(fs)
    return add_features(df)


def add_features(df):
    """出走表 (race_id/race_date/.../field_size 付き) に検証と同じ派生列を足して返す。
    scripts/verify_blood_signal.py も、DB 全体から作った出走表にこれを当てて照合する。"""
    df = df.copy()
    df["track"] = df["track_condition"].map(_TRACK).fillna("")
    df["cls"] = [_cls(g, n) for g, n in zip(df["grade"], df["race_name"])]
    df["month"] = df["race_date"].str[5:7].astype(int)
    df["age"] = df["race_date"].str[:4].astype(int) - pd.to_numeric(df["birth_year"], errors="coerce")
    df["finish"] = pd.to_numeric(df["finish_position"], errors="coerce").fillna(0).astype(int)
    df = df.sort_values(["horse_id", "race_date", "race_id"]).reset_index(drop=True)
    g = df.groupby("horse_id", sort=False)
    for col, src in (("prev_date", "race_date"), ("prev_surface", "surface"), ("prev_distance", "distance"),
                     ("prev_finish", "finish"), ("prev_popularity", "popularity")):
        df[col] = g[src].shift(1)
    df["career_runs"] = g.cumcount()
    df["weight"] = pd.to_numeric(df["weight"], errors="coerce")
    df["prev_weight"] = g["weight"].shift(1)
    df["fc_ratio"] = df["passing_order"].map(_first_pos) / df["field_size"]
    df["recent_front"] = (g["fc_ratio"].shift(1).le(0.3) | g["fc_ratio"].shift(2).le(0.3)
                          | g["fc_ratio"].shift(3).le(0.3))
    nm = df["race_name"].fillna("").str.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    df["mixed_age"] = nm.str.contains("3歳以上|4歳以上|３歳以上|４歳以上", regex=True)
    df["age_limited"] = ~df["mixed_age"]
    df["long_stretch"] = df["venue"].isin(["東京", "新潟", "中京"]).values | np.array(
        [((v, d) in _OUTER and sf == "芝") for v, d, sf in zip(df["venue"], df["distance"], df["surface"])],
        dtype=bool)
    df["short_stretch"] = df["venue"].isin(["中山", "福島", "小倉", "函館", "札幌"])
    df["kongan"] = (df["distance"] % 400 == 0)
    df["rest_days"] = (pd.to_datetime(df["race_date"]) - pd.to_datetime(df["prev_date"])).dt.days
    df["dist_change_m"] = df["distance"] - df["prev_distance"]
    df["sire_n"] = df["sire"].map(norm_name)
    df["damsire_n"] = df["damsire"].map(norm_name)
    return df


def apply_rules(rows, payload):
    """rows (build_table の出力の一部) に規則を当て、{index: {'blood_buy','blood_fade'}} を返す。"""
    rules = payload["rules"]
    ks = payload.get("kokubetsu") or {}
    best = {}
    for chapter, rr in rules.items():
        is_ds = chapter.startswith("母父")
        nm = norm_name(chapter.replace("母父", "", 1) if is_ds else chapter)
        part = rows[(rows["damsire_n"] if is_ds else rows["sire_n"]) == nm]
        if part.empty:
            continue
        for r in rr:
            lv = r.get("status")
            if lv not in LEVEL_RANK or r.get("kind") not in ("buy", "fade"):
                continue
            m, bad = match(part, r.get("conditions") or {}, ks)
            if not usable(bad):
                continue
            key = "blood_buy" if r["kind"] == "buy" else "blood_fade"
            for idx in part.index[m]:
                cur = best.setdefault(idx, {"blood_buy": "", "blood_fade": ""})
                if LEVEL_RANK[lv] > LEVEL_RANK.get(cur[key], 0):
                    cur[key] = lv
    return best


def flags_for_race(conn, race_id):
    """そのレースの出走馬ごとの {horse_number: {'blood_buy','blood_fade'}}。

    判定できなかった時 (鍵なし・復号失敗・例外・障害・日付不明) は None。
    判定して該当馬がいなかった時は {}。呼び出し側はこの2つを区別して保存する。
    """
    payload = _load_payload()
    if not payload:
        return None
    try:
        from race_utils import is_jump_race
        race = conn.execute("SELECT race_date, race_name, distance, surface FROM races WHERE race_id = ?",
                            (race_id,)).fetchone()
        if not race or not race[0]:
            return None
        race_date = race[0]
        if is_jump_race(race[1], race[2] or 0, race[3] or ""):
            return None                    # 障害は対象外 (書籍の条件は平地のもの、#123)
        hids = [r[0] for r in conn.execute("SELECT horse_id FROM results WHERE race_id = ?", (race_id,)).fetchall()]
        df = build_table(conn, hids, race_date)
        if df.empty:
            return {}
        today = df[df["race_id"] == race_id]
        res = apply_rules(today, payload)
        out = {}
        for idx, v in res.items():
            hn = today.at[idx, "horse_number"]
            try:
                out[int(hn)] = v
            except (TypeError, ValueError):
                continue
        return out
    except Exception as e:     # 表示用の補助情報なので、予想は止めない
        _warn(f"{race_id} の判定をスキップ ({type(e).__name__}: {str(e)[:120]})")
        return None


# ── 暗号化 (ローカルで条件データを更新する時だけ使う) ─────────────────

def encrypt_payload(plain_json_path, out_path=ENC_PATH):
    """平文の条件データ (JSON) を暗号化して data/blood_rules.enc に書く。鍵は BOOK_RULES_KEY。"""
    if not os.environ.get("BOOK_RULES_KEY"):
        raise SystemExit("BOOK_RULES_KEY を設定してから実行してください")
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt", "-base64", "-A",
         "-pass", "env:BOOK_RULES_KEY", "-in", str(plain_json_path), "-out", str(out_path)],
        capture_output=True, env=os.environ)
    if r.returncode != 0:
        raise SystemExit(r.stderr.decode("utf-8", "replace"))
    return out_path
