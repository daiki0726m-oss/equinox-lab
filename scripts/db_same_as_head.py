#!/usr/bin/env python3
"""作業ファイル keiba.db の中身が、この job が展開した版 (または HEAD) と同じかを判定する (#183)。

db_pack.sh が固める前に呼ぶ。同じなら db_pack.sh は `git checkout HEAD -- keiba.db.gz` で
HEAD の gz をそのまま残す (= `git diff --cached --quiet` が真になり、commit・push が起きない)。

なぜ必要か: unpack (索引の貼り直し + _pack_meta の削除) と pack (_pack_meta の作成 + 索引の削除
+ VACUUM) の往復で SQLite のヘッダ (schema cookie / file change counter) が進み、さらに CI と手元で
SQLite の版が違うと VACUUM 後のページ配置そのものが変わる。中身が同じでも gz のバイト列が毎回
変わるので、各 workflow の「変更なし」判定が一度も真にならず、何も変えていない run まで 26MB の
gz を commit し、-X theirs で古い DB を push する機会 (#70) を作っていた。バイト列を揃えるのは
SQLite の版の違いがある限り不可能なので、論理的な中身を突き合わせる。

比べる相手 (どちらかと同じなら「同じ」)
  1. この job が展開した版: db_unpack.sh が展開した gz と、その時点の HEAD の gz の blob id を
     git ディレクトリの keiba_db_base に記録している。両者が同じ (= その時の HEAD を展開した) 時だけ
     使う。auto_post_x のように展開の後で `git pull` して HEAD の gz が他の workflow の新しい版に
     進む job でも、「この job は DB を何も変えていない」を正しく判定する (HEAD と比べると
     「変更あり」になり、まさに古い DB を -X theirs で push してしまう)。手で古い版を checkout して
     展開した時 (意図的な巻き戻し) は使わないので、巻き戻しは従来どおり固められる。
  2. HEAD の gz (展開の記録が無い job、または変更がたまたま HEAD と一致した時)。
  どちらと同じでも残すのは HEAD の gz: この job が足したものは何も無いので、HEAD の版で正しい。

origin モード (env DB_PACK_COMPARE=origin、#185): 上の 1・2 の代わりに **origin の最新の gz だけ**と
比べる (この中で `git fetch origin <branch>` してから。branch は GITHUB_REF_NAME、無ければ main)。
着順を集め直す job (race_day_runner・collect_results) が使う。これらの job の役目は「自分が持っている
当日の着順・配当を origin に届ける」ことで、他の workflow が古い DB を -X theirs で push して origin の
着順が消えた時は押し直す必要がある。HEAD (runner では自分が最後に push した版) や展開した版と比べると、
手元が変わっていないだけで「同じ」になり、消えた着順を押し直さない。origin と同じなら、届けるものは
何も無い。同じ時に残すのは origin の gz (db_pack.sh が `git checkout origin/<branch> -- keiba.db.gz`):
HEAD に push できなかった自分の commit が残っていても、この job の commit の木が origin と同じ中身に
なる (HEAD の gz に戻すと、rebase で古い自分の gz が origin を上書きしうる)。fetch に失敗した時・origin に
gz が無い時は「判定できない」(= 従来どおり固める)。

比較するもの
  - user_version / application_id
  - テーブル・ビュー・トリガーの定義 (sqlite_master の type / name / tbl_name / sql)
  - 索引の定義: sqlite_master の索引と _pack_meta に退避された DDL を合わせた集合
    (作業ファイルは unpack で貼り直した索引、gz は pack が _pack_meta に退避した DDL を持つ)
  - 各テーブルの全行: rowid ごとに全列を突き合わせる (rowid も一致が必要 = 厳しい側に倒す)
比較しないもの
  - sqlite_sequence (AUTOINCREMENT の採番位置。行を足して消しただけの run は「同じ」になる。
    採番位置が戻っても、消えた行の番号はどこにも残っていないので衝突しない)
  - _pack_meta の行そのもの (索引の集合として比べる) / sqlite_stat1〜4 (ANALYZE の派生値)
  - ページ配置・ヘッダ・ジャーナルモード (中身ではない)
比べられない形 (WITHOUT ROWID の表、rowid の別名が全部列名に使われている表) が出てきたら
「判定できない」にする (= 従来どおり固める)。

終了コード
  0 = 同じ / 1 = 違う / 2 = 判定できない (比べる相手の gz が取れない・展開失敗・時間切れ・例外)
  db_pack.sh は 0 の時だけ HEAD (origin モードでは origin) の gz に戻す。1 と 2 は従来どおり固める
  (判定の失敗で pack を止めない)。
"""
import gzip
import io
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

DB = "keiba.db"
GZ_PATH = "keiba.db.gz"
BASE_NAME = "keiba_db_base"     # db_unpack.sh が書く (git ディレクトリの中。worktree ごとに別)
TIME_BUDGET_SEC = float(os.environ.get("DB_SAME_CHECK_BUDGET_SEC", "60"))
SKIP_TABLES = {"sqlite_sequence", "_pack_meta"}
ROWID_ALIASES = ("rowid", "_rowid_", "oid")
# 部分クローン (手元の blob:none) で blob が無い時にネットへ取りに行かない (固まらない)
GIT_ENV = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")


class Unsupported(Exception):
    """この形の表は厳密に比べられない (= 判定できない)。"""


def _qi(name):
    return '"' + name.replace('"', '""') + '"'


def _affinity(decl):
    """SQLite の型名 → 列の型親和性 (https://www.sqlite.org/datatype3.html 3.1)。"""
    d = (decl or "").upper()
    if "INT" in d:
        return "INTEGER"
    if "CHAR" in d or "CLOB" in d or "TEXT" in d:
        return "TEXT"
    if "BLOB" in d or not d:
        return "BLOB"
    if "REAL" in d or "FLOA" in d or "DOUB" in d:
        return "REAL"
    return "NUMERIC"


def _git(*args, timeout=30):
    return subprocess.run(["git", *args], capture_output=True, env=GIT_ENV, timeout=timeout)


def _baselines():
    """比べる相手の (説明, blob id) を、展開した版 → HEAD の順に返す (同じ blob は1回だけ)。"""
    out = []
    try:
        p = _git("rev-parse", "--git-path", BASE_NAME)
        path = p.stdout.decode().strip() if p.returncode == 0 else ""
        if path and os.path.exists(path):
            # 1行目 = 展開した gz、2行目 = 展開した時点の HEAD の gz。同じ時だけ使う: 手で別の版を
            # checkout して展開した (巻き戻し・衝突の手動解決) なら、その版と同じでも「何も変えていない」
            # ことにはならない (HEAD と比べて違えば固める)
            ids = open(path, encoding="ascii", errors="replace").read().split()
            bid = ids[0] if len(ids) == 2 and ids[0] == ids[1] else ""
            if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", bid) \
                    and _git("cat-file", "-e", bid).returncode == 0:
                out.append(("この job が展開した版", bid))
    except Exception:
        pass
    try:
        p = _git("rev-parse", "--verify", "--quiet", f"HEAD:{GZ_PATH}")
        bid = p.stdout.decode().strip()
        if p.returncode == 0 and bid and bid not in {b for _, b in out}:
            out.append(("HEAD", bid))
    except Exception:
        pass
    return out


def compare_mode():
    """'origin' (着順を集め直す job、#185) か '' (既定: 展開した版 → HEAD、#183)。"""
    # db_pack.sh と同じく完全一致 (表記ゆれで比べる相手と残す gz が食い違わないように)
    return "origin" if os.environ.get("DB_PACK_COMPARE", "") == "origin" else ""


def origin_ref():
    """origin モードで比べる (そして同じなら残す) ref。db_pack.sh も同じ規則で決める。"""
    branch = os.environ.get("GITHUB_REF_NAME") or "main"
    return branch, f"origin/{branch}"


def _origin_baseline():
    """origin の最新の gz の (説明, blob id)。取れなければ例外 (= 判定できない)。

    fetch してから読む: race_day_runner の最終 step のように直前に fetch していない呼び出しでも、
    古い origin と比べて「同じ」と誤って押し直しを止めないため。浅いクローン (CI の checkout) では
    --depth 1 で取る (深いクローンを浅くしない)。部分クローン (手元の blob:none) で blob が無ければ
    ネットに取りに行かず例外にする (GIT_ENV の GIT_NO_LAZY_FETCH)。"""
    branch, ref = origin_ref()
    shallow = _git("rev-parse", "--is-shallow-repository").stdout.decode().strip() == "true"
    # refspec を明示する: 単一ブランチのクローン (clone --depth 1 等) では `git fetch origin <branch>` が
    # origin/<branch> を更新しないことがあり、その時は古い origin と比べてしまう
    args = (["fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"]
            + (["--depth", "1"] if shallow else []))
    p = _git(*args, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"git fetch origin {branch} が失敗 (exit {p.returncode}): "
                           f"{p.stderr.decode(errors='replace').strip()[:200]}")
    p = _git("rev-parse", "--verify", "--quiet", f"{ref}:{GZ_PATH}")
    bid = p.stdout.decode().strip()
    if p.returncode != 0 or not bid:
        raise RuntimeError(f"{ref} に {GZ_PATH} が無い")
    if _git("cat-file", "-e", bid).returncode != 0:
        raise RuntimeError(f"{ref}:{GZ_PATH} の blob が手元に無い (部分クローン?)")
    return (f"{ref} の最新版", bid)


def _extract(bid, dst):
    """blob (gz) を展開して dst に書く。取れなければ例外。"""
    p = _git("cat-file", "blob", bid, timeout=120)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(f"git cat-file blob {bid[:10]} が失敗 (exit {p.returncode})")
    with gzip.GzipFile(fileobj=io.BytesIO(p.stdout)) as g, open(dst, "wb") as out:
        shutil.copyfileobj(g, out, 1 << 20)   # 末尾まで読む = gzip の CRC も検査される
    if os.path.getsize(dst) == 0:
        raise RuntimeError("展開した DB が空")


def _schema(c, s):
    return c.execute(
        f"SELECT type, name, tbl_name, sql FROM {s}.sqlite_master "
        "WHERE type IN ('table','view','trigger') "
        "AND name NOT IN ('sqlite_sequence','_pack_meta') AND name NOT GLOB 'sqlite_stat[0-9]*' "
        "ORDER BY type, name").fetchall()


def _indexes(c, s):
    idx = set(c.execute(
        f"SELECT name, sql FROM {s}.sqlite_master WHERE type='index' AND sql IS NOT NULL"))
    has_meta = c.execute(
        f"SELECT 1 FROM {s}.sqlite_master WHERE type='table' AND name='_pack_meta'").fetchone()
    if has_meta:
        idx |= set(c.execute(f"SELECT name, sql FROM {s}._pack_meta WHERE sql IS NOT NULL"))
    return idx


def _same_rows(c, table, sql):
    """main と h の table が行単位で同じか。違えば理由の文字列、同じなら None。"""
    t = _qi(table)
    if re.search(r"WITHOUT\s+ROWID", sql or "", re.I):
        # 差集合 (EXCEPT) は列の照合順序と 1 = 1.0 を使うので厳密でない。今のスキーマには無い
        raise Unsupported(f"{table} は WITHOUT ROWID の表")
    cols = list(c.execute(f"PRAGMA main.table_info({t})"))
    names = {r[1].lower() for r in cols}
    rid = next((a for a in ROWID_ALIASES if a not in names), None)
    if rid is None:
        raise Unsupported(f"{table} は rowid の別名がすべて列名に使われている")
    n_main = c.execute(f"SELECT count(*) FROM main.{t}").fetchone()[0]
    n_head = c.execute(f"SELECT count(*) FROM h.{t}").fetchone()[0]
    if n_main != n_head:
        return f"{table}: 行数 {n_head:,} → {n_main:,}"
    if n_main == 0:
        return None
    conds = []
    for _cid, name, decl, *_rest in cols:
        col = _qi(name)
        # IS は NULL 同士も一致扱い。COLLATE BINARY で列の照合順序 (NOCASE 等) に関係なくバイト比較。
        cond = f"a.{col} IS b.{col} COLLATE BINARY"
        # IS は整数 1 と実数 1.0 を等しいとみなす。型親和性のある列では同じ値は必ず同じ型で
        # 保存されるので区別不要だが、親和性の無い (BLOB) 列だけは型も比べる
        if _affinity(decl) == "BLOB":
            cond = f"({cond} AND typeof(a.{col}) = typeof(b.{col}))"
        conds.append(cond)
    where = " AND ".join(conds) if conds else "1"
    matched = c.execute(
        f"SELECT count(*) FROM main.{t} AS a JOIN h.{t} AS b ON b.{rid} = a.{rid} "
        f"WHERE {where}").fetchone()[0]
    if matched != n_main:
        return f"{table}: {n_main - matched:,} 行が異なる"
    return None


def compare(work_db, other_db):
    """同じなら None、違えば理由の文字列。比べられない時は例外。"""
    deadline = time.monotonic() + TIME_BUDGET_SEC
    c = sqlite3.connect(f"file:{quote(os.path.abspath(work_db))}", uri=True)
    try:
        # 時間切れ (DB が想定外に大きい等) は例外にして「判定できない」= 従来どおり固める側に倒す
        c.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 200_000)
        c.execute("ATTACH DATABASE ? AS h",
                  (f"file:{quote(os.path.abspath(other_db))}?mode=ro&immutable=1",))
        for pragma in ("user_version", "application_id"):
            a = c.execute(f"PRAGMA main.{pragma}").fetchone()[0]
            b = c.execute(f"PRAGMA h.{pragma}").fetchone()[0]
            if a != b:
                return f"{pragma}: {b} → {a}"
        sm, sh = _schema(c, "main"), _schema(c, "h")
        if sm != sh:
            diff = sorted({(r[0], r[1]) for r in set(sm) ^ set(sh)})
            return "定義が異なる: " + ", ".join(f"{t}:{n}" for t, n in diff[:5])
        im, ih = _indexes(c, "main"), _indexes(c, "h")
        if im != ih:
            return "索引が異なる: " + ", ".join(sorted({n for n, _ in im ^ ih})[:5])
        tables = [(name, sql) for typ, name, _tbl, sql in sm
                  if typ == "table" and name not in SKIP_TABLES]
        # 小さい表から比べる (違いが見つかった時点で終える。行数の違いはどの表でもすぐ分かる)
        sizes = {name: c.execute(f"SELECT count(*) FROM main.{_qi(name)}").fetchone()[0]
                 for name, _ in tables}
        for name, sql in sorted(tables, key=lambda x: sizes[x[0]]):
            if time.monotonic() > deadline:   # 小さい表は progress handler が呼ばれる前に終わるため
                raise TimeoutError(f"{TIME_BUDGET_SEC:g} 秒を超えた")
            why = _same_rows(c, name, sql)
            if why:
                return why
        return None
    finally:
        c.close()


def main():
    if not os.path.exists(DB):
        print(f"⚠️ #183: {DB} が無い → 判定せず従来どおり固める")
        return 2
    t0 = time.monotonic()
    if compare_mode() == "origin":
        try:
            bases = [_origin_baseline()]
        except Exception as e:
            print(f"⚠️ #185: origin の {GZ_PATH} と比べられない ({e}) → 従来どおり固める")
            return 2
    else:
        bases = _baselines()
    if not bases:
        print(f"⚠️ #183: 比べる相手の {GZ_PATH} が取れない (展開の記録も HEAD の gz も無い) → 従来どおり固める")
        return 2
    diffs, errors = [], []
    tmpdir = tempfile.mkdtemp(prefix="db_same_as_head_")   # repo の外 (git add の対象にしない)
    try:
        for label, bid in bases:
            other = os.path.join(tmpdir, "other.db")
            try:
                _extract(bid, other)
                why = compare(DB, other)
            except Exception as e:
                errors.append(f"{label}: {e}")
                continue
            finally:
                if os.path.exists(other):
                    os.remove(other)
            if why is None:
                print(f"🟰 #183: keiba.db の中身は{label}と同じ ({time.monotonic() - t0:.1f}s)")
                return 0
            diffs.append(f"{label}から: {why}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    dt = time.monotonic() - t0
    if diffs:
        print(f"✏️ #183: 変更あり — {' / '.join(diffs)} ({dt:.1f}s)")
        for e in errors:
            print(f"   (比べられなかった相手: {e})")
        return 1
    print(f"⚠️ #183: 中身の比較に失敗 ({' / '.join(errors)}) → 従来どおり固める")
    return 2


if __name__ == "__main__":
    sys.exit(main())
