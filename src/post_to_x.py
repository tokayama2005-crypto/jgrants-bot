"""公開済みの新着補助金を X (API v2 / OAuth 1.0a) へ自動投稿するスクリプト。
- 追加パッケージ不要（Python標準ライブラリのみ）
- data/posted_x.json で投稿済みIDを記録し、重複投稿を防止
- 公開URLが本番でHTTP 200応答するページのみ投稿（デプロイ前の404事故を防止）
- X APIキー未設定時はエラー終了せず正常スキップ（既存パイプラインを壊さない）
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
PUBLIC_DIR = ROOT / "public"
SUBSIDIES_PATH = DATA_DIR / "subsidies.json"
POSTED_PATH = DATA_DIR / "posted_x.json"

X_TWEETS_URL = "https://api.x.com/2/tweets"
X_MAX_WEIGHTED_CHARS = 280
X_URL_WEIGHT = 23


def load_dotenv_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def percent_encode(val: str) -> str:
    return urllib.parse.quote(str(val), safe="~")


def build_oauth1_header(
    method: str,
    url: str,
    consumer_key: str,
    consumer_secret: str,
    token: str,
    token_secret: str,
) -> str:
    oauth_params = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": token,
        "oauth_version": "1.0",
    }
    parsed = urllib.parse.urlsplit(url)
    base_url = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}"
    sig_params = list(oauth_params.items())
    if parsed.query:
        sig_params.extend(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))

    encoded_pairs = sorted((percent_encode(k), percent_encode(v)) for k, v in sig_params)
    param_str = "&".join(f"{k}={v}" for k, v in encoded_pairs)
    base_str = "&".join([method.upper(), percent_encode(base_url), percent_encode(param_str)])
    signing_key = f"{percent_encode(consumer_secret)}&{percent_encode(token_secret)}"
    digest = hmac.new(signing_key.encode("utf-8"), base_str.encode("utf-8"), hashlib.sha1).digest()
    oauth_params["oauth_signature"] = base64.b64encode(digest).decode("ascii")

    header_parts = [f'{percent_encode(k)}="{percent_encode(v)}"' for k, v in sorted(oauth_params.items())]
    return "OAuth " + ", ".join(header_parts)


def x_weighted_len(text: str, url: str = "") -> int:
    """X仕様に準拠した文字数カウント（ASCII=1, 日本語・絵文字=2, URL=23）。"""
    body = text.replace(url, "") if url else text
    weight = X_URL_WEIGHT if (url and url in text) else 0
    for ch in body:
        weight += 1 if ord(ch) <= 0x007F else 2
    return weight


def truncate_to_weight(text: str, max_weight: int) -> str:
    if max_weight <= 4:
        return ""
    out: list[str] = []
    cur = 0
    for ch in text:
        w = 1 if ord(ch) <= 0x007F else 2
        if cur + w > max_weight - 2:
            return "".join(out).rstrip() + "…"
        out.append(ch)
        cur += w
    return "".join(out)


def parse_end_dt(dt_str: str | None) -> datetime | None:
    if not dt_str:
        return None
    s = dt_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def format_max_limit(raw_val) -> str:
    if raw_val is None or raw_val == "":
        return "上限額は公募要領を確認"
    try:
        num = int(float(raw_val))
    except (TypeError, ValueError):
        return str(raw_val)
    if num <= 0:
        return "上限額は公募要領を確認"
    if num >= 100_000_000:
        oku = num / 100_000_000
        return f"最大 {oku:.1f}億円".replace(".0億円", "億円")
    if num >= 10_000:
        man = num // 10_000
        return f"最大 {man:,}万円"
    return f"最大 {num:,}円"


def format_end_date(dt_str: str | None) -> str:
    dt = parse_end_dt(dt_str)
    if not dt:
        return "公募要領を確認"
    jst_ts = dt.timestamp() + 9 * 3600
    jst_dt = datetime.fromtimestamp(jst_ts, tz=timezone.utc)
    return jst_dt.strftime("%Y/%m/%d")


def build_post_text(item: dict, page_url: str) -> str:
    title = str(item.get("plain_title") or item.get("official_title") or "新着補助金").strip()
    one_liner = str(item.get("one_liner") or "").strip()
    max_limit = format_max_limit(item.get("subsidy_max_limit"))
    rate = str(item.get("subsidy_rate") or "").strip()
    area = str(item.get("target_area") or "全国").strip()
    if len(area) > 12:
        area = area[:11] + "…"
    end_date = format_end_date(item.get("acceptance_end_datetime"))

    rate_part = f"（補助率 {rate}）" if rate and rate != "不明" else ""
    hashtags = "#補助金 #中小企業 #個人事業主"

    def compose(t: str, s: str) -> str:
        lines = [
            f"【補助金速報】{t}",
            f"上限：{max_limit}{rate_part}",
            f"締切：{end_date}｜対象：{area}",
        ]
        if s:
            lines.append("")
            lines.append(s)
        lines.extend(["", f"詳細・注意点👇\n{page_url}", hashtags])
        return "\n".join(lines)

    post = compose(title, one_liner)
    if x_weighted_len(post, page_url) <= X_MAX_WEIGHTED_CHARS:
        return post

    base_no_summary = compose(title, "")
    remain = X_MAX_WEIGHTED_CHARS - x_weighted_len(base_no_summary, page_url) - 2
    if remain >= 20 and one_liner:
        trimmed_summary = truncate_to_weight(one_liner, remain)
        post = compose(title, trimmed_summary)
        if x_weighted_len(post, page_url) <= X_MAX_WEIGHTED_CHARS:
            return post

    base_min = compose("", "")
    remain_title = X_MAX_WEIGHTED_CHARS - x_weighted_len(base_min, page_url)
    trimmed_title = truncate_to_weight(title, remain_title)
    return compose(trimmed_title, "")


def is_live_page_ready(url: str) -> bool:
    """公開URLがHTTP 200かつ個別補助金ページ本体を返しているか確認する。"""
    req = urllib.request.Request(url, headers={"User-Agent": "jgrants-bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                return False
            body = resp.read(16384).decode("utf-8", errors="ignore")
            return 'class="panel"' in body
    except Exception:
        return False


def post_tweet(text: str, api_key: str, api_secret: str, access_token: str, access_secret: str) -> dict:
    payload = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    auth_header = build_oauth1_header("POST", X_TWEETS_URL, api_key, api_secret, access_token, access_secret)
    req = urllib.request.Request(
        X_TWEETS_URL,
        data=payload,
        method="POST",
        headers={
            "Authorization": auth_header,
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "jgrants-bot/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_posted() -> dict:
    if not POSTED_PATH.exists():
        return {}
    try:
        data = json.loads(POSTED_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_posted(posted: dict) -> None:
    POSTED_PATH.parent.mkdir(parents=True, exist_ok=True)
    POSTED_PATH.write_text(json.dumps(posted, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="新着補助金をXへ自動投稿します。")
    parser.add_argument("--dry-run", action="store_true", help="実際には投稿せず、生成される投稿文だけ表示します。")
    parser.add_argument("--skip-url-check", action="store_true", help="本番URLの生存確認をスキップします。")
    args = parser.parse_args()

    load_dotenv_file(ROOT / ".env")

    site_base_url = os.getenv("SITE_BASE_URL", "https://jgrants-bot.pages.dev").strip().rstrip("/")
    if not site_base_url or "example.pages.dev" in site_base_url:
        site_base_url = "https://jgrants-bot.pages.dev"

    try:
        max_posts = int(os.getenv("MAX_X_POSTS_PER_RUN", "1") or "1")
    except ValueError:
        max_posts = 1
    max_posts = max(1, min(max_posts, 5))

    api_key = os.getenv("X_API_KEY", "").strip()
    api_secret = os.getenv("X_API_SECRET", "").strip()
    access_token = os.getenv("X_ACCESS_TOKEN", "").strip()
    access_secret = os.getenv("X_ACCESS_TOKEN_SECRET", "").strip()

    if not args.dry_run and not all([api_key, api_secret, access_token, access_secret]):
        print("[X] X API credentials are not configured yet. Skipping X auto-post.")
        return 0

    if not SUBSIDIES_PATH.exists():
        print(f"[X] {SUBSIDIES_PATH} not found. Skipping.")
        return 0

    subsidies = json.loads(SUBSIDIES_PATH.read_text(encoding="utf-8"))
    if not isinstance(subsidies, dict):
        print("[X] subsidies.json format unexpected. Skipping.")
        return 0

    posted = load_posted()
    now = datetime.now(timezone.utc)

    candidates: list[tuple[float, str, dict]] = []
    for sid, item in subsidies.items():
        if not isinstance(item, dict):
            continue
        if sid in posted:
            continue
        if not (PUBLIC_DIR / "subsidies" / f"{sid}.html").exists():
            continue
        end_dt = parse_end_dt(item.get("acceptance_end_datetime"))
        if end_dt and end_dt <= now:
            continue
        sort_key = end_dt.timestamp() if end_dt else float("inf")
        candidates.append((sort_key, sid, item))

    candidates.sort(key=lambda x: x[0])
    if not candidates:
        print("[X] No unposted active subsidies found.")
        return 0

    posted_count = 0
    for _, sid, item in candidates:
        if posted_count >= max_posts:
            break

        page_url = f"{site_base_url}/subsidies/{sid}.html"
        if not args.dry_run and not args.skip_url_check:
            if not is_live_page_ready(page_url):
                print(f"[X] Skipping {sid} for now (page not live yet: {page_url})")
                continue

        text = build_post_text(item, page_url)
        wlen = x_weighted_len(text, page_url)

        if args.dry_run:
            print("=" * 60)
            print(f"[DRY-RUN] ID={sid} | weighted_len={wlen}/{X_MAX_WEIGHTED_CHARS}")
            print(text)
            print("=" * 60)
            posted_count += 1
            continue

        try:
            res = post_tweet(text, api_key, api_secret, access_token, access_secret)
            tweet_id = (res.get("data") or {}).get("id", "")
            posted[sid] = {
                "tweet_id": tweet_id,
                "posted_at": datetime.now(timezone.utc).isoformat(),
                "url": page_url,
            }
            save_posted(posted)
            print(f"[X] Posted {sid} -> tweet_id={tweet_id} ({page_url})")
            posted_count += 1
            if posted_count < max_posts:
                time.sleep(3)
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            print(f"[X] HTTP Error {e.code} for {sid}: {err_body}")
            if e.code in (401, 402, 403, 429):
                print("[X] Stopping X posting for this run without failing site build.")
                break
        except Exception as e:
            print(f"[X] Unexpected error for {sid}: {e}")
            break

    print(f"[X] Done. Posted {posted_count} item(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
