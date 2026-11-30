#!/bin/bash
# keiba.db (作業ファイル) → keiba.db.gz (git管理用) に圧縮 (#64)
# -n: gzip ヘッダから timestamp を除去する。ただしこれだけでは「中身が同じならバイト同一」にならない
#     (下の #183 を参照)。中身が同じ時は HEAD の gz をそのまま残すことで no-op commit を防ぐ。
set -e

# 🟰 #183 (2026-11-28): DB の中身が変わっていなければ keiba.db.gz を書き換えない。
#   unpack (索引の貼り直し + _pack_meta 削除) と pack (_pack_meta 作成 + 索引削除 + VACUUM) の往復で
#   SQLite ヘッダの schema cookie (+25) と file change counter (+2) が進み、CI (SQLite 3.46) と手元
#   (3.51) では VACUUM 後のページ配置まで変わる。そのため何も変えていない run でも gz のバイト列が
#   毎回変わり、各 workflow の `git diff --cached --quiet` (変更なし判定) が一度も真になっていなかった
#   (= 26MB の無駄 commit と、-X theirs で古い DB を push する #70 型の巻き戻しの機会)。
#   バイト列は SQLite の版がある限り揃えられないので、論理的な中身 (定義・索引・全行) を
#   「この job が展開した版」(db_unpack.sh が blob id を記録) と HEAD の gz に突き合わせ、どちらかと
#   同じなら HEAD の gz に戻して終える (scripts/db_same_as_head.py、手元の実測で約1秒)。
#   展開した版と比べるのは、展開の後で git pull して HEAD が他の workflow の新しい gz に進む job
#   (auto_post_x の投稿ロック) でも「何も変えていない」と判定し、古い DB を push しないため。
#   この判定は下の取り込み (#84/#169) より前に行う: 何も変えていない run は push しないので、
#   origin の新しい行を取り込む必要が無い (取り込むと「変更あり」になり、まさに古い DB を push する)。
#   判定できない時 (HEAD に gz が無い・展開失敗・時間切れ・例外) は従来どおり固める。
#   DB_PACK_ALWAYS=1 で判定を飛ばして従来どおり固める。
#   DB_PACK_COMPARE=origin (#185、race_day_runner・collect_results) は HEAD や展開した版ではなく origin の
#   最新の gz と比べ、同じなら origin の gz を残す (他の workflow に消された着順を押し直す役を失わないため。
#   理由は db_same_as_head.py の冒頭)。比べる ref は db_same_as_head.origin_ref と同じ規則。
_RESTORE_REF="HEAD"
if [ "${DB_PACK_COMPARE:-}" = "origin" ]; then _RESTORE_REF="origin/${GITHUB_REF_NAME:-main}"; fi
if [ "${DB_PACK_ALWAYS:-}" != "1" ] && python3 scripts/db_same_as_head.py; then
  if git checkout "$_RESTORE_REF" -- keiba.db.gz 2>/dev/null; then
    # ↓ race_day_runner はこの「中身が同じなので固め直さない」の文言で「origin と同じ」を判定している (#185)
    echo "📦 keiba.db.gz は ${_RESTORE_REF} のまま (中身が同じなので固め直さない, #183/#185)"
    exit 0
  fi
  echo "⚠️ #183: ${_RESTORE_REF} の keiba.db.gz に戻せなかった → 従来どおり固める"
fi

# 🛡 #84: commit 直前に origin/main の「未来レース」を local に退避マージ。
#   9+ workflow が並行で keiba.db.gz を read-modify-write し、push 時の -X theirs
#   (ローカル優先) や run 作成時固定の stale checkout により、古い DB が新しい DB を
#   巻き戻す事故が起きる (2026-06-17: 朝登録の 6/20-21 レースが昼までに消え、
#   先週の函館スプリントS=6/13 を今週予告として誤投稿)。
#   全 db_pack 呼び出し (= 全 commit 経路) でガードを通し、「未来レースが origin より
#   減った DB を commit する」ことを構造的に不可能にする。純加算 (local に無い未来レース
#   のみ補填) なので既存データは不変。CI でのみ実行 (ローカル開発では no-op)。
if [ -n "$GITHUB_ACTIONS" ]; then
  git fetch origin main --depth 1 >/dev/null 2>&1 || true
  python3 scripts/db_guard_future_races.py || true
  # 🛡 #169: 予測キャッシュも同じ場所で取り込む。未来レースのガード (#84) は races/results の
  #   「行の有無」しか見ないため、既にある行の中身 (= 再予測した新しい版・post_predict の seal) は
  #   古い DB の push でそのまま巻き戻っていた (10/31・11/01: 09:4x の odds_flash 再予測と
  #   10:25 の seal が runner の push で毎回消えた)。origin の新しい予測行と seal を local に
  #   取り込んでから固めるので、どの workflow の DB push でも predictions_cache が巻き戻らない。
  #   終了コード 3 (= local を変えた) は正常系なので握る。
  #   race_day_runner (env DB_MERGE_STATE あり) からの呼び出しでは取り込まない (#169 レビュー)。
  #   ここで取り込むと JSON を書き出し直さないまま「取り込み済み」を記録してしまい、pull --rebase
  #   後の確認 (remerge_if_origin_moved) が skip → 古い JSON を -X theirs で push していた。
  #   runner は commit 直前と pull の後に自分で取り込み + JSON の書き出し直しをするので、
  #   この窓 (commit 直前の確認 〜 pull) も pull 後の確認が覆う。
  if [ -z "$DB_MERGE_STATE" ]; then
    python3 scripts/db_merge_predictions.py --ref origin/main || true
  fi
fi

sqlite3 keiba.db "PRAGMA wal_checkpoint(TRUNCATE);" 2>/dev/null || true

# 📉 #153 (2026-09-10): 索引を落として VACUUM した**コピー**を固める。
#   索引は派生データで、展開側で 0.6 秒で貼り直せる。実測 120MB 中 38MB が索引で、
#   gz は 33.1MB → 21.4MB (-35%)。リポジトリが 79.4GB に達し GitHub が容量警告を
#   返しているため、1コミットあたりのバイト数を直接削る。
#   作業ファイル keiba.db 自体は触らない (同じ job の後続ステップが索引付きのまま使える)。
#   落とした索引の DDL は _pack_meta に入れて運ぶので、展開側が元どおり復元できる。
PACKED=""
if python3 - <<'PY'
import os, shutil, sqlite3, sys
src, tmp = "keiba.db", "keiba.db.pack.tmp"
if not os.path.exists(src):
    sys.exit(1)
try:
    shutil.copyfile(src, tmp)
    c = sqlite3.connect(tmp)
    idx = list(c.execute(
        "SELECT name, sql FROM sqlite_master "
        "WHERE type='index' AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"))
    c.execute("CREATE TABLE IF NOT EXISTS _pack_meta (name TEXT PRIMARY KEY, sql TEXT)")
    c.execute("DELETE FROM _pack_meta")
    c.executemany("INSERT INTO _pack_meta (name, sql) VALUES (?, ?)", idx)
    for name, _ in idx:
        c.execute(f'DROP INDEX IF EXISTS "{name}"')
    c.commit()
    c.execute("VACUUM")
    c.close()
    print(f"🗜 索引 {len(idx)} 件を退避して VACUUM (展開時に復元)")
except Exception as e:
    print(f"⚠️ 索引退避に失敗 → 従来どおり丸ごと固める: {e}")
    if os.path.exists(tmp):
        os.remove(tmp)
    sys.exit(1)
PY
then
  PACKED="keiba.db.pack.tmp"
fi

if [ -n "$PACKED" ] && [ -s "$PACKED" ]; then
  gzip -9nc "$PACKED" > keiba.db.gz
  rm -f "$PACKED"
else
  gzip -9nc keiba.db > keiba.db.gz
fi
echo "📦 keiba.db → keiba.db.gz ($(du -h keiba.db.gz | cut -f1))"
