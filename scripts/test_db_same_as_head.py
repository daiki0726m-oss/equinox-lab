#!/usr/bin/env python3
"""db_pack.sh の「中身が HEAD と同じなら gz を書き換えない」(#183) の検査。

一時ディレクトリに小さな git リポジトリと DB を作り、本物の db_unpack.sh / db_pack.sh /
db_same_as_head.py をコピーして動かす (本番の keiba.db には触らない。数秒で終わる)。
    python3 scripts/test_db_same_as_head.py
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def check(name, cond):
    print(("  ✅ " if cond else "  ❌ ") + name)
    if not cond:
        FAILS.append(name)


def sh(cmd, cwd, env=None, ok=True):
    e = {k: v for k, v in os.environ.items()
         if k not in ("GITHUB_ACTIONS", "DB_MERGE_STATE", "DB_PACK_ALWAYS",
                      "DB_SAME_CHECK_BUDGET_SEC")}
    e.update(env or {})
    r = subprocess.run(cmd, cwd=cwd, env=e, shell=True, capture_output=True, text=True)
    if ok and r.returncode != 0:
        raise RuntimeError(f"{cmd} → exit {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r


def make_repo(td, name="repo", extra_sql=""):
    repo = os.path.join(td, name)
    os.makedirs(os.path.join(repo, "scripts"))
    for f in ("db_pack.sh", "db_unpack.sh", "db_same_as_head.py"):
        shutil.copy(os.path.join(ROOT, "scripts", f), os.path.join(repo, "scripts", f))
    c = sqlite3.connect(os.path.join(repo, "keiba.db"))
    c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE races (race_id TEXT PRIMARY KEY, venue TEXT, weather TEXT,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE results (id INTEGER PRIMARY KEY AUTOINCREMENT, race_id TEXT NOT NULL,
                              horse_number INTEGER, odds REAL, UNIQUE(race_id, horse_number));
        CREATE TABLE loose (k INTEGER PRIMARY KEY, v);                       -- 型の無い列
        CREATE TABLE names (k INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE);
        CREATE INDEX idx_results_race ON results(race_id);
        CREATE INDEX idx_races_venue ON races(venue);
    """)
    c.executemany("INSERT INTO races VALUES (?,?,?,'2026-11-28 00:00:00')",
                  [(f"R{i:03d}", "東京" if i % 2 else "京都", None if i % 3 else "晴")
                   for i in range(200)])
    c.executemany("INSERT INTO results (race_id, horse_number, odds) VALUES (?,?,?)",
                  [(f"R{i // 10:03d}", i % 10 + 1, round(1.5 + i * 0.1, 1)) for i in range(2000)])
    c.executemany("INSERT INTO loose VALUES (?,?)", [(1, 1), (2, "x"), (3, None), (4, 2.5)])
    c.executemany("INSERT INTO names VALUES (?,?)", [(1, "Alpha"), (2, "beta")])
    if extra_sql:
        c.executescript(extra_sql)
    c.commit()
    c.close()
    sh("git init -q -b main && git config user.email t@t && git config user.name t", repo)
    sh("bash scripts/db_pack.sh && rm -f keiba.db keiba.db-wal keiba.db-shm", repo)
    sh("git add keiba.db.gz scripts && git commit -q -m init", repo)
    return repo


def head_bytes(repo):
    return subprocess.run(["git", "cat-file", "blob", "HEAD:keiba.db.gz"], cwd=repo,
                          capture_output=True).stdout


def trial(repo, sql=None, env=None):
    """HEAD から unpack → sql を流す → pack。(gz が HEAD とバイト同一か, pack の出力) を返す。"""
    sh("git checkout -q HEAD -- keiba.db.gz && bash scripts/db_unpack.sh", repo)
    if sql:
        c = sqlite3.connect(os.path.join(repo, "keiba.db"))
        c.executescript(sql)
        c.commit()
        c.close()
    r = sh("bash scripts/db_pack.sh", repo, env=env)
    with open(os.path.join(repo, "keiba.db.gz"), "rb") as f:
        same = f.read() == head_bytes(repo)
    sh("git add keiba.db.gz", repo)
    quiet = sh("git diff --cached --quiet", repo, ok=False).returncode == 0
    sh("git reset -q keiba.db.gz", repo)
    if same != quiet:
        FAILS.append(f"byte 比較と git diff の判定が食い違う: {sql}")
    return same, r.stdout


def main():
    td = tempfile.mkdtemp(prefix="test_db_same_as_head_")
    try:
        repo = make_repo(td)
        print("■ 完了条件")
        same, out = trial(repo)
        check("unpack → 何もせず pack → HEAD とバイト同一 (git diff --cached --quiet が真)", same)
        check("その時は固め直さず HEAD の gz を残したと表示する", "HEAD のまま" in out)
        same, _ = trial(repo, "UPDATE results SET odds = odds + 0.1 WHERE id = 2000;")
        check("1行の値を変えれば gz が変わる", not same)

        print("■ 中身が変わったら必ず固める")
        cases = [
            ("行を1つ消す", "DELETE FROM results WHERE id = 7;"),
            ("行を1つ足す", "INSERT INTO races VALUES ('R999','中山',NULL,'2026-11-28 00:00:00');"),
            ("NULL → 空文字", "UPDATE races SET weather = '' WHERE race_id = 'R001';"),
            ("型の無い列で整数 1 → 実数 1.0", "UPDATE loose SET v = 1.0 WHERE k = 1;"),
            ("NOCASE 列で大文字・小文字だけ変える", "UPDATE names SET name = 'ALPHA' WHERE k = 1;"),
            ("同じ中身の行を別の rowid で入れ直す (rowid も比べる側に倒す)",
             "DELETE FROM races WHERE race_id='R005'; "
             "INSERT INTO races VALUES ('R005','京都','晴','2026-11-28 00:00:00');"),
            ("索引を足す", "CREATE INDEX idx_test ON races(weather);"),
            ("索引を消す", "DROP INDEX idx_races_venue;"),
            ("列を足す", "ALTER TABLE races ADD COLUMN extra TEXT;"),
            ("表を足す", "CREATE TABLE newtab (x INTEGER);"),
            ("user_version を変える", "PRAGMA user_version = 7;"),
        ]
        for name, sql in cases:
            same, _ = trial(repo, sql)
            check(name, not same)

        print("■ 中身が変わっていなければ書き換えない")
        same, _ = trial(repo, "UPDATE results SET odds = odds;")
        check("同じ値で UPDATE しただけ", same)
        same, _ = trial(repo, "INSERT INTO results (race_id, horse_number, odds) VALUES ('X',1,1.0); "
                              "DELETE FROM results WHERE race_id = 'X';")
        check("行を足して消しただけ (sqlite_sequence だけ進む)", same)
        same, _ = trial(repo, "PRAGMA journal_mode=DELETE;")
        check("ジャーナルモードを変えただけ", same)
        same, _ = trial(repo, "ANALYZE;")
        check("ANALYZE しただけ (sqlite_stat1 は派生値)", same)

        print("■ 判定できない時は従来どおり固める (pack は止めない)")
        same, out = trial(repo, None, env={"DB_PACK_ALWAYS": "1"})
        check("DB_PACK_ALWAYS=1 なら判定せずに固める", not same and "#183" not in out)
        same, out = trial(repo, None, env={"DB_SAME_CHECK_BUDGET_SEC": "0"})
        check("時間切れは「判定できない」→ 固める", not same and "比較に失敗" in out)
        # 展開の記録が無い job (HEAD とだけ比べる) で、HEAD の gz が壊れている
        base = sh("git rev-parse --git-path keiba_db_base", repo).stdout.strip()
        sh("printf 'not a gzip' > keiba.db.gz && git add keiba.db.gz && git commit -q -m broken", repo)
        sh("git show HEAD~1:keiba.db.gz > keiba.db.gz.good && gunzip -c keiba.db.gz.good > keiba.db "
           "&& rm keiba.db.gz.good", repo)
        os.remove(os.path.join(repo, base))
        r = sh("bash scripts/db_pack.sh", repo, ok=False)
        check("HEAD の gz が壊れていたら固める (exit 0)",
              r.returncode == 0 and "比較に失敗" in r.stdout and head_bytes(repo) != open(
                  os.path.join(repo, "keiba.db.gz"), "rb").read())
        # HEAD に gz が無い
        sh("git rm -q --cached keiba.db.gz && git commit -q -m nogz", repo)
        r = sh("bash scripts/db_pack.sh", repo, ok=False)
        check("HEAD に gz が無ければ固める (exit 0)",
              r.returncode == 0 and os.path.getsize(os.path.join(repo, "keiba.db.gz")) > 0)

        print("■ 比べられない形の表は「判定できない」→ 固める")
        for nm, extra in (("wr", "CREATE TABLE wr (a TEXT, b INTEGER, PRIMARY KEY (a, b)) WITHOUT ROWID;"
                                 "INSERT INTO wr VALUES ('a', 1), ('b', 2);"),
                          ("al", "CREATE TABLE al (rowid TEXT, oid TEXT, _rowid_ TEXT, v INTEGER);"
                                 "INSERT INTO al VALUES ('x','y','z',1), ('x','y','z',1);")):
            r2 = make_repo(td, name="repo_" + nm, extra_sql=extra)
            same, out = trial(r2)
            check(f"{nm}: 何も変えていなくても判定せず固める", not same and "比較に失敗" in out)
        r3 = make_repo(td, name="repo_alias", extra_sql="CREATE TABLE ra (rowid TEXT, v INTEGER);"
                                                         "INSERT INTO ra VALUES ('x',1), ('x',2);")
        same, _ = trial(r3)
        check("rowid という列があっても本物の rowid (_rowid_) で突き合わせる: 変更なし → 同じ", same)
        same, _ = trial(r3, "UPDATE ra SET v = 3 WHERE v = 2;")
        check("同: 1行変える → 固める", not same)
        same, _ = trial(r3, "CREATE TABLE sqliteXstat9 (x); INSERT INTO sqliteXstat9 VALUES (1);")
        check("sqlite_stat に似た名前の表は比べる対象 (足せば固める)", not same)

        print("■ 展開の後で HEAD が進む job (auto_post_x の投稿ロックの git pull)")
        r4 = make_repo(td, name="repo_moved")
        # job: 展開する → その間に他の workflow が DB を進めて push → job が pull して HEAD が進む
        sh("bash scripts/db_unpack.sh", r4)
        other = os.path.join(td, "other")
        sh(f"git clone -q {r4} {other} && git -C {other} config user.email t@t "
           f"&& git -C {other} config user.name t", td)
        sh("bash scripts/db_unpack.sh && sqlite3 keiba.db \"UPDATE results SET odds = 99 WHERE id = 1;\" "
           "&& bash scripts/db_pack.sh && git add keiba.db.gz && git commit -q -m other", other)
        sh(f"git pull -q {other} main", r4)          # HEAD の gz が「他の workflow の版」に進む
        moved = head_bytes(r4)
        r = sh("bash scripts/db_pack.sh", r4)
        cur = open(os.path.join(r4, "keiba.db.gz"), "rb").read()
        quiet = sh("git add keiba.db.gz && git diff --cached --quiet", r4, ok=False).returncode == 0
        check("job が DB を変えていなければ、進んだ HEAD の gz を残す (古い DB で上書きしない)",
              cur == moved and quiet and "展開した版と同じ" in r.stdout)
        sh("git reset -q keiba.db.gz && git checkout -q HEAD -- keiba.db.gz", r4)
        c = sqlite3.connect(os.path.join(r4, "keiba.db"))
        c.execute("UPDATE races SET weather = 'job' WHERE race_id = 'R002'")
        c.commit()
        c.close()
        r = sh("bash scripts/db_pack.sh", r4)
        cur = open(os.path.join(r4, "keiba.db.gz"), "rb").read()
        check("job が DB を変えていれば、HEAD が進んでいても固める", cur != moved and "変更あり" in r.stdout)
        # 同じ job で一度 commit した後、何も変えずにもう一度 pack (展開した版とは違うが HEAD と同じ)
        sh("git add keiba.db.gz && git commit -q -m job", r4)
        same_bytes = head_bytes(r4)
        r = sh("bash scripts/db_pack.sh", r4)
        check("commit した後の再 pack は HEAD と同じ → 書き換えない",
              open(os.path.join(r4, "keiba.db.gz"), "rb").read() == same_bytes and "HEADと同じ" in r.stdout)
        # 手で古い版を checkout して展開 → pack (意図的な巻き戻し) は従来どおり固める
        sh("git checkout -q HEAD~1 -- keiba.db.gz && bash scripts/db_unpack.sh", r4)
        older = open(os.path.join(r4, "keiba.db.gz"), "rb").read()
        r = sh("bash scripts/db_pack.sh", r4)
        staged = sh("git add keiba.db.gz && git diff --cached --quiet", r4, ok=False).returncode != 0
        check("手で古い版を展開して pack (巻き戻し) は固める — 展開した版を基準にしない",
              staged and "この job が展開した版と同じ" not in r.stdout
              and open(os.path.join(r4, "keiba.db.gz"), "rb").read() != head_bytes(r4))
        sh("git reset -q keiba.db.gz && git checkout -q HEAD -- keiba.db.gz", r4)

        print("■ origin モード (DB_PACK_COMPARE=origin、#185: race_day_runner・collect_results)")
        # 本番の CI と同じく origin (bare) から浅くクローンした job を作る
        src = make_repo(td, name="repo_origin_src")
        bare = os.path.join(td, "origin.git")
        sh(f"git clone -q --bare {src} {bare}", td)

        def clone(name):
            d = os.path.join(td, name)
            sh(f"git clone -q --depth 1 file://{bare} {d} && git -C {d} config user.email t@t "
               f"&& git -C {d} config user.name t", td)
            sh("bash scripts/db_unpack.sh", d)
            return d

        def push_change(sql, name):
            """別の workflow: 最新を展開 → sql → 固めて push。"""
            d = clone(name)
            c = sqlite3.connect(os.path.join(d, "keiba.db"))
            c.executescript(sql)
            c.commit()
            c.close()
            sh("bash scripts/db_pack.sh && git add keiba.db.gz && git commit -q -m other && git push -q origin HEAD:main", d)

        def origin_blob(d):
            return sh("git rev-parse origin/main:keiba.db.gz", d).stdout.strip()

        ORG = {"DB_PACK_COMPARE": "origin"}
        job = clone("job_runner")
        r = sh("bash scripts/db_pack.sh", job, env=ORG)
        quiet = sh("git add keiba.db.gz && git diff --cached --quiet", job, ok=False).returncode == 0
        check("手元が origin と同じ → origin の gz を残す (commit しない)",
              quiet and "origin/main の最新版と同じ" in r.stdout and "origin/main のまま" in r.stdout)
        # 他の workflow が古い DB を -X theirs で push して着順を消した (#70) — job の手元は HEAD と同じ
        push_change("UPDATE results SET odds = NULL WHERE race_id = 'R005';", "other_wipe")
        r_head = sh("bash scripts/db_pack.sh", job)          # 既定 (#183): HEAD / 展開した版と比べる
        quiet_head = sh("git add keiba.db.gz && git diff --cached --quiet", job, ok=False).returncode == 0
        check("(対照) 既定の比較では手元が HEAD と同じなので押し直さない = 消された着順が戻らない",
              quiet_head and "HEAD のまま" in r_head.stdout)
        r = sh("bash scripts/db_pack.sh", job, env=ORG)
        staged = sh("git add keiba.db.gz && git diff --cached --quiet", job, ok=False).returncode != 0
        check("origin モードでは origin が手元と違う → 固めて押し直す", staged and "変更あり" in r.stdout)
        sh("git commit -q -m job && git pull -q --rebase -X theirs origin main && git push -q origin HEAD:main", job)
        chk = clone("check_after")
        n_null = sqlite3.connect(os.path.join(chk, "keiba.db")).execute(
            "SELECT count(*) FROM results WHERE race_id = 'R005' AND odds IS NULL").fetchone()[0]
        check("押し直した後の origin では消された着順が戻っている", n_null == 0)
        # push できなかった自分の commit (手元とは違う古い gz) が HEAD に残っていて、手元 = origin の時
        job2 = clone("job_unpushed")
        c = sqlite3.connect(os.path.join(job2, "keiba.db"))
        c.execute("UPDATE races SET weather = 'stale' WHERE race_id = 'R010'")
        c.commit()
        c.close()
        sh("bash scripts/db_pack.sh && git add keiba.db.gz && git commit -q -m unpushed", job2, env=ORG)
        push_change("UPDATE races SET weather = 'stale' WHERE race_id = 'R010'; "
                    "UPDATE races SET weather = 'new' WHERE race_id = 'R011';", "other_ahead")
        c = sqlite3.connect(os.path.join(job2, "keiba.db"))
        c.execute("UPDATE races SET weather = 'new' WHERE race_id = 'R011'")   # 手元 = origin になる
        c.commit()
        c.close()
        r = sh("bash scripts/db_pack.sh", job2, env=ORG)
        cur_blob = sh("git hash-object keiba.db.gz", job2).stdout.strip()
        staged = sh("git add keiba.db.gz && git diff --cached --quiet", job2, ok=False).returncode != 0
        check("HEAD に古い自分の gz が残っていても、同じなら origin の gz を置く (commit の木 = origin の中身)",
              cur_blob == origin_blob(job2) and staged and "origin/main のまま" in r.stdout)
        sh("git commit -q -m job2 && git pull -q --rebase -X theirs origin main && git push -q origin HEAD:main", job2)
        chk2 = clone("check_after2")
        w = dict(sqlite3.connect(os.path.join(chk2, "keiba.db")).execute(
            "SELECT race_id, weather FROM races WHERE race_id IN ('R010','R011')").fetchall())
        check("rebase で push できなかった古い gz が origin を上書きしない", w == {"R010": "stale", "R011": "new"})
        # origin に届かない (fetch 失敗) → 判定できない → 従来どおり固める
        job3 = clone("job_nofetch")
        sh("git remote set-url origin file:///nonexistent/origin.git", job3)
        r = sh("bash scripts/db_pack.sh", job3, env=ORG, ok=False)
        staged = sh("git add keiba.db.gz && git diff --cached --quiet", job3, ok=False).returncode != 0
        check("origin に fetch できなければ「判定できない」→ 固める (exit 0)",
              r.returncode == 0 and staged and "origin の keiba.db.gz と比べられない" in r.stdout)
        # GITHUB_REF_NAME の branch と比べ、その branch の gz を残す (db_pack.sh と db_same_as_head.py で同じ規則)
        sh("git checkout -q -b feat && git push -q origin feat", job)
        push_change("UPDATE results SET odds = 7.7 WHERE id = 3;", "other_main")   # main だけ進める
        r = sh("bash scripts/db_pack.sh", job, env=dict(ORG, GITHUB_REF_NAME="feat"))
        quiet = sh("git add keiba.db.gz && git diff --cached --quiet", job, ok=False).returncode == 0
        check("GITHUB_REF_NAME=feat なら origin/feat と比べて残す (main が進んでいても関係ない)",
              quiet and "origin/feat のまま" in r.stdout)
    finally:
        shutil.rmtree(td, ignore_errors=True)
    print()
    if FAILS:
        print(f"❌ {len(FAILS)} 件失敗")
        for f in FAILS:
            print("   - " + f)
        return 1
    print("✅ すべて通過")
    return 0


if __name__ == "__main__":
    sys.exit(main())
