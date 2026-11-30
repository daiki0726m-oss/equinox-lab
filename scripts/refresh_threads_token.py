#!/usr/bin/env python3
"""Threads long-lived アクセストークンを refresh して有効期限を約60日延長する。

Threads (Meta) の long-lived token は60日有効。発行から24時間経過後〜失効前
(60日以内) に refresh_access_token を呼ぶと、そこから更に約60日延長された
新トークンが得られる。週次 cron で呼び続ければ実質無期限に維持できる。

⚠️ 60日を過ぎて失効したトークンは refresh 不可 → ブラウザでの再認証(手動)が必要。
   そのため cron は「失効するずっと前 (毎週)」に実行するのが肝心。

使い方:
  # ローカル (.env or 環境変数の THREADS_ACCESS_TOKEN を使用)
  python3 scripts/refresh_threads_token.py
    → 成功時、新トークンを stdout の最終行に出力 (メッセージは stderr)

  # GitHub Actions
  workflow は stdout の1行を受けて gh secret set に渡す (ログ・output には書かない)。

  # 登録し直した直後の確認 (#188): 読み取りだけの API (/me) を1回叩き、THREADS_USER_ID と一致するか見る
  python3 scripts/refresh_threads_token.py --check
    → refresh はしない (発行から24時間未満のトークンは refresh できず、失敗と区別がつかないため)

終了コード: 0=成功 / 1=refresh失敗・確認失敗(失効含む) / 2=トークン未設定
"""
import os
import sys
import json
import urllib.request
import urllib.parse
import urllib.error

REFRESH_URL = "https://graph.threads.net/refresh_access_token"


def _load_env(key: str) -> str | None:
    """post_x.py:load_threads_client と同じ読み方: .env を全部読み (同じキーは後の行が勝つ)、
    値が無い・空なら環境変数。"""
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    env_vars = {}
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env_vars[k.strip()] = v.strip().strip('"').strip("'")
    return env_vars.get(key) or os.environ.get(key)


def _load_token() -> str | None:
    return _load_env("THREADS_ACCESS_TOKEN")


ME_URL = "https://graph.threads.net/v1.0/me"


def check(token: str) -> int:
    """読み取りだけの確認。トークンが有効で、投稿先の THREADS_USER_ID と同じアカウントか。
    トークンの値は一切出力しない (公開リポジトリの Actions ログは誰でも読める)。"""
    url = f"{ME_URL}?{urllib.parse.urlencode({'fields': 'id,username', 'access_token': token})}"
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            err = json.loads(body).get("error") or {}
            body = f"code={err.get('code')} type={err.get('type')} message={err.get('message')}"
        except ValueError:
            body = body[:200]
        print(f"❌ トークンが使えない (HTTP {e.code}): {body}", file=sys.stderr)
        print("   → Meta for Developers で長期トークンを発行し直し、THREADS_ACCESS_TOKEN を登録し直してください",
              file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"❌ 確認できなかった (通信エラー): {type(e).__name__}", file=sys.stderr)
        return 1
    uid = (_load_env("THREADS_USER_ID") or "").strip()
    got = str(data.get("id", ""))
    print(f"✅ トークンは有効 (アカウント @{data.get('username', '?')})", file=sys.stderr)
    if not uid:
        print("⚠️ THREADS_USER_ID が未設定 — 投稿にはこのアカウントの id が必要", file=sys.stderr)
        return 1
    if got != uid:
        print("❌ THREADS_USER_ID がこのトークンのアカウントと違う — 投稿は失敗する。"
              "THREADS_USER_ID をこのアカウントの id に登録し直してください", file=sys.stderr)
        return 1
    print("✅ THREADS_USER_ID とも一致 — 投稿できる状態", file=sys.stderr)
    return 0


def main() -> int:
    token = _load_token()
    if not token:
        print("❌ THREADS_ACCESS_TOKEN が未設定 (.env / 環境変数)", file=sys.stderr)
        return 2
    if "--check" in sys.argv[1:]:
        return check(token)

    params = urllib.parse.urlencode({
        "grant_type": "th_refresh_token",
        "access_token": token,
    })
    url = f"{REFRESH_URL}?{params}"

    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"❌ Threads token refresh 失敗 (HTTP {e.code})", file=sys.stderr)
        print(f"   応答: {body}", file=sys.stderr)
        low = body.lower()
        if "expired" in low or "session has expired" in low or e.code in (400, 401):
            print("⚠️ トークンが失効済みの可能性。refresh は不可 → "
                  "Meta for Developers で新しい long-lived token を再発行し、"
                  "GitHub Secrets の THREADS_ACCESS_TOKEN を手動更新してください。",
                  file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"❌ Threads token refresh エラー: {e}", file=sys.stderr)
        return 1

    new_token = data.get("access_token")
    expires_in = int(data.get("expires_in", 0) or 0)
    days = expires_in // 86400

    if not new_token:
        print(f"❌ 応答に access_token がありません: {data}", file=sys.stderr)
        return 1

    print(f"✅ Threads token refresh 成功 (新しい有効期限: 約 {days} 日)", file=sys.stderr)

    # #188: 以前はここで GITHUB_OUTPUT に new_token を書いていたが、workflow は stdout で受けており
    # 使っていなかった。登録前の新しいトークンは Actions の自動マスクの対象外なので、書かない。

    # stdout には新トークンのみ (1行)。NEW_TOKEN=$(...) で受けられる。
    print(new_token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
