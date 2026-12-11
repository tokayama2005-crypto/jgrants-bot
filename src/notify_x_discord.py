"""公開済みの新着補助金の「X本ポスト（URLなし・伸びやすい）＋リプ欄用（URL付き）」を Discord へ自動通知するスクリプト。
- 完全無料（X API課金不要・Python標準ライブラリのみ）
- Xアルゴリズム対策：1ポスト目から外部URLを除外し、1行目に金額フック・ハッシュタグは1個に最適化
- 2ポスト目（リプ欄用）に注意点＋サイトURLをセットで通知
- data/notified_x_discord.json で通知済みIDを記録し、重複通知を防止
- 公開URLが本番でHTTP 200応答するページのみ通知（デプロイ前の404事故を防止）
- DISCORD_WEBHOOK_URL 未設定時はエラー終了せず正常スキップ
"""

from __future__ import annotations

import argparse
import json
import os
import re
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
        return ""
    try:
        num = int(float(raw_val))
    except (TypeError, ValueError):
        return ""
    if num <= 0:
        return ""
    if num >= 100_000_000:
        oku = num / 100_000_000
        return f"最大{oku:.1f}億円".replace(".0億円", "億円")
    if num >= 10_000:
        man = num // 10_000
        return f"最大{man:,}万円"
    return f"最大{num:,}円"


def format_end_date(dt_str: str | None) -> str:
    dt = parse_end_dt(dt_str)
    if not dt:
        return "公募要領を確認"
    jst_ts = dt.timestamp() + 9 * 3600
    jst_dt = datetime.fromtimestamp(jst_ts, tz=timezone.utc)
    return jst_dt.strftime("%Y/%m/%d")


def clean_rate(raw_rate) -> str:
    rate = str(raw_rate or "").strip()
    if not rate or rate in ("不明", "なし", "-", "—", "公募要領を確認"):
        return ""
    if len(rate) > 16:
        rate = rate[:15] + "…"
    return rate


def build_hook_badge(item: dict) -> str:
    """タイムラインで指を止める1行目フック（金額・補助率優先）を生成する。"""
    max_limit = format_max_limit(item.get("subsidy_max_limit"))
    rate = clean_rate(item.get("subsidy_rate"))
    parts: list[str] = []
    if max_limit:
        parts.append(max_limit)
    if rate:
        parts.append(f"補助率{rate}")
    if parts:
        return "【" + "｜".join(parts) + "】"
    return "【補助金速報】"


def extract_short_expense(item: dict) -> str:
    exps = item.get("eligible_expenses")
    if not isinstance(exps, list) or not exps:
        return ""
    cleaned = [str(x).strip() for x in exps if str(x).strip()]
    if not cleaned:
        return ""
    first = cleaned[0]
    if len(first) > 22:
        first = first[:21] + "…"
    return f"{first} ほか" if len(cleaned) >= 2 else first


def build_main_post_text(item: dict) -> str:
    """1ポスト目（外部URLなし・金額フック強め・ハッシュタグ1個）を生成する。"""
    hook = build_hook_badge(item)
    title = str(item.get("plain_title") or item.get("official_title") or "新着補助金").strip()
    one_liner = str(item.get("one_liner") or "").strip()
    area = str(item.get("target_area") or "全国").strip()
    if len(area) > 12:
        area = area[:11] + "…"
    end_date = format_end_date(item.get("acceptance_end_datetime"))
    expense_short = extract_short_expense(item)

    footer_cta = "詳細・対象要件・注意点はリプ欄👇\n#補助金"

    def compose(t: str, s: str, exp: str) -> str:
        lines = [
            f"{hook}",
            t,
            "",
            f"・対象：{area}｜締切：{end_date}",
        ]
        if exp:
            lines.append(f"・経費例：{exp}")
        if s:
            lines.append("")
            lines.append(s)
        lines.extend(["", footer_cta])
        return "\n".join(lines)

    # 1. 全盛りで収まるか確認
    post = compose(title, one_liner, expense_short)
    if x_weighted_len(post) <= X_MAX_WEIGHTED_CHARS:
        return post

    # 2. one_liner を文字数に合わせて短縮（経費例あり）
    base_with_exp = compose(title, "", expense_short)
    remain = X_MAX_WEIGHTED_CHARS - x_weighted_len(base_with_exp) - 2
    if remain >= 24 and one_liner:
        post = compose(title, truncate_to_weight(one_liner, remain), expense_short)
        if x_weighted_len(post) <= X_MAX_WEIGHTED_CHARS:
            return post

    # 3. 経費例を外して one_liner を収める
    post_no_exp = compose(title, one_liner, "")
    if x_weighted_len(post_no_exp) <= X_MAX_WEIGHTED_CHARS:
        return post_no_exp

    base_no_exp = compose(title, "", "")
    remain2 = X_MAX_WEIGHTED_CHARS - x_weighted_len(base_no_exp) - 2
    if remain2 >= 20 and one_liner:
        post = compose(title, truncate_to_weight(one_liner, remain2), "")
        if x_weighted_len(post) <= X_MAX_WEIGHTED_CHARS:
            return post

    # 4. タイトルを短縮して確実に280以内に収める
    base_min = compose("", "", "")
    remain_title = X_MAX_WEIGHTED_CHARS - x_weighted_len(base_min)
    return compose(truncate_to_weight(title, remain_title), "", "")


def build_reply_post_text(item: dict, page_url: str) -> str:
    """2ポスト目（リプライ欄用：注意点＋サイトURL）を生成する。"""
    caution = str(item.get("caution_point") or "").strip()
    caution = re.sub(r"\s+", " ", caution)

    def compose_reply(c: str) -> str:
        lines: list[str] = []
        if c:
            lines.append(f"⚠️申請時の注意点：{c}")
            lines.append("")
        lines.append("▼ 対象要件・対象経費・公式リンクまとめ")
        lines.append(page_url)
        return "\n".join(lines)

    if not caution:
        return compose_reply("")

    reply = compose_reply(caution)
    if x_weighted_len(reply, page_url) <= X_MAX_WEIGHTED_CHARS:
        return reply

    base_reply = compose_reply("")
    # "⚠️申請時の注意点：" + 2改行分の余白を差し引く
    prefix_weight = x_weighted_len("⚠️申請時の注意点：\n\n")
    remain = X_MAX_WEIGHTED_CHARS - x_weighted_len(base_reply, page_url) - prefix_weight
    if remain >= 20:
        return compose_reply(truncate_to_weight(caution, remain))
    return base_reply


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


def send_discord_webhook(
    webhook_url: str,
    item: dict,
    page_url: str,
    main_text: str,
    reply_text: str,
) -> None:
    title = str(item.get("plain_title") or item.get("official_title") or "新着補助金").strip()
    intent_url = build_x_intent_url(main_text)
    safe_main = main_text.replace("```", "---")
    safe_reply = reply_text.replace("```", "---")

    max_limit_label = format_max_limit(item.get("subsidy_max_limit")) or "上限額は公募要領を確認"
    end_label = format_end_date(item.get("acceptance_end_datetime"))

    description = (
        f"**[🚀 ① ワンタップでX本ポスト画面を開く（URLなし）]({intent_url})**\n"
        f"1. 上のリンクをタップしてそのまま **「ポスト」**\n"
        f"2. 下の **② リプ欄用** をコピーして、自分のポストに **返信（リプライ）** でURLを貼る"
    )

    payload = {
        "username": "補助金X投稿アシスタント",
        "content": "📣 **X投稿案（URLリプ分離版）が届きました**",
        "embeds": [
            {
                "title": title[:250],
                "url": page_url,
                "description": description,
                "color": 0x1D9BF0,
                "fields": [
                    {
                        "name": "📝 ① 本ポスト本文（確認・コピペ用）",
                        "value": f"```\n{safe_main[:990]}\n```",
                        "inline": False,
                    },
                    {
                        "name": "💬 ② リプ欄用テキスト（コピーして自分の投稿に返信）",
                        "value": f"```\n{safe_reply[:990]}\n```",
                        "inline": False,
                    },
                ],
                "footer": {
                    "text": f"締切: {end_label} | 上限: {max_limit_label}"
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
    parser = argparse.ArgumentParser(description="新着補助金のX投稿案（本ポスト＋リプ用）をDiscordへ自動通知します。")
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

        main_text = build_main_post_text(item)
        reply_text = build_reply_post_text(item, page_url)
        w_main = x_weighted_len(main_text)
        w_reply = x_weighted_len(reply_text, page_url)

        if args.dry_run:
            print("=" * 60)
            print(f"[DRY-RUN] ID={sid}")
            print(f"--- ① 本ポスト (URLなし | {w_main}/{X_MAX_WEIGHTED_CHARS}) ---")
            print(main_text)
            print(f"--- ② リプ欄用 (URL付き | {w_reply}/{X_MAX_WEIGHTED_CHARS}) ---")
            print(reply_text)
            print("--- ① ワンタップX投稿URL ---")
            print(build_x_intent_url(main_text))
            print("=" * 60)
            sent_count += 1
            continue

        try:
            send_discord_webhook(webhook_url, item, page_url, main_text, reply_text)
            notified[sid] = {
                "notified_at": datetime.now(timezone.utc).isoformat(),
                "url": page_url,
            }
            save_notified(notified)
            print(f"[Discord] Sent 2-step X draft for {sid} ({page_url})")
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
