"""
🐦 X (Twitter) 自動投稿スクリプト
EQUINOX Lab — AI競馬予測の自動配信

使い方:
  # レース当日の予想投稿（メインレース）
  python post_x.py predict --date 20260322

  # 的中結果報告
  python post_x.py results --date 20260322

  # 平日コンテンツ（自動選択）
  python post_x.py weekday

  # テスト（投稿せずにプレビュー）
  python post_x.py predict --date 20260322 --dry-run
"""

import argparse
import sys
import os
import json
import re
import random
import time
import urllib.request
import sqlite3
import urllib.parse
import urllib.error
from datetime import datetime, timedelta, timezone

# JST タイムゾーン
JST = timezone(timedelta(hours=9))

# note URL
NOTE_URL = "https://note.com/equinox_lab"

def now_jst():
    """日本時間の現在時刻を返す"""
    return datetime.now(JST)

sys.path.insert(0, os.path.dirname(__file__))

from database import init_db, get_db, acquire_post_slot, release_post_slot, clear_post_slot


# ─── 投稿スロット排他制御 (#41) ────────────────────────────────────
# 1日1スロット1回の atomic lock。cron/watchdog/手動 のどこから何回 trigger
# されても、同じ (post_date, slot_name) で 2 度目以降は skip される。
# 失敗時は posted_slots 行を削除して再試行可能。
def _slot_sidecar_path(post_date=None):
    """#141: 投稿スロットlockのテキスト正本。
    DB (posted_slots) の UNIQUE 制約は #41 で「二重投稿の物理保証」として入れたが、
    実測で直近12開催日中6日が二重・8/22は三重配信されていた。機序は
    「post側がlockをpush → race_day_runner のループ内 commit が -X theirs で
    DB を丸ごと上書き → lockが消滅 → 次のrunがfetch+resetしても取得できてしまう」
    (#70 の gz clobber がそのまま lock を殺す)。posted_marks サイドカーは
    テキストなので12/12日 clobber を生き延びている実績があり、同じ方式に移す。"""
    from datetime import datetime as _d, timezone as _tz, timedelta as _td
    d = post_date or _d.now(_tz(_td(hours=9))).strftime('%Y%m%d')
    d = str(d).replace('-', '')
    return os.path.join("docs", "data", f"posted_slots_{d}.json")


def _slot_sidecar_read(post_date=None):
    """ローカル → GitHub raw の順に読む。clobber されたローカルだけを信じない。"""
    path = _slot_sidecar_path(post_date)
    data = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f) or {}
        except Exception:
            data = {}
    try:
        import requests as _rq
        _r = _rq.get("https://raw.githubusercontent.com/daiki0726m-oss/equinox-lab/main/"
                     + path.replace(os.sep, "/"), timeout=8)
        if _r.status_code == 200:
            remote = _r.json() or {}
            # 和集合を取る (どちらかに記録があれば「投稿済み」= 二重投稿を防ぐ側に倒す)
            for k, v in (remote.get("slots") or {}).items():
                data.setdefault("slots", {}).setdefault(k, v)
    except Exception:
        pass
    return data


def _slot_sidecar_write(slot_name, post_date=None):
    path = _slot_sidecar_path(post_date)
    data = _slot_sidecar_read(post_date)
    data.setdefault("slots", {})[slot_name] = {
        "posted_at": datetime.now(timezone(timedelta(hours=9))).strftime('%Y-%m-%d %H:%M:%S'),
        "run_id": os.environ.get('GITHUB_RUN_ID'),
        "event": os.environ.get('GITHUB_EVENT_NAME'),
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        print(f"📝 slot サイドカーに記録: {path} [{slot_name}]")
    except Exception as e:
        print(f"⚠️ slot サイドカー書き込み失敗: {e}")


def _slot_sidecar_clear(slot_name, post_date=None):
    """#141: 偽lock解放 (#91) の際、サイドカーからも消す。
    これを忘れるとサイドカーが「投稿済み」を主張し続け、
    結果が揃った後の再試行が永久にスキップされる (#70 の lock 解放漏れの再発)。"""
    path = _slot_sidecar_path(post_date)
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f) or {}
        if (data.get("slots") or {}).pop(slot_name, None) is not None:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            print(f"   ↩️ slot サイドカーからも [{slot_name}] を解放")
    except Exception as e:
        print(f"   ⚠️ slot サイドカー解放失敗: {e}")


MARK_DISPLAY_ORDER = ['◎', '○', '▲', '△', '×', '☆', '注']


def marked_in_order(horses):
    """印のついた馬を表示順に返す。**同じ印が複数ついていても全部返す**。

    #143 (2026-09-02): △(連下) を2頭に増やしたため、
    `{h['mark']: h for h in horses}` のように印をキーにする実装は
    2頭目の△を黙って落とす。印を読む箇所は必ずこの関数を通すこと。
    """
    order = {m: i for i, m in enumerate(MARK_DISPLAY_ORDER)}
    return sorted([h for h in horses if h.get('mark') in order],
                  key=lambda h: (order[h['mark']],
                                 -(h.get('pred_top3') or h.get('pred_top3_pct') or 0)))


_HELD_SLOTS = set()      # lock を取ったが、まだ投稿していない slot
_POSTED_SLOTS = set()    # 実際に投稿できた slot


def mark_slot_posted(slot_key):
    """実際に投稿できた時に呼ぶ。これが呼ばれなかった slot は自動で解放される。
    slot_key は (slot_name, post_date) タプル。"""
    _POSTED_SLOTS.add(slot_key)


def _slot_delivered(slot_name):
    """#150: その slot が実際に配信できたか (post_date を問わず)。"""
    return any(k[0] == slot_name for k in _POSTED_SLOTS)


def release_unposted_slots():
    """#146: 投稿しないまま終了した slot の lock を必ず解放する。

    lock は「同じ内容を二度投稿しない」ための札であって、
    「試したが投稿できなかった」記録ではない。ところが cmd_* には
    lock 取得後にデータ不足等で return する経路が **11箇所** あり、
    そこを通ると投稿していないのに札だけが立った。
    #141 で lock の正本をテキストサイドカーに移した結果、この札が
    DB clobber で消えることもなくなり、**その日ずっと再試行できない**状態に。
    実際 9/2・9/3 の夜の投稿が2日連続で消えている。

    そこで「投稿できた」と明示された slot 以外は、処理の最後に必ず解放する。
    """
    if '--dry-run' in sys.argv:
        return   # #150: dry-run は lock を取っていないので解放もしない
    for slot, pdate in sorted(_HELD_SLOTS - _POSTED_SLOTS, key=lambda x: (x[0], x[1] or '')):
        try:
            clear_post_slot(slot, post_date=pdate)
            _slot_sidecar_clear(slot, pdate)
            print(f"↩️ [{slot}] 投稿しないまま終了 → lock を解放 (次の実行で再試行可能)")
        except Exception as e:
            print(f"⚠️ [{slot}] lock 解放に失敗: {e}")


def _acquire_or_exit(slot_name, post_date=None):
    """各 cmd_* の冒頭で呼ぶ。lock 取れなければ exit 0 で正常終了。

    post_date: lock の対象日 (YYYYMMDD)。省略時は「今日」。
      #150: 旧実装は acquire が常に「今日」、解放側は `--date` の日を使っており、
      過去日を --date で補完実行すると **別日のロックを壊し、当日分でブロック**される
      非対称があった。lock の意味は「その日の投稿を1回だけ」なので対象日で取る。

    DRY_RUN (--dry-run) 時は lock を取らずに通す (本番投稿しないため)。
    SKIP_POST_LOCK=1 でも lock を完全 bypass (緊急復旧用)。
    _POST_LOCK_DELEGATED=1 は internal 委譲時に set (cmd 間委譲で子の lock を取らせない)。
    """
    if os.environ.get('SKIP_POST_LOCK') == '1':
        print(f"⚠️ SKIP_POST_LOCK=1 のため atomic lock を bypass ({slot_name})")
        return
    if os.environ.get('_POST_LOCK_DELEGATED') == '1':
        # 親 cmd_* が既に別 slot で lock 取得済み、子は lock を取らない
        print(f"↪️ delegated 内部委譲のため [{slot_name}] lock を skip")
        return
    # --dry-run は sys.argv で見る (acquire 前に呼ばれるため args 未パース)
    if '--dry-run' in sys.argv:
        # dry-run でも lock は試すが、取得しない (= skip 判定なし、ただ通す)
        return
    # #141: DB lock より先にテキストサイドカーを見る。
    # DB は並行 workflow の -X theirs push で丸ごと巻き戻るが、テキストは残る。
    _sc = (_slot_sidecar_read(post_date).get("slots") or {}).get(slot_name)
    if _sc:
        print(f"⏭️ 既に本日 [{slot_name}] 投稿済み (slot サイドカー)")
        print(f"   posted_at={_sc.get('posted_at')}  run_id={_sc.get('run_id')}  event={_sc.get('event')}")
        print(f"   再投稿したい場合: {_slot_sidecar_path()} から該当 slot を削除")
        sys.exit(0)

    ok, prev = acquire_post_slot(
        slot_name,
        run_id=os.environ.get('GITHUB_RUN_ID'),
        workflow_event=os.environ.get('GITHUB_EVENT_NAME'),
        post_date=post_date,
    )
    if not ok:
        posted_at = prev.get('posted_at') if prev else '?'
        run_id = prev.get('run_id') if prev else '?'
        event = prev.get('workflow_event') if prev else '?'
        success = prev.get('success', 1) if prev else 1
        print(f"⏭️ 既に本日 [{slot_name}] 投稿済み (atomic lock skip)")
        print(f"   posted_at={posted_at}  run_id={run_id}  event={event}  success={success}")
        print(f"   再投稿したい場合: sqlite3 keiba.db \"DELETE FROM posted_slots WHERE post_date=date('now','+9 hours') AND slot_name='{slot_name}';\"")
        sys.exit(0)
    print(f"🔒 [{slot_name}] atomic lock 取得: {datetime.now(timezone(timedelta(hours=9))).strftime('%H:%M JST')}")
    _slot_sidecar_write(slot_name, post_date)   # #141: 同時にテキスト正本にも記録
    _HELD_SLOTS.add((slot_name, post_date))     # #146: 投稿できなければ最後に解放する


def _release_on_failure(slot_name, exc):
    """投稿失敗時の cleanup。lock 自体は残し success=0 マークのみ (二重投稿を防ぐ)。"""
    try:
        release_post_slot(slot_name, note=f"{type(exc).__name__}: {str(exc)[:100]}")
        print(f"⚠️ [{slot_name}] 投稿失敗、lock を success=0 マーク (二重投稿はやはり防止)")
    except Exception:
        pass

# X API (tweepy)
try:
    import tweepy
    HAS_TWEEPY = True
except ImportError:
    HAS_TWEEPY = False


# ─── Threads API ───

def load_threads_client():
    """Threads APIの認証情報を読み込む"""
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    env_vars = {}
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env_vars[k.strip()] = v.strip().strip('"').strip("'")

    user_id = env_vars.get("THREADS_USER_ID") or os.environ.get("THREADS_USER_ID")
    access_token = env_vars.get("THREADS_ACCESS_TOKEN") or os.environ.get("THREADS_ACCESS_TOKEN")

    if not user_id or not access_token:
        return None  # Threads未設定の場合はスキップ（エラーにしない）

    return {"user_id": user_id, "access_token": access_token}


def _chunk_tweets_for_threads(tweets, limit=500):
    """#103: X の tweet 列を Threads 上限 (500字・単純文字数) で再チャンクする。
    tweet 境界でのみ結合し、X 用の継続マーカー行は落とす。"""
    chunks, cur = [], ""
    for t in tweets:
        t_clean = "\n".join(
            l for l in t.split("\n")
            if l.strip() not in ("🧵続く", "→ 続く🧵", "🧵 続く")
            and not re.match(r"^🧵?\s*\(\d+/\d+\)\s*$", l.strip())  # #104: 「🧵 (2/2)」ページ番号は Threads では無意味
        ).strip()
        if not t_clean:
            continue
        cand = (cur + "\n\n" + t_clean) if cur else t_clean
        if len(cand) <= limit:
            cur = cand
        else:
            if cur:
                chunks.append(cur)
            while len(t_clean) > limit:  # 単体500超の安全弁 (通常起きない)
                chunks.append(t_clean[:limit])
                t_clean = t_clean[limit:]
            cur = t_clean
    if cur:
        chunks.append(cur)
    return chunks


def post_threads_thread(threads_client, tweets, dry_run=False):
    """#103: Threads へ本物のスレッド (reply chain) として投稿する。

    旧実装 (adapt_text_for_threads) は X の全 tweet を1投稿に結合して 497字で
    切り捨てており、予想スレッド (15 tweets ≈ 2,000字超) の9割が Threads に
    届いていなかった (ユーザー指摘 2026-07-06)。
    """
    if not threads_client:
        return []
    if isinstance(tweets, str):
        tweets = [tweets]
    chunks = _chunk_tweets_for_threads(tweets)
    ids = []
    prev = None
    for ch in chunks:
        pid = post_to_threads(threads_client, ch, dry_run=dry_run, reply_to_id=prev)
        if not pid:
            print(f"  ⚠️ Threads chain 中断 ({len(ids)}/{len(chunks)} 投稿済)")
            break
        ids.append(pid)
        prev = pid if pid != "threads-dry-run" else None
    if ids and not dry_run:
        print(f"  ✅ Threads スレッド投稿完了 ({len(ids)}/{len(chunks)}件)")
    return ids


def adapt_text_for_threads(tweets):
    """X用のスレッド（複数ツイート）をThreads用の1投稿に変換
    
    Threadsは500文字なので、X用の複数ツイートを結合できる。
    ハッシュタグはそのまま使える（Threadsもサポート）。
    """
    if isinstance(tweets, str):
        tweets = [tweets]
    
    # 複数ツイートを結合
    combined = "\n\n".join(tweets)
    
    # 500文字に収める（Threadsの制限）
    if len(combined) > 500:
        combined = combined[:497] + "..."
    
    return combined


def post_to_threads(threads_client, text, dry_run=False, reply_to_id=None):
    """Threads APIで投稿する
    
    Threads Publishing APIの2ステップ:
    1. メディアコンテナを作成（POST /{user_id}/threads）
    2. 公開する（POST /{user_id}/threads_publish）
    """
    if not threads_client:
        return None
    
    user_id = threads_client["user_id"]
    access_token = threads_client["access_token"]
    
    if dry_run:
        _rp = f" (reply→{reply_to_id})" if reply_to_id else ""
        print(f"\n🧵 Threads プレビュー ({len(text)}文字){_rp}:")
        print(f"{'─'*40}")
        print(text)
        print(f"{'─'*40}")
        return "threads-dry-run"
    
    try:
        # Step 1: Create media container
        create_url = f"https://graph.threads.net/v1.0/{user_id}/threads"
        _params = {
            "media_type": "TEXT",
            "text": text,
            "access_token": access_token,
        }
        # #103: reply chain (Threads API は reply_to_id でスレッド化できる)
        if reply_to_id:
            _params["reply_to_id"] = reply_to_id
        create_data = urllib.parse.urlencode(_params).encode("utf-8")
        
        req = urllib.request.Request(create_url, data=create_data, method="POST")
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            container_id = result["id"]
        
        # Step 2: Wait for processing
        time.sleep(2)
        
        # Step 3: Publish
        publish_url = f"https://graph.threads.net/v1.0/{user_id}/threads_publish"
        publish_data = urllib.parse.urlencode({
            "creation_id": container_id,
            "access_token": access_token,
        }).encode("utf-8")
        
        req = urllib.request.Request(publish_url, data=publish_data, method="POST")
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            post_id = result["id"]
        
        print(f"  ✅ Threads投稿完了 (ID: {post_id})")
        return post_id
        
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else str(e)
        print(f"  ⚠️ Threads投稿失敗: {e.code} {error_body}")
        return None
    except Exception as e:
        print(f"  ⚠️ Threads投稿失敗: {e}")
        return None


def load_x_client():
    """X APIクライアントを初期化"""
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    env_vars = {}
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env_vars[k.strip()] = v.strip().strip('"').strip("'")

    api_key = env_vars.get("X_API_KEY") or os.environ.get("X_API_KEY")
    api_secret = env_vars.get("X_API_SECRET") or os.environ.get("X_API_SECRET")
    access_token = env_vars.get("X_ACCESS_TOKEN") or os.environ.get("X_ACCESS_TOKEN")
    access_secret = env_vars.get("X_ACCESS_SECRET") or os.environ.get("X_ACCESS_SECRET")

    if not all([api_key, api_secret, access_token, access_secret]):
        print("❌ X APIキーが設定されていません")
        print("   .env ファイルに以下を設定してください:")
        print("   X_API_KEY=xxx")
        print("   X_API_SECRET=xxx")
        print("   X_ACCESS_TOKEN=xxx")
        print("   X_ACCESS_SECRET=xxx")
        return None

    bearer_token = env_vars.get("X_BEARER_TOKEN") or os.environ.get("X_BEARER_TOKEN")

    client = tweepy.Client(
        bearer_token=bearer_token,
        consumer_key=api_key,
        consumer_secret=api_secret,
        access_token=access_token,
        access_token_secret=access_secret
    )
    # 画像 upload 用に v1.1 API も attach (tweepy.Client は media_upload を持たない)
    try:
        auth = tweepy.OAuth1UserHandler(api_key, api_secret, access_token, access_secret)
        v1_api = tweepy.API(auth)
        client._v1_api = v1_api  # 画像 upload に使う
    except Exception as e:
        print(f"  ℹ️ V1 API 初期化失敗(画像投稿無効): {e}")
        client._v1_api = None

    # 🆕 Cloudflare bot 判定回避 (#47): create_tweet (write/POST) が 403 "Just a moment"
    # (Cloudflare JS チャレンジ HTML) でブロックされる事象。read(GET)は通るが write(POST)が
    # ブロックされる = tweepy デフォルトの User-Agent (python-requests) が bot 判定される。
    # requests session にブラウザ風 UA を設定して通過を試みる。
    try:
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
        if getattr(client, "session", None) is not None:
            client.session.headers["User-Agent"] = ua
        if getattr(client, "_v1_api", None) is not None and getattr(client._v1_api, "session", None) is not None:
            client._v1_api.session.headers["User-Agent"] = ua
    except Exception as e:
        print(f"  ℹ️ User-Agent 設定スキップ: {e}")

    return client


def x_weighted_len(text):
    """X APIの文字数カウント（日本語/絵文字=2, ASCII=1）"""
    count = 0
    for c in text:
        count += 2 if ord(c) > 127 else 1
    return count


def _post_history_paths():
    """投稿履歴ファイルパス(優先順)

    設計 (2026-05-25 明文化):
    - docs/data/.post_history.json: git tracked (source of truth, CI が commit)
    - .post_history.json (root): .gitignore 対象 (local 作業用バックアップ)

    両方に書き込むのは、新規 clone 直後など docs/data/ が無い環境での
    フォールバック動作のため。読み込みは docs/data/ 優先で converge する。
    """
    repo_root = os.path.dirname(__file__)
    return [
        os.path.join(repo_root, "docs", "data", ".post_history.json"),  # primary
        os.path.join(repo_root, ".post_history.json"),                   # local fallback
    ]


def _load_post_history():
    """投稿履歴を読み込む。docs/data/ 配下優先、なければローカル fallback。"""
    for p in _post_history_paths():
        if os.path.exists(p):
            try:
                with open(p, 'r') as f:
                    return json.load(f)
            except (json.JSONDecodeError, IOError):
                continue
    return {}


def _save_post_history(history):
    """投稿履歴を保存。docs/data/ を primary (git source of truth)、
    ローカル fallback (.post_history.json) も同期書込で常に最新化。"""
    paths = _post_history_paths()
    primary = paths[0]
    try:
        os.makedirs(os.path.dirname(primary), exist_ok=True)
    except Exception:
        pass
    for p in paths:
        try:
            with open(p, 'w') as f:
                json.dump(history, f, indent=2)
        except Exception:
            pass


def race_recently_posted(race_id, hours=18):
    """race_id が直近 N 時間以内に投稿されているか。

    weekday/morning/evening の slot 間で同レース連発を回避するために使う。
    """
    if not race_id:
        return False
    history = _load_post_history()
    key = f"race:{race_id}"
    if key not in history:
        return False
    last_ts = history[key]
    try:
        elapsed = now_jst().timestamp() - float(last_ts)
        return elapsed < hours * 3600
    except (TypeError, ValueError):
        return False


def _record_threads_post(post_ids, meta):
    """#131: Threads 投稿の id と型をサイドカーに追記する。

    後日 scripts/collect_threads_insights.py が各 id の閲覧数・いいね等を取得し、
    「どの型 (ability_gap / minimal / upset / transparency / chu_value / confidence)
    が読まれるか」を実データで判定するための土台。DB でなくテキスト sidecar に
    書くのは #70/#101 の clobber 回避。
    """
    path = os.path.join("docs", "data", "threads_posts.json")
    rec = []
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            rec = []
    now = now_jst().isoformat()
    for i, pid in enumerate(post_ids):
        rec.append({
            "post_id": pid,
            "posted_at": now,
            "slot": meta.get("slot", ""),
            "pattern": meta.get("pattern", ""),
            "race_id": meta.get("race_id", ""),
            "race_name": meta.get("race_name", ""),
            "chunk": i,
            "chars": meta.get("chars", 0),
        })
    rec = rec[-500:]          # 直近500件だけ保持
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    print(f"  📈 Threads投稿を記録: {len(post_ids)}件 (型={meta.get('pattern','-')})")


def post_thread(client, tweets, dry_run=False, threads_client=None, race_id=None,
                image_paths=None, threads_override=None, threads_meta=None):
    """ツイートのリスト（スレッド）をX + Threadsに投稿（重複チェック付き）

    Args:
        race_id: 任意。指定すると `race:<id>` キーで履歴に記録し、
                 同じ race_id が直近24h で投稿済みなら skip する。
        image_paths: 各ツイートに添付する画像パスのリスト(同 index で対応)。
                     例: [None, "chart1.png", None] = ツイート2にだけ画像。
                     画像は X API v1.1 で upload → media_id 取得 → create_tweet。
    """
    import hashlib

    _pending_history = None   # #150: 投稿成功後に保存する履歴 (失敗時は焼かない)

    # ─── 重複投稿チェック ───
    # 全ツイートの内容をハッシュ化（先頭だけでなく全文）
    content_key = hashlib.md5("||".join(tweets).encode()).hexdigest()[:16]

    # 投稿履歴ファイル
    history_path, local_history_path = _post_history_paths()

    if not dry_run:
        try:
            now_ts = now_jst().timestamp()
            history = _load_post_history()

            # race_id ベース dedup は廃止 (同レース別 angle の投稿は OK)。
            # 同レース短時間ベタ重複は content_key (本文ハッシュ) で十分防げる。

            # 24時間以内に同じハッシュがあればスキップ (本文重複のみ防御)
            if content_key in history:
                last_ts = history[content_key]
                elapsed = now_ts - last_ts
                if elapsed < 86400:  # 24時間
                    elapsed_min = int(elapsed / 60)
                    hrs = elapsed_min // 60
                    mins = elapsed_min % 60
                    print(f"⚠️ 重複検出: 同じ内容が{hrs}時間{mins}分前に投稿済み → スキップ")
                    print(f"  ハッシュ: {content_key}")
                    return []

            # X APIでも直近ツイートと比較（二重ガード）
            if client and HAS_TWEEPY:
                try:
                    me = client.get_me()
                    if me and me.data:
                        recent = client.get_users_tweets(
                            me.data.id, max_results=10,
                            tweet_fields=["created_at"]
                        )
                        if recent and recent.data:
                            # 結果ツイート (📊 印別着順 系) はスレッド先頭が常に
                            # 「📊 N/M AI予想 印別着順 + 📍京都11R...」で同じになる問題があった。
                            # → 京都だけ投稿した hit_flash と、全 3R+集計 を投稿する results が
                            #    tweets[0] / tweets[1] 一致で重複と誤判定されていた (PR #88 で修正)。
                            # v3 (2026-05-25): 集計ツイートが見つからない場合の tweets[1] フォールバックを
                            # 削除。tweets[1] は別レース構成で同じ内容になり得るため、旧バグ復活リスクあり。
                            # → 集計ツイート未検出時は API 重複チェック自体をスキップし、
                            #   local history dict (race:{id} キー) のみで重複判定する。
                            check_tweet = None
                            for t in tweets:
                                if "集計" in t and ("◎の戦績" in t or "印馬の" in t):
                                    check_tweet = t
                                    break
                            if check_tweet is None:
                                # 集計ツイートなし = X API 重複チェック対象外。
                                # 通常の morning/weekday/evening 投稿等はこちらに該当。
                                # local history-based dedup (content_key / race:{id}) が継続して効く。
                                pass
                            else:
                                first_chunk = check_tweet[:80].strip()
                                if len(first_chunk) >= 30:
                                    for t in recent.data:
                                        if first_chunk in t.text:
                                            print(f"⚠️ 重複検出（X API）: 同じ内容が既に投稿済み → スキップ")
                                            print(f"  既存ツイート: {t.text[:80]}...")
                                            return []
                except Exception as api_err:
                    err_type = type(api_err).__name__
                    detail = ""
                    if hasattr(api_err, 'response') and api_err.response is not None:
                        try:
                            detail = f" | response: {api_err.response.text[:300]}"
                        except Exception:
                            pass
                    print(f"  ℹ️ X API重複チェックスキップ [{err_type}]: {api_err}{detail}")

            # 投稿履歴を記録（古いエントリは削除: 7日超）
            history = {k: v for k, v in history.items()
                       if isinstance(v, (int, float)) and (now_ts - v) < 604800}
            history[content_key] = now_ts
            # race_id を指定された場合は race:<id> キーも記録
            # → 別 mode/別 hash で同じレースを 24h以内に再投稿することを防ぐ
            if race_id:
                history[f"race:{race_id}"] = now_ts

            # #150: ここでは **まだ保存しない**。旧実装は投稿ループの前に
            # 保存していたため、X/Threads が両方落ちた日に「投稿していないのに
            # ハッシュだけ焼かれ、同じ本文の再投稿が24時間ブロックされる」状態に
            # なっていた。実際に投稿できてから保存する (下の _commit_history)。
            _pending_history = history

        except Exception as e:
            print(f"⚠️ 重複チェックエラー（続行）: {e}")

    tweet_ids = []
    parent_id = None

    for i, text in enumerate(tweets):
        wlen = x_weighted_len(text)
        if dry_run:
            label = "ツイート" if i == 0 else f"└ リプライ{i}"
            print(f"\n📝 {label} ({len(text)}文字 / X:{wlen}):")
            print(f"{'─'*40}")
            print(text)
            print(f"{'─'*40}")
            tweet_ids.append(f"dry-run-{i}")
        else:
            if wlen > 280:
                print(f"  ⚠️ ツイート{i+1}が{wlen}文字（上限280）。短縮が必要です。")
            try:
                kwargs = {"text": text}
                if parent_id:
                    kwargs["in_reply_to_tweet_id"] = parent_id
                # 画像添付 (image_paths が指定されていれば該当 index の画像を upload)
                if image_paths and i < len(image_paths) and image_paths[i]:
                    img_path = image_paths[i]
                    v1_api = getattr(client, '_v1_api', None)
                    if v1_api and os.path.exists(img_path):
                        try:
                            media = v1_api.media_upload(img_path)
                            kwargs["media_ids"] = [media.media_id]
                            print(f"  📷 画像 upload 完了 ({img_path})")
                        except Exception as me:
                            print(f"  ⚠️ 画像 upload 失敗: {me} (text のみで投稿)")
                result = client.create_tweet(**kwargs)
                tid = result.data["id"]
                tweet_ids.append(tid)
                parent_id = tid
                print(f"  ✅ X投稿完了 (ID: {tid}, X:{wlen}文字)")
            except Exception as e:
                # 詳細ロギング (2026-05-25): tweepy 例外から full response を抽出
                # 旧: "X投稿失敗: 403 Forbidden" だけで原因不明だった
                err_type = type(e).__name__
                err_msg = str(e)
                detail = ""
                # tweepy.errors.HTTPException 系は response 属性を持つ
                if hasattr(e, 'response') and e.response is not None:
                    try:
                        body = e.response.text[:500]
                        detail = f" | response: {body}"
                    except Exception:
                        pass
                # tweepy.errors.TweepyException の api_errors / api_codes も拾う
                if hasattr(e, 'api_errors'):
                    detail += f" | api_errors: {e.api_errors}"
                if hasattr(e, 'api_codes'):
                    detail += f" | api_codes: {e.api_codes}"
                print(f"  ❌ X投稿失敗 [{err_type}]: {err_msg}{detail}")
                # 403 の特殊ヒント
                if "403" in err_msg or err_type == "Forbidden":
                    print(f"     ヒント: X API tier 制限 / token 失効 / 重複コンテンツ / アカウント制限 のいずれか")
                    print(f"     確認: https://developer.x.com/en/portal/dashboard")
                break

    # Threads にも同時投稿 — #103: 1投稿に潰さず 500字チャンクの reply chain で全文送る
    if threads_client:
        # #122: threads_override が渡された場合は X 用スレッドでなくそちらを投稿する
        # (Threads は 1投稿完結・型ローテーションの専用コンポーザ)
        _tids = post_threads_thread(threads_client, threads_override or tweets, dry_run=dry_run)
        # #131: 投稿IDと型を記録 — 後から「どの型が読まれたか」を計測するため。
        # これが無いと投稿の効果を一切測れない (予想精度は検証済みだが配信効果は未計測)。
        if _tids and not dry_run:
            try:
                _record_threads_post(_tids, threads_meta or {})
            except Exception as _e:
                print(f"  ⚠️ Threads投稿記録に失敗(非致命): {_e}")

    # #146: 1本でも実際に投稿できたら、保持中の lock を「確定」させる。
    # これを通らなかった slot は release_unposted_slots() で自動解放される。
    _delivered = bool(tweet_ids) or bool(locals().get('_tids'))
    if not dry_run and _delivered:
        for _s in list(_HELD_SLOTS):
            mark_slot_posted(_s)
        # #150: 投稿できた時だけ本文ハッシュを焼く
        if _pending_history is not None:
            try:
                _save_post_history(_pending_history)
            except Exception as _e:
                print(f"⚠️ 投稿履歴の保存に失敗(非致命): {_e}")
    elif not dry_run:
        print("❌ X・Threads とも1本も投稿できなかった (履歴・lock は確定させない)")

    return tweet_ids


def post_tweet(client, text, reply_to=None, dry_run=False, threads_client=None, race_id=None,
               threads_meta=None):
    """単一ツイートまたは自動分割して投稿（X + Threads同時）

    race_id を指定すると、post_thread の race-id ベース dedup を有効化する。
    threads_meta: Threads 投稿の計測メタ (#131/#150)。付けないと slot 不明で記録され、
      「どの時間帯・どの型が読まれたか」を後から比較できない
      (実測: 記録40件中37件が型なし = 平日投稿が全部計測不能だった)。
    """
    if isinstance(text, list):
        return post_thread(client, text, dry_run=dry_run, threads_client=threads_client,
                           race_id=race_id, threads_meta=threads_meta)
    return post_thread(client, [text], dry_run=dry_run, threads_client=threads_client,
                       race_id=race_id, threads_meta=threads_meta)


def _fetch_predictions_from_pages(date_str):
    """GitHub PagesのJSONから予測データを取得（ローカルDBフォールバック用）

    Actions側のDBで生成された予測をそのまま使うことで、
    ダッシュボードとX投稿の印が一致するようにする。
    """
    import requests as req
    url = f"https://raw.githubusercontent.com/daiki0726m-oss/equinox-lab/main/docs/data/predictions_{date_str}.json"
    try:
        resp = req.get(url, timeout=15)
        if resp.status_code != 200:
            print(f"  ❌ GitHub Pages JSON取得失敗: {resp.status_code}")
            return []

        data = resp.json()
        venues = data.get('venues', {})
        result = []

        for venue_name, races in venues.items():
            for race in races:
                horses = race.get('horses', [])
                # predictions_jsonの形式に変換
                preds_list = []
                for h in horses:
                    preds_list.append({
                        'horse_number': h.get('horse_number', 0),
                        'horse_name': h.get('horse_name', ''),
                        'mark': h.get('mark', ''),
                        'pred_win_pct': h.get('pred_win_pct', 0),
                        # #95: 表示用シャープ化勝率も引き継ぐ (旧cacheは未定義→pred_win_pct継承)
                        'pred_win_display_pct': h.get('pred_win_display_pct', h.get('pred_win_pct', 0)),
                        'pred_top3_pct': h.get('pred_top3_pct', 0),
                        'odds_win': h.get('odds_win', 0),
                        'popularity': h.get('popularity', 0),
                        'si_avg': h.get('si_avg', 0),
                        # #169: 点数表の内訳と同じ指数 (V2d) を Threads の「スピード指数」に渡す。
                        # キーがある時だけ渡す (無い = 内訳も旧指数 → si_avg を使う)
                        **{k: h[k] for k in ('si_avg_v', 'si_latest_v') if k in h},
                        # #175: 影の印と印に使った点数表 (この経路で投稿した日も posted_marks に凍結するため)
                        **{k: h[k] for k in ('mark_shadow', 'sc_model', 'sc_ver') if k in h},
                        'jockey_name': h.get('jockey_name', ''),
                    })

                # DB行と同じキー名のdictを作成
                # v4 (2026-05-25): should_bet も伝播して投稿対象選定で利用
                race_dict = {
                    'race_id': race.get('race_id', ''),
                    'race_name': race.get('race_name', ''),
                    'venue': race.get('venue', venue_name),
                    'distance': race.get('distance', 0),
                    'surface': race.get('surface', ''),
                    'track_condition': race.get('track_condition', ''),
                    'grade': race.get('grade', ''),
                    'race_number': race.get('race_number', 0),
                    'start_time': race.get('start_time', ''),
                    'predictions_json': json.dumps(preds_list, ensure_ascii=False),
                    'all_bets_json': json.dumps(race.get('all_bets', {}), ensure_ascii=False),
                    'confidence': race.get('confidence', 'C'),
                    'should_bet': 1 if race.get('should_bet') else 0,
                }
                result.append(race_dict)

        print(f"  ✅ GitHub Pagesから{len(result)}レースの予測を取得")
        return result
    except Exception as e:
        print(f"  ❌ GitHub Pages JSON取得エラー: {e}")
        return []


# ─── レース当日: メインレース予想 ───
def cmd_predict(args):
    """レース前の買い目公開ツイート（11R + 信頼度S/A）

    🛡 時間ガード (2026-05-23 追加):
    post_predict は朝の予想公開専用。GAS や workflow_dispatch で誤発火された場合、
    レース終了後に「予想」が投稿される事故が発生した (5/23 16:33 JST)。
    対象日のメインレース(11R)の発走時刻を過ぎている場合は投稿せず即座にスキップ。

    🔒 atomic lock (#41, 2026-06-07): 同じ日の post_predict は何回 trigger されても 1 回のみ。
    """
    date_str = args.date
    dt = datetime.strptime(date_str, "%Y%m%d")

    # ─── 🛡 ハード上限ガード (#69, 2026-06-15): 午後の予想再投稿を完全遮断 ───
    # 6/14 宝塚記念で 15:05 JST (発走35分前) に予想5連スレッドが再投稿される事故。
    # 真因: #45 で「11時以降全スキップ」を撤廃し「発走済みレースを個別除外」に変更
    #   → 未発走の午後レース (宝塚 15:40) は除外されず、午後でも投稿されてしまった。
    # atomic lock も #68 の gz-push 遅延で後続 run に見えず素通り。
    # → post_predict は「朝のコンテンツ投下」専用。当日 12:00 JST を過ぎたら
    #   ロック状態に依存せず即 exit。SKIP_TIME_GUARD=1 で緊急 override 可。
    if (os.environ.get('SKIP_TIME_GUARD') != '1'
            and now_jst().strftime("%Y%m%d") == date_str
            and now_jst().hour >= 12):
        print(f"⏭️ [post_predict] {now_jst().strftime('%H:%M JST')} は上限 12:00 を超過 "
              f"→ 午後の予想再投稿を遮断 (#69)。override: SKIP_TIME_GUARD=1")
        return

    # ─── 🛡 下限ガード (#172, 2026-11-06): 予想の確定 (9:30) より前に投稿しない ───
    # 確定前は 9:00 の odds_flash が予想を作り直しうる。先に投稿すると、投稿した印 (凍結) と
    # 確定した予想が別物になる (投稿したレースは以後作り直されない #169)。投稿 = 確定と同時。
    # GAS の時刻トリガー (1時間の幅で発火) が 9:0x に来た時など。lock を取る前に返すので、
    # 次の cron (9:30/9:50)・runner・watchdog がそのまま投稿できる。
    from race_utils import prediction_lock_passed, PREDICTION_LOCK_LABEL
    if (os.environ.get('SKIP_TIME_GUARD') != '1'
            and now_jst().strftime("%Y%m%d") == date_str
            and not prediction_lock_passed(now_jst())):
        print(f"⏭️ [post_predict] {now_jst().strftime('%H:%M JST')} は予想の確定 "
              f"({PREDICTION_LOCK_LABEL}) より前 → 投稿しない (#172)。override: SKIP_TIME_GUARD=1")
        return

    _acquire_or_exit('post_predict', post_date=date_str)
    weekday = ["月", "火", "水", "木", "金", "土", "日"][dt.weekday()]
    date_label = f"{dt.month}/{dt.day}({weekday})"
    date_hyphen = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"

    # ─── 🛡 時間ガード (#45 改): レース後の予想投稿を防ぐ ───
    # 旧版は「当日11時以降は全スキップ」だったが粗すぎた (11時前でも午前の発走済み
    # レースを投稿し、11時以降は未発走の午後レースも投稿不能になる)。
    # → 時刻ベースの全体スキップを廃止し、後段で「発走済みレースを個別に除外」する
    #   方式に変更 (下記 _not_started フィルタ)。これにより常に「未発走レースのみ」
    #   を投稿し、過ぎたレースは出さない。
    all_races = []

    # まずローカルDBから取得 (should_bet も含めて取得)
    with get_db() as conn:
        all_races = conn.execute("""
            SELECT ra.race_id, ra.race_name, ra.venue, ra.distance, ra.surface,
                   ra.track_condition, ra.grade, ra.race_number, ra.start_time,
                   pc.predictions_json, pc.all_bets_json, pc.confidence, pc.should_bet,
                   pc.created_at AS pc_created_at
            FROM races ra
            JOIN predictions_cache pc ON ra.race_id = pc.race_id
            WHERE (ra.race_date = ? OR ra.race_date = ?)
            ORDER BY ra.venue, ra.race_number
        """, (date_str, date_hyphen)).fetchall()

    # ローカルDBにない場合 → GitHub PagesのJSONからフォールバック取得
    if not all_races:
        print(f"📡 ローカルDBに予測なし → GitHub Pages JSONから取得...")
        all_races = _fetch_predictions_from_pages(date_str)

    if not all_races:
        print(f"❌ {date_str} の予測データがありません")
        return

    # DB由来 (sqlite3.Row) と JSON由来 (dict) が混在しうる。以降 .get()/[] を一貫して
    # 使えるよう dict に統一する。
    # (2026-05-30 #38: sqlite3.Row は .get() を持たず cmd_predict が AttributeError で
    #  全 post_predict 投稿が落ちていた。dict 化で両経路を安全に統一)
    all_races = [dict(r) for r in all_races]

    # 投稿対象の選定は _select_target_races に集約 (#39: 予想と結果で同一ロジックを共有)。
    # 対象 = 11R(全会場) + 注目 S/A(should_bet優先で最大3件)。post_predict は
    # 「投資推奨」でなく「AI 注目馬コンテンツ」なので confidence S/A を選定基準にする。
    target_races = _select_target_races(all_races)
    # 🆕 発走済みレースを除外 (#45): 現在時刻を過ぎたレースは「過ぎたレース」として投稿しない。
    # start_time(HH:MM)が現在時刻より前なら発走済み。当日のみ適用(過去日付の再投稿は対象外)。
    if now_jst().strftime("%Y%m%d") == date_str:
        _now = now_jst()
        def _not_started(r):
            st = (r.get("start_time") or "").strip()
            if ":" not in st:
                return True  # 発走時刻不明は安全側で残す
            try:
                hh, mm = map(int, st.split(":")[:2])
                return (hh, mm) > (_now.hour, _now.minute)
            except Exception:
                return True
        _b = len(target_races)
        target_races = [r for r in target_races if _not_started(r)]
        if _b != len(target_races):
            print(f"⏭️ 発走済み {_b - len(target_races)}レースを除外 (過ぎたレースは投稿しない / 現在 {_now.strftime('%H:%M')})")
    target_ids = {_race_key(r) for r in target_races}

    if not target_races:
        print(f"❌ 投稿対象レースがありません")
        return

    print(f"🏇 {date_label} 投稿対象: {len(target_races)}レース")
    print(f"   (11R: {sum(1 for r in target_races if r['race_number']==11)}件 / "
          f"注目(S/A): {sum(1 for r in target_races if r['confidence'] in ('S','A') and r['race_number']!=11)}件)\n")

    # ── ツイート1: サマリー ──
    main_races = [r for r in target_races if r['race_number'] == 11]
    s_races = [r for r in target_races if r['confidence'] in ('S', 'A') and r['race_number'] != 11]

    t1 = f"🧠 AI競馬予想 {date_label}\n\n"

    # メインレースの◎
    for race in main_races:
        preds = json.loads(race['predictions_json']) if race['predictions_json'] else []
        honmei = next((p for p in preds if p.get('mark') == '◎'), None)
        if not honmei and preds:
            honmei = sorted(preds, key=lambda x: x.get('pred_win_pct', 0), reverse=True)[0]
        grade = f" [{race['grade']}]" if race['grade'] else ""
        t1 += f"📍{race['venue']}11R {race['race_name']}{grade}\n"
        if honmei:
            # 「◎ 5番 馬名」形式で fact_check の馬名/馬番検出を確実に通す
            t1 += f"  ◎ {honmei.get('horse_number',0)}番 {honmei.get('horse_name','?')}\n"

    # #97: 高信頼カウントは 11R を含む全対象レースで数える (スレッド内の⭐/🔥の
    # 実数と一致させる — 旧実装は 11R を除外しており「6件」なのに⭐が7個等のズレ)
    _high_conf_n = sum(1 for r in target_races if r['confidence'] in ('S', 'A'))
    if _high_conf_n:
        t1 += f"\n🔥 AI高信頼レース: {_high_conf_n}件\n"

    t1 += f"\nAI印は🧵↓で事前公開\n"
    t1 += f"{data_credit(short=True)}\n"
    t1 += "#AI競馬 #競馬予想"

    # ── ツイート2以降: 各レースの印 ──
    bet_tweets = []
    # #97: 実際に投稿した印のスナップショット (結果投稿はこれだけを読む)。
    # 旧実装は結果側が cache/JSON の「現在の印」を読み直すため、日中に cache が
    # 再生成されると朝の予想と別の印で採点される事故が起きた (6/28 函館記念で実発生)。
    _posted_marks = {}
    _posted_shadow = {}     # #175: 影の印 (サイドカーの "shadow" キー。既存の読み手は "races" だけ読む)
    try:
        from volatility import compute_race_upset_history as _upset_hist
    except Exception:
        _upset_hist = None

    for race in target_races:
        preds = json.loads(race['predictions_json']) if race['predictions_json'] else []

        # 印を全て取得。#143: △が2頭あるので dict でなく順序リストで扱う
        marked_list = marked_in_order(preds)
        marks = {}
        for p in marked_list:
            marks.setdefault(p['mark'], p)      # 旧コード互換 (代表1頭)
        if not marked_list and preds:
            sorted_p = sorted(preds, key=lambda x: x.get('pred_win_pct', 0), reverse=True)
            for i, mk in enumerate(['◎', '○', '▲', '△', '△', '☆', '注']):
                if i < len(sorted_p):
                    sorted_p[i] = dict(sorted_p[i], mark=mk)
                    marked_list.append(sorted_p[i])
                    marks.setdefault(mk, sorted_p[i])

        grade = f" [{race['grade']}]" if race['grade'] else ""
        # 信頼度アルファベット表記に戻す (2026-05-24 v4)
        conf_emoji = "🔥" if race['confidence'] == 'S' else "⭐" if race['confidence'] == 'A' else "📊"
        is_main = "メイン" if race['race_number'] == 11 else ""

        t = f"{conf_emoji} {race['venue']}{race['race_number']}R {race['race_name']}{grade}"
        t += f" {is_main}\n" if is_main else "\n"
        # #163: 見出しの下には何も足さない。📐 (頭数別の捕捉率 #151) と、その代わりに一度入れた
        # 💴 (◎の期待値) の行は、どちらもユーザー判断で投稿から外した (期待値はダッシュボードだけ)。
        t += "\n"

        # 印（全て表示)— 「{mark} {番号}番 {馬名}」形式で fact_check に確実に通す
        # #100: 注 (妙味longshot) はオッズを併記 — 「夢の配当枠」であることを
        # 数字で示す (回収期待は主張しない: OOS検証で単勝78%/複勝71% #100)
        for p in marked_list:           # #143: △2頭を両方出す
            mk = p['mark']
            if p:
                # #150: 印が7つに増え、⚡荒れ度/💡能力値の1行が272字予算から
                # silent drop していた (実測 8/35レース)。マーク直後の空白を詰めて
                # 7字ぶんの余白を作る (fact_check の「N番 カナ」判定は維持)。
                if mk == '注' and (p.get('odds_win') or 0) >= 7:
                    t += f"{mk}{p.get('horse_number',0)}番 {p.get('horse_name','?')}（想定単{p.get('odds_win'):.0f}倍）\n"
                else:
                    t += f"{mk}{p.get('horse_number',0)}番 {p.get('horse_name','?')}\n"

        # ── #102: 追加情報 (⚡荒れ度/穴注意/💡能力) は X の280字予算内で優先度順に追記 ──
        # (無条件追記だと6印+⚡2行+穴+💡で350字超になり X が投稿拒否する — 実測350字)
        def _xw(s):
            return sum(2 if ord(ch) > 127 else 1 for ch in s)
        _extras = []
        if _upset_hist is not None:
            try:
                _rd = race.get('race_date') or f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
                uh = _upset_hist(race.get('race_name', ''), _rd)
                if uh and uh['label'] in ('荒れやすい', '紐荒れ'):
                    # 荒れ=分布の尻尾が太る (1人気が最弱ではない #96/#100) → 軸は維持し
                    # カバーを広げるのが正しい含意。レース固有の実測を根拠に添える (#94)。
                    # #114: 行を短縮 — 旧76字は印6行の長い日に272字予算から silent drop
                    # していた (七夕賞2026 で実発生、290>272)。紐荒れ型も⚡対象に。
                    _tag = '荒れ傾向' if uh['label'] == '荒れやすい' else '紐荒れ型'
                    # #148: marks は印をキーにした dict なので、#143 で2頭になった
                    # △ の片方が集合に入らず、**すでに印を打った馬を「印の外の穴」として
                    # 名指しする**自己矛盾が起きていた (同一ツイート内で
                    # 「△11番 リジル」と「穴注意: リジル」が並ぶ)。
                    # 同関数内の marked_list (順序リスト) を使えば全頭が入る。
                    _marked = {p.get('horse_number') for p in marked_list}
                    # #150: 上限を 30倍に (注と同じ #114 の band)。上限なしだと
                    # pred_top3×オッズ の最大化が深い大穴に吸われ、実際に
                    # 「穴注意: ○○（想定単347倍）」のような非現実的な推奨が出ていた。
                    # OOS実測 (#114): 上限なし=複勝7.4%/単勝ROI72円 に対し
                    # 7-30倍=複勝19.7%/単勝ROI91円。深い大穴は favorite-longshot bias
                    # で構造的に過剰人気 (#58/#100)。
                    # #170: 取消と分かっている馬は候補にしない (💡能力値1位と同じ判定)。
                    # 取消が API の番兵 (-3.0倍/9999人気) でしか分からない時、cache の odds_win は
                    # 推定値 (0.8/勝率) になり 7-30倍に入りうる。
                    from race_utils import is_scratched_horse as _isscr
                    _cands = [q for q in preds
                              if q.get('horse_number') not in _marked
                              and not _isscr(q)
                              and 7 <= (q.get('odds_win') or 0) < 30]
                    _v = max(_cands, key=lambda q: (q.get('pred_top3_pct') or 0) * (q.get('odds_win') or 0)) if _cands else None
                    if _v and (_v.get('pred_top3_pct') or 0) > 0:
                        # 統合1行 (⚡タグ+実利の穴馬)。分割2行は272字予算に入らない日が多い
                        _extras.append(f"\n⚡{_tag}・穴注意: {_v.get('horse_name','?')}"
                                       f"（想定単{_v.get('odds_win'):.0f}倍）\n")
                    else:
                        _extras.append(f"\n⚡{_tag}: 勝ち馬平均{uh['avg_win_pop']:.0f}人気"
                                       f"/二桁人気馬券内{uh['big_rate']*100:.0f}%\n")
                elif uh and uh['label'] == '堅い':
                    _extras.append(f"\n🔒過去{uh['n']}年は堅め (勝ち馬平均{uh['avg_win_pop']:.0f}人気)\n")
            except Exception:
                pass
        # #98: AI独自視点 (人気非依存の能力モデル) — 能力上位なのに人気薄の時のみ
        try:
            # #169: 取消馬は名指ししない (取消馬は人気=頭数で来るので「想定15人気」の
            # 能力値1位として出る条件を満たしてしまう。11/01 東京7R 11番で再現)。
            # 予測時に分かった取消は cache の scratched、その後に分かった取消は
            # 番兵 9999人気 で拾う (#171: 999.9倍だけでは取消にしない)。
            # #170: 判定は race_utils.is_scratched_horse に一本化 (Threads の能力値ランキングと同じ)
            from race_utils import is_scratched_horse as _isscr2, field_popularities as _fpops
            _by_ab = sorted((q for q in preds if (q.get('ability_score') or 0) > 0
                             and not _isscr2(q)),
                            key=lambda q: -(q.get('ability_score') or 0))
            if _by_ab:
                _ab_top = _by_ab[0]
                # #170 手直し: 能力1位を出走馬で選ぶので、比べる人気も出走馬の中で数える
                # (取消馬が中位人気の番兵時代のレースで、人気を1つ以上低く言わないように)
                _ab_pop = _fpops(preds).get(_ab_top.get('horse_number'),
                                            _ab_top.get('popularity') or 0)
                if _ab_pop >= 5:
                    # #150: 印が7つに増えた分だけ文字数予算が厳しく、この行が
                    # 13レース中3レースで落ちていた。オッズ非依存の独自視点 (#98) は
                    # 数少ない差別化要素なので、文言を詰めて載る確率を上げる。
                    _extras.append(f"\n💡AI能力値1位 {_ab_top.get('horse_name','?')}"
                                   f"(想定{_ab_pop}人気)\n")
        except Exception:
            pass
        _dropped = []
        for _ex in _extras:
            if _xw(t) + _xw(_ex) <= 272:  # ハッシュタグ等の余白を8字残す
                t += _ex
            else:
                _dropped.append(_ex.strip())
        if _dropped:
            # #150: 旧実装は黙って捨てていたため「⚡を実装したのに配信されない」
            # (#114) が繰り返し起きた。落ちたことをログに残し、回帰を検知できるようにする。
            print(f"   ℹ️ 字数予算({_xw(t)}/272)で補足を{len(_dropped)}件ドロップ: "
                  + " / ".join(x[:24] for x in _dropped))

        # 投稿する印を記録 (dry-run でも収集、保存は投稿成功時のみ)
        rid = race.get('race_id')
        if rid:
            _posted_marks[rid] = [
                {'mark': _p['mark'], 'horse_number': _p.get('horse_number', 0),
                 'horse_name': _p.get('horse_name', ''),
                 # #99: 投稿時点のオッズ/人気を不変記録 (事後の refresh で汚染されない
                 # 検証用スナップショット — バックテストの look-ahead 汚染の再発防止)
                 'odds_win_at_post': _p.get('odds_win', 0),
                 'popularity_at_post': _p.get('popularity', 0)}
                for _p in marked_list          # #143: △2頭を両方記録
            ]
            # #175: 影の印 (印に使わなかった方の点数表で選んだ5頭) も投稿時点で凍結する。
            # 毎週の比較 (scorecard_shadow_report) が、投稿したレースでも同じ時点の印で並べられるように
            _shadow = [{'mark': _p.get('mark_shadow'), 'horse_number': _p.get('horse_number', 0)}
                       for _p in preds if _p.get('mark_shadow')]
            if _shadow:
                _posted_shadow[rid] = {'sc_model': next((_p.get('sc_model') for _p in preds
                                                         if _p.get('sc_model')), ''),
                                       # #187: 点数表ファイルの版 (作り直した後の比較を混ぜない)
                                       'sc_ver': next((_p.get('sc_ver') for _p in preds
                                                       if _p.get('sc_ver')), ''),
                                       'marks': _shadow}

        bet_tweets.append(t)

    # ── 最終ツイート: CTA ──
    t_last = f"📊 以上 {date_label} のAI予想印です\n\n"
    t_last += f"全{len(target_races)}レースの印を\n"
    t_last += f"レース前に事前公開しています\n\n"
    # #115: 透明性を前面に (収益化の核 = 「凍結記録・後出しなし」の信頼)
    t_last += "📌 印は投稿時点で凍結記録\n(削除・後出し・的中だけ自慢なし)\n\n"
    t_last += "結果は夕方に速報します🎯\n\n"
    t_last += f"{data_credit()}\n"
    t_last += "#AI競馬 #競馬予想"

    # レース名ハッシュタグ（メインレース）
    for race in main_races[:2]:
        if race['grade']:
            tag = race['race_name'].replace(' ', '').replace('　', '')
            t_last += f" #{tag}"

    tweets = [t1] + bet_tweets + [t_last]

    # ファクトチェック（致命的な問題があれば投稿中止）
    for tw in tweets:
        if not fact_check_tweet(tw):
            print("🚫 ファクトチェック不合格のため投稿を中止します")
            return

    client = None
    threads_client = load_threads_client()
    if not args.dry_run:
        client = load_x_client()
        # #130 (2026-08-28): X が使えない時に return すると **Threads まで止まる**。
        # X はクレジット枯渇・tier 制限・Cloudflare 等で落ちることが実際に何度もあり
        # (#23/#47)、現在も投稿不能。片方が死んでももう片方は配信を続ける。
        if not client and not threads_client:
            print("❌ X も Threads も利用できないため投稿中止")
            return
        if not client:
            print("⚠️ X が利用不可 — Threads のみに投稿します")

    # #122: Threads は X スレッドの再チャンクでなく専用の1投稿完結型に切替。
    # チェーンは2投稿目以降が読まれず、6投稿×400字の記号の壁になっていた。
    # 主役レース (信頼度が最も高い、同点ならメイン) を1つ選び、型をローテーションする。
    _threads_override = None
    _threads_meta = None
    try:
        import threads_composer as _tc
        _rank = {'S': 0, 'A': 1, 'B': 2, 'C': 3, 'D': 4}
        # 主役は「重賞・特別 > 信頼度」の順 — 一般の関心は重賞に集まるので、
        # 平場の高信頼レースより G3 を看板にする方がリーチが取れる (#71 の媒体役割分担)。
        def _flagship_key(r):
            _rn = r.get('race_name') or ''
            # 障害・ジャンプは ML 学習データ外 (#95) かつ一般の関心も薄いので看板にしない
            from race_utils import is_jump_race as _isj   # #123: "新潟JS" 等も障害と判定
            _jump = 1 if _isj(_rn) else 0
            # 重賞 (G1-G3) > OP/L > 特別 > その他。看板は世間の関心が集まる格上を優先し、
            # 同格内でのみ信頼度で比べる (高信頼の平場が G3 を押しのけないように)。
            _g = (r.get('grade') or '').strip()
            if _g in ('G1', 'G2', 'G3'):
                _tier = 0
            elif _g in ('OP', 'L', 'リステッド'):
                _tier = 1
            elif _is_stakes_race(r):
                _tier = 2
            else:
                _tier = 3
            return (_jump, _tier,
                    _rank.get((r.get('confidence') or 'D'), 9),
                    -(r.get('race_number') or 0))
        _cands = sorted(target_races, key=_flagship_key)
        for _r in _cands:
            _r2 = dict(_r)
            # cmd_predict の race 行は印を predictions_json (文字列) で持つ。
            # JSON export 経路は 'horses' を持つ — 両方を吸収して正規化する。
            if not _r2.get('horses'):
                try:
                    _r2['horses'] = json.loads(_r2.get('predictions_json') or '[]')
                except Exception:
                    _r2['horses'] = []
            # #126: race_date は JSON export に含まれないため必ず補う
            # (course_records の look-ahead 遮断が race_date に依存する)
            if not _r2.get('race_date'):
                _r2['race_date'] = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
            if not _r2.get('upset_hist'):
                try:
                    from volatility import compute_race_upset_history as _uh
                    _r2['upset_hist'] = _uh(
                        _r2.get('race_name', ''),
                        _r2.get('race_date') or f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}")
                except Exception:
                    pass
            # #124: 「何で評価したか」を出すため、当コースの血統/騎手実績を引いて渡す
            _stats = None
            try:
                # #148: △ が抜けていたため、印を打った馬の一部に
                # コース実績が付かなかった (#143 で △ が2頭になった際の漏れ)
                _hns = [h.get('horse_number') for h in (_r2.get('horses') or [])
                        if h.get('mark') in ('◎', '○', '▲', '△', '☆', '注')]
                with get_db() as _conn:
                    _stats = _tc.course_records(_conn, _r2, _hns)
            except Exception as _se:
                print(f"   (コース実績の取得スキップ: {_se})")
            _pat, _txt = _tc.build_threads_predict_post(
                _r2, n_other_races=max(len(target_races) - 1, 0), date_str=date_str,
                stats=_stats)
            if _txt:
                _threads_override = [_txt]
                _threads_meta = {"slot": "post_predict", "pattern": _pat,
                                 "race_id": _r2.get("race_id", ""),
                                 "race_name": _r2.get("race_name", ""), "chars": len(_txt)}
                print(f"🧵 Threads: 1投稿完結 (パターン={_pat}, {len(_txt)}字)")
                break
    except Exception as _e:
        print(f"⚠️ Threads コンポーザ失敗 (X用チャンクにフォールバック): {_e}")

    _ids = post_thread(client, tweets, dry_run=args.dry_run, threads_client=threads_client,
                       threads_override=_threads_override, threads_meta=_threads_meta)

    # #150: 1本も配信できていないのに「投稿した」記録を残さない。
    # X は #130 時点で投稿不能、Threads も token 失効歴がある。両方落ちた日に
    # 記録だけが残ると: (1) raceday-health-guard が posted_marks の存在を見て
    # 「投稿済み」と誤認し12時のハード上限まで復旧しない、(2) 17:30 の結果投稿が
    # 一度も配信していないレースの結果を報告する (#46/#71 の絶対ルール違反)、
    # (3) seal で予測が凍結され --force でも作り直せない。
    _delivered = bool(_ids) or _slot_delivered('post_predict')
    if not args.dry_run and not _delivered:
        print("🚫 配信ゼロのため posted_at / サイドカー / seal は書かない (次の実行で再試行可能)")
        return

    # 🆕 投稿したレースを記録 (#46): 結果投稿はこの posted_at のレースのみ報告する。
    # 「予想投稿したレース = 結果投稿するレース」を物理保証。発走済み除外(#45)で予想を
    # 絞った場合でも、結果が _select_target_races の再計算で予想していないレースまで
    # 報告する事故を根絶する (target_races は発走済み除外後の実投稿レース)。
    if not args.dry_run:
        _ts = now_jst().isoformat()
        # #150: 正本 (テキストサイドカー) を **先に** 書く。
        # DB (keiba.db.gz) は並行 workflow の -X theirs push で clobber され得る
        # (7/5 実発生: 10:23 に書いた posted_at/posted_marks が runner の push で消失)。
        # 旧実装は無防備な DB UPDATE が先で、そこで例外が出るとサイドカーごと
        # 書かれずに終わっていた。正本を先・DB を非致命の後追いにする。
        try:
            _sidecar = {r.get('race_id'): _posted_marks.get(r.get('race_id'), [])
                        for r in target_races if r.get('race_id')}
            _sc_path = os.path.join("docs", "data", f"posted_marks_{date_str}.json")
            os.makedirs(os.path.dirname(_sc_path), exist_ok=True)
            # #169: 投稿した版の予測キャッシュ時刻 (UTC)。予測時点スナップショット
            # (prediction_snapshot.at_posting) が「印の集合が同じでも信頼度・買い目・オッズの
            # 違う版」の中から配信した版を特定する鍵。Pages JSON 経由の投稿には無い
            _pca = {r.get('race_id'): r.get('pc_created_at') for r in target_races
                    if r.get('race_id') and r.get('pc_created_at')}
            with open(_sc_path, "w", encoding="utf-8") as _f:
                json.dump({"date": date_str, "posted_at": _ts, "races": _sidecar,
                           "pred_created_at": _pca,
                           "shadow": {r.get('race_id'): _posted_shadow[r.get('race_id')]
                                      for r in target_races if r.get('race_id') in _posted_shadow}},
                          _f, ensure_ascii=False, indent=1)
            print(f"📌 サイドカー保存: {_sc_path} (clobber耐性の正本)")
            # #114: 投稿本文の全文も記録 — 「⚡/穴注意が実際に配信されたか」を後から
            # 検証できる記録が無かった (post_history はハッシュ管理で本文が残らない)
            _tw_path = os.path.join("docs", "data", f"posted_tweets_{date_str}.json")
            with open(_tw_path, "w", encoding="utf-8") as _f:
                json.dump({"date": date_str, "posted_at": _ts, "tweets": tweets},
                          _f, ensure_ascii=False, indent=1)
            print(f"📌 投稿全文保存: {_tw_path}")
        except Exception as _e:
            print(f"⚠️ サイドカー保存失敗(非致命): {_e}")

        # DB 側の記録 (clobber され得るので後追い・非致命)
        try:
            with get_db() as conn:
                for r in target_races:
                    rid = r.get('race_id')
                    if rid:
                        # #97: 実際に投稿した印のスナップショットも保存
                        # #169: posted_at は UTC の CURRENT_TIMESTAMP 形式に統一。旧版は JST の
                        # ISO 文字列 (_ts) を書き、seal_predictions_for_date の UTC と同じ列に
                        # 混在していた (読む側は NULL 判定のみ。サイドカーの posted_at は JST のまま)。
                        conn.execute(
                            "UPDATE predictions_cache SET posted_at = CURRENT_TIMESTAMP, "
                            "posted_marks_json = ? WHERE race_id = ?",
                            (json.dumps(_posted_marks.get(rid, []), ensure_ascii=False), rid))
            print(f"📌 投稿済みレース+印を記録: {len(target_races)}件 (結果投稿はこの印のみ採点)")
        except Exception as _e:
            print(f"⚠️ posted_at の DB 記録に失敗(非致命、サイドカーが正本): {_e}")

    # 投稿成功 → 予測キャッシュを seal(以降 --force でも上書き不可)
    # これで結果配信時に「投稿時の予測」と異なる予測を参照する事故を防ぐ
    if not args.dry_run:
        try:
            from database import seal_predictions_for_date
            # #169: seal は実際に投稿したレースだけ (旧実装は当日の全レース)。
            # 上の DB 記録が例外で途中終了した時の後追い (投稿したレースの正本はサイドカー)。
            seal_predictions_for_date(date_str, [r.get('race_id') for r in target_races])
        except Exception as e:
            print(f"⚠️ seal失敗(非致命): {e}")


def _load_sidecar(date_str):
    """#101: 投稿印サイドカー (docs/data/posted_marks_YYYYMMDD.json) を丸ごと読む。
    ローカル → GitHub raw の順。無ければ None。"""
    data = None
    path = os.path.join("docs", "data", f"posted_marks_{date_str}.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = None
    if data is None:
        try:
            import requests as _rq
            r = _rq.get(f"https://raw.githubusercontent.com/daiki0726m-oss/equinox-lab/main/docs/data/posted_marks_{date_str}.json", timeout=10)
            data = r.json() if r.status_code == 200 else None
        except Exception:
            data = None
    return data or None


def _post_predict_happened(date_str):
    """#150: その日 post_predict が実際に投稿まで到達したか。
    slot サイドカー (テキスト正本) → DB posted_slots の順で見る。
    結果投稿の対象を「再計算」に落とす前の最後の関門。"""
    try:
        path = _slot_sidecar_path(date_str)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                if (json.load(f).get("slots") or {}).get("post_predict"):
                    return True
    except Exception:
        pass
    try:
        from database import is_slot_posted
        return bool(is_slot_posted('post_predict', date_str))
    except Exception:
        return False


def _sidecar_race_ids(date_str):
    """#141: その日「実際に予想投稿した」レースIDの一覧。
    完走ガード等の『予想したレース』判定はこれを第一正本にする —
    DB の posted_at (seal) は #70 の gz clobber で消えており、実測16開催日中14日で
    消失していた。targets が空だとガードが fail-open して、まだ発走していない
    薄暮レース (中京11R 18:00発走 等) の結果を17:5x に「報告」してしまう。"""
    data = _load_sidecar(date_str)
    if not data:
        return []
    return list((data.get("races") or {}).keys())


def _load_sidecar_marks(date_str, race_id):
    """該当レースの投稿時点の印。無ければ [] (呼び出し側が DB → cache にフォールバック)。"""
    data = _load_sidecar(date_str)
    if not data:
        return []
    return (data.get("races") or {}).get(race_id) or []


def _race_key(r):
    """レース識別キー。race_id があれば優先、無ければ (venue, race_number)。"""
    return r.get('race_id') or (r.get('venue'), r.get('race_number'))


def _is_stakes_race(r):
    """重賞 or 特別(OP/リステッド/名前が特別・S・杯・記念)か判定 (#71)。"""
    import re as _re
    g = (r.get('grade') or '').strip()
    if g in ('G1', 'G2', 'G3', 'Ｇ１', 'Ｇ２', 'Ｇ３', 'OP', 'Ｌ', 'L', 'リステッド'):
        return True
    nm = r.get('race_name') or ''
    # 「○○特別」「○○S/ステークス」「○○杯」「○○記念」= 特別競走
    # #150: 「賞」と漢字+S を取りこぼしていた (西宮S / 札幌スポニチ賞 / HBC賞 …)。
    # 2026年だけで121件が特別なのに未判定だった。「賞金」等の誤爆は除外。
    if '賞金' in nm:
        return bool(_re.search(r'特別|ステークス|ｽﾃｰｸｽ|杯|記念', nm))
    # #161: 「○○C」(カップの略記) も特別競走。キタサンブラックC / マイラーズC / AJCC 等
    # 67種中65種が未判定で、2026-09-21 10R キタサンブラックC が投稿対象から漏れた。
    return bool(_re.search(r'特別|ステークス|ｽﾃｰｸｽ|[ぁ-んァ-ヶー一-龥A-Za-z0-9]S(\b|$|\()|'
                           r'[ぁ-んァ-ヶー一-龥A-Za-z0-9]C$|杯|記念|賞', nm))


def _select_target_races(all_races, max_total=None):
    """予想投稿・結果投稿で共通の対象レース選定 (#39 → #71 拡大)。

    対象 (#71, 2026-06-15 ユーザー指示で「重賞・特別 + S/A/B」に拡大):
      1. 全会場 11R
      2. 重賞 (G1/G2/G3) — 全件
      3. 特別・OP・リステッド — 全件 (_is_stakes_race)
      4. 信頼度 S/A/B の注目レース — should_bet 優先・S>A>B 順で残り枠を埋める
    予想(cmd_predict)と結果(cmd_results)で必ず同じレース集合を扱う単一の真実。

    max_total: X 投稿数制限への安全弁。重賞・特別は must-have で必ず通すが、
      S/A/B の追加分は合計が max_total を超えない範囲に絞る。
      env POST_MAX_RACES で上書き可 (default 14)。0/None なら env or 14。
    """
    import os as _os
    if max_total is None:
        try:
            max_total = int(_os.environ.get('POST_MAX_RACES', '14'))
        except ValueError:
            max_total = 14

    # #148: 障害・未勝利・新馬は ML も点数表も学習範囲外。
    # should_bet 側は #123 で共通判定 (race_utils) を使って正しく投資を止めているが、
    # **投稿の選定だけがこの判定を使っておらず**、同じレースを平場と同じ体裁で
    # 印つきで公開していた。実測: 直近の凍結記録14件が該当
    # (ソレイユJS / 新潟JS / 3歳以上障害OP / 3歳未勝利 の11R など)。
    # 「投資しないと判断した層を、根拠のある予想として出す」のは配信として矛盾する。
    try:
        from race_utils import is_ml_out_of_domain as _ood
    except Exception:
        def _ood(_n):
            return False

    selected = []
    seen = set()

    def _add(r):
        if _ood(r.get('race_name') or ''):
            return
        k = _race_key(r)
        if k not in seen:
            selected.append(r)
            seen.add(k)

    # 1. 全会場 11R (メインレース)
    for r in all_races:
        if r.get('race_number') == 11:
            _add(r)
    # 2-3. 重賞・特別・OP — must-have (全件、cap 対象外)
    for r in all_races:
        if _is_stakes_race(r):
            _add(r)
    # 4. S/A/B 注目 — should_bet 優先・S>A>B、残り枠 (max_total まで) を埋める
    #    ただし未勝利・新馬は除外 (#28: 未経験馬は ML が学習できず信頼度がノイズ。
    #    重賞・特別の未勝利は存在しないので上の must-have には影響しない)。
    _noise_class = ('未勝利', '新馬')
    candidates = [
        r for r in all_races
        if _race_key(r) not in seen and r.get('confidence') in ('S', 'A', 'B')
        and (r.get('grade') or '') not in _noise_class
    ]
    candidates.sort(key=lambda r: (
        0 if r.get('should_bet') in (1, True) else 1,
        {'S': 0, 'A': 1, 'B': 2}.get(r.get('confidence'), 3),
    ))
    for r in candidates:
        if len(selected) >= max_total:
            print(f"   ⚠️ 投稿上限 {max_total} 到達 → S/A/B 注目を {len(candidates) - candidates.index(r)} 件ドロップ (POST_MAX_RACES で調整可)")
            break
        _add(r)
    return selected


# ─── レース当日: 的中結果報告 ───
def _build_results_from_json(date_str):
    """公開済み JSON (docs/data/predictions_YYYYMMDD.json) から
    11R の race_data を組み立てる。
    JSON は git-tracked なので cache@v4 の race condition 影響なし。
    結果未確定 (finish が 0/None) のレースは除外。
    """
    import requests as req
    # 第一: ローカル checkout 内の最新 JSON (Actions でも main を checkout 済み)
    local_path = os.path.join("docs", "data", f"predictions_{date_str}.json")
    data = None
    if os.path.exists(local_path):
        try:
            with open(local_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            print(f"  📂 ローカル JSON 読み込み: {local_path}")
        except Exception as e:
            print(f"  ⚠️ ローカル JSON 読み込み失敗: {e}")
    # 第二: GitHub Pages から取得
    if data is None:
        url = f"https://raw.githubusercontent.com/daiki0726m-oss/equinox-lab/main/docs/data/predictions_{date_str}.json"
        try:
            r = req.get(url, timeout=15)
            if r.status_code == 200:
                data = r.json()
                print(f"  🌐 GitHub から JSON 取得")
            else:
                print(f"  ⚠️ GitHub JSON HTTP {r.status_code}")
                return []
        except Exception as e:
            print(f"  ⚠️ GitHub JSON 取得失敗: {e}")
            return []
    if not data:
        return []

    venues = data.get('venues', {}) if isinstance(data, dict) else {}
    race_data = []
    mark_order = ['◎', '○', '▲', '△', '×', '☆', '注']

    # 🆕 結果投稿の対象 = 実際に予想投稿したレース (posted_at IS NOT NULL) のみ (#46)。
    # DB から「投稿済み race_id」を取得し、JSON 側でそれだけをフィルタする。
    # (発走済み除外で予想を絞った場合でも、予想していないレースの結果は報告しない)
    # #169: 第一正本はサイドカー (builder 1/2 と同じ)。seal_predictions_for_date は当日の
    # **全レース**に posted_at を付けるため、#169 で seal が push で消えなくなると、
    # posted_at 第一のままでは予想していないレースまで報告する (#46/#150 の再発)。
    posted_ids = set(_sidecar_race_ids(date_str))
    try:
        with get_db() as conn:
            posted_ids = posted_ids or {
                row[0] for row in conn.execute(
                    "SELECT pc.race_id FROM predictions_cache pc JOIN races ra ON pc.race_id = ra.race_id "
                    "WHERE (ra.race_date = ? OR ra.race_date = ?) AND pc.posted_at IS NOT NULL",
                    (date_str, f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}")
                ).fetchall()
            }
    except Exception:
        pass   # #169: サイドカー由来の posted_ids は捨てない

    flat_races = []
    for venue_name, races in venues.items():
        for race in races:
            race = dict(race)
            race.setdefault('venue', venue_name)
            flat_races.append(race)

    # 🆕 #61 seal消失フォールバック (DB builder と同一思想):
    # posted_at が全消失していても posted_slots に post_predict 成功記録があれば
    # 対象を _select_target_races で再計算する (結果投稿の全滅を防ぐ)。
    if not posted_ids:
        try:
            from database import is_slot_posted
            if is_slot_posted('post_predict', date_str):
                print("⚠️ seal 消失だが posted_slots に記録あり → JSON 側で対象を再計算 (#61)")
                posted_ids = {r.get('race_id') for r in _select_target_races(flat_races)}
        except Exception:
            pass

    for race in flat_races:
        if race.get('race_id') not in posted_ids:
            continue
        horses = race.get('horses', [])
        # v3 (2026-05-17): ユーザー指摘「中途半端な状態で投稿しないで」への対応。
        # 旧版は any() で「1頭でも確定なら投稿」→ 「?着」が並ぶ未完成投稿が発生。
        # 新版は「全頭 finish 確定」かつ「1-3着がすべて確定」を必須とする。
        # (除外/中止が複数あるレースは confirmed=horse_count - 失格 を許容)
        finishes = [
            h.get('finish', 0) or 0 for h in horses
            if isinstance(h.get('finish'), int)
        ]
        # #150: 判定を #91/#141 の「1着が存在すればそのレースは確定」に統一。
        # 旧実装には2つの取りこぼしがあった:
        #  (a) 1着同着 {1,1,3} は set が {1,3} になり len<3 で **永久ドロップ**
        #      (2025年以降 31件が結果報告から消えていた)
        #  (b) 取消2頭以上で unconfirmed>1 となりドロップ (#91 と同じ誤り)
        # collect はレース単位で全着順を一括保存するので、1着の存在が確定の証。
        if not any(f == 1 for f in finishes):
            continue  # まだ確定していない

        marked = []
        from export_predictions import scratched_for_export as _scr_res
        for horse in marked_in_order(horses):   # #143: △2頭を両方
            m = horse['mark']
            fin = horse.get('finish')
            if not isinstance(fin, int) or fin < 1:
                fin = None
            # #173: 着順の無い印馬が走ったか。export が走った馬に dnf、そのうち失格に dq を立てる
            # (取消とは排他)。取消の判定は DB ビルダー (unplaced_status_map) と同じく確定レースの
            # 999.9倍も取消とみなす (#171 より前に export した JSON は scratched が無く、取消馬が
            # 999.9倍・人気=頭数のまま残っている: 4/26 東京10R ウェイワードアクト 等5頭)
            _unpl = None
            if fin is None:
                # export が着順欄 (#173 finish_status) から立てた dq/dnf/excluded を先に見る
                # (export の unplaced_status と同じ順。旧 JSON にはこれらが無いので取消の判定に進む)
                _unpl = ('dq' if horse.get('dq')
                         else 'dnf' if horse.get('dnf')
                         else 'excluded' if horse.get('excluded')
                         else 'scratched' if _scr_res(
                            horse, {'odds': horse.get('odds_win'),
                                    'popularity': horse.get('popularity')},
                            race_finished=True)
                         else 'unknown')
            marked.append({
                'mark': m,
                'horse_number': horse.get('horse_number', 0),
                'horse_name': horse.get('horse_name', ''),
                'finish': fin,
                'popularity': horse.get('popularity') or 0,
                'unplaced': _unpl,
            })

        if marked:
            race_data.append({
                'venue': race.get('venue', ''),
                'race_number': race.get('race_number', 11),
                'race_name': race.get('race_name', ''),
                'grade': race.get('grade') or '',
                'marks': marked,
            })

    return race_data


def _build_results_jsonmarks_dbfinish(date_str):
    """#70 根本対策: 結果投稿の堅牢ビルダー。

    設計: keiba.db.gz の単一バイナリ clobber で predictions_cache が消えても動くよう、
      - **印 (◎○▲) は per-day JSON ファイルから** (git-tracked text、clobber されない)
      - **着順は results テーブルから** (workflow の collect step が直前に新規収集)
    両者を race_id + horse_number で結合する。predictions_cache / posted_at(seal) に
    一切依存しない。6/14 宝塚の結果未投稿 (予測キャッシュ clobber) の再発を構造的に防ぐ。
    """
    import requests as req
    local_path = os.path.join("docs", "data", f"predictions_{date_str}.json")
    data = None
    if os.path.exists(local_path):
        try:
            with open(local_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"  ⚠️ ローカル JSON 読込失敗: {e}")
    if data is None:
        url = f"https://raw.githubusercontent.com/daiki0726m-oss/equinox-lab/main/docs/data/predictions_{date_str}.json"
        try:
            r = req.get(url, timeout=15)
            data = r.json() if r.status_code == 200 else None
        except Exception:
            data = None
    if not data:
        return []

    venues = data.get('venues', {}) if isinstance(data, dict) else {}
    flat_races = []
    for venue_name, races in venues.items():
        for race in races:
            race = dict(race)
            race.setdefault('venue', venue_name)
            flat_races.append(race)
    if not flat_races:
        return []

    # #150: 対象レース = 実際に予想投稿したレース。正本はサイドカー
    # docs/data/posted_marks_YYYYMMDD.json (git tracked テキスト、#101/#141)。
    #
    # 旧実装は posted_at (seal) を第一にしていたが、seal_predictions_for_date は
    # **当日の全レース**に posted_at を付ける (投稿したレースだけではない)。
    # そのため seal が生き残った日は、結果投稿が予想した ~14レースでなく
    # 全36レースを報告する (8/29 は 37ツイート配信)。逆に seal が #70 の
    # gz clobber で消えた日は再計算に落ちる。どちらも「投稿したレース」ではない。
    # builder2 (_build_results_from_db) と完走ガードは既にサイドカー第一なので、
    # 主ビルダーだけが取り残されていた (#46 の再発)。
    target_ids = set(_sidecar_race_ids(date_str))
    if not target_ids:
        try:
            with get_db() as _c:
                _hyphen = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
                rows = _c.execute(
                    "SELECT pc.race_id FROM predictions_cache pc "
                    "JOIN races ra ON ra.race_id = pc.race_id "
                    "WHERE (ra.race_date = ? OR ra.race_date = ?) AND pc.posted_at IS NOT NULL",
                    (date_str, _hyphen)).fetchall()
                target_ids = {r[0] for r in rows}
        except Exception:
            target_ids = set()
    if not target_ids:
        # サイドカーも seal も無い場合のみ再計算にフォールバック (#61)。
        # ただし「そもそも予想投稿していない日」に結果だけ出すのは禁止なので、
        # post_predict の成功記録がある時に限る。
        if _post_predict_happened(date_str):
            target = _select_target_races(flat_races)
            target_ids = {r.get('race_id') for r in target}
        else:
            print("  ⏭️ 予想投稿の記録が無いため結果対象なし (サイドカー/seal/lock いずれも無し)")
            return []

    race_data = []
    mark_order = ['◎', '○', '▲', '△', '×', '☆', '注']
    with get_db() as conn:
        for race in flat_races:
            if race.get('race_id') not in target_ids:
                continue
            rid = race.get('race_id')
            # 着順は results テーブル (新規収集済み) が source of truth
            # #173: 人気は着順の無い馬 (競走中止など) の分も引く (旧版は finish_position>0 の行だけで
            # pop_map を作っており、8/08「◎7 サトノエピック 中止」(1番人気) に人気が付かなかった)。
            # 取消の番兵 (9999) は表示側 (_mark_lines) で落とす
            _res_rows = conn.execute(
                "SELECT horse_number, finish_position, popularity FROM results "
                "WHERE race_id=?", (rid,)
            ).fetchall()
            finish_map = {row[0]: row[1] for row in _res_rows if (row[1] or 0) > 0}
            pop_map = {row[0]: (row[2] or 0) for row in _res_rows}
            if not finish_map:
                continue  # まだ結果が収集されていない → スキップ (次 run で再試行)
            # 結果が確定してから投稿 (中途半端な "?着" を出さない)。
            # #141: 旧実装は set(1..3着) の要素数が3未満なら捨てていたため、
            # 1着同着 {1,1,3} は set={1,3} で len=2 → **永久にスキップ**されていた
            # (実例 8/16 中京11R。JRA の同着は年7件、うち1件は安田記念G1)。
            # #91 で確立した「1着が存在すればそのレースは確定」基準に統一する
            # (collect はレース単位で全着順を一括保存するため、1着の存在が確定の証)。
            if 1 not in finish_map.values():
                continue
            # #173: 着順の無い馬が走ったか (取消 / 中止 / 除外か中止)。旧表示は一律「除外」で、
            # 競走中止の馬 (走った = 外れ) まで 3着内率の分母から外していた
            from export_predictions import unplaced_status_map
            unplaced_map = unplaced_status_map(conn, rid)

            marked = []
            # #97: 投稿時の印スナップショット (posted_marks_json) を最優先。
            # JSON/cache の「現在の印」は日中の再生成で朝の投稿とズレることがある
            # (6/28 函館記念で◎○が入替わったまま採点する事故が実発生)。
            snap = _load_sidecar_marks(date_str, rid)
            if not snap:
                snap_row = conn.execute(
                    "SELECT posted_marks_json FROM predictions_cache WHERE race_id = ?",
                    (rid,)).fetchone()
                if snap_row and snap_row[0]:
                    try:
                        snap = json.loads(snap_row[0]) or []
                    except Exception:
                        snap = []
            if snap:
                for s in snap:
                    marked.append({
                        'mark': s.get('mark', ''),
                        'horse_number': s.get('horse_number', 0),
                        'horse_name': s.get('horse_name', ''),
                        'finish': finish_map.get(s.get('horse_number', 0)),
                        # #118: 人気併記 (#116) が本番で出なかった真因 — 最優先ビルダーの
                        # snap 分岐 (毎回通る) だけ popularity 付与が漏れていた (#21型)
                        'popularity': pop_map.get(s.get('horse_number', 0), 0),
                        # #173: snap 分岐 (毎回通る) にも付ける (#118 と同じ漏れを作らない)
                        'unplaced': unplaced_map.get(s.get('horse_number', 0)),
                    })
            else:
                horses = race.get('horses', [])
                for h in marked_in_order(horses):   # #143: △2頭を両方
                    m = h['mark']
                    marked.append({
                        'mark': m,
                        'horse_number': h.get('horse_number', 0),
                        'horse_name': h.get('horse_name', ''),
                        'finish': finish_map.get(h.get('horse_number', 0)),
                        'popularity': h.get('popularity') or 0,
                        'unplaced': unplaced_map.get(h.get('horse_number', 0)),
                    })
            if marked:
                race_data.append({
                    'venue': race.get('venue', ''),
                    'race_number': race.get('race_number', 11),
                    'race_name': race.get('race_name', ''),
                    'grade': race.get('grade') or '',
                    'marks': marked,
                })
    return race_data


def _build_results_from_db(date_str, date_hyphen):
    """DB (predictions_cache + results) から 11R の race_data を組み立てる。
    JSON が無い場合のフォールバック。
    """
    race_data = []
    try:
        with get_db() as conn:
            # 🆕 2026-07-20: 対象レース選定の第一正本はサイドカー (#101 の完成形)。
            # posted_at (seal) / posted_slots は DB clobber (#70) で消える実績が複数回
            # (7/19 も消えた)。posted_marks_YYYYMMDD.json は git tracked テキストで不変。
            _sc_races = []
            try:
                _sc_path = os.path.join("docs", "data", f"posted_marks_{date_str}.json")
                if os.path.exists(_sc_path):
                    with open(_sc_path, encoding="utf-8") as _f:
                        _sc_races = list((json.load(_f).get('races') or {}).keys())
            except Exception:
                _sc_races = []
            if _sc_races:
                _ph = ','.join('?' * len(_sc_races))
                races = conn.execute(f"""
                    SELECT ra.race_id, ra.race_name, ra.venue, ra.grade, ra.race_number,
                           pc.predictions_json, pc.confidence, pc.should_bet
                    FROM races ra
                    JOIN predictions_cache pc ON ra.race_id = pc.race_id
                    WHERE ra.race_id IN ({_ph})
                    ORDER BY ra.venue, ra.race_number
                """, _sc_races).fetchall()
                if races:
                    return _assemble_results_race_data(conn, races, date_str)
            # 🆕 結果投稿の対象 = 実際に予想投稿したレース (posted_at IS NOT NULL) のみ (#46)。
            # 旧版は _select_target_races の再計算だったが、発走済み除外(#45)で予想を絞った
            # 場合に「予想していないレースの結果まで報告」する事故が起きた。実投稿の記録を正とする。
            races = conn.execute("""
                SELECT ra.race_id, ra.race_name, ra.venue, ra.grade, ra.race_number,
                       pc.predictions_json, pc.confidence, pc.should_bet
                FROM races ra
                JOIN predictions_cache pc ON ra.race_id = pc.race_id
                WHERE (ra.race_date = ? OR ra.race_date = ?)
                  AND pc.posted_at IS NOT NULL
                ORDER BY ra.venue, ra.race_number
            """, (date_str, date_hyphen)).fetchall()

            # 🆕 #61 seal消失フォールバック (週末リハーサルで発見):
            # posted_at (seal) は再predict/push競合/DB復元で消えることがある (6/7 で実際に消えた)。
            # seal が無くても posted_slots (atomic lock) に post_predict 成功の記録があれば
            # 「その日は予想を投稿した」事実は確実なので、対象レースを _select_target_races で
            # 再計算して結果投稿の全滅 (silent skip) を防ぐ。
            if not races:
                from database import is_slot_posted
                if is_slot_posted('post_predict', date_str):
                    print("⚠️ seal (posted_at) 消失だが posted_slots に post_predict 成功記録あり"
                          " → 対象レースを再計算 (#61 fallback)")
                    all_rows = [dict(r) for r in conn.execute("""
                        SELECT ra.race_id, ra.race_name, ra.venue, ra.grade, ra.race_number,
                               pc.predictions_json, pc.confidence, pc.should_bet
                        FROM races ra
                        JOIN predictions_cache pc ON ra.race_id = pc.race_id
                        WHERE (ra.race_date = ? OR ra.race_date = ?)
                        ORDER BY ra.venue, ra.race_number
                    """, (date_str, date_hyphen)).fetchall()]
                    races = _select_target_races(all_rows)

            if not races:
                return []

            return _assemble_results_race_data(conn, races, date_str)
    except Exception as e:
        print(f"  ⚠️ DB フォールバック失敗: {e}")
        return []


def _assemble_results_race_data(conn, races, date_str):
    """races 行 (cache join 済) から結果投稿用 race_data を組み立てる共通部。
    2026-07-20: sidecar-first 選定 (#101完成形) と legacy 選定の両方から呼ばれる。"""
    race_data = []
    if True:
        if True:
            all_rows = [dict(r) for r in races]
            mark_order = ['◎', '○', '▲', '△', '×', '☆', '注']
            for race in all_rows:
                preds_raw = race.get('predictions_json')
                preds = json.loads(preds_raw) if preds_raw else []

                race_id = race.get('race_id')
                if not race_id:
                    continue

                # #173: 人気は着順の無い馬の分も引く (主ビルダーと同じ。番兵は _mark_lines で落とす)
                finishes = conn.execute("""
                    SELECT horse_number, finish_position, popularity FROM results
                    WHERE race_id = ?
                """, (race_id,)).fetchall()
                finish_map = {f['horse_number']: f['finish_position'] for f in finishes
                              if (f['finish_position'] or 0) > 0}
                pop_map = {f['horse_number']: (f['popularity'] or 0) for f in finishes}
                if not finish_map:
                    continue
                # #173: 着順の無い馬が走ったか (主ビルダーと同じ判定。未確定のレースは {})
                from export_predictions import unplaced_status_map
                unplaced_map = unplaced_status_map(conn, race_id)

                marked = []
                # #97: 投稿時の印スナップショット優先 (JSON path と同じ理由)
                snap = _load_sidecar_marks(date_str, race_id)
                if not snap:
                    snap_row = conn.execute(
                        "SELECT posted_marks_json FROM predictions_cache WHERE race_id = ?",
                        (race_id,)).fetchone()
                    if snap_row and snap_row[0]:
                        try:
                            snap = json.loads(snap_row[0]) or []
                        except Exception:
                            snap = []
                if snap:
                    for s in snap:
                        marked.append({
                            'mark': s.get('mark', ''),
                            'horse_number': s.get('horse_number', 0),
                            'horse_name': s.get('horse_name', ''),
                            'finish': finish_map.get(s.get('horse_number', 0)),
                            'popularity': pop_map.get(s.get('horse_number', 0), 0),
                            'unplaced': unplaced_map.get(s.get('horse_number', 0)),
                        })
                else:
                    for horse in marked_in_order(preds):   # #143: △2頭を両方
                        m = horse['mark']
                        fin = finish_map.get(horse.get('horse_number', 0))
                        marked.append({
                            'mark': m,
                            'horse_number': horse.get('horse_number', 0),
                            'horse_name': horse.get('horse_name', ''),
                            'finish': fin,
                            'popularity': pop_map.get(horse.get('horse_number', 0), 0),
                            'unplaced': unplaced_map.get(horse.get('horse_number', 0)),
                        })

                race_data.append({
                    'venue': race.get('venue', ''),
                    'race_number': race.get('race_number', 11),
                    'race_name': race.get('race_name', ''),
                    'grade': race.get('grade') or '',
                    'marks': marked,
                })
    return race_data


def cmd_results(args):
    """印別着順を報告するスレッド投稿(金額情報なし)。

    各レース毎に1ツイート + 締めツイートで集計を表示。
    ◎○▲△△☆注 それぞれの着順 + 1-3着には絵文字。

    データソース優先順位 (root-cause-fix: cache@v4 が脆いので JSON-first):
      1. GitHub Pages の docs/data/predictions_YYYYMMDD.json (git-tracked, 永続)
      2. ローカル DB (predictions_cache + results) — ephemeral cache のフォールバック

    🔒 atomic lock (#41, 2026-06-07): 同じ日の results は何回 trigger されても 1 回のみ。
    """
    date_str = args.date
    dt = datetime.strptime(date_str, "%Y%m%d")
    _acquire_or_exit('results', post_date=date_str)
    weekday = ["月", "火", "水", "木", "金", "土", "日"][dt.weekday()]
    date_label = f"{dt.month}/{dt.day}({weekday})"
    date_hyphen = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"

    # ── 着順は DB の results が source of truth (#41) ──
    # JSON の finish は「結果確定後の再 export」が漏れると欠落し、印馬が "除外" と
    # 誤表示される (実際 11R 以外は finish=None で全滅していた)。着順が確実な DB を
    # 最優先にし、DB が空のとき (cache 事故等) のみ JSON にフォールバックする。
    # #70 根本対策: JSON印 × DB着順 の堅牢ビルダーを最優先 (predictions_cache clobber 耐性)。
    race_data = _build_results_jsonmarks_dbfinish(date_str)
    src = "JSON印×DB着順" if race_data else None
    # フォールバック: 旧 DB builder (predictions_cache 健在時) → 旧 JSON builder
    if not race_data:
        race_data = _build_results_from_db(date_str, date_hyphen)
        src = "DB" if race_data else None
    if not race_data:
        race_data = _build_results_from_json(date_str)
        src = "JSON" if race_data else None

    if not race_data:
        # 🆕 #70: データ無しで return する前に lock を必ず解放する。
        # 旧版は _acquire_or_exit で取った lock を解放せず return → success=1 のまま残り、
        # 後でデータが揃っても「投稿済み」扱いで永久にスキップ (6/14 結果未投稿の主因)。
        # データはまだ無い (収集が間に合っていない) だけなので、後続 run が再試行できるよう release。
        if not getattr(args, 'dry_run', False):
            clear_post_slot('results', post_date=date_str)
            _slot_sidecar_clear('results', date_str)
        print(f"❌ {date_str} の予測データがありません(JSON/DB共に) → lock 削除して再試行可能に (#70)")
        return
    print(f"📥 結果ソース: {src}")

    # 結果未確定 (finish_map 空) のレースは _build_*_ 内ですでに除外済み
    if not race_data:
        if not getattr(args, 'dry_run', False):
            clear_post_slot('results', post_date=date_str)
            _slot_sidecar_clear('results', date_str)
        print(f"❌ {date_str} の結果がまだ出ていません → lock 削除 (#70)")
        return

    # 🛡 完走待ちガード (#46: posted_at ベース):
    # 実際に予想投稿したレース (posted_at IS NOT NULL) が全部完走するまで結果投稿を
    # スキップ =「予想した全レースの結果が揃ってから一括報告」を保証。
    # post_predict が投稿時に posted_at を記録するので、これが「投稿したレース」の正。
    is_partial_ok = os.environ.get("ALLOW_PARTIAL_RESULTS", "0") == "1"
    if not is_partial_ok:
        with get_db() as conn:
            # #141: 対象の第一正本はサイドカー。posted_at は #70 の DB clobber で消え、
            # 実測16開催日中14日で消失していた。targets=[] だと下の
            # `if targets and incomplete` が False になりガードが素通り (fail-open) し、
            # **まだ発走していない薄暮レースの結果を報告しようとする**
            # (8/15-8/23 の中京11R 17:50-18:00発走が4週連続で17:5x に処理され永久未報告)。
            _sc_ids = _sidecar_race_ids(date_str)
            if _sc_ids:
                _ph = ','.join('?' * len(_sc_ids))
                targets = [dict(r) for r in conn.execute(f"""
                    SELECT race_id, venue, race_number, race_name
                    FROM races WHERE race_id IN ({_ph})
                """, _sc_ids).fetchall()]
                print(f"🛡 完走ガード対象: サイドカーの {len(targets)}レース")
            else:
                targets = [dict(r) for r in conn.execute("""
                    SELECT ra.race_id, ra.venue, ra.race_number, ra.race_name
                    FROM races ra JOIN predictions_cache pc ON ra.race_id = pc.race_id
                    WHERE (ra.race_date = ? OR ra.race_date = ?)
                      AND pc.posted_at IS NOT NULL
                """, (date_str, date_hyphen)).fetchall()]
                print(f"🛡 完走ガード対象: posted_at の {len(targets)}レース (サイドカー無し)")

            # #150: targets が1件も取れない = 「予想したレース」が特定できない状態。
            # 旧実装は下の `if targets and incomplete` が False になり **ガードごと素通り**
            # していた (8/15-8/23 の中京11R 17:50発走が 17:5x に処理され4週連続で永久未報告)。
            # 対象不明のときは保守側に倒し、当日の最終発走+30分を過ぎるまで投稿しない。
            if not targets:
                _last = conn.execute(
                    "SELECT MAX(start_time) FROM races WHERE race_date = ? OR race_date = ?",
                    (date_str, date_hyphen)).fetchone()[0]
                if _last and now_jst().strftime("%Y%m%d") == date_str:
                    try:
                        _h, _m = (int(x) for x in str(_last).split(":")[:2])
                        _cut = now_jst().replace(hour=_h, minute=_m, second=0, microsecond=0) + timedelta(minutes=30)
                        if now_jst() < _cut:
                            print(f"⚠️ 予想レースを特定できず (サイドカー/seal 共に無し)。"
                                  f"最終発走 {_last} +30分 ({_cut.strftime('%H:%M')}) まで結果投稿を保留")
                            if not getattr(args, 'dry_run', False):
                                clear_post_slot('results', post_date=date_str)
                                _slot_sidecar_clear('results', date_str)
                            return
                    except (ValueError, TypeError):
                        pass

            incomplete = []
            for t in targets:
                row = conn.execute(
                    "SELECT COUNT(*) c, SUM(CASE WHEN finish_position > 0 THEN 1 ELSE 0 END) d, "
                    "SUM(CASE WHEN finish_position = 1 THEN 1 ELSE 0 END) w "
                    "FROM results WHERE race_id = ?", (t['race_id'],)
                ).fetchone()
                total = row['c'] or 0
                done = row['d'] or 0
                has_winner = (row['w'] or 0) >= 1
                # 🆕 #91: 出走取消/除外は finish_position=0 のまま残るため「全頭確定 (done≧total-1)」
                #   を要求すると取消2頭以上で結果報告が永久ブロックされる
                #   (2026-06-21 阪神1R 14/16=取消2頭 で結果が一晩未投稿)。collect はレース単位で
                #   全着順を一括保存するので、1着が存在すれば そのレースは確定済 = 残り finish=0 は取消。
                #   よって「1着が居れば完走」と判定 (取消は何頭でも許容)。
                if total == 0 or not has_winner:
                    incomplete.append((t, total, done))

        if targets and incomplete:
            print(f"⚠️ 予想 {len(targets)}レース中 {len(incomplete)}レース未完走 → 投稿スキップ")
            for t, total, done in incomplete[:5]:
                print(f"   未完走: {t.get('venue')}{t.get('race_number')}R "
                      f"{(t.get('race_name') or '')[:14]} ({done}/{total})")
            print(f"   (予想した全レース確定後に一括報告する設計)")
            print(f"   バイパス: 環境変数 ALLOW_PARTIAL_RESULTS=1")
            # 🆕 #91: lock は完走チェック『前』に取得済 → skip のまま放置すると偽 lock が残り、
            #   後続の results run が「投稿済」と誤認して永久に投稿できない。skip 時は lock を解放。
            try:
                if not getattr(args, 'dry_run', False):
                    clear_post_slot('results', post_date=date_str)
                    _slot_sidecar_clear('results', date_str)
                print("   ↩️ 未完走スキップのため results lock を解放 (次回再試行可能に)")
            except Exception as _e:
                print(f"   ⚠️ lock 解放失敗: {_e}")
            return

    def medal(fin):
        return {1: '🏆', 2: '🥈', 3: '🥉'}.get(fin, '')

    from export_predictions import UNPLACED_LABEL, UNPLACED_RAN
    from race_utils import SCRATCH_POP

    def fmt_finish(fin, unplaced=None):
        # v3 (2026-05-17): 「?着」表示を廃止 (中途半端表示を禁止)。
        # 上記の has_finish フィルタで「全頭確定」レースのみ通過するため、
        # ここで未確定 (0/None) になることは原則ない (取消・除外・中止のみ)。
        # #173: 旧実装は着順0を一律「除外」と出していたが、11/07・08 の5頭のうち4頭は通過順が
        # あり走っていた (netkeiba で確かめた3頭はすべて競走中止)。
        # 取消 (目印あり) / 中止 (通過順あり = 走った) / 失格 (通過順と走破時計あり) /
        # 除外/中止 (区別できない) に分ける
        if fin:
            return f'{fin}着'
        return UNPLACED_LABEL.get(unplaced, UNPLACED_LABEL['unknown'])

    # 集計
    n_races = len(race_data)
    won = placed = showed = 0      # ◎の1着/2着内/3着内
    total_marked = 0
    top3_marked = 0
    n_scratched = 0     # 取消 (走っていない = 返還) → 分母から外す
    n_excluded = 0      # 競走除外 (走っていない = 返還、着順欄「除」#173) → 分母から外す
    n_unknown = 0       # 除外か中止か区別できない → 分母から外す (従来どおり)
    n_dnf = 0           # 競走中止 (走った = 外れ) → 分母に入れる (#173)
    n_dq = 0            # 失格 (走った = 外れ) → 分母に入れる (#173)
    for r in race_data:
        for m in r['marks']:
            # #150: 取消・除外 (finish=0/None) を母数に入れない。
            # 旧実装は「印馬の3着内率 4/7 (57%)」の分母に走っていない馬を
            # 含めており、率を実際より低く報告していた。
            # #173: ただし競走中止は走っている (馬券は外れ) ので分母に入れる。
            # 旧実装はこれも外しており、8/08 ◎サトノエピック (1.6倍・通過順 2-2-2-2 で着順なし) などで
            # 率を高く報告していた (8/08 の集計は 27/70 → 27/72)
            if not m['finish']:
                _st = m.get('unplaced')
                if _st in UNPLACED_RAN:
                    if _st == 'dq':
                        n_dq += 1
                    else:
                        n_dnf += 1
                    total_marked += 1
                elif _st == 'scratched':
                    n_scratched += 1
                elif _st == 'excluded':
                    n_excluded += 1
                else:
                    n_unknown += 1
                continue
            total_marked += 1
            if m['finish'] <= 3:
                top3_marked += 1
            if m['mark'] == '◎' and m['finish']:
                if m['finish'] == 1: won += 1
                if m['finish'] <= 2: placed += 1
                if m['finish'] <= 3: showed += 1

    # 各レース毎のツイート
    tweets = []
    for i, r in enumerate(race_data):
        is_first = (i == 0)
        is_last_race = (i == len(race_data) - 1)
        grade_label = f"({r['grade']})" if r['grade'] else ""

        def _head(rn_len=None):
            _h = ""
            if is_first:
                _h += f"📊 {date_label} AI予想 印別着順\n\n"
            _rn = r['race_name'] if rn_len is None else r['race_name'][:rn_len]
            return _h + f"📍 {r['venue']}{r['race_number']}R {_rn}{grade_label}\n\n"
        t = _head()

        n_in_top3 = 0
        # 2026-07-20 ユーザー要望: 着順に人気を併記。人気分の字数は馬名を段階的に
        # 短縮して捻出 (8字→溢れたら6字で再構成、固定パディング復活はしない #97)
        def _mark_lines(name_len, with_pop=True):
            # #150: 印が6→7 (☆ 追加・△2頭) に増えたため書式を1行ぶん詰める。
            # 「◎ 16番 ○○○ 12着(2人気) 🏆」→「◎16 ○○○ 12着(2人気)🏆」
            # これで7印でも人気併記 (#116 のユーザー要望) を落とさずに280字に収まる。
            lines = ""
            for m in r['marks']:
                mdl = medal(m['finish'])
                name_disp = m['horse_name'][:name_len]
                # #173: 人気を出すのは 0<人気<999 で取消でない時だけ。取消馬の人気は番兵 9999
                # (JSON フォールバックで「取消(9999人気)」と出ていた) か #171 以前の「人気=頭数」で、
                # どちらも実際の人気ではない。競走中止・除外の人気は発走前の実際の人気なので出す
                try:
                    _pv = int(m.get('popularity') or 0)
                except (TypeError, ValueError):
                    _pv = 0
                _pop = (f"({_pv}人気)"
                        if (with_pop and 0 < _pv < SCRATCH_POP
                            and m.get('unplaced') != 'scratched') else "")
                lines += f"{m['mark']}{m['horse_number']} {name_disp} {fmt_finish(m['finish'], m.get('unplaced'))}{_pop}{mdl}\n"
            return lines

        for m in r['marks']:
            if m['finish'] and m['finish'] <= 3:
                n_in_top3 += 1
        _tail = f"\n🎯 印{n_in_top3}頭が3着以内\n🧵続く"

        # #150: 印が6→7 (☆ 追加, △ 2頭) に増えたぶん本文が伸び、実測15本中11本が
        # X の280字を超えていた (最大315字)。超過ツイートは投稿に失敗して
        # 親を失い、スレッドがそこで分断される。
        # 「250字を超えたら馬名8→6」の1段だけでは足りないので、
        # **締め行まで含めた実長**で 280 に収まるまで段階的に縮める。
        # 縮める順は「読みやすさを守る」優先度で:
        #   ① そのまま → ② レース名を12字 → ③ 馬名8→6 → ④ 人気を落とす → ⑤ 馬名4
        # 馬名は識別の要なので最後まで守る (人気は #116 の要望なので馬名より先に落とす)。
        _body = None
        for _rn, _nl, _wp in ((None, 8, True), (None, 7, True), (12, 7, True),
                              (12, 6, True), (12, 5, True), (12, 4, True),
                              (12, 4, False)):
            _h = _head(_rn)
            _cand = _mark_lines(_nl, _wp)
            if x_weighted_len(_h + _cand + _tail) <= 280:
                t, _body = _h, _cand
                break
        if _body is None:
            # ここまで縮めても入らない = 印行を2ツイートに分割する
            t = _head(12)
            _lines = _mark_lines(8, True).rstrip("\n").split("\n")
            _half = (len(_lines) + 1) // 2
            tweets.append(t + "\n".join(_lines[:_half]) + "\n🧵続く")
            t = f"📍 {r['venue']}{r['race_number']}R (続き)\n\n"
            _body = "\n".join(_lines[_half:]) + "\n"
        t += _body + _tail
        tweets.append(t)

    # 締めツイート
    t_last = f"📊 {date_label} 集計({n_races}R)\n\n"
    t_last += f"◎の戦績:\n"
    t_last += f" 🏆勝利:    {won}/{n_races}\n"
    t_last += f" 🥈連対(1-2): {placed}/{n_races}\n"
    t_last += f" 🥉複勝(1-3): {showed}/{n_races}\n"
    # #115: 外れ週も同じフォーマットで必ず出す「全成績公開」の宣言
    next_label = "来週も"
    if dt.weekday() == 5:  # 土曜
        next_label = "明日も"
    _foot = ("\n📌 予想は投稿時点で凍結記録\n外れも隠さず毎週ROIを公開しています\n"
             f"\n{next_label}AI予想配信🔔\n"
             "#競馬予想 #AI予想 #競馬結果")
    if total_marked > 0:
        rate = round(top3_marked * 100 / total_marked)
        # #173: 外した理由を正確に書く (旧実装は除外も中止も「取消N頭を除く」と書いていた)。
        # 区別できない馬は各レースの行では「除外/中止」だが、注記では「理由不明」と書く
        # (「除外/中止N頭を除く、中止N頭は着外」だと中止が除く側と入れる側の両方に出て読み違える)。
        # 3種が重なると 280字を超えうる (各2桁頭数の合成ケースで、旧案の書式は 288) ので、入らなければ
        # 着外の注記 → 全注記の順に落とす (各レースの行に「取消」「中止」と出ているので読み取れる)
        _ex = [f"{lab}{n}頭" for lab, n in (("取消", n_scratched), ("除外", n_excluded),
                                             ("理由不明", n_unknown)) if n]
        _ex_note = f"{'・'.join(_ex)}を除く" if _ex else ""
        _ran = [f"{lab}{n}頭" for lab, n in (("競走中止", n_dnf), ("失格", n_dq)) if n]
        _dnf_note = f"{'・'.join(_ran)}は着外" if _ran else ""
        _rate = f"\n印馬の3着内率: {top3_marked}/{total_marked} ({rate}%)"
        for _notes in ([_ex_note, _dnf_note], [_ex_note], []):
            _notes = [x for x in _notes if x]
            _sc = f" ※{'、'.join(_notes)}" if _notes else ""
            if x_weighted_len(t_last + _rate + _sc + "\n" + _foot) <= 280:
                break
        t_last += f"{_rate}{_sc}\n"

    t_last += _foot
    tweets.append(t_last)

    client = None
    threads_client = load_threads_client()
    if not args.dry_run:
        client = load_x_client()
        # #130 (2026-08-28): X が使えない時に return すると **Threads まで止まる**。
        # X はクレジット枯渇・tier 制限・Cloudflare 等で落ちることが実際に何度もあり
        # (#23/#47)、現在も投稿不能。片方が死んでももう片方は配信を続ける。
        if not client and not threads_client:
            print("❌ X も Threads も利用できないため投稿中止")
            return
        if not client:
            print("⚠️ X が利用不可 — Threads のみに投稿します")

    # #140: どのスロットの投稿かを計測に残す (旧実装は 40件中37件が「型なし」で
    # 時間帯別の比較ができなかった)
    post_thread(client, tweets, dry_run=args.dry_run, threads_client=threads_client,
                threads_meta={"slot": "results"})

    # #118: 結果スレッドも全文記録 (predict と同様 #114) — 「人気が出てない」等の
    # 実配信検証を可能に (今回まさに記録が無く検証に難儀した)
    if not args.dry_run:
        try:
            _tw_path = os.path.join("docs", "data", f"posted_tweets_{date_str}_results.json")
            with open(_tw_path, "w", encoding="utf-8") as _f:
                json.dump({"date": date_str, "posted_at": now_jst().isoformat(),
                           "tweets": tweets}, _f, ensure_ascii=False, indent=1)
            print(f"📌 結果投稿全文保存: {_tw_path}")
        except Exception as _e:
            print(f"⚠️ 結果全文保存失敗(非致命): {_e}")


# ─── 平日コンテンツ ───

def _resolve_slot_name(base_slot, today):
    """曜日別の slot_composer 用 slot 名を解決。

    base_slot = 'morning' / 'weekday' / 'evening' に対して、
    曜日に応じた専用 builder があれば優先 (tue_evening, wed_*, thu_*, fri_*)。

    マッピング:
    - 月(0): morning, weekday, evening (汎用)
    - 火(1): morning, weekday, tue_evening (前走パターン特化)
    - 水(2): wed_morning, wed_weekday (追い切り), wed_evening (危険な人気馬)
    - 木(3): thu_morning, thu_weekday (注目TOP3), thu_evening (最終予想)
    - 金(4): fri_morning (パターン発掘), fri_weekday (注目馬), fri_evening (告知)
    """
    dow = today.weekday() if hasattr(today, 'weekday') else 0
    table = {
        # (dow, base_slot) → 専用 slot 名
        (1, "evening"): "tue_evening",
        (2, "morning"): "wed_morning",
        (2, "weekday"): "wed_weekday",
        (2, "evening"): "wed_evening",
        (3, "morning"): "thu_morning",
        (3, "weekday"): "thu_weekday",
        (3, "evening"): "thu_evening",
        (4, "morning"): "fri_morning",
        (4, "weekday"): "fri_weekday",
        (4, "evening"): "fri_evening",
    }
    return table.get((dow, base_slot), base_slot)


def _build_weekday_post(slot, today):
    """slot='morning'|'weekday'|'evening' のツイートを生成。

    2026-05-26: 新 slot_composer (X スレッド対応、最大3 tweet) を優先試行。
    曜日別の専用 builder (tue_evening, wed_*, thu_*, fri_*) があれば自動的に切替。
    失敗時は旧 weekday_engine にフォールバック。

    Returns:
        (tweet_or_tweets, race_id) のタプル。tweet_or_tweets は str または list[str]。
        post_tweet() は list なら自動的に thread 投稿する。
    """
    today_d = today.date() if hasattr(today, 'date') else today

    # 曜日別の slot 名に解決
    resolved_slot = _resolve_slot_name(slot, today)
    if resolved_slot != slot:
        print(f"📅 曜日別 slot: {slot} → {resolved_slot}")

    # ─── 新パス: slot_composer ───
    if not os.environ.get("USE_OLD_COMPOSER"):
        try:
            from slot_composer import build_slot_post
            from tweet_fact_check import db_fact_check

            with get_db() as conn:
                # base slot から race を取得 (resolved_slot は build_slot_post 側で使う)
                slot_idx = {"morning": 0, "weekday": 1, "evening": 2}.get(slot, 0)
                race_row = get_todays_race(conn, slot=slot_idx)
                # 🛡 #83: 今週末の重賞が未登録なら、旧パスに落とさず即スキップ。
                #   旧 weekday_engine も get_todays_race を使うが、ここで止めて
                #   過去レース誤投稿の経路を完全に断つ (誤投稿より無投稿が安全)。
                if not race_row:
                    print("ℹ️ 今週末の重賞が未登録 → 過去レースは出さず投稿スキップ (#83)")
                    return None, None
                if race_row:
                    race = dict(race_row) if hasattr(race_row, 'keys') else race_row
                    if isinstance(race, dict) and race.get("race_name"):
                        tweets, meta = build_slot_post(resolved_slot, race, conn)
                        # 🆕 (#50): builder が中身ゼロで意図的にスキップ (tweets=None / 空) した場合は、
                        # 旧パス (weekday_engine) にフォールバックすると同じ空投稿を復活させてしまうため、
                        # ここで明示的に「投稿スキップ」として返す (ヘッダー+CTA だけの空投稿を出さない)。
                        if not tweets:
                            print(f"ℹ️ slot_composer が中身ゼロでスキップ判定 "
                                  f"(slot={resolved_slot}, meta={meta.get('skipped', 'empty')}) → 投稿しない")
                            return None, race.get("race_id")
                        # tweets は list[str]。1要素なら通常投稿、複数ならスレッド投稿。
                        # ファクトチェックは全 tweet で実行 (1つでも失敗で全体ブロック)
                        all_passed = True
                        for tw in (tweets if isinstance(tweets, list) else [tweets]):
                            passed, issues = db_fact_check(tw)
                            if not passed:
                                all_passed = False
                                print(f"⚠️ ファクトチェック失敗:")
                                for i in issues:
                                    print(f"   {i}")
                                break
                        if all_passed:
                            n_tweets = len(tweets) if isinstance(tweets, list) else 1
                            print(f"✅ slot_composer 採用 (x_len={meta['char_count']}, tweets={n_tweets}, sections={meta['sections_used']})")
                            return tweets, race.get("race_id")
                        else:
                            print(f"⚠️ slot_composer 出力が fact_check ブロック → 旧パスへ")
        except Exception as e:
            print(f"⚠️ slot_composer エラー (旧パスへフォールバック): {e}")
            import traceback
            traceback.print_exc()

    # ─── 旧パス: weekday_engine (fallback) ───
    try:
        from weekday_engine import build_post_for_slot
    except Exception as e:
        print(f"⚠️ weekday_engine インポート失敗: {e}")
        return None, None

    try:
        from course_stats import get_course_stats
    except Exception:
        get_course_stats = lambda v, s, d: None  # noqa: E731

    try:
        with get_db() as conn:
            result = build_post_for_slot(
                slot=slot,
                today_d=today_d,
                conn=conn,
                get_todays_race_fn=get_todays_race,
                get_course_stats_fn=get_course_stats,
                get_entry_jockeys_fn=get_entry_jockeys,
                hashtags_fn=make_race_hashtags,
                jockey_filter_fn=filter_jockey_stats,
                return_race=True,
            )
        if isinstance(result, tuple) and len(result) == 2:
            return result
        return result, None
    except Exception as e:
        print(f"⚠️ {slot} 投稿エラー: {e}")
        import traceback
        traceback.print_exc()
        return None, None


def cmd_weekday(args):
    """平日昼: 今週末メインレースのコース分析（曜日別テーマ・日付動的表現）

    🛡 時間ガード (2026-05-25 追加 / 同日 +1h 拡大):
    cmd_weekday は 11:00-15:59 JST 専用。GitHub Actions cron が
    1-3h 遅延発火するケースは正常運転として許容するが、夕方以降は
    昼コンテンツとして不適切なのでスキップ (5/25 は 17:03 発火 → 正しくスキップ)。
    SKIP_TIME_GUARD=1 で意図的にバイパス可能(テスト用)。

    🔒 atomic lock (#41, 2026-06-07): 同じ日の weekday は何回 trigger されても 1 回のみ。
    """
    _acquire_or_exit('weekday')
    if not os.environ.get("SKIP_TIME_GUARD"):
        now = now_jst()
        if not (11 <= now.hour <= 15):
            print(f"⚠️ cmd_weekday 時間ガード: {now.strftime('%H:%M JST')} は対象外 (11:00-15:59 のみ)")
            print(f"   バイパスするには環境変数 SKIP_TIME_GUARD=1 を設定。")
            return

    fetch_weekend_races()
    today = now_jst()
    dow = today.weekday()
    print(f"📅 昼投稿 JST曜日: {['月','火','水','木','金','土','日'][dow]}曜日")

    tweet, race_id = _build_weekday_post('weekday', today)

    if not tweet:
        print("⚠️ 投稿コンテンツを生成できませんでした → 投稿スキップ")
        return

    client = None
    threads_client = load_threads_client()
    if not args.dry_run:
        client = load_x_client()
        # #130 (2026-08-28): X が使えない時に return すると **Threads まで止まる**。
        # X はクレジット枯渇・tier 制限・Cloudflare 等で落ちることが実際に何度もあり
        # (#23/#47)、現在も投稿不能。片方が死んでももう片方は配信を続ける。
        if not client and not threads_client:
            print("❌ X も Threads も利用できないため投稿中止")
            return
        if not client:
            print("⚠️ X が利用不可 — Threads のみに投稿します")

    post_tweet(client, tweet, dry_run=args.dry_run, threads_client=threads_client, race_id=race_id, threads_meta={"slot": "weekday"})


# (削除 2026-06-01) generate_weekly_summary は「月曜=先週末成績サマリー」用に
# 作られたがどこからも呼ばれていないデッドコードだった。月曜の投稿は
# _build_weekday_post('morning') による「来週末メインレースのコース分析」で確定
# (ユーザー選択)。混乱防止のため削除。先週末の振り返りが必要になったら再実装する。


def generate_jockey_ranking():
    """火曜: データ系ローテーション（4週サイクル）"""
    today = now_jst()
    week_num = today.isocalendar()[1] % 4  # 0-3でローテーション

    if week_num == 0:
        return _generate_trainer_ranking()
    elif week_num == 1:
        return _generate_jt_combo()
    elif week_num == 2:
        return _generate_course_analysis()
    else:
        return _generate_distance_specialty()


def _generate_trainer_ranking():
    """調教師ランキング"""
    today = now_jst()
    start_date = today - timedelta(days=30)

    with get_db() as conn:
        last_race = conn.execute("""
            SELECT MAX(ra.race_date) as d FROM races ra
            JOIN results r ON ra.race_id = r.race_id
            WHERE r.finish_position > 0 AND ra.race_date <= date('now')
        """).fetchone()
        end_dt = datetime.strptime(last_race['d'], "%Y-%m-%d") if last_race and last_race['d'] else today

        trainers = conn.execute("""
            SELECT t.trainer_name,
                   COUNT(*) as entries,
                   SUM(CASE WHEN r.finish_position = 1 THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN r.finish_position <= 3 THEN 1 ELSE 0 END) as top3
            FROM results r
            JOIN trainers t ON r.trainer_id = t.trainer_id
            JOIN races ra ON r.race_id = ra.race_id
            WHERE ra.race_date >= date('now', '-30 days')
            AND ra.race_date <= date('now')
            AND r.finish_position > 0
            GROUP BY t.trainer_id
            HAVING entries >= 10
            ORDER BY CAST(wins AS FLOAT)/entries DESC
            LIMIT 5
        """).fetchall()

    if not trainers:
        return None  # データ不足時はスキップ

    period = f"{start_date.year}/{start_date.month}/{start_date.day}〜{end_dt.year}/{end_dt.month}/{end_dt.day}"

    t1 = f"🏆 調教師 勝率ランキング\n"
    t1 += f"集計期間: {period}\n\n"
    t1 += "勝率が高い=仕上げ力がある厩舎\n"
    t1 += "10頭以上出走の調教師を集計\n\n"
    t1 += "📊直近30日のトレンド分析\n"
    t1 += "#競馬予想 #AI予想 🧵↓"

    medals = ["🥇", "🥈", "🥉", " 4.", " 5."]
    t2 = f"📊 勝率ランキング({period})\n\n"
    for i, t in enumerate(trainers):
        win_rate = round(t['wins']/t['entries']*100, 1)
        top3_rate = round(t['top3']/t['entries']*100, 1)
        t2 += f"{medals[i]}{t['trainer_name']}\n"
        t2 += f"  勝率{win_rate}% 複勝率{top3_rate}%({t['entries']}頭)\n"

    t3 = "💡 馬券に活かすポイント\n\n"
    t3 += "勝率が高い厩舎は仕上げが上手い\n"
    t3 += "特に休み明けの馬に注目\n\n"
    t3 += "AIは騎手×調教師の相性も\n"
    t3 += "モデルに組み込んでいます🧠"

    return [t1, t2, t3]


def _generate_jt_combo():
    """騎手×調教師コンビ好成績"""
    today = now_jst()
    start_date = today - timedelta(days=90)

    with get_db() as conn:
        last_race = conn.execute("""
            SELECT MAX(ra.race_date) as d FROM races ra
            JOIN results r ON ra.race_id = r.race_id
            WHERE r.finish_position > 0 AND ra.race_date <= date('now')
        """).fetchone()
        end_dt = datetime.strptime(last_race['d'], "%Y-%m-%d") if last_race and last_race['d'] else today

        combos = conn.execute("""
            SELECT j.jockey_name, t.trainer_name,
                   COUNT(*) as rides,
                   SUM(CASE WHEN r.finish_position = 1 THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN r.finish_position <= 3 THEN 1 ELSE 0 END) as top3
            FROM results r
            JOIN jockeys j ON r.jockey_id = j.jockey_id
            JOIN trainers t ON r.trainer_id = t.trainer_id
            JOIN races ra ON r.race_id = ra.race_id
            WHERE ra.race_date >= date('now', '-90 days')
            AND ra.race_date <= date('now')
            AND r.finish_position > 0
            GROUP BY r.jockey_id, r.trainer_id
            HAVING rides >= 5
            ORDER BY CAST(top3 AS FLOAT)/rides DESC
            LIMIT 5
        """).fetchall()

    if not combos:
        return None  # データ不足時はスキップ

    period = f"{start_date.year}/{start_date.month}/{start_date.day}〜{end_dt.year}/{end_dt.month}/{end_dt.day}"

    t1 = "🤝 騎手×調教師 好相性コンビTOP5\n"
    t1 += f"集計期間: {period}\n\n"
    t1 += "同じ騎手でも調教師との相性で\n"
    t1 += "成績が大きく変わる\n\n"
    t1 += "📊直近90日のトレンド分析\n"
    t1 += "#競馬予想 #AI予想 🧵↓"

    t2 = f"📊 複勝率が高いコンビ\n\n"
    for i, c in enumerate(combos, 1):
        jname = c['jockey_name'].lstrip('▲△★☆')
        rate = round(c['top3']/c['rides']*100)
        t2 += f"{i}. {jname}×{c['trainer_name']}\n"
        t2 += f"  複勝率{rate}% ({c['top3']}/{c['rides']})\n"

    t3 = "💡 コンビ力の見方\n\n"
    t3 += "好相性コンビの馬が出走したら\n"
    t3 += "人気がなくても要注意\n\n"
    t3 += "AIの最重要特徴量がこの\n"
    t3 += "騎手×調教師コンビの実績です🧠"

    return [t1, t2, t3]


def _generate_course_analysis():
    """コース別成績分析"""
    today = now_jst()

    # 今週末の開催場を取得
    with get_db() as conn:
        venues = conn.execute("""
            SELECT DISTINCT venue FROM races
            WHERE race_date > date('now') AND race_date <= date('now', '+7 days')
        """).fetchall()

        if not venues:
            return None  # データ不足時はスキップ

        venue_name = venues[0]['venue']

        # そのコースでの枠番別成績
        frame_data = conn.execute("""
            SELECT
                CASE WHEN r.horse_number <= 4 THEN '内枠(1-4)'
                     WHEN r.horse_number <= 8 THEN '中枠(5-8)'
                     ELSE '外枠(9-)' END as frame_group,
                COUNT(*) as runs,
                SUM(CASE WHEN r.finish_position <= 3 THEN 1 ELSE 0 END) as top3
            FROM results r
            JOIN races ra ON r.race_id = ra.race_id
            WHERE ra.venue = ?
            AND ra.race_date >= date('now', '-90 days')
            AND ra.race_date <= date('now')
            AND r.finish_position > 0
            GROUP BY frame_group
            ORDER BY frame_group
        """, (venue_name,)).fetchall()

        # 脚質別成績
        pace_data = conn.execute("""
            SELECT
                CASE WHEN r.passing_order LIKE '1-%' OR r.passing_order LIKE '2-%' THEN '先行'
                     ELSE '差し・追込' END as style,
                COUNT(*) as runs,
                SUM(CASE WHEN r.finish_position <= 3 THEN 1 ELSE 0 END) as top3
            FROM results r
            JOIN races ra ON r.race_id = ra.race_id
            WHERE ra.venue = ?
            AND ra.race_date >= date('now', '-90 days')
            AND ra.race_date <= date('now')
            AND r.finish_position > 0
            AND r.passing_order != ''
            GROUP BY style
        """, (venue_name,)).fetchall()

    t1 = f"🏟️ {venue_name}コース傾向分析\n"
    t1 += f"直近90日のデータから\n\n"
    t1 += f"今週末の{venue_name}開催に向けて\n"
    t1 += "コースバイアスをチェック\n\n"
    t1 += "📊直近90日のトレンド分析\n"
    t1 += "#競馬予想 #AI予想 🧵↓"

    t2 = f"📊 {venue_name}の傾向\n\n"
    if frame_data:
        t2 += "【枠番別複勝率】\n"
        for f in frame_data:
            rate = round(f['top3']/f['runs']*100, 1) if f['runs'] > 0 else 0
            t2 += f"・{f['frame_group']}: {rate}%({f['runs']}走)\n"
    if pace_data:
        t2 += "\n【脚質別複勝率】\n"
        for p in pace_data:
            rate = round(p['top3']/p['runs']*100, 1) if p['runs'] > 0 else 0
            t2 += f"・{p['style']}: {rate}%({p['runs']}走)\n"

    t3 = "💡 馬券に活かすポイント\n\n"
    t3 += f"{venue_name}のバイアスを把握して\n"
    t3 += "有利な条件の馬を狙うのが基本\n\n"
    t3 += "AIもコース傾向を加味して\n"
    t3 += "予測しています🧠"

    return [t1, t2, t3]


def _generate_distance_specialty():
    """距離替わり成功率データ"""
    with get_db() as conn:
        # 距離短縮/延長時の成績
        dist_data = conn.execute("""
            WITH race_pairs AS (
                SELECT r.horse_id, ra.distance as dist,
                       LAG(ra.distance) OVER (PARTITION BY r.horse_id ORDER BY ra.race_date) as prev_dist,
                       r.finish_position
                FROM results r
                JOIN races ra ON r.race_id = ra.race_id
                WHERE r.finish_position > 0
                AND ra.race_date >= date('now', '-180 days')
                AND ra.race_date <= date('now')
            )
            SELECT
                CASE WHEN dist > prev_dist THEN '距離延長'
                     WHEN dist < prev_dist THEN '距離短縮'
                     ELSE '同距離' END as change_type,
                COUNT(*) as runs,
                SUM(CASE WHEN finish_position <= 3 THEN 1 ELSE 0 END) as top3
            FROM race_pairs
            WHERE prev_dist IS NOT NULL
            GROUP BY change_type
            ORDER BY change_type
        """).fetchall()

    if not dist_data:
        return None  # データ不足時はスキップ

    t1 = "📏 距離変更と成績の関係\n\n"
    t1 += "距離を延長/短縮した馬は\n"
    t1 += "成績にどう影響する？\n"
    t1 += "半年分のデータで検証\n\n"
    t1 += "📊直近180日のトレンド分析\n"
    t1 += "#競馬予想 #AI予想 🧵↓"

    t2 = "📊 距離変更別の複勝率\n\n"
    for d in dist_data:
        rate = round(d['top3']/d['runs']*100, 1) if d['runs'] > 0 else 0
        t2 += f"・{d['change_type']}: 複勝率{rate}%({d['runs']}走)\n"
    t2 += "\n※ 直近180日の全レース対象"

    t3 = "💡 馬券に活かすポイント\n\n"
    t3 += "距離変更は重要なファクター\n"
    t3 += "木曜の注目馬でも\n"
    t3 += "条件替わりの馬をピックアップ中\n\n"
    t3 += "AIは過去の距離別成績を\n"
    t3 += "個別に評価しています🧠"

    return [t1, t2, t3]


# ─── 共通ヘルパー: 今週末の重賞データ取得 ───────────────────

# G1レース名リスト
G1_RACES = [
    '桜花賞', '皐月賞', '天皇賞', '日本ダービー', 'オークス', '宝塚記念',
    '菊花賞', '秋華賞', 'エリザベス女王杯', 'マイルチャンピオンシップ', 'マイルCS',
    'ジャパンカップ', 'ジャパンC', '有馬記念', '高松宮記念', 'フェブラリーS',
    'フェブラリーステークス', '大阪杯', 'NHKマイルC', 'NHKマイルカップ',
    'ヴィクトリアマイル', '安田記念', 'スプリンターズS', 'スプリンターズステークス',
    'チャンピオンズC', 'チャンピオンズカップ', '朝日杯', '阪神JF',
    'ホープフルS', 'ホープフルステークス',
]

# G2レース名リスト
G2_RACES = [
    '阪神牝馬S', 'ニュージーランドT', 'ニュージーランドトロフィー',
    '毎日杯', '日経賞', '阪神大賞典', 'スプリングS', 'スプリングステークス',
    '弥生賞', 'チューリップ賞', '中山記念', '京都記念', '小倉大賞典',
    '東京新聞杯', 'ダービー卿CT', 'ダービー卿チャレンジトロフィー',
    'マーチS', 'マーチステークス', 'ファルコンS', 'ファルコンステークス',
    '愛知杯', 'フィリーズレビュー', '金鯱賞', 'きさらぎ賞',
    '京王杯SC', 'セントウルS', 'オールカマー', '毎日王冠',
    '富士S', 'スワンS', 'アルゼンチン共和国杯', 'ステイヤーズS',
    '札幌記念', '新潟記念', '目黒記念', '産経大阪杯',
    '青葉賞', 'フローラS', 'セントライト記念', 'ローズS',
    '神戸新聞杯', '京都大賞典', 'デイリー杯',
]


def detect_grade(race_name, db_grade=None):
    """レース名またはDB格からG1/G2/G3/L/OPを判定

    Args:
        race_name: レース名
        db_grade: DBのgradeカラム値（G1/G2/G3/L/OP等）。あれば最優先。
    """
    # DB格が設定されていれば最優先
    if db_grade:
        # 正規化
        grade_map = {'GI': 'G1', 'GII': 'G2', 'GIII': 'G3'}
        normalized = grade_map.get(db_grade, db_grade)
        if normalized in ('G1', 'G2', 'G3', 'L', 'OP'):
            return normalized
        # 条件クラス（3勝クラス等）は空を返す
        return ''

    # フォールバック: レース名からの判定（G1/G2のみ確実に判定可能）
    for name in G1_RACES:
        if race_name.startswith(name) or race_name == name:
            return 'G1'
    for name in G2_RACES:
        if race_name.startswith(name) or race_name == name:
            return 'G2'
    # G3以下はレース名だけでは正確に判定不可のため空を返す
    return ''

def fetch_weekend_races():
    """来週末の11Rをスクレイピングし、DBに登録する"""
    from scraper import NetkeibaScraper
    import time as _time

    today = now_jst()
    dow = today.weekday()
    days_until_sat = (5 - dow) % 7
    if days_until_sat == 0 and dow != 5:
        days_until_sat = 7
    if dow == 5:
        days_until_sat = 0
    elif dow == 6:
        days_until_sat = 6

    next_sat = today + timedelta(days=days_until_sat)
    next_sun = next_sat + timedelta(days=1)

    with get_db() as conn:
        # 既に登録済みか確認
        existing = conn.execute("""
            SELECT COUNT(*) as c FROM races
            WHERE race_date BETWEEN ? AND ? AND race_number = 11
        """, (next_sat.strftime('%Y-%m-%d'), next_sun.strftime('%Y-%m-%d'))).fetchone()

        if existing['c'] > 0:
            print(f"✅ {next_sat.strftime('%m/%d')}-{next_sun.strftime('%m/%d')} のレースは登録済み({existing['c']}件)")
            return

        print(f"📥 {next_sat.strftime('%m/%d')}-{next_sun.strftime('%m/%d')} のレースを取得中...")
        scraper = NetkeibaScraper()
        registered = 0

        for target_date in [next_sat, next_sun]:
            date_str = target_date.strftime('%Y%m%d')
            try:
                race_ids = scraper.get_race_list_by_date(date_str)
                r11_ids = [rid for rid in race_ids if rid.endswith('11')]

                for rid in r11_ids:
                    # #169: 日付が読めないページでも一覧の日付で保存する (race_date="" を書かない)
                    data = scraper.scrape_shutuba(rid, race_date_hint=date_str)
                    if data:
                        # #169: 天候・馬場が空 (発表前) なら既存の値を空で消さない
                        from race_meta import keep_existing_race_meta
                        data = keep_existing_race_meta(rid, data, conn=conn)
                        # #185: 値が全部同じなら書き換えない (旧 INSERT OR REPLACE と同じ値)
                        from database import upsert_if_changed
                        upsert_if_changed(conn, "races", ("race_id",), {
                            "race_id": data['race_id'], "race_name": data['race_name'],
                            "race_date": data['race_date'], "venue": data['venue'],
                            "race_number": data['race_number'], "surface": data['surface'],
                            "distance": data['distance'], "grade": data['grade'],
                            "direction": data['direction'], "weather": data['weather'],
                            "track_condition": data['track_condition'],
                            "horse_count": data['horse_count'], "start_time": data['start_time'],
                        })

                        # 出走馬もresultsに仮登録（horse_number, horse_id, odds, popularity等）
                        # impost(斤量)もINSERTするように修正(features.pyがdtype要求するため必須)
                        entries = data.get('entries', [])
                        # 🆕 幽霊馬対策 (#43): 最新スクレイプの馬番に無い結果未確定レコードを削除
                        # (枠順確定前の仮馬番が確定後も残る「幽霊馬」を根絶。save_race_to_db と同じ)
                        _snums = [e.get('horse_number', 0) for e in entries if e.get('horse_number')]
                        # #150e: 5頭未満のスクレイプは取得失敗とみなし削除しない
                        if _snums and len(_snums) < 5:
                            print(f"  🛡 {rid}: 同期削除をスキップ ({len(_snums)}頭のみ取得)")
                            _snums = []
                        if _snums:
                            _ph = ",".join("?" * len(_snums))
                            conn.execute(
                                f"DELETE FROM results WHERE race_id = ? AND finish_position = 0 "
                                f"AND horse_number NOT IN ({_ph})",
                                (rid, *_snums)
                            )
                        for entry in entries:
                            if entry.get('horse_id'):
                                conn.execute("""
                                    INSERT OR IGNORE INTO results
                                    (race_id, horse_id, horse_number, odds, popularity, post_position,
                                     finish_position, finish_time, last_3f, passing_order, weight, weight_change, impost)
                                    VALUES (?,?,?,?,?,?, 0,0,0,0,0,0,?)
                                """, (rid, entry['horse_id'], entry.get('horse_number', 0),
                                      entry.get('odds', 0), entry.get('popularity', 0),
                                      entry.get('post_position', 0),
                                      entry.get('impost', 57.0)))
                                # horsesテーブルにも登録。#90: 化け名(U+FFFD)なら正しい名で自己修復。
                                # 生年は horse_id 先頭4桁。既存行は NULL の時だけ埋める
                                from database import birth_year_from_horse_id, BIRTH_YEAR_FILL_SQL
                                conn.execute(f"""
                                    INSERT INTO horses (horse_id, horse_name, birth_year)
                                    VALUES (?,?,?)
                                    ON CONFLICT(horse_id) DO UPDATE SET
                                        horse_name = CASE
                                            WHEN (horses.horse_name IS NULL OR horses.horse_name = ''
                                                  OR horses.horse_name LIKE '%'||CHAR(65533)||'%')
                                                 AND excluded.horse_name != ''
                                                 AND excluded.horse_name NOT LIKE '%'||CHAR(65533)||'%'
                                            THEN excluded.horse_name ELSE horses.horse_name END,
                                        {BIRTH_YEAR_FILL_SQL}
                                """, (entry['horse_id'], entry.get('horse_name', ''),
                                      birth_year_from_horse_id(entry['horse_id'])))

                        registered += 1
                        print(f"  ✅ {data['race_name']} ({data['venue']}{data['surface']}{data['distance']}m)")
                    _time.sleep(1)
            except Exception as e:
                print(f"  ⚠️ {date_str} スクレイピングエラー: {e}")

        conn.commit()
        print(f"✅ {registered}レース登録完了")


def get_weekend_graded_races(conn, allow_past=True):
    """今週末の11Rを取得。G1>G2>G3>OPでソート。

    allow_past=True (既定): 今週末レースが未登録なら直近の過去11Rにフォールバック
        (結果反映/ダッシュボード等、過去レースを扱う文脈用)。
    allow_past=False: 過去フォールバックを無効化 (#83)。朝/昼/夜の「今週の予告」
        投稿が、今週末レース未登録時に先週のレースを掴んで投稿する事故を防ぐ。
        2026-06-17 昼に函館スプリントS(6/13=先週)を今週予告として誤投稿した実害から導入。
    """
    today = now_jst()
    dow = today.weekday()
    days_until_sat = (5 - dow) % 7
    if days_until_sat == 0 and dow != 5:
        days_until_sat = 7
    if dow == 5:
        days_until_sat = 0
    elif dow == 6:
        days_until_sat = 6

    next_sat = today + timedelta(days=days_until_sat)
    next_sun = next_sat + timedelta(days=1)
    sat_str = next_sat.strftime('%Y-%m-%d')
    sun_str = next_sun.strftime('%Y-%m-%d')

    # まず来週末のレースを検索。
    # #129 (2026-08-28): 旧実装は `race_number = 11` 固定だったが、**メインレースは
    # 必ずしも11Rではない**。夏の薄暮開催など変則日程では重賞が7-8Rに組まれる
    # (2026-08-30 新潟記念=8R / 中京2歳S=7R、8/9・8/16・8/23 も同様で今夏は毎週発生)。
    # その結果、平日の題材が 11R の「3歳以上1勝クラス」になり、今週末の G3 を
    # 差し置いて平場を看板にしていた (ユーザー指摘)。
    # → 重賞・OP を番号に関係なく拾い、無ければ 11R にフォールバックする。
    result = conn.execute("""
        SELECT race_id, race_name, venue, surface, distance, grade, race_date, race_number
        FROM races
        WHERE race_date BETWEEN ? AND ?
          AND (grade IN ('G1','G2','G3','L','OP','リステッド') OR race_number = 11)
        ORDER BY race_date, venue
    """, (sat_str, sun_str)).fetchall()

    # 来週末のレースがなければ直近の11Rを使う (allow_past=True のときのみ)。
    # allow_past=False の前方視点投稿では、過去レースを掴むくらいなら空を返して
    # 呼び出し側にスキップさせる (#83: 先週レースの誤投稿防止)。
    if not result and allow_past:
        result = conn.execute("""
            SELECT race_id, race_name, venue, surface, distance, grade, race_date, race_number
            FROM races
            WHERE (grade IN ('G1','G2','G3','L','OP','リステッド') OR race_number = 11)
              AND race_date <= ?
            ORDER BY race_date DESC
            LIMIT 6
        """, (today.strftime('%Y-%m-%d'),)).fetchall()

    # sqlite3.Rowをdictに変換（.get()が使えるように）
    result = [dict(r) for r in result]

    # G1 > G2 > G3 > L > OP でソート
    grade_order = {'G1': 0, 'G2': 1, 'G3': 2, 'L': 3, 'OP': 4, '': 5}
    from race_utils import is_jump_race
    result = sorted(result, key=lambda r: (
        1 if is_jump_race(r.get('race_name', '')) else 0,     # #123: 障害は看板にしない
        grade_order.get(detect_grade(r['race_name'], r.get('grade')), 5),
        r.get('race_date', ''), r.get('venue', '')))

    return result


def get_race_jockeys(conn, race_id):
    """レースの出走馬の騎手名リストを取得"""
    rows = conn.execute("""
        SELECT DISTINCT r.jockey FROM results r
        WHERE r.race_id = ?
    """, (race_id,)).fetchall()
    if rows:
        return [r['jockey'] for r in rows if r['jockey']]

    # resultsにまだデータがない場合（レース前）、scrapedデータから取得を試みる
    # race_idから出馬表の騎手を取得
    return []


def get_entry_jockeys(race):
    """出馬表ページから今回の出走馬の騎手名リストを取得"""
    try:
        import re
        import requests
        from bs4 import BeautifulSoup
        url = f"https://race.netkeiba.com/race/shutuba.html?race_id={race['race_id']}"
        resp = requests.get(url, headers={
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                          'AppleWebKit/537.36 (KHTML, like Gecko) '
                          'Chrome/120.0.0.0 Safari/537.36'
        }, timeout=15)
        # #181: 旧実装は 'euc-jp' 決め打ちで、出馬表の UTF-8 化 (#85) 以降は騎手名が文字化けし、
        # 「今週騎乗する騎手」での絞り込み (2026-06-04 の絶対ルール) が1人も一致しなかった。
        from text_decode import decode_html
        soup = BeautifulSoup(decode_html(resp), 'lxml')
        table = soup.find('table', class_='Shutuba_Table')
        if not table:
            return []

        jockeys = []
        for tr in table.find_all('tr', class_='HorseList'):
            tds = tr.find_all('td')
            if len(tds) >= 7:
                jockey_td = tds[6]
                jockey_link = jockey_td.find('a')
                name = jockey_link.text.strip() if jockey_link else jockey_td.text.strip()
                if name and name != '○○':
                    jockeys.append(name)
        return jockeys
    except Exception as e:
        print(f"⚠️ 騎手取得エラー: {e}")
        return []


def filter_jockey_stats(jockey_stats, entry_jockeys):
    """コース騎手成績を出走馬の騎手でフィルタリング

    entry_jockeysが空の場合はそのまま返す（フォールバック）。
    騎手名は部分一致で照合（例: 'ルメール' と 'Ｃ．ルメール'）。
    """
    if not entry_jockeys:
        return jockey_stats

    filtered = []
    for j in jockey_stats:
        stat_name = j['jockey']
        for entry_name in entry_jockeys:
            # 部分一致（姓だけの場合に対応）
            if entry_name in stat_name or stat_name in entry_name:
                filtered.append(j)
                break
    return filtered if filtered else jockey_stats[:3]  # フィルタ結果が空なら上位3人


def get_main_weekend_race(conn):
    """今週末の最もグレードの高い重賞を1つ返す"""
    races = get_weekend_graded_races(conn)
    if races:
        return races[0]
    return None


def get_todays_race(conn, slot=0):
    """今日の曜日＋時間帯に応じて週末レースをローテーションで返す。

    方針: 同じレースを複数日 featured するのは OK(同レースのストーリー積み上げ)。
    重複防止は build_morning/weekday/evening_tweet が dow 別 angle で
    違う content を出すことで実現する(同じハッシュは content_key で弾く)。

    slot: 0=朝, 1=昼, 2=夜

    重賞3件: dow と slot を組合せてローテ
    重賞2件: 同上(2巡で1サイクル)
    重賞1件: 全て同レース(同じレースだが日替りで content 変わる)
    金曜: メイン固定

    🛡 #83: 前方視点の投稿 (朝/昼/夜) は過去レースを絶対に返さない。
    get_weekend_graded_races の過去フォールバックが暴発すると先週のレースを
    「今週の予告」として投稿してしまう (2026-06-17 昼に函館スプリントS=6/13 を
    今週予告として誤投稿した実害)。allow_past=False + race_date>=today の二重防御で、
    今週末レース未登録時は None を返してスキップさせる (誤投稿より無投稿が遥かにマシ)。
    """
    today_str = now_jst().strftime('%Y-%m-%d')
    all_races = [r for r in get_weekend_graded_races(conn, allow_past=False)
                 if (r['race_date'] or '') >= today_str]
    if not all_races:
        return None

    graded = [r for r in all_races
              if detect_grade(r['race_name'], r.get('grade')) in ('G1', 'G2', 'G3')]
    if not graded:
        graded = all_races[:1]

    # #104: 重賞が1-2件しかない週は OP/リステッド → その他特別 を足して最大3レースで
    # ローテする。旧実装は重賞1件の週に全平日スロットが同一レース一色になり
    # 「七夕賞ばっかりで内容が薄い」(2026-07-07 ユーザー指摘) 状態だった。
    # graded[0] (最上位グレード) は先頭を維持 = 金曜のメイン固定はこれまで通り。
    if len(graded) < 3:
        _in = {r.get('race_id') for r in graded}
        _extras = [r for r in all_races if r.get('race_id') not in _in]
        _extras.sort(key=lambda r: 0 if (r.get('grade') or '') in ('OP', 'L', 'リステッド') else 1)
        graded = graded + _extras[:3 - len(graded)]

    dow = now_jst().weekday()  # 0=月 ... 4=金

    if len(graded) == 1:
        return graded[0]

    if dow == 4:  # 金曜はメイン固定(まとめツイート用)
        return graded[0]

    # ローテ式: dow * 3 + slot を使うことで slot 跨ぎ・日跨ぎでも循環する
    idx = (dow * 3 + slot) % len(graded)
    return graded[idx]


def get_top_races(conn, n=3):
    """今週末のG1>G2>G3順で最大n件のレースを返す"""
    races = get_weekend_graded_races(conn)
    return races[:n]


def get_frame_stats(conn, venue, surface, distance):
    """枠順別複勝率を返す"""
    stats = []
    for pos in range(1, 9):
        r = conn.execute("""
            SELECT COUNT(*) as t, SUM(CASE WHEN r.finish_position<=3 THEN 1 ELSE 0 END) as t3
            FROM results r JOIN races ra ON r.race_id=ra.race_id
            WHERE ra.venue=? AND ra.surface=? AND ra.distance=? AND r.finish_position>0 AND r.post_position=?
        """, (venue, surface, distance, pos)).fetchone()
        rate = round(r['t3'] / r['t'] * 100, 1) if r['t'] > 0 else 0
        stats.append({'pos': pos, 'total': r['t'], 't3': r['t3'], 'rate': rate})
    return stats


def get_sire_course_stats(conn, sire, venue, surface, distance):
    """種牡馬×コースの成績"""
    r = conn.execute("""
        SELECT COUNT(*) as runs, SUM(CASE WHEN r.finish_position<=3 THEN 1 ELSE 0 END) as t3,
               SUM(CASE WHEN r.finish_position=1 THEN 1 ELSE 0 END) as wins, AVG(r.last_3f) as avg3f
        FROM results r JOIN races ra ON r.race_id=ra.race_id JOIN horses h ON r.horse_id=h.horse_id
        WHERE ra.venue=? AND ra.surface=? AND ra.distance=? AND r.finish_position>0 AND h.sire=?
    """, (venue, surface, distance, sire)).fetchone()
    if r and r['runs'] and r['runs'] > 0:
        return {'runs': r['runs'], 't3': r['t3'], 'wins': r['wins'],
                'rate': round(r['t3'] / r['runs'] * 100, 1),
                'avg3f': round(r['avg3f'], 1) if r['avg3f'] else None}
    return {'runs': 0, 't3': 0, 'wins': 0, 'rate': 0, 'avg3f': None}


def get_damsire_course_stats(conn, damsire, venue, surface, distance):
    """母父×コースの成績"""
    r = conn.execute("""
        SELECT COUNT(*) as runs, SUM(CASE WHEN r.finish_position<=3 THEN 1 ELSE 0 END) as t3
        FROM results r JOIN races ra ON r.race_id=ra.race_id JOIN horses h ON r.horse_id=h.horse_id
        WHERE ra.venue=? AND ra.surface=? AND ra.distance=? AND r.finish_position>0 AND h.damsire=?
    """, (venue, surface, distance, damsire)).fetchone()
    if r and r['runs'] and r['runs'] > 0:
        return {'runs': r['runs'], 't3': r['t3'], 'rate': round(r['t3'] / r['runs'] * 100, 1)}
    return {'runs': 0, 't3': 0, 'rate': 0}


def get_last3f_stats(conn, venue, surface, distance):
    """上がり3F別成績"""
    stats = []
    for label, lo, hi in [("33秒台以下", 30, 33.999), ("34秒台", 34, 34.999),
                           ("35秒台", 35, 35.999), ("36秒以上", 36, 45)]:
        r = conn.execute("""
            SELECT COUNT(*) as t, SUM(CASE WHEN r.finish_position<=3 THEN 1 ELSE 0 END) as t3,
                   SUM(CASE WHEN r.finish_position=1 THEN 1 ELSE 0 END) as w
            FROM results r JOIN races ra ON r.race_id=ra.race_id
            WHERE ra.venue=? AND ra.surface=? AND ra.distance=? AND r.finish_position>0
            AND r.last_3f BETWEEN ? AND ?
        """, (venue, surface, distance, lo, hi)).fetchone()
        if r and r['t'] > 0:
            stats.append({'label': label, 'total': r['t'],
                          'win_rate': round(r['w'] / r['t'] * 100, 1),
                          'top3_rate': round(r['t3'] / r['t'] * 100, 1)})
    return stats


def get_popularity_stats(conn, venue, surface, distance):
    """人気別成績"""
    stats = []
    for label, lo, hi in [("1-3番人気", 1, 3), ("4-6番人気", 4, 6),
                           ("7-9番人気", 7, 9), ("10番人気〜", 10, 30)]:
        r = conn.execute("""
            SELECT COUNT(*) as t, SUM(CASE WHEN r.finish_position<=3 THEN 1 ELSE 0 END) as t3,
                   SUM(CASE WHEN r.finish_position=1 THEN 1 ELSE 0 END) as w
            FROM results r JOIN races ra ON r.race_id=ra.race_id
            WHERE ra.venue=? AND ra.surface=? AND ra.distance=? AND r.finish_position>0
            AND r.popularity BETWEEN ? AND ?
        """, (venue, surface, distance, lo, hi)).fetchone()
        if r and r['t'] > 0:
            stats.append({'label': label, 'total': r['t'],
                          'win_rate': round(r['w'] / r['t'] * 100, 1),
                          'top3_rate': round(r['t3'] / r['t'] * 100, 1)})
    return stats


def entries_have_sire(entries):
    """出走馬リストにsire情報があるか判定"""
    return any(e['sire'] for e in entries) if entries else False


def get_course_top_sires(conn, venue, surface, distance, limit=5):
    """コース全体の種牡馬複勝率ランキング"""
    return conn.execute("""
        SELECT h.sire, COUNT(*) as runs,
               SUM(CASE WHEN r.finish_position<=3 THEN 1 ELSE 0 END) as t3,
               ROUND(SUM(CASE WHEN r.finish_position<=3 THEN 1.0 ELSE 0 END)/COUNT(*)*100, 1) as rate
        FROM results r JOIN races ra ON r.race_id=ra.race_id
        JOIN horses h ON r.horse_id=h.horse_id
        WHERE ra.venue=? AND ra.surface=? AND ra.distance=?
        AND r.finish_position>0 AND h.sire IS NOT NULL AND h.sire != ''
        GROUP BY h.sire HAVING runs >= 5
        ORDER BY rate DESC LIMIT ?
    """, (venue, surface, distance, limit)).fetchall()


def get_course_top_damsires(conn, venue, surface, distance, limit=5):
    """コース全体の母父複勝率ランキング"""
    return conn.execute("""
        SELECT h.damsire, COUNT(*) as runs,
               SUM(CASE WHEN r.finish_position<=3 THEN 1 ELSE 0 END) as t3,
               ROUND(SUM(CASE WHEN r.finish_position<=3 THEN 1.0 ELSE 0 END)/COUNT(*)*100, 1) as rate
        FROM results r JOIN races ra ON r.race_id=ra.race_id
        JOIN horses h ON r.horse_id=h.horse_id
        WHERE ra.venue=? AND ra.surface=? AND ra.distance=?
        AND r.finish_position>0 AND h.damsire IS NOT NULL AND h.damsire != ''
        GROUP BY h.damsire HAVING runs >= 5
        ORDER BY rate DESC LIMIT ?
    """, (venue, surface, distance, limit)).fetchall()


def get_race_entries(conn, race_id):
    """レースの出走馬情報を取得"""
    return conn.execute("""
        SELECT r.horse_number, r.horse_id, r.odds, r.popularity, r.post_position,
               h.horse_name, h.sire, h.damsire, j.jockey_name
        FROM results r LEFT JOIN horses h ON r.horse_id=h.horse_id
        LEFT JOIN jockeys j ON r.jockey_id=j.jockey_id
        WHERE r.race_id=? ORDER BY r.horse_number
    """, (race_id,)).fetchall()


def make_race_hashtags(race):
    """レースからハッシュタグを生成 (brand line は冗長なので省略)"""
    tag = race['race_name'].replace(' ', '').replace('　', '')
    return f"#{tag} #競馬予想 #AI予想"


# ─── DB統計情報（投稿に期間情報を自動挿入） ───

_db_stats_cache = None

def get_db_stats(conn=None):
    """DB全体の統計情報を取得（キャッシュ付き）"""
    global _db_stats_cache
    if _db_stats_cache:
        return _db_stats_cache

    def _query(c):
        row = c.execute("""
            SELECT MIN(race_date) as start_date, MAX(race_date) as end_date,
                   COUNT(DISTINCT race_id) as race_count
            FROM races WHERE race_date < date('now', '+1 day')
        """).fetchone()
        total = c.execute("""
            SELECT COUNT(*) as c FROM results WHERE finish_position > 0
        """).fetchone()
        return {
            'start_date': row['start_date'],
            'end_date': row['end_date'],
            'race_count': row['race_count'],
            'horse_count': total['c'],
        }

    if conn:
        _db_stats_cache = _query(conn)
    else:
        with get_db() as c:
            _db_stats_cache = _query(c)
    return _db_stats_cache


def data_credit(conn=None, short=False):
    """投稿末尾のクレジット（固定テキスト）"""
    if short:
        return "🧠 AI KEIBA PREDICTOR"
    else:
        return "🧠 AI KEIBA PREDICTOR | EQUINOX Lab"


def generate_pickup_horse():
    """木曜: 今週末の注目馬（3つの切り口）"""
    today = now_jst()

    # 今週末のレース日を特定
    with get_db() as conn:
        weekend = conn.execute("""
            SELECT DISTINCT race_date FROM races
            WHERE race_date > date('now') AND race_date <= date('now', '+7 days')
            ORDER BY race_date LIMIT 2
        """).fetchall()

    if not weekend:
        return None  # データ不足時はスキップ

    weekend_dates = [w['race_date'] for w in weekend]
    weekend_str = "・".join([f"{datetime.strptime(d,'%Y-%m-%d').month}/{datetime.strptime(d,'%Y-%m-%d').day}" for d in weekend_dates])

    with get_db() as conn:
        # ① 条件替わり: 前走は不得意条件で凡走→今週は得意条件
        dist_change = conn.execute("""
            WITH weekend_entries AS (
                SELECT r.horse_id, ra.race_name, ra.distance, ra.surface
                FROM results r
                JOIN races ra ON r.race_id = ra.race_id
                WHERE ra.race_date > date('now') AND ra.race_date <= date('now', '+7 days')
                AND r.finish_position = 0
            ),
            last_race AS (
                SELECT r.horse_id, ra.distance as last_dist, ra.surface as last_surf,
                       r.finish_position as last_pos,
                       ROW_NUMBER() OVER (PARTITION BY r.horse_id ORDER BY ra.race_date DESC) as rn
                FROM results r JOIN races ra ON r.race_id = ra.race_id
                WHERE r.finish_position > 0
            ),
            good_cond AS (
                SELECT r.horse_id, ra.distance, ra.surface,
                       COUNT(*) as runs,
                       SUM(CASE WHEN r.finish_position <= 3 THEN 1 ELSE 0 END) as top3
                FROM results r JOIN races ra ON r.race_id = ra.race_id
                WHERE r.finish_position > 0
                GROUP BY r.horse_id, ra.distance, ra.surface
                HAVING runs >= 2 AND top3 >= 1
            )
            SELECT h.horse_name, we.race_name,
                   lr.last_surf||lr.last_dist||'m' as last_cond, lr.last_pos,
                   we.surface||we.distance||'m' as this_cond,
                   gc.runs, gc.top3
            FROM weekend_entries we
            JOIN horses h ON we.horse_id = h.horse_id
            JOIN last_race lr ON we.horse_id = lr.horse_id AND lr.rn = 1
            JOIN good_cond gc ON we.horse_id = gc.horse_id
                AND gc.distance = we.distance AND gc.surface = we.surface
            WHERE (we.distance != lr.last_dist OR we.surface != lr.last_surf)
            AND lr.last_pos >= 4
            ORDER BY CAST(gc.top3 AS FLOAT)/gc.runs DESC
            LIMIT 3
        """).fetchall()

        # ③ ベストタイム上位なのに前走凡走
        si_adv = conn.execute("""
            WITH weekend_entries AS (
                SELECT r.horse_id, ra.race_id, ra.race_name, ra.distance, ra.surface
                FROM results r JOIN races ra ON r.race_id = ra.race_id
                WHERE ra.race_date > date('now') AND ra.race_date <= date('now', '+7 days')
                AND r.finish_position = 0
            ),
            best_time AS (
                SELECT r.horse_id, MIN(r.finish_time_seconds) as bt, ra.distance, ra.surface
                FROM results r JOIN races ra ON r.race_id = ra.race_id
                WHERE r.finish_position > 0 AND r.finish_time_seconds > 0
                GROUP BY r.horse_id, ra.distance, ra.surface
            ),
            ranked AS (
                SELECT we.race_id, we.race_name, we.horse_id, bt.bt,
                       RANK() OVER (PARTITION BY we.race_id ORDER BY bt.bt) as rnk,
                       COUNT(*) OVER (PARTITION BY we.race_id) as total
                FROM weekend_entries we
                JOIN best_time bt ON we.horse_id = bt.horse_id
                    AND bt.distance = we.distance AND bt.surface = we.surface
            ),
            last_race AS (
                SELECT r.horse_id, r.finish_position as last_pos,
                       ROW_NUMBER() OVER (PARTITION BY r.horse_id ORDER BY ra.race_date DESC) as rn
                FROM results r JOIN races ra ON r.race_id = ra.race_id
                WHERE r.finish_position > 0
            )
            SELECT h.horse_name, rk.race_name, rk.rnk, rk.total, lr.last_pos
            FROM ranked rk
            JOIN horses h ON rk.horse_id = h.horse_id
            JOIN last_race lr ON rk.horse_id = lr.horse_id AND lr.rn = 1
            WHERE rk.rnk <= 2 AND lr.last_pos >= 4 AND rk.total >= 3
            ORDER BY rk.race_name, rk.rnk
            LIMIT 3
        """).fetchall()

        # ④ コース替わり: 得意競馬場に替わる
        venue_change = conn.execute("""
            WITH weekend_entries AS (
                SELECT r.horse_id, ra.race_name, ra.venue
                FROM results r JOIN races ra ON r.race_id = ra.race_id
                WHERE ra.race_date > date('now') AND ra.race_date <= date('now', '+7 days')
                AND r.finish_position = 0
            ),
            last_race AS (
                SELECT r.horse_id, ra.venue as last_venue, r.finish_position as last_pos,
                       ROW_NUMBER() OVER (PARTITION BY r.horse_id ORDER BY ra.race_date DESC) as rn
                FROM results r JOIN races ra ON r.race_id = ra.race_id
                WHERE r.finish_position > 0
            ),
            venue_rec AS (
                SELECT r.horse_id, ra.venue, COUNT(*) as runs,
                       SUM(CASE WHEN r.finish_position <= 3 THEN 1 ELSE 0 END) as top3
                FROM results r JOIN races ra ON r.race_id = ra.race_id
                WHERE r.finish_position > 0
                GROUP BY r.horse_id, ra.venue
                HAVING runs >= 2 AND top3 >= 1
            )
            SELECT h.horse_name, we.race_name, we.venue,
                   lr.last_venue, lr.last_pos, vr.runs, vr.top3
            FROM weekend_entries we
            JOIN horses h ON we.horse_id = h.horse_id
            JOIN last_race lr ON we.horse_id = lr.horse_id AND lr.rn = 1
            JOIN venue_rec vr ON we.horse_id = vr.horse_id AND vr.venue = we.venue
            WHERE we.venue != lr.last_venue AND lr.last_pos >= 4
            ORDER BY CAST(vr.top3 AS FLOAT)/vr.runs DESC
            LIMIT 3
        """).fetchall()

    # データがなければコラムに切替
    if not dist_change and not si_adv and not venue_change:
        return None  # データ不足時はスキップ

    # ── ツイート1: フック ──
    t1 = f"🔍 今週末({weekend_str})の注目馬\n\n"
    t1 += "前走凡走でも今回条件が変わる馬を\n"
    t1 += "3つの切り口でAIがピックアップ\n\n"
    t1 += f"{data_credit(short=True)}\n"
    t1 += "#競馬予想 #AI予想 🧵↓"

    # ── ツイート2: データ ──
    t2 = ""
    if dist_change:
        t2 += "🔄 条件替わりで好走期待\n"
        for h in dist_change:
            rate = round(h['top3']/h['runs']*100)
            t2 += f"・{h['horse_name']}({h['race_name']})\n"
            t2 += f" 前走{h['last_cond']}{h['last_pos']}着→今週{h['this_cond']}\n"
            t2 += f" 同条件{h['runs']}走 複勝率{rate}%\n"

    if venue_change:
        if t2:
            t2 += "\n"
        t2 += "🏟️ 得意競馬場に替わる\n"
        for h in venue_change:
            rate = round(h['top3']/h['runs']*100)
            t2 += f"・{h['horse_name']}({h['race_name']})\n"
            t2 += f" 前走{h['last_venue']}{h['last_pos']}着→今週{h['venue']}\n"
            t2 += f" {h['venue']}{h['runs']}走 複勝率{rate}%\n"

    if si_adv:
        if t2:
            t2 += "\n"
        t2 += "⏱️ タイム上位なのに前走凡走\n"
        for h in si_adv:
            t2 += f"・{h['horse_name']}({h['race_name']})\n"
            t2 += f" 前走{h['last_pos']}着→同距離ベスト{h['total']}頭中{h['rnk']}位\n"

    if not t2:
        t2 = "今週はデータ該当馬が少なめ。\n週末のAI予想をお待ちください。"

    # ── ツイート3: 解説 ──
    t3 = "💡 なぜ前走凡走馬に注目？\n\n"
    t3 += "前走の着順が悪いと人気が落ちる\n"
    t3 += "→ オッズが高くなる\n"
    t3 += "→ 条件が合えば期待値が跳ねる\n\n"
    t3 += "土曜朝にメインレースの\n"
    t3 += "AI予想を配信予定🔔"

    return [t1, t2, t3]


def generate_race_data_analysis():
    """火曜: 今週末の開催コース傾向をデータ分析"""
    today = now_jst()

    try:
        with get_db() as conn:
            # 今週末のレースの開催場所を取得
            venues = conn.execute("""
                SELECT DISTINCT venue FROM races
                WHERE race_date > date('now') AND race_date <= date('now', '+7 days')
                AND venue IS NOT NULL AND venue != ''
            """).fetchall()

            if not venues:
                return None  # データ不足時はスキップ

            venue_names = [v['venue'] for v in venues]
            tweets = []

            t1 = f"📊 今週末の開催場データ分析\n\n"
            t1 += f"🏟️ 開催: {'・'.join(venue_names)}\n\n"

            for vname in venue_names[:2]:  # 最大2場
                # そのコースの過去データ
                stats = conn.execute("""
                    SELECT COUNT(*) as total,
                           SUM(CASE WHEN r.popularity = 1 AND r.finish_position = 1 THEN 1 ELSE 0 END) as fav_wins,
                           SUM(CASE WHEN r.popularity >= 6 AND r.finish_position <= 3 THEN 1 ELSE 0 END) as dark_top3
                    FROM results r JOIN races ra ON r.race_id = ra.race_id
                    WHERE ra.venue = ? AND r.finish_position > 0
                """, (vname,)).fetchone()

                if stats and stats['total'] > 0:
                    fav_r = round(stats['fav_wins'] / stats['total'] * 100, 1)
                    dark_r = round(stats['dark_top3'] / stats['total'] * 100, 1)
                    t1 += f"📍 {vname}\n"
                    t1 += f" 1番人気勝率: {fav_r}%\n"
                    t1 += f" 6番人気以下の複勝率: {dark_r}%\n"
                    if fav_r >= 35:
                        t1 += f" → 堅い傾向。本命から入りたい🔒\n"
                    elif dark_r >= 20:
                        t1 += f" → 穴馬が走る。ワイド注目🎯\n"
                    else:
                        t1 += f" → 中穴狙いが面白い💡\n"
                    t1 += "\n"

            t1 += f"週末の予想はこちら👇\n"
            t1 += f"{NOTE_URL}\n\n"
            t1 += "#競馬データ #コース傾向"

            # ハッシュタグに場名追加
            for vname in venue_names[:2]:
                t1 += f" #{vname}競馬"

            return t1

    except Exception as e:
        print(f"⚠️ レースデータ分析エラー: {e}")
        return None  # データ不足時はスキップ


def generate_horse_spotlight():
    """水曜: 今週末出走予定の注目馬をスポットライト"""
    today = now_jst()

    try:
        with get_db() as conn:
            # 今週末のメインレース(11R)の予測データから上位馬を取得
            main_races = conn.execute("""
                SELECT ra.race_id, ra.race_name, ra.venue, ra.surface,
                       ra.distance, ra.grade, ra.race_date,
                       pc.predictions_json
                FROM races ra
                JOIN predictions_cache pc ON ra.race_id = pc.race_id
                WHERE ra.race_date > date('now') AND ra.race_date <= date('now', '+7 days')
                AND ra.race_number >= 10
                ORDER BY ra.grade DESC, ra.race_number DESC
            """).fetchall()

            if not main_races:
                return None  # データ不足時はスキップ

            # 最もグレードの高いレースから注目馬を選出
            spotlight_race = main_races[0]
            preds = json.loads(spotlight_race['predictions_json']) if spotlight_race['predictions_json'] else []

            if len(preds) < 2:
                return None  # データ不足時はスキップ

            top = preds[0]
            rival = preds[1]

            rd = datetime.strptime(spotlight_race['race_date'], '%Y-%m-%d')
            dow = ['月','火','水','木','金','土','日'][rd.weekday()]

            t = f"🌟 今週の注目馬\n\n"
            t += f"📍 {spotlight_race['venue']} {spotlight_race['race_name']}\n"
            if spotlight_race.get('grade'):
                t += f"🏆 {spotlight_race['grade']} "
            t += f"{spotlight_race['surface']}{spotlight_race['distance']}m\n"
            t += f"📅 {rd.month}/{rd.day}({dow})\n\n"

            # ◎の馬の詳細
            win_pct = top.get('pred_win_display_pct') or top.get('pred_win_pct', top.get('pred_win', 0))
            t += f"◎ {top.get('horse_name', '?')}\n"
            t += f" AI勝率: {win_pct:.1f}%\n"
            if top.get('reasons'):
                for r in top['reasons'][:2]:
                    t += f" ✅ {r}\n"

            t += f"\n○ {rival.get('horse_name', '?')}\n"
            rival_pct = rival.get('pred_win_display_pct') or rival.get('pred_win_pct', rival.get('pred_win', 0))
            t += f" AI勝率: {rival_pct:.1f}%\n\n"

            gap = win_pct - rival_pct
            if gap >= 10:
                t += "→ ◎が頭一つ抜けている構図🔥\n"
            elif gap >= 3:
                t += "→ 実力拮抗。展開次第で逆転も💥\n"
            else:
                t += "→ 大混戦。穴馬の台頭にも注意⚡\n"

            t += f"\n詳細予想は週末朝に配信👇\n"
            t += f"{NOTE_URL}\n\n"

            # ハッシュタグ
            race_tag = spotlight_race['race_name'].replace(' ', '').replace('　', '')
            t += f"#競馬予想 #{race_tag}"

            return t

    except Exception as e:
        print(f"⚠️ 注目馬スポットライトエラー: {e}")
        return None  # データ不足時はスキップ


def generate_weekend_preview():
    """金曜: 今週末の重賞＋AI注目馬（3ツイート）"""
    today = now_jst()

    with get_db() as conn:
        # 今週末のレース（11R）を取得
        races_11r = conn.execute("""
            SELECT ra.race_id, ra.race_name, ra.venue, ra.distance,
                   ra.surface, ra.race_date
            FROM races ra
            WHERE ra.race_date > date('now') AND ra.race_date <= date('now', '+7 days')
            AND ra.race_number = 11
            ORDER BY ra.race_date, ra.venue
        """).fetchall()

        if not races_11r:
            return None  # データ不足時はスキップ

        # 各レースのAI予測上位を取得
        race_picks = []
        for race in races_11r:
            pred = conn.execute("""
                SELECT predictions_json FROM predictions_cache
                WHERE race_id = ?
            """, (race['race_id'],)).fetchone()

            top_horses = []
            if pred and pred['predictions_json']:
                preds = json.loads(pred['predictions_json'])
                top_horses = [p.get('horse_name', '?') for p in preds[:2]]

            race_picks.append({
                'venue': race['venue'],
                'name': race['race_name'],
                'surface': race['surface'],
                'distance': race['distance'],
                'date': race['race_date'],
                'picks': top_horses,
            })

        # 開催場所
        venues = list(set(r['venue'] for r in races_11r))
        dates = sorted(set(r['race_date'] for r in races_11r))
        dow_labels = {5: '土', 6: '日', 0: '月'}
        date_parts = []
        for d in dates:
            dt = datetime.strptime(d, '%Y-%m-%d')
            dow = dow_labels.get(dt.weekday(), '')
            date_parts.append(f"{dt.month}/{dt.day}({dow})")
        date_str = "・".join(date_parts)

    # ツイート1: フック
    t1 = f"📅 今週末のレース\n"
    t1 += f"{date_str}\n"
    t1 += f"開催: {'・'.join(venues)}\n\n"
    t1 += "メインレースのAI注目馬を\n"
    t1 += "一足先にチラ見せ\n\n"
    t1 += f"{data_credit(short=True)}\n"
    t1 += "#競馬予想 #AI予想 🧵↓"

    # ツイート2: 日付別にグループ化
    t2 = ""
    from itertools import groupby
    for date_key, group in groupby(race_picks, key=lambda x: x['date']):
        dt = datetime.strptime(date_key, '%Y-%m-%d')
        dow = dow_labels.get(dt.weekday(), '')
        t2 += f"📆 {dt.month}/{dt.day}({dow})\n"
        for rp in group:
            t2 += f"🏇{rp['venue']} {rp['name']}\n"
            t2 += f" {rp['surface']}{rp['distance']}m"
            if rp['picks']:
                t2 += f" AI注目:{'/'.join(rp['picks'])}\n"
            else:
                t2 += " AI注目:分析中\n"
        t2 += "\n"

    # ツイート3: 配信案内
    t3 = "🔔 明日朝9時半すぎにAI印の最終予想を配信\n\n"
    t3 += "各レースの◎○▲△と\n"
    t3 += "AI印を注目レース分 公開\n\n"   # #150: 記号列挙と「全レース」の過大予告をやめる
    t3 += "フォロー&通知ONで\n"
    t3 += "見逃さないようにしてください👀"

    return [t1, t2, t3]


# ─── 土曜夜: 全レース答え合わせ ───
def cmd_answer_check(args):
    """当日の全レースの◎の着順を集計して答え合わせ投稿"""
    date_str = args.date
    dt = datetime.strptime(date_str, "%Y%m%d")
    weekday = ["月", "火", "水", "木", "金", "土", "日"][dt.weekday()]
    date_label = f"{dt.month}/{dt.day}({weekday})"
    date_hyphen = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"

    with get_db() as conn:
        # 全レース（11Rだけでなく全R）の◎の着順を取得
        races = conn.execute("""
            SELECT ra.race_id, ra.race_name, ra.venue, ra.race_number,
                   pc.predictions_json
            FROM races ra
            JOIN predictions_cache pc ON ra.race_id = pc.race_id
            WHERE (ra.race_date = ? OR ra.race_date = ?)
            ORDER BY ra.venue, ra.race_number
        """, (date_str, date_hyphen)).fetchall()

        if not races:
            print(f"❌ {date_str} の予測データがありません")
            return

        total = 0
        honmei_wins = 0
        honmei_top3 = 0
        highlights = []  # 高オッズ的中

        for race in races:
            preds = json.loads(race['predictions_json']) if race['predictions_json'] else []
            if not preds:
                continue

            # ◎を特定
            honmei = None
            for p in preds:
                if p.get('mark') == '◎':
                    honmei = p
                    break
            if not honmei:
                honmei = preds[0] if preds else None
            if not honmei:
                continue

            hn = honmei.get('horse_number', 0)
            horse_name = honmei.get('horse_name', '?')

            # 着順取得
            actual = conn.execute("""
                SELECT finish_position, odds FROM results
                WHERE race_id = ? AND horse_number = ?
                AND finish_position > 0
            """, (race['race_id'], hn)).fetchone()

            if not actual:
                continue

            total += 1
            fp = actual['finish_position']
            odds = actual['odds'] or 0

            if fp == 1:
                honmei_wins += 1
                honmei_top3 += 1
                if odds >= 3.0:  # 3倍以上の的中はハイライト
                    highlights.append({
                        'venue': race['venue'],
                        'race_number': race['race_number'],
                        'horse_name': horse_name,
                        'odds': odds,
                        'position': fp,
                    })
            elif fp <= 3:
                honmei_top3 += 1

    if total == 0:
        print(f"❌ {date_str} の結果がまだ出ていません")
        return

    win_rate = round(honmei_wins / total * 100) if total > 0 else 0
    top3_rate = round(honmei_top3 / total * 100) if total > 0 else 0

    # ── ツイート1: 概要 ──
    t1 = f"📊 {date_label} AI予想の答え合わせ\n\n"
    t1 += f"全{total}レースの◎結果:\n"
    t1 += f"🥇 1着: {honmei_wins}回（{win_rate}%）\n"
    t1 += f"🏅 3着内: {honmei_top3}回（{top3_rate}%）\n\n"

    if win_rate >= 30:
        t1 += "好調をキープ📈\n"
    elif win_rate >= 20:
        t1 += "安定の成績📊\n"
    else:
        t1 += "反省点を次に活かします📝\n"

    t1 += f"\n{data_credit(short=True)}\n#競馬予想 #AI予想 #競馬結果"

    # ── ツイート2: ハイライト ──
    t2 = ""
    if highlights:
        t2 = "💰 注目の的中\n\n"
        for h in sorted(highlights, key=lambda x: x['odds'], reverse=True)[:5]:
            t2 += f"✅ {h['venue']}{h['race_number']}R "
            t2 += f"◎{h['horse_name']} → {h['position']}着"
            t2 += f"（{h['odds']:.1f}倍）\n"
    else:
        t2 = "📋 1着的中は人気馬中心でした\n\n"
        t2 += "高配当の的中はなし\n"
        t2 += "次回は穴馬の精度向上を目指します"

    # ── ツイート3: 次回予告 ──
    is_saturday = dt.weekday() == 5
    t3 = ""
    if is_saturday:
        t3 = "🔔 明日もAI予想を配信\n\n"
        t3 += "朝9時半すぎにAI印の最終予想を投稿\n"
        t3 += "フォロー&通知ONで見逃さない👀"
    else:
        t3 = "🔔 来週も毎日配信\n\n"
        t3 += "火〜木: 重賞データ分析（note）\n"
        t3 += "土日朝: 全レースAI予想\n\n"
        t3 += "フォローして見逃さないでください🔔"

    tweets = [t1, t2, t3]

    client = None
    threads_client = load_threads_client()
    if not args.dry_run:
        client = load_x_client()
        # #130 (2026-08-28): X が使えない時に return すると **Threads まで止まる**。
        # X はクレジット枯渇・tier 制限・Cloudflare 等で落ちることが実際に何度もあり
        # (#23/#47)、現在も投稿不能。片方が死んでももう片方は配信を続ける。
        if not client and not threads_client:
            print("❌ X も Threads も利用できないため投稿中止")
            return
        if not client:
            print("⚠️ X が利用不可 — Threads のみに投稿します")

    # #140: どのスロットの投稿かを計測に残す (旧実装は 40件中37件が「型なし」で
    # 時間帯別の比較ができなかった)
    post_thread(client, tweets, dry_run=args.dry_run, threads_client=threads_client,
                threads_meta={"slot": "answer_check"})


# ─── 日曜夜: 週間ROIレビュー ───
def cmd_weekly_review(args):
    """今週末（土日）の全レースROIをまとめて報告"""
    today = now_jst()
    # 直近の土日を取得
    if today.weekday() == 6:  # 日曜
        sun = today
        sat = today - timedelta(days=1)
    elif today.weekday() == 5:  # 土曜
        sat = today
        sun = today + timedelta(days=1)
    else:
        # 平日の場合は先週末
        days_since_sun = today.weekday() + 1
        sun = today - timedelta(days=days_since_sun)
        sat = sun - timedelta(days=1)

    sat_str = sat.strftime("%Y-%m-%d")
    sun_str = sun.strftime("%Y-%m-%d")
    dr = f"{sat.month}/{sat.day}-{sun.month}/{sun.day}"

    with get_db() as conn:
        # 全レースの◎の着順を集計
        races = conn.execute("""
            SELECT ra.race_id, ra.race_name, ra.venue,
                   pc.predictions_json, pc.all_bets_json
            FROM races ra
            JOIN predictions_cache pc ON ra.race_id = pc.race_id
            WHERE ra.race_date IN (?, ?)
            ORDER BY ra.race_date, ra.venue, ra.race_number
        """, (sat_str, sun_str)).fetchall()

        if not races:
            print(f"❌ {dr} の予測データがありません")
            # フォールバック
            args_mock = type('Args', (), {'dry_run': getattr(args, 'dry_run', False)})()
            return cmd_weekday(args_mock)

        total_races = 0
        honmei_wins = 0
        honmei_top3 = 0
        total_invested = 0
        total_payout = 0
        bet_type_stats = {}  # 券種別の投資/回収

        for race in races:
            preds = json.loads(race['predictions_json']) if race['predictions_json'] else []
            all_bets = json.loads(race['all_bets_json']) if race['all_bets_json'] else {}

            if not preds:
                continue

            # ◎を特定
            honmei = None
            for p in preds:
                if p.get('mark') == '◎':
                    honmei = p
                    break
            if not honmei and preds:
                honmei = preds[0]

            if honmei:
                hn = honmei.get('horse_number', 0)
                actual = conn.execute("""
                    SELECT finish_position FROM results
                    WHERE race_id = ? AND horse_number = ?
                    AND finish_position > 0
                """, (race['race_id'], hn)).fetchone()

                if actual:
                    total_races += 1
                    if actual['finish_position'] == 1:
                        honmei_wins += 1
                        honmei_top3 += 1
                    elif actual['finish_position'] <= 3:
                        honmei_top3 += 1

            # 券種別ROI計算
            payouts = conn.execute("""
                SELECT bet_type, combination, payout_amount
                FROM payouts WHERE race_id = ?
            """, (race['race_id'],)).fetchall()
            payout_map = {(p['bet_type'], p['combination']): p['payout_amount'] for p in payouts}

            finishes = conn.execute("""
                SELECT horse_number, finish_position FROM results
                WHERE race_id = ? AND finish_position > 0
            """, (race['race_id'],)).fetchall()
            finish_map = {f['horse_number']: f['finish_position'] for f in finishes}

            for bt, bt_bets in all_bets.items():
                if bt not in bet_type_stats:
                    bet_type_stats[bt] = {'invested': 0, 'payout': 0}

                for b in bt_bets:
                    amount = b.get('amount', 100)
                    bet_type_stats[bt]['invested'] += amount
                    total_invested += amount

                    hns = b.get('horse_numbers', [])
                    is_hit = False
                    actual_payout = 0

                    if bt == '単勝' and len(hns) >= 1:
                        if finish_map.get(hns[0]) == 1:
                            is_hit = True
                            actual_payout = payout_map.get(('単勝', str(hns[0])), 0)
                    elif bt == '三連単' and len(hns) >= 3:
                        ordered = [h for h, f in sorted(finish_map.items(), key=lambda x: x[1]) if f <= 3]
                        if hns[:3] == ordered[:3]:
                            is_hit = True
                            combo = '-'.join(str(h) for h in hns[:3])
                            actual_payout = payout_map.get(('三連単', combo), 0)

                    if is_hit and actual_payout > 0:
                        payout_val = int(actual_payout * (amount / 100))
                        bet_type_stats[bt]['payout'] += payout_val
                        total_payout += payout_val

    if total_races == 0:
        print(f"❌ {dr} の結果がまだ出ていません")
        return

    win_rate = round(honmei_wins / total_races * 100) if total_races > 0 else 0
    top3_rate = round(honmei_top3 / total_races * 100) if total_races > 0 else 0
    overall_roi = round(total_payout / total_invested * 100) if total_invested > 0 else 0

    # ── ツイート1: 週間レポート ──
    t1 = f"📊 今週のAI予想 成績レポート\n"
    t1 += f"({dr})\n\n"
    t1 += f"対象: 全{total_races}レース\n"
    t1 += f"◎1着率: {win_rate}%（{honmei_wins}/{total_races}R）\n"
    t1 += f"◎複勝率: {top3_rate}%（{honmei_top3}/{total_races}R）\n\n"

    # 券種別ROI
    for bt in ['単勝', '三連単']:
        if bt in bet_type_stats and bet_type_stats[bt]['invested'] > 0:
            roi = round(bet_type_stats[bt]['payout'] / bet_type_stats[bt]['invested'] * 100)
            emoji = "✅" if roi >= 100 else "📉"
            t1 += f"{bt}ROI: {roi}%{emoji}\n"

    t1 += f"\n{data_credit(short=True)}\n#競馬予想 #AI予想 #競馬結果"

    # ── ツイート2: 透明性 ──
    profit = int(total_payout - total_invested)
    t2 = "📋 収支の透明レポート\n\n"
    t2 += f"投資: {int(total_invested):,}円\n"
    t2 += f"回収: {int(total_payout):,}円\n"
    t2 += f"収支: {'+' if profit >= 0 else ''}{profit:,}円\n"
    t2 += f"ROI: {overall_roi}%\n\n"

    if overall_roi >= 100:
        t2 += "プラス収支で週を終了📈"
    else:
        t2 += "マイナスですが長期で見てください📊"

    # ── ツイート3: 来週の予告 ──
    t3 = "🔔 来週のスケジュール\n\n"
    t3 += "火〜木 12:00: 重賞データ分析\n"
    t3 += "土日 7:00: 全レースAI予想\n"
    t3 += "土日 20:00: 結果報告\n\n"
    t3 += "フォローして見逃さないでください🔔"  # #79: note 自動言及を削除 (手動投稿のため)

    tweets = [t1, t2, t3]

    client = None
    threads_client = load_threads_client()
    if not args.dry_run:
        client = load_x_client()
        # #130 (2026-08-28): X が使えない時に return すると **Threads まで止まる**。
        # X はクレジット枯渇・tier 制限・Cloudflare 等で落ちることが実際に何度もあり
        # (#23/#47)、現在も投稿不能。片方が死んでももう片方は配信を続ける。
        if not client and not threads_client:
            print("❌ X も Threads も利用できないため投稿中止")
            return
        if not client:
            print("⚠️ X が利用不可 — Threads のみに投稿します")

    # #140: どのスロットの投稿かを計測に残す (旧実装は 40件中37件が「型なし」で
    # 時間帯別の比較ができなかった)
    post_thread(client, tweets, dry_run=args.dry_run, threads_client=threads_client,
                threads_meta={"slot": "weekly_review"})


# ─── 平日: note記事プロモ ───
def generate_note_promo():
    """articlesフォルダから「今週末のレース」記事のみ選んでプロモツイートを生成"""
    import glob
    import re

    articles_dir = os.path.join(os.path.dirname(__file__), "articles")
    today = now_jst()

    # 今週末の土日の日付を算出
    days_until_sat = (5 - today.weekday()) % 7
    if days_until_sat == 0 and today.weekday() == 5:
        days_until_sat = 0  # 土曜当日
    next_sat = today + timedelta(days=days_until_sat)
    next_sun = next_sat + timedelta(days=1)

    # DBから今週末のレース名を取得（フィルタ用）
    upcoming_race_names = set()
    try:
        with get_db() as conn:
            sat_str = next_sat.strftime("%Y-%m-%d")
            sun_str = next_sun.strftime("%Y-%m-%d")
            races = conn.execute("""
                SELECT DISTINCT race_name FROM races
                WHERE race_date IN (?, ?)
                AND (grade IS NOT NULL AND grade != '')
            """, (sat_str, sun_str)).fetchall()
            for r in races:
                upcoming_race_names.add(r['race_name'])
            print(f"📅 今週末のレース: {', '.join(upcoming_race_names) if upcoming_race_names else 'なし'}")
    except Exception as e:
        print(f"⚠️ DB参照エラー: {e}")

    # 記事を検索（review_やyyyymmdd形式は除外）
    promo_files = []
    if os.path.exists(articles_dir):
        for f in glob.glob(os.path.join(articles_dir, "*.md")):
            basename = os.path.basename(f)
            # review_、日付形式、_x.txt、part2（後編は金曜用）を除外
            if basename.startswith("review_") or basename.startswith("2026"):
                continue
            if "_x." in basename:
                continue

            # 記事のタイトルからレース名を抽出してフィルタ
            try:
                with open(f, 'r', encoding='utf-8') as fh:
                    first_lines = fh.read(500)

                # 記事タイトルにDBの今週末レース名が含まれているかチェック
                is_upcoming = False
                if upcoming_race_names:
                    for race_name in upcoming_race_names:
                        # レース名の部分一致（大阪杯 ↔ osaka_hai など）
                        race_short = race_name.replace('（', '').replace('）', '')
                        if race_short in first_lines:
                            is_upcoming = True
                            break

                # ファイル名からもチェック（osaka_hai, derby_ct など）
                race_name_map = {
                    '大阪杯': ['osaka_hai'],
                    'ダービー卿': ['derby_ct'],
                    'チャーチルダウンズ': ['churchill'],
                    '高松宮': ['takamatsunomiya'],
                    '毎日杯': ['mainichi_hai'],
                    '日経賞': ['nikkei_sho'],
                    'マーチS': ['march_s'],
                }
                if not is_upcoming:
                    for rname, patterns in race_name_map.items():
                        if any(p in basename for p in patterns):
                            if rname in str(upcoming_race_names) or any(rname in n for n in upcoming_race_names):
                                is_upcoming = True
                                break

                if is_upcoming:
                    promo_files.append(f)
                    print(f"  ✅ 今週末対象: {basename}")
                else:
                    print(f"  ⏭️ スキップ（過去レース）: {basename}")

            except Exception:
                continue

    if not promo_files:
        print("📝 今週末対象の記事なし → フォールバック")
        return None  # データ不足時はスキップ

    # 更新日順でソート
    promo_files.sort(key=os.path.getmtime, reverse=True)

    # 今日の曜日で記事を選ぶ（火=0番目, 水=1番目, 木=2番目）
    dow = today.weekday()
    idx = dow - 1  # 火=0, 水=1, 木=2
    if idx < 0 or idx >= len(promo_files):
        idx = 0

    article_path = promo_files[min(idx, len(promo_files) - 1)]
    print(f"📰 選択記事: {os.path.basename(article_path)}")

    # 記事の内容を読み取り
    with open(article_path, 'r', encoding='utf-8') as f:
        content = f.read()

    # タイトルを抽出（最初の # 行）
    title = ""
    key_points = []
    for line in content.split("\n"):
        line = line.strip()
        if line.startswith("# ") and not title:
            title = line.replace("# ", "")
        # ポイントになるデータを抽出（太字や✅の行）
        if ("**" in line and "→" in line and len(key_points) < 3):
            key_points.append(line.replace("**", ""))
        elif (line.startswith("✅") or line.startswith("❌")) and len(key_points) < 3:
            key_points.append(line)

    if not title:
        return None  # データ不足時はスキップ

    # レース名からハッシュタグを動的生成
    race_hashtags = ""
    hashtag_map = {
        '大阪杯': '#大阪杯', 'ダービー卿': '#ダービー卿CT',
        'チャーチルダウンズ': '#チャーチルダウンズC', '高松宮': '#高松宮記念',
        '毎日杯': '#毎日杯', '日経賞': '#日経賞', 'マーチ': '#マーチS',
        '桜花賞': '#桜花賞', '皐月賞': '#皐月賞', '天皇賞': '#天皇賞',
        '宝塚記念': '#宝塚記念', 'NHKマイル': '#NHKマイルC',
    }
    for race_key, hashtag in hashtag_map.items():
        if race_key in title:
            race_hashtags = hashtag
            break

    # ── ツイート1: フック ──
    t1 = f"📊 {title}\n\n"
    t1 += "noteで無料公開中👇\n\n"
    if key_points:
        for kp in key_points[:2]:
            t1 += f"・{kp}\n"
        t1 += "\n"
    t1 += f"{race_hashtags} #競馬データ #競馬予想"

    # ── ツイート2: 記事からデータを引用 ──
    t2 = "📋 記事のポイント\n\n"
    if "多次元分析" in content or "AI" in title:
        t2 += "AIの多次元分析で\n"
        t2 += "従来の一次元分析では見えない\n"
        t2 += "複合パターンを解説しています\n\n"
    if key_points:
        for kp in key_points:
            t2 += f"📌 {kp}\n"
    else:
        t2 += "傾向データ＋注目馬＋危険な人気馬\n"
        t2 += "をデータで分析しています"

    # ── ツイート3: CTA ──
    t3 = "🔔 noteで全文を無料公開中\n\n"
    t3 += "プロフィールのリンクからどうぞ👀\n\n"

    # 今週末のメインレースを予告
    if upcoming_race_names:
        main_races = [n for n in upcoming_race_names if any(g in n for g in ['G', '杯', '記念', 'S', 'ステークス'])]
        if main_races:
            t3 += f"📢 今週末は {main_races[0]} 🔥\n"
            t3 += "AI予想は土日朝9時半すぎに配信します\n\n"

    t3 += "フォローして見逃さないでください！"

    return [t1, t2, t3]



# ─── ファクトチェック ───
def fact_check_tweet_or_thread(tweet_or_thread):
    """tweet (str) または thread (list[str]) を受け取り、全要素を fact_check する。

    5/26 の slot_composer 導入で `_build_weekday_post` が list を返すようになったが、
    cmd_morning/evening は string 前提で `fact_check_tweet(tweet)` を呼んでいた結果、
    5/27 朝の morning cron が TypeError で失敗。
    この helper で str/list 両方を統一的に処理する。
    """
    items = tweet_or_thread if isinstance(tweet_or_thread, list) else [tweet_or_thread]
    # 🆕 #53: 「具体的な馬名ゼロ=中身なし」チェックはスレッド全体で評価する。
    # X 上でスレッドは一体表示されるため、tweet1 に注目馬(実名)があれば、ローテ/枠等の
    # 統計補足 tweet が単独で馬名を持たなくても全体としては中身がある。これを各 tweet
    # 個別に要求すると、注目馬リード + 統計補足 の良い構成が補足 tweet で落ちてしまう。
    import re as _re
    joined = "\n".join(t for t in items if isinstance(t, str))
    thread_has_horse = bool(
        _re.search(r'\d{1,2}番\s*[ァ-ヴー]', joined) or
        _re.search(r'[◎○▲△×☆注]\s?\d{1,2}\s+[ァ-ヴー]{2,}', joined) or   # #150: 詰め書式「◎3 マジックローズ」
        _re.search(r'[ァ-ヴー]{3,}\s*[:：]', joined) or       # 注目馬「馬名: 根拠」
        _re.search(r'該当(出走馬)?:\s*[ァ-ヴー]', joined) or  # 「該当出走馬: 馬名」
        _re.search(r'\d{4}\s+[ァ-ヴー]{3,}', joined)          # 「2025 馬名」歴代
    )
    for t in items:
        if not isinstance(t, str):
            print(f"⚠️ fact_check: 予期しない型 {type(t).__name__} → スキップ")
            return False
        # スレッド全体に馬名があれば個別 tweet の馬名要求を解除 (補足統計 tweet を通す)
        if not fact_check_tweet(t, require_horse=not thread_has_horse):
            return False
    return True


def fact_check_tweet(tweet_text, require_horse=True):
    """ツイートの数値データをDBと照合して検証する。
    数値が含まれるツイートの場合、DBからデータを再取得して一致を確認。
    不一致があればWarningを出す。

    Args:
        require_horse: True なら「具体的な馬名/馬番ゼロ = 中身なし」を致命的扱いにする。
            スレッド投稿で全体には注目馬があるが補足 tweet 単独には馬名が無い場合、
            呼び出し側 (fact_check_tweet_or_thread) が False を渡して個別 tweet の
            馬名要求を解除する (#53)。

    Returns:
        True: チェック通過（投稿OK）
        False: 致命的な問題あり（投稿ブロック推奨）
    """
    import re
    issues = []
    critical = False  # 致命的 → 投稿ブロック

    # 勝率/複勝率の表記を検証
    pct_matches = re.findall(r'(\d+\.?\d*)%', tweet_text)
    for pct in pct_matches:
        val = float(pct)
        if val > 100:
            issues.append(f"🚫 {val}% は100%を超えています")
            critical = True
        if val == 0:
            issues.append(f"⚠️ 0% は不自然な値です")

    # 金額表記の検証
    yen_matches = re.findall(r'([\d,]+)円', tweet_text)
    for yen in yen_matches:
        val = int(yen.replace(',', ''))
        if val > 10000000:  # 1000万円超
            issues.append(f"🚫 {yen}円 は異常に高額です")
            critical = True

    # ROIの検証
    roi_matches = re.findall(r'ROI[:\s]*(\d+)%', tweet_text)
    for roi in roi_matches:
        val = int(roi)
        if val > 10000:
            issues.append(f"🚫 ROI {val}% は異常値です")
            critical = True

    # ── 内容整合性チェック ──
    # 成績レポートで分析数が極端に少ない
    r_match = re.search(r'(\d+)R分析', tweet_text)
    if r_match:
        race_count = int(r_match.group(1))
        if race_count < 3 and '成績' in tweet_text:
            issues.append(f"🚫 成績レポートで{race_count}R分析は少なすぎます（通常6R以上）")
            critical = True

    # 全て0/0の無意味なレポート
    zero_matches = re.findall(r'0/\d+ \(0%\)', tweet_text)
    all_stats = re.findall(r'(\d+)/(\d+)', tweet_text)
    if all_stats and all(n == '0' for n, _ in all_stats):
        issues.append("🚫 全ての成績が0件 — データが正しく取得されていません")
        critical = True

    # 的中報告で投資0円
    if '的中' in tweet_text or '回収' in tweet_text:
        invest_match = re.search(r'投資[:\s]*([\d,]+)円', tweet_text)
        if invest_match and int(invest_match.group(1).replace(',', '')) == 0:
            issues.append("🚫 投資0円の的中報告は不正です")
            critical = True

    # 🚫 #54 (2026-06-09): 「N勝/M」分数表記の禁止 (ユーザー「絶対やめて」を機械化)
    # 「2勝/5」「3勝/8」のような勝数を分母付き分数で書く表記はユーザーが繰り返し
    # 禁止指示。CLAUDE.md #49 で sec_rotation/prev_race を採用見送りにしたが、
    # builder 改修で復活した (#53)。「気をつける」では再発するので commit 前に
    # ここで物理ブロックし、生成箇所を「過去N年でX勝」等の自然表記に直す。
    # (「複勝率75%(15/20)」のような %+サンプル数の括弧表記は対象外 = 勝/負を直接
    #  分数化したものだけを禁止)
    bad_fraction = re.search(r'\d+\s*勝\s*/\s*\d+', tweet_text) or \
                   re.search(r'\d+\s*/\s*\d+\s*勝', tweet_text)
    if bad_fraction:
        issues.append(f"🚫 禁止された分数表記「{bad_fraction.group(0)}」(N勝/M は使わない → 「過去N年でX勝」等に)")
        critical = True

    # 🚫 #97: 「該当馬なし/該当出走馬なし」系の内部メッセージは投稿禁止。
    # 絶対ルール (2026-06-04)「該当馬がいないパターン情報は出さない」+ #49 の
    # ブロック語彙「該当馬なし」の変種 (該当出走馬なし 等) がすり抜けて実投稿された
    # ため、regex で機械ブロック (#54 と同じ思想: 気をつけるでなく物理的に不可能に)。
    nashi = re.search(r'該当[^\n]{0,6}馬なし', tweet_text)
    if nashi:
        issues.append(f"🚫 内部メッセージ「{nashi.group(0)}」が投稿に混入 (該当ゼロならセクション自体を出さない)")
        critical = True

    # ── v9 「中身なし」検出 — データ薄い slot は投稿ブロック ──
    # 「(○○データ収集中)」「該当なし」「(取得中)」等のプレースホルダー残存
    empty_patterns = [
        r'\(.*データ?(収集|取得)中\)',
        r'\(.*未確定\)',
        r'\(.*未登録\)',
        r'該当(する|なし|データなし)',
        r'\[URL\]',
        r'\(URL\)',
        r'\(記事公開後',
        r'\[TODO\]',
        r'\[馬名\]',
    ]
    for pat in empty_patterns:
        if re.search(pat, tweet_text):
            issues.append(f"🚫 中身なしプレースホルダー: {pat}")
            critical = True

    # 投稿に具体的な馬名/馬番が1つも含まれない 「中身なし」検出
    # → 「{番号}番 {馬名}」or「⭐{番号}番」or「{年}年:{馬名}」のパターン
    # 🆕 #53 (2026-06-08): 枠順抽選前の注目馬セクションは馬番を伏せ「1️⃣ ミステリーウェイ: 父…」
    #   形式 (馬番なし) になる。従来の「数字+番+カナ」regex では検出できず誤ブロックしていた
    #   (ユーザー「中身がない」の一因)。「カタカナ名(3字+) + コロン」= 注目馬の実名表記を追加。
    has_specific_horse = (
        re.search(r'\d{1,2}番\s*[ァ-ヴー]', tweet_text) or
        re.search(r'[◎○▲△×☆注]\s?\d{1,2}\s+[ァ-ヴー]{2,}', tweet_text) or   # #150: 詰め書式「◎3 マジックローズ」
        re.search(r'⭐\s*\d', tweet_text) or
        re.search(r'\d{4}\s+[ァ-ヴー]{3,}', tweet_text) or
        re.search(r'\d{4}年:?\s*[ァ-ヴー]{3,}', tweet_text) or
        re.search(r'[ァ-ヴー]{3,}\s*[:：]', tweet_text)  # 注目馬「馬名: 根拠」形式
    )
    # ただし馬名不要な投稿カテゴリは許容 (universal_fallback の8テーマ + その他)
    # v9 universal_fallback で出る theme_title を網羅
    no_horse_ok_keywords = [
        'ラインナップ', '配信お知らせ', '配信予定',
        # post_predict のフッター CTA (馬名なしが正常)
        'AI予想印です', '結果は夕方に速報', '事前公開しています',
        'レース前に事前公開',
        # v8 builder 由来
        '騎手コース適性', '騎手TOP', '父TOP', '母父TOP',
        # v9 universal_fallback の 8テーマ
        '枠順傾向', '脚質傾向', '末脚の威力', '人気別 成績',
        'コース×父血統', 'コース×母父', 'コース騎手TOP', '過去勝ち馬パターン',
        '独自パターン分析', '勝ち馬パターン',
        # v9.3 で使う theme_title (上の部分一致だけだと拾えないため追加)
        '父血統TOP', '人気別傾向',
        # 汎用カテゴリ
        'コース傾向', 'コース分析', '上がり3F最速馬の実績',
        '末脚分析', '末脚有望馬',
        # 見出し記号からの判定
        '【勝ち馬パターン', '当コース', '【枠順', '【脚質',
        '【人気別', '【末脚', '【コース',
    ]
    # 🆕 データ系投稿 (コース傾向/血統/騎手ランキング等) は具体的な馬名が無くても統計が中身。
    # %率・着度数[N-N-N-N]・成績表記・ランキングが複数あれば「中身あり」とみなす (#47)。
    # キーワードのホワイトリスト (no_horse_ok_keywords) だけだと slot_composer の新セクション
    # (historical/pop_trust/sires 等) で漏れて、データ豊富な投稿まで誤ブロックしていた。
    _pct = len(re.findall(r'\d+(?:\.\d+)?\s*%', tweet_text))
    _frac = bool(re.search(r'\(\s*\d+\s*/\s*\d+\s*\)', tweet_text))  # (15/20) サンプル数
    has_data_substance = (
        _pct >= 2 or                                              # 率データ2個以上
        (_pct >= 1 and _frac) or                                  # 率+サンプル数 (複勝率75%(15/20))
        re.search(r'\[\d+-\d+-\d+-\d+\]', tweet_text) or          # 着度数 [N-N-N-N]
        re.search(r'\d+\.\d+\.\d+\.\d+', tweet_text) or           # 成績表記 N.N.N.N
        len(re.findall(r'\d+位|TOP\s*\d|第\d', tweet_text)) >= 2  # ランキング
    )
    needs_horse = require_horse and not any(kw in tweet_text for kw in no_horse_ok_keywords)
    if needs_horse and not has_specific_horse and not has_data_substance:
        issues.append("🚫 具体的な馬名/馬番が含まれない投稿(中身なし)")
        critical = True

    # 本文(ハッシュタグ・URLを除く)が極端に短い (有意なinfo がない)
    body_lines = [
        ln for ln in tweet_text.split('\n')
        if ln.strip() and not ln.startswith('#')
        and not re.match(r'^https?://', ln.strip())
    ]
    if len(body_lines) < 5:
        # 5行未満なら情報量不足の可能性
        issues.append(f"⚠️ 本文の行数が少ない({len(body_lines)}行)、内容希薄の可能性")

    # 既存 regex チェック結果
    if issues:
        print("🔍 ファクトチェック結果 (regex):")
        for issue in issues:
            print(f"  {issue}")
        if critical:
            print("  🚫 致命的な問題があるため投稿をブロックします")
            return False

    # 🆕 DB クロスファクトチェック (2026-05-25 追加)
    # 「過去6年」と書いて 2022/2023 がない、DB に存在しない馬名等を検出
    try:
        from tweet_fact_check import db_fact_check
        passed_db, db_issues = db_fact_check(tweet_text)
        if db_issues:
            print("🔍 ファクトチェック結果 (DB クロス):")
            for issue in db_issues:
                print(f"  {issue}")
        if not passed_db:
            print("  🚫 DB 整合性エラーで投稿ブロック")
            return False
    except ImportError:
        print("  ℹ️ tweet_fact_check 未導入 (skip)")
    except Exception as e:
        print(f"  ℹ️ DB ファクトチェック skip (エラー): {e}")

    if not issues:
        print("✅ ファクトチェック通過")
    return True


# (cmd_hit_flash は #57 で削除 — 完走ガードで常にスキップされる構造的 no-op だった。
#  結果投稿は cmd_results (17:30) に一本化)


# ─── オッズ確定＋最終見解 ───
def cmd_odds_flash(args):
    """オッズ確定後の最終見解ツイート

    🔒 atomic lock (#41, 2026-06-07): 同じ日の odds_flash は何回 trigger されても 1 回のみ。
    """
    date_str = args.date
    dt = datetime.strptime(date_str, "%Y%m%d")
    _acquire_or_exit('odds_flash', post_date=date_str)
    weekday = ["月", "火", "水", "木", "金", "土", "日"][dt.weekday()]
    date_label = f"{dt.month}/{dt.day}({weekday})"
    date_hyphen = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"

    # 🛡 時間ガード: odds_flash は朝 (9:00〜確定の 9:30 #172) 専用
    # 午後の誤発火は無意味 (post_predict が後で本投稿するため)
    if not os.environ.get("SKIP_TIME_GUARD"):
        now = now_jst()
        if now.strftime("%Y%m%d") == date_str and (now.hour < 9 or now.hour >= 11):
            print(f"⚠️ odds_flash 時間ガード: {now.strftime('%H:%M JST')} は対象外 (9:00-10:59 のみ)")
            return
        # #172: 確定 (9:30) を過ぎたら投稿しない。朝オッズは「最後の作り直し + 最終見解」で、
        # 9:30 の印 (post_predict) より後に出ると予告 (9:00 朝オッズ → 9:30 印) と順番が逆になる
        # (9:00 の cron が30分以上遅れた日)。runner・保険・SLO も確定後は代打しない。
        from race_utils import prediction_lock_passed as _lock_passed
        if now.strftime("%Y%m%d") == date_str and _lock_passed(now):
            print(f"⚠️ odds_flash: {now.strftime('%H:%M JST')} は予想の確定 (9:30) 後 → 投稿しない (#172)")
            return

    with get_db() as conn:
        races = conn.execute("""
            SELECT ra.race_id, ra.race_name, ra.venue, ra.grade,
                   pc.predictions_json
            FROM races ra
            JOIN predictions_cache pc ON ra.race_id = pc.race_id
            WHERE (ra.race_date = ? OR ra.race_date = ?)
            AND ra.race_number = 11
            ORDER BY ra.venue
        """, (date_str, date_hyphen)).fetchall()

    if not races:
        print(f"❌ {date_str} の11R予測データがありません")
        return

    tweets = []
    for race in races:
        preds = json.loads(race['predictions_json']) if race['predictions_json'] else []
        if not preds:
            continue

        rname = race['race_name']
        venue = race['venue']
        grade = f" [{race['grade']}]" if race['grade'] else ""

        # #97: TOP3 の軸を「印 (◎○▲)」に統一。
        # 旧実装は AI勝率(pred_win)順で、45分後の post_predict の印 (複勝率軸 #77) と
        # 別の馬を「最終見解🥇」として出す不一致が 6/27-28 に3レース中2レースで発生。
        # さらにソート=温度1 / 表示=温度3 のチャネル混在で「🥈の勝率が🥇より高い」
        # 矛盾表示も実投稿に出ていた (#95 取り残し)。印順に統一して両方を同時に解消。
        _mark_pri = {'◎': 0, '○': 1, '▲': 2}
        top3 = sorted(
            (p for p in preds if p.get('mark') in _mark_pri),
            key=lambda x: _mark_pri[x['mark']])[:3]
        if len(top3) < 3:
            # 印が無い旧cache → 表示チャネルの勝率順 (ソートと表示の軸を一致させる)
            top3 = sorted(
                preds,
                key=lambda x: x.get('pred_win_display_pct') or x.get('pred_win_pct', 0),
                reverse=True)[:3]

        # #161: 実際の時刻を書く。旧版は常に「9:30時点」と書いていたが、ガードは 10:59 まで
        # 通すので、cron 遅延や平日開催のセーフティネット経由では事実と違う時刻を公開していた (#118 と同型)。
        _t = now_jst()
        tweet = f"📊 朝オッズ チェック（{_t.hour}:{_t.minute:02d}時点・確定は発走直前）\n\n"
        tweet += f"{venue}11R {rname}{grade}\n\n"

        _fallback_medals = ['🥇', '🥈', '🥉']
        for i, p in enumerate(top3):
            mk = p.get('mark') or _fallback_medals[i]
            # #95: 表示は温度×3 のシャープ化勝率 (エンタメ)、EV計算には使わない
            win_pct = p.get('pred_win_display_pct') or p.get('pred_win_pct', 0)
            odds = p.get('odds_win', 0)
            name = p.get('horse_name', '?')
            pop = p.get('popularity', '?')
            tweet += f"{mk} {name}\n"
            tweet += f"  AI勝率{win_pct}% / {odds}倍(想定{pop}番人気)\n"

        # #163: 旧「💎◯◯は妙味あり！」(AI勝率×オッズ > 1.2) は根拠が無いので撤去。
        # 代わりに一度入れた 💴 (◎の期待値) の行も、ユーザー判断で投稿から外した。
        _tags = "\n#競馬予想 #AI予想"

        # #79: note は手動投稿のため自動リンクを入れない (ユーザー指示)。
        tweet += _tags

        # ファクトチェック
        print(f"\n📊 ファクトチェック: {venue} {rname}")
        for i, p in enumerate(top3):
            _mk = p.get('mark') or _fallback_medals[i]
            print(f"  {_mk} {p.get('horse_name','?')}: "
                  f"AI勝率{p.get('pred_win_pct',0)}% / "
                  f"オッズ{p.get('odds_win',0)}倍 / "
                  f"{p.get('popularity','?')}人気")
        if not fact_check_tweet(tweet):
            # #150: 1レースが不合格でも、既に組み立てた他会場のツイートまで捨てない。
            # 旧実装は return で全体を破棄していたため、1レースの不備で
            # オッズ速報がその日まるごと配信されなかった。
            print(f"🚫 ファクトチェック不合格 → このレースのみ除外して継続")
            continue

        tweets.append(tweet)

    if not tweets:
        print("❌ 投稿するデータがありません")
        return

    client = None
    threads_client = load_threads_client()
    if not args.dry_run:
        client = load_x_client()
        # #130 (2026-08-28): X が使えない時に return すると **Threads まで止まる**。
        # X はクレジット枯渇・tier 制限・Cloudflare 等で落ちることが実際に何度もあり
        # (#23/#47)、現在も投稿不能。片方が死んでももう片方は配信を続ける。
        if not client and not threads_client:
            print("❌ X も Threads も利用できないため投稿中止")
            return
        if not client:
            print("⚠️ X が利用不可 — Threads のみに投稿します")

    # 各レースを個別ツイートとして投稿
    for tweet in tweets:
        post_tweet(client, tweet, dry_run=args.dry_run, threads_client=threads_client, threads_meta={"slot": "odds_flash"})


# ─── 朝ツイート（平日7:30） ───
def cmd_morning(args):
    """平日朝: 今週末メインレースのコース分析（曜日別テーマ・日付動的表現）

    🛡 時間ガード (2026-05-25 追加 / 同日 +1h 拡大):
    cmd_morning は 朝 7:00-11:59 JST 専用。GitHub Actions cron が
    1h+ 遅延発火することが頻発 (5/25 朝は 1h, 昼は 4.5h 遅延) するため、
    7:30 予定の cron が 8:30-9:30 に発火するケースは正常運転として許容。
    ただし 12時超え (= 大幅遅延) は朝コンテンツとして不適切なのでスキップ。
    SKIP_TIME_GUARD=1 で意図的にバイパス可能(テスト用)。

    🔒 atomic lock (#41, 2026-06-07): 同じ日の morning は何回 trigger されても 1 回のみ。
    """
    _acquire_or_exit('morning')
    if not os.environ.get("SKIP_TIME_GUARD"):
        now = now_jst()
        if not (7 <= now.hour <= 11):
            print(f"⚠️ cmd_morning 時間ガード: {now.strftime('%H:%M JST')} は対象外 (7:00-11:59 のみ)")
            print(f"   バイパスするには環境変数 SKIP_TIME_GUARD=1 を設定。")
            return

    fetch_weekend_races()
    today = now_jst()
    dow = today.weekday()
    print(f"📅 朝投稿 JST曜日: {['月','火','水','木','金','土','日'][dow]}曜日")

    tweet, race_id = _build_weekday_post('morning', today)

    if not tweet:
        print("⚠️ 投稿コンテンツを生成できませんでした（レース未登録 or データ不足）→ 投稿スキップ")
        return

    # 5/27 fix: thread (list[str]) も受け取れるよう helper を使う
    if not fact_check_tweet_or_thread(tweet):
        print("🚫 ファクトチェック不合格のため投稿を中止します")
        return

    client = None
    threads_client = load_threads_client()
    if not args.dry_run:
        client = load_x_client()
        # #130 (2026-08-28): X が使えない時に return すると **Threads まで止まる**。
        # X はクレジット枯渇・tier 制限・Cloudflare 等で落ちることが実際に何度もあり
        # (#23/#47)、現在も投稿不能。片方が死んでももう片方は配信を続ける。
        if not client and not threads_client:
            print("❌ X も Threads も利用できないため投稿中止")
            return
        if not client:
            print("⚠️ X が利用不可 — Threads のみに投稿します")

    post_tweet(client, tweet, dry_run=args.dry_run, threads_client=threads_client, race_id=race_id, threads_meta={"slot": "morning"})



# ─── 夜ツイート（平日20:00） ───
def cmd_evening(args):
    """平日夜: 今週末メインレースの総合プレビュー（曜日別テーマ・日付動的表現）

    🛡 時間ガード (2026-05-25 追加 / 同日 +1h 拡大):
    cmd_evening は 19:00-23:59 JST 専用。GitHub Actions cron が
    1-3h 遅延発火するケースは正常運転として許容。
    SKIP_TIME_GUARD=1 で意図的にバイパス可能(テスト用)。

    🔒 atomic lock (#41, 2026-06-07): 同じ日の evening は何回 trigger されても 1 回のみ。
    """
    _acquire_or_exit('evening')
    if not os.environ.get("SKIP_TIME_GUARD"):
        now = now_jst()
        if not (19 <= now.hour <= 23):
            print(f"⚠️ cmd_evening 時間ガード: {now.strftime('%H:%M JST')} は対象外 (19:00-23:59 のみ)")
            print(f"   バイパスするには環境変数 SKIP_TIME_GUARD=1 を設定。")
            return

    fetch_weekend_races()
    today = now_jst()
    dow = today.weekday()
    print(f"📅 夜投稿 JST曜日: {['月','火','水','木','金','土','日'][dow]}曜日")

    tweet, race_id = _build_weekday_post('evening', today)

    if not tweet:
        print("⚠️ 投稿コンテンツを生成できませんでした → 投稿スキップ")
        return

    # 5/27 fix: thread (list[str]) も受け取れるよう helper を使う
    if not fact_check_tweet_or_thread(tweet):
        print("🚫 ファクトチェック不合格のため投稿を中止します")
        return

    client = None
    threads_client = load_threads_client()
    if not args.dry_run:
        client = load_x_client()
        # #130 (2026-08-28): X が使えない時に return すると **Threads まで止まる**。
        # X はクレジット枯渇・tier 制限・Cloudflare 等で落ちることが実際に何度もあり
        # (#23/#47)、現在も投稿不能。片方が死んでももう片方は配信を続ける。
        if not client and not threads_client:
            print("❌ X も Threads も利用できないため投稿中止")
            return
        if not client:
            print("⚠️ X が利用不可 — Threads のみに投稿します")

    post_tweet(client, tweet, dry_run=args.dry_run, threads_client=threads_client, race_id=race_id, threads_meta={"slot": "evening"})



def main():
    parser = argparse.ArgumentParser(
        description="🐦 EQUINOX Lab — X自動投稿"
    )
    subparsers = parser.add_subparsers(dest="command")

    # predict
    p_pred = subparsers.add_parser("predict", help="メインレース予想を投稿")
    p_pred.add_argument("--date", required=True, help="対象日 (YYYYMMDD)")
    p_pred.add_argument("--dry-run", action="store_true", help="投稿せずプレビュー")

    # results
    p_res = subparsers.add_parser("results", help="的中結果を投稿")
    p_res.add_argument("--date", required=True, help="対象日 (YYYYMMDD)")
    p_res.add_argument("--dry-run", action="store_true", help="投稿せずプレビュー")

    # weekday
    p_week = subparsers.add_parser("weekday", help="平日コンテンツを投稿")
    p_week.add_argument("--dry-run", action="store_true", help="投稿せずプレビュー")

    # answer_check
    p_ans = subparsers.add_parser("answer_check", help="全レース答え合わせを投稿")
    p_ans.add_argument("--date", required=True, help="対象日 (YYYYMMDD)")
    p_ans.add_argument("--dry-run", action="store_true", help="投稿せずプレビュー")

    # weekly_review
    p_rev = subparsers.add_parser("weekly_review", help="週間ROIレビューを投稿")
    p_rev.add_argument("--dry-run", action="store_true", help="投稿せずプレビュー")

    # odds_flash（オッズ確定＋最終見解）
    p_odds = subparsers.add_parser("odds_flash", help="オッズ確定＋最終見解")
    p_odds.add_argument("--date", required=True, help="対象日 (YYYYMMDD)")
    p_odds.add_argument("--dry-run", action="store_true", help="投稿せずプレビュー")

    # morning（朝ツイート）
    p_morning = subparsers.add_parser("morning", help="平日朝のデータTipsツイート")
    p_morning.add_argument("--dry-run", action="store_true", help="投稿せずプレビュー")

    # evening（夜ツイート）
    p_evening = subparsers.add_parser("evening", help="平日夜のツイート")
    p_evening.add_argument("--dry-run", action="store_true", help="投稿せずプレビュー")

    # fetch_races（来週末レース取得）
    subparsers.add_parser("fetch_races", help="来週末の11Rをスクレイピングして登録")

    # preview（平日15テンプレを実投稿せずに表示）
    p_prev = subparsers.add_parser("preview", help="月-金 × 朝/昼/夜 = 15テンプレを表示")
    p_prev.add_argument("--monday", help="基準月曜の日付 (YYYYMMDD)、省略時は今週の月曜")

    args = parser.parse_args()
    init_db()

    # fetch_racesはtweepy不要
    if args.command == "fetch_races":
        fetch_weekend_races()
        return

    if not HAS_TWEEPY and not getattr(args, "dry_run", False):
        print("❌ tweepy がインストールされていません")
        print("   pip install tweepy")
        return

    # #146: どの経路で return しても、投稿していない slot の lock は必ず解放する。
    # (cmd_* には lock 取得後の早期 return が11箇所あり、そこで枠が焼き切れていた)
    try:
        _dispatch(args, parser)
    finally:
        release_unposted_slots()


def _dispatch(args, parser):
    if args.command == "predict":
        cmd_predict(args)
    elif args.command == "results":
        cmd_results(args)
    elif args.command == "weekday":
        cmd_weekday(args)
    elif args.command == "answer_check":
        cmd_answer_check(args)
    elif args.command == "weekly_review":
        cmd_weekly_review(args)
    elif args.command == "odds_flash":
        cmd_odds_flash(args)
    elif args.command == "morning":
        cmd_morning(args)
    elif args.command == "evening":
        cmd_evening(args)
    elif args.command == "fetch_races":
        fetch_weekend_races()
    elif args.command == "preview":
        cmd_preview(args)
    else:
        parser.print_help()


def cmd_preview(args):
    """月-金 × 朝/昼/夜 の15テンプレートを実投稿せずに表示する。"""
    from datetime import date as _date, timedelta as _td
    if getattr(args, 'monday', None):
        s = args.monday
        base = _date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        # 月曜以外を渡された場合は最寄り月曜に補正
        if base.weekday() != 0:
            base = base - _td(days=base.weekday())
    else:
        today = now_jst().date()
        base = today - _td(days=today.weekday())  # 今週の月曜
    print(f"\n📋 平日15テンプレートのプレビュー (月曜基準: {base})\n")

    days = '月火水木金'
    slots = [('morning', '7:30'), ('weekday', '12:30'), ('evening', '20:00')]

    fetch_weekend_races()  # DB に来週末データを補充
    for i in range(5):
        d = base + _td(days=i)
        for slot, hhmm in slots:
            class _A:
                pass
            today_dt = datetime(d.year, d.month, d.day, int(hhmm.split(':')[0]),
                                tzinfo=timezone(timedelta(hours=9)))
            tweet = _build_weekday_post(slot, today_dt)
            print('=' * 64)
            print(f"  {d} ({days[i]}) {hhmm} [{slot}]")
            print('-' * 64)
            print(tweet or '<生成不可>')
            print()


if __name__ == "__main__":
    main()

