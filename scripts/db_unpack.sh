#!/bin/bash
# keiba.db.gz (git管理の正本) → keiba.db (作業ファイル) を展開 (#64)
set -e
if [ -f keiba.db.gz ]; then
  # #167: 前のプロセスが接続を閉じずに死ぬと keiba.db-wal / -shm が残る (git 管理外なので
  #   reset --hard でも消えない)。別の DB の WAL が展開した最新 DB に重なると壊れる
  #   (最終レビューで再現: malformed、または当て直しが消えた gz が exit 0 で push 対象になる)。
  rm -f keiba.db-wal keiba.db-shm
  gunzip -c keiba.db.gz > keiba.db
  # 🟰 #183: 展開した gz の blob id と、その時点の HEAD の gz の blob id を git ディレクトリ
  #   (worktree ごとに別) に記録する。db_pack.sh は「展開したのがその時の HEAD の gz だった」時に限り
  #   展開した版と中身を比べ、同じなら「この job は DB を何も変えていない」として gz を書き換えない。
  #   展開の後で git pull して HEAD の gz が進む job (auto_post_x の投稿ロック) でも正しく判定するため。
  #   手で別の版を checkout して展開した時 (巻き戻し・衝突の手動解決) は2行が食い違うので使わない
  #   (= HEAD と比べ、違えば固める)。記録できなくても展開は続ける (db_pack.sh は HEAD と比べる)。
  _base=$(git rev-parse --git-path keiba_db_base 2>/dev/null) \
    && { git hash-object keiba.db.gz; git rev-parse --verify --quiet HEAD:keiba.db.gz; } \
       2>/dev/null > "$_base" || true
  # 📉 #153 (2026-09-10): db_pack.sh は索引を落として固めている (gz -35%)。
  #   _pack_meta に退避された DDL から元の索引を貼り直す (実測 0.6 秒)。
  #   _pack_meta が無い gz (旧形式) はそのまま = 後方互換。
  python3 - <<'PY' || echo "⚠️ 索引の復元に失敗 (検索が遅くなるだけで動作はする)"
import sqlite3
c = sqlite3.connect("keiba.db")
has = c.execute(
    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_pack_meta'").fetchone()
if has:
    rows = list(c.execute("SELECT name, sql FROM _pack_meta WHERE sql IS NOT NULL"))
    for _name, sql in rows:
        c.execute(sql)
    c.execute("DROP TABLE _pack_meta")
    c.commit()
    print(f"🔧 索引 {len(rows)} 件を復元")
c.close()
PY
  echo "✅ keiba.db.gz → keiba.db 展開 ($(du -h keiba.db | cut -f1))"
else
  echo "⚠️ keiba.db.gz が見つからない (初回シード or 異常)"
fi
