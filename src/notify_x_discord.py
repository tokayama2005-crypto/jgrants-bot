"""公開済みの新着補助金の「完成済みX投稿文＋ワンタップ投稿リンク」を Discord へ自動通知するスクリプト。
- 完全無料（X API課金不要・Python標準ライブラリのみ）
- data/notified_x_discord.json で通知済みIDを記録し、重複通知を防止
- 公開URLが本番でHTTP 200応答するページのみ通知（デプロイ前の404事故を防止）
- DISCORD_WEBHOOK_URL 未設定時はエラー終了せず正常スキップ
"""

from __future__ import annotations

import argparse
import json
import os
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
NOTIFIED_PATH = DATA_DIR / "notified_x_discord.json"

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


def build_x_intent_url(post_text: str) -> str:
    """タップするだけで本文入力済みのX投稿画面が開くWeb Intent URLを生成する。"""
    return "https://x.com/intent/post?text=" + urllib.parse.quote(post_text, safe="")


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


def send_discord_webhook(webhook_url: str, item: dict, page_url: str, post_text: str) -> None:
    title = str(item.get("plain_title") or item.get("official_title") or "新着補助金").strip()
    intent_url = build_x_intent_url(post_text)
    safe_block = post_text.replace("```", "---")

    description = (
        f"**[🚀 ワンタップでX投稿画面を開く]({intent_url})**\n"
        f"（Xアプリまたはブラウザが投稿文入力済みの状態で開きます）\n\n"
        f"**コピペ用テキスト:**\n"
        f"```\n{safe_block}\n```"
    )
    if len(description) > 4000:
        description = description[:3990] + "\n```"

    payload = {
        "username": "補助金X投稿アシスタント",
        "content": "📣 **新しいX投稿案が届きました**（リンクをタップして「ポスト」を押すだけで投稿できます）",
        "embeds": [
            {
                "title": title[:250],
                "url": page_url,
                "description": description,
                "color": 0x1D9BF0,
                "footer": {
                    "text": f"締切: {format_end_date(item.get('acceptance_end_datetime'))} | 上限: {format_max_limit(item.get('subsidy_max_limit'))}"
                },
            }
        ],
    }

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "jgrants-bot/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def load_notified() -> dict:
    if not NOTIFIED_PATH.exists():
        return {}
    try:
        data = json.loads(NOTIFIED_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_notified(notified: dict) -> None:
    NOTIFIED_PATH.parent.mkdir(parents=True, exist_ok=True)
    NOTIFIED_PATH.write_text(json.dumps(notified, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="新着補助金のX投稿案をDiscordへ自動通知します。")
    parser.add_argument("--dry-run", action="store_true", help="Discordへ送らず、生成される投稿文とワンタップURLを表示します。")
    parser.add_argument("--skip-url-check", action="store_true", help="本番URLの生存確認をスキップします。")
    args = parser.parse_args()

    load_dotenv_file(ROOT / ".env")

    site_base_url = os.getenv("SITE_BASE_URL", "https://jgrants-bot.pages.dev").strip().rstrip("/")
    if not site_base_url or "example.pages.dev" in site_base_url:
        site_base_url = "https://jgrants-bot.pages.dev"

    try:
        max_notify = int(os.getenv("MAX_X_NOTIFY_PER_RUN", "1") or "1")
    except ValueError:
        max_notify = 1
    max_notify = max(1, min(max_notify, 5))

    webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not args.dry_run and not webhook_url:
        print("[Discord] DISCORD_WEBHOOK_URL is not configured yet. Skipping notification.")
        return 0

    if not SUBSIDIES_PATH.exists():
        print(f"[Discord] {SUBSIDIES_PATH} not found. Skipping.")
        return 0

    subsidies = json.loads(SUBSIDIES_PATH.read_text(encoding="utf-8"))
    if not isinstance(subsidies, dict):
        print("[Discord] subsidies.json format unexpected. Skipping.")
        return 0

    notified = load_notified()
    now = datetime.now(timezone.utc)

    candidates: list[tuple[float, str, dict]] = []
    for sid, item in subsidies.items():
        if not isinstance(item, dict):
            continue
        if sid in notified:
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
        print("[Discord] No unnotified active subsidies found.")
        return 0

    sent_count = 0
    for _, sid, item in candidates:
        if sent_count >= max_notify:
            break

        page_url = f"{site_base_url}/subsidies/{sid}.html"
        if not args.dry_run and not args.skip_url_check:
            if not is_live_page_ready(page_url):
                print(f"[Discord] Skipping {sid} for now (page not live yet: {page_url})")
                continue

        post_text = build_post_text(item, page_url)
        wlen = x_weighted_len(post_text, page_url)

        if args.dry_run:
            print("=" * 60)
            print(f"[DRY-RUN] ID={sid} | weighted_len={wlen}/{X_MAX_WEIGHTED_CHARS}")
            print(post_text)
            print("-" * 60)
            print("One-tap X URL:", build_x_intent_url(post_text))
            print("=" * 60)
            sent_count += 1
            continue

        try:
            send_discord_webhook(webhook_url, item, page_url, post_text)
            notified[sid] = {
                "notified_at": datetime.now(timezone.utc).isoformat(),
                "url": page_url,
            }
            save_notified(notified)
            print(f"[Discord] Sent X draft for {sid} ({page_url})")
            sent_count += 1
            if sent_count < max_notify:
                time.sleep(2)
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            print(f"[Discord] HTTP Error {e.code} for {sid}: {err_body}")
            break
        except Exception as e:
            print(f"[Discord] Unexpected error for {sid}: {e}")
            break

    print(f"[Discord] Done. Sent {sent_count} notification(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
