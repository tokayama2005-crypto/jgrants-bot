"""公開済みの新着補助金を Discord へ自動通知するスクリプト（X集客最適化・完全無料版）。
機能:
1. 通常の新着通知（青）：1ポスト目（URLなし・金額フック強め）＋2ポスト目（リプ欄用・注意点＋URL）
2. 締切直前アラート（橙）：募集終了まで残り7日以内の案件を1回だけ再告知（同日重複は自動回避）
3. 週1回の保存版まとめ（緑）：毎週日曜朝（JST 06:00〜11:59）に募集中の上位4件を一覧ポスト化
- 外部ライブラリ不要（Python標準ライブラリのみ）
- data/notified_x_discord.json / data/notified_x_alerts.json で重複通知を防止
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
PUBLIC_DIR = ROOT / "public"
SUBSIDIES_PATH = DATA_DIR / "subsidies.json"
NOTIFIED_PATH = DATA_DIR / "notified_x_discord.json"
ALERTS_PATH = DATA_DIR / "notified_x_alerts.json"

JST = timezone(timedelta(hours=9))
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


def parse_dt(dt_str: str | None) -> datetime | None:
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


def parse_max_limit_num(raw_val) -> int:
    if raw_val is None or raw_val == "":
        return 0
    try:
        num = int(float(raw_val))
        return num if num > 0 else 0
    except (TypeError, ValueError):
        return 0


def format_max_limit(raw_val) -> str:
    num = parse_max_limit_num(raw_val)
    if num <= 0:
        return ""
    if num >= 100_000_000:
        oku = num / 100_000_000
        return f"最大{oku:.1f}億円".replace(".0億円", "億円")
    if num >= 10_000:
        man = num // 10_000
        return f"最大{man:,}万円"
    return f"最大{num:,}円"


def format_end_date(dt_str: str | None, short: bool = False) -> str:
    dt = parse_dt(dt_str)
    if not dt:
        return "公募要領を確認"
    jst_dt = dt.astimezone(JST)
    return jst_dt.strftime("%m/%d") if short else jst_dt.strftime("%Y/%m/%d")


def calc_remaining_days_jst(end_dt: datetime, now_utc: datetime) -> int:
    """JST暦日ベースで締切までの残日数を計算（当日=0, 明日=1, ...）。"""
    end_date = end_dt.astimezone(JST).date()
    today = now_utc.astimezone(JST).date()
    return (end_date - today).days


def clean_rate(raw_rate) -> str:
    rate = str(raw_rate or "").strip()
    if not rate or rate in ("不明", "なし", "-", "—", "公募要領を確認"):
        return ""
    if len(rate) > 16:
        rate = rate[:15] + "…"
    return rate


def build_hook_badge(item: dict, urgent_days: int | None = None) -> str:
    max_limit = format_max_limit(item.get("subsidy_max_limit"))
    rate = clean_rate(item.get("subsidy_rate"))

    if urgent_days is not None:
        if urgent_days <= 0:
            day_label = "本日締切"
        elif urgent_days == 1:
            day_label = "明日締切"
        else:
            day_label = f"あと{urgent_days}日で締切"
        parts = [day_label]
        if max_limit:
            parts.append(max_limit)
        elif rate:
            parts.append(f"補助率{rate}")
        return "⚠️【" + "｜".join(parts) + "】"

    parts = []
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


def build_main_post_text(item: dict, urgent_days: int | None = None) -> str:
    """1ポスト目（外部URLなし・金額/締切フック強め・ハッシュタグ1個）を生成する。"""
    hook = build_hook_badge(item, urgent_days=urgent_days)
    title = str(item.get("plain_title") or item.get("official_title") or "新着補助金").strip()
    one_liner = str(item.get("one_liner") or "").strip()
    area = str(item.get("target_area") or "全国").strip()
    if len(area) > 12:
        area = area[:11] + "…"
    end_date = format_end_date(item.get("acceptance_end_datetime"))
    expense_short = extract_short_expense(item)

    if urgent_days is not None:
        footer_cta = "申請忘れ防止に保存推奨。詳細・注意点はリプ欄👇\n#補助金"
    else:
        footer_cta = "詳細・対象要件・注意点はリプ欄👇\n#補助金"

    def compose(t: str, s: str, exp: str) -> str:
        lines = [
            hook,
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

    post = compose(title, one_liner, expense_short)
    if x_weighted_len(post) <= X_MAX_WEIGHTED_CHARS:
        return post

    base_with_exp = compose(title, "", expense_short)
    remain = X_MAX_WEIGHTED_CHARS - x_weighted_len(base_with_exp) - 2
    if remain >= 24 and one_liner:
        post = compose(title, truncate_to_weight(one_liner, remain), expense_short)
        if x_weighted_len(post) <= X_MAX_WEIGHTED_CHARS:
            return post

    post_no_exp = compose(title, one_liner, "")
    if x_weighted_len(post_no_exp) <= X_MAX_WEIGHTED_CHARS:
        return post_no_exp

    base_no_exp = compose(title, "", "")
    remain2 = X_MAX_WEIGHTED_CHARS - x_weighted_len(base_no_exp) - 2
    if remain2 >= 20 and one_liner:
        post = compose(title, truncate_to_weight(one_liner, remain2), "")
        if x_weighted_len(post) <= X_MAX_WEIGHTED_CHARS:
            return post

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
    prefix_weight = x_weighted_len("⚠️申請時の注意点：\n\n")
    remain = X_MAX_WEIGHTED_CHARS - x_weighted_len(base_reply, page_url) - prefix_weight
    if remain >= 20:
        return compose_reply(truncate_to_weight(caution, remain))
    return base_reply


def build_weekly_digest_posts(active_items: list[tuple[str, dict, datetime | None]], site_base_url: str) -> tuple[str, str]:
    """保存・ブックマーク狙いの週1まとめポスト（本ポスト＋リプ欄用）を生成する。"""
    now_utc = datetime.now(timezone.utc)
    total = len(active_items)

    # 締切が近い案件（45日以内）と上限額が大きい案件をバランスよく上位4件選出
    def score(entry: tuple[str, dict, datetime | None]) -> tuple[int, float, int]:
        _, item, end_dt = entry
        max_num = parse_max_limit_num(item.get("subsidy_max_limit"))
        if end_dt:
            rem = calc_remaining_days_jst(end_dt, now_utc)
            bucket = 0 if rem <= 45 else 1
            return (bucket, end_dt.timestamp(), -max_num)
        return (2, float("inf"), -max_num)

    ranked = sorted(active_items, key=score)
    top_entries = ranked[:4]
    nums = ["①", "②", "③", "④", "⑤"]

    header = "【保存版】今チェックすべき募集中補助金まとめ"
    footer = f"全{total}件の一覧・対象経費・注意点はリプ欄👇\n#補助金"

    def build_lines(title_max_weight: int) -> str:
        lines = [header, ""]
        for idx, (_, item, end_dt) in enumerate(top_entries):
            raw_t = str(item.get("plain_title") or item.get("official_title") or "補助金").strip()
            t_short = truncate_to_weight(raw_t, title_max_weight)
            meta_parts: list[str] = []
            lim = format_max_limit(item.get("subsidy_max_limit"))
            if lim:
                meta_parts.append(lim)
            if end_dt:
                meta_parts.append(f"〜{format_end_date(item.get('acceptance_end_datetime'), short=True)}")
            meta = f"（{'｜'.join(meta_parts)}）" if meta_parts else ""
            lines.append(f"{nums[idx]} {t_short}{meta}")
        lines.extend(["", footer])
        return "\n".join(lines)

    main_post = ""
    for w in (36, 30, 26, 22, 18):
        cand = build_lines(w)
        if x_weighted_len(cand) <= X_MAX_WEIGHTED_CHARS:
            main_post = cand
            break
    if not main_post:
        top_entries = ranked[:3]
        main_post = build_lines(22)

    top_url = f"{site_base_url}/"
    reply_post = (
        f"▼ 募集中の補助金まとめ一覧（全{total}件・毎日自動更新）\n"
        f"{top_url}"
    )
    return main_post, reply_post


def build_x_intent_url(post_text: str) -> str:
    return "https://x.com/intent/post?text=" + urllib.parse.quote(post_text, safe="")


def is_live_page_ready(url: str) -> bool:
    req = urllib.request.Request(url, headers={"User-Agent": "jgrants-bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                return False
            body = resp.read(16384).decode("utf-8", errors="ignore")
            return 'class="panel"' in body
    except Exception:
        return False


def send_discord_card(
    webhook_url: str,
    header_msg: str,
    card_title: str,
    card_url: str,
    color_hex: int,
    footer_text: str,
    main_text: str,
    reply_text: str,
) -> None:
    intent_url = build_x_intent_url(main_text)
    safe_main = main_text.replace("```", "---")
    safe_reply = reply_text.replace("```", "---")

    description = (
        f"**[🚀 ① ワンタップでX本ポスト画面を開く（URLなし）]({intent_url})**\n"
        f"1. 上のリンクをタップしてそのまま **「ポスト」**\n"
        f"2. 下の **② リプ欄用** をコピーして、自分のポストに **返信（リプライ）** でURLを貼る"
    )

    payload = {
        "username": "補助金X投稿アシスタント",
        "content": header_msg,
        "embeds": [
            {
                "title": card_title[:250],
                "url": card_url,
                "description": description,
                "color": color_hex,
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
                "footer": {"text": footer_text[:200]},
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


def load_json_dict(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_json_dict(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def should_run_weekly_digest(alerts: dict, now_utc: datetime, force: bool) -> bool:
    if force:
        return True
    now_jst = now_utc.astimezone(JST)
    # 毎週日曜（weekday == 6）の朝 06:00〜11:59 JST に自動発火
    if now_jst.weekday() != 6 or not (6 <= now_jst.hour < 12):
        return False
    last_dt = parse_dt(alerts.get("last_digest_at"))
    if last_dt and (now_utc - last_dt).total_seconds() < 6 * 86400:
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="新着補助金・締切アラート・週1まとめのX投稿案をDiscordへ通知します。")
    parser.add_argument("--dry-run", action="store_true", help="Discordへ送らず生成結果だけ表示します。")
    parser.add_argument("--skip-url-check", action="store_true", help="本番URLの生存確認をスキップします。")
    parser.add_argument("--digest", action="store_true", help="曜日に関わらず週1まとめポストを生成（送信/プレビュー）します。")
    parser.add_argument("--preview-all", action="store_true", help="通常・締切アラート・週1まとめをすべてドライラン表示します。")
    args = parser.parse_args()

    if args.preview_all:
        args.dry_run = True
        args.digest = True

    load_dotenv_file(ROOT / ".env")

    site_base_url = os.getenv("SITE_BASE_URL", "https://jgrants-bot.pages.dev").strip().rstrip("/")
    if not site_base_url or "example.pages.dev" in site_base_url:
        site_base_url = "https://jgrants-bot.pages.dev"

    try:
        max_notify = int(os.getenv("MAX_X_NOTIFY_PER_RUN", "1") or "1")
    except ValueError:
        max_notify = 1
    max_notify = max(1, min(max_notify, 5))

    try:
        max_urgent = int(os.getenv("MAX_URGENT_ALERTS_PER_RUN", "1") or "1")
    except ValueError:
        max_urgent = 1
    max_urgent = max(0, min(max_urgent, 3))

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

    notified = load_json_dict(NOTIFIED_PATH)
    alerts = load_json_dict(ALERTS_PATH)
    urgent_map = alerts.setdefault("urgent", {})
    if not isinstance(urgent_map, dict):
        urgent_map = {}
        alerts["urgent"] = urgent_map

    now_utc = datetime.now(timezone.utc)

    # アクティブな公開済み補助金を収集
    active_items: list[tuple[str, dict, datetime | None]] = []
    for sid, item in subsidies.items():
        if not isinstance(item, dict):
            continue
        if not (PUBLIC_DIR / "subsidies" / f"{sid}.html").exists():
            continue
        end_dt = parse_dt(item.get("acceptance_end_datetime"))
        if end_dt and end_dt <= now_utc:
            continue
        active_items.append((sid, item, end_dt))

    if not active_items:
        print("[Discord] No active subsidies found.")
        return 0

    # --- 1. 通常の新着通知（未通知のアクティブ案件を締切が近い順に最大 max_notify 件） ---
    regular_candidates = [
        (end_dt.timestamp() if end_dt else float("inf"), sid, item)
        for sid, item, end_dt in active_items
        if sid not in notified
    ]
    regular_candidates.sort(key=lambda x: x[0])

    sent_regular = 0
    notified_this_run: set[str] = set()

    for _, sid, item in regular_candidates:
        if sent_regular >= max_notify:
            break
        page_url = f"{site_base_url}/subsidies/{sid}.html"
        if not args.dry_run and not args.skip_url_check:
            if not is_live_page_ready(page_url):
                print(f"[Discord] Skipping {sid} for now (page not live yet: {page_url})")
                continue

        main_text = build_main_post_text(item)
        reply_text = build_reply_post_text(item, page_url)

        if args.dry_run:
            print("=" * 60)
            print(f"[DRY-RUN: 通常新着] ID={sid}")
            print(f"--- ① 本ポスト ({x_weighted_len(main_text)}/{X_MAX_WEIGHTED_CHARS}) ---")
            print(main_text)
            print(f"--- ② リプ欄用 ({x_weighted_len(reply_text, page_url)}/{X_MAX_WEIGHTED_CHARS}) ---")
            print(reply_text)
            print("=" * 60)
            sent_regular += 1
            notified_this_run.add(sid)
            continue

        try:
            title = str(item.get("plain_title") or item.get("official_title") or "新着補助金").strip()
            footer_txt = f"締切: {format_end_date(item.get('acceptance_end_datetime'))} | 上限: {format_max_limit(item.get('subsidy_max_limit')) or '公募要領を確認'}"
            send_discord_card(
                webhook_url=webhook_url,
                header_msg="📣 **新着補助金のX投稿案（URLリプ分離版）が届きました**",
                card_title=title,
                card_url=page_url,
                color_hex=0x1D9BF0,
                footer_text=footer_txt,
                main_text=main_text,
                reply_text=reply_text,
            )
            notified[sid] = {
                "notified_at": now_utc.isoformat(),
                "url": page_url,
            }
            save_json_dict(NOTIFIED_PATH, notified)
            notified_this_run.add(sid)
            sent_regular += 1
            print(f"[Discord] Sent regular X draft for {sid} ({page_url})")
            time.sleep(2)
        except Exception as e:
            print(f"[Discord] Error sending regular draft for {sid}: {e}")
            break

    # --- 2. 締切直前アラート（残り7日以内・1案件1回・同日通常通知との重複は回避） ---
    urgent_candidates: list[tuple[int, str, dict]] = []
    for sid, item, end_dt in active_items:
        if not end_dt:
            continue
        if sid in urgent_map or sid in notified_this_run:
            continue
        rem_days = calc_remaining_days_jst(end_dt, now_utc)
        if not (0 <= rem_days <= 7):
            continue
        # 通常通知から24時間未満なら同日重複を避けてスキップ（--preview-all時は表示確認のため許可）
        if not args.preview_all and sid in notified:
            prev_dt = parse_dt((notified.get(sid) or {}).get("notified_at"))
            if prev_dt and (now_utc - prev_dt).total_seconds() < 24 * 3600:
                continue
        urgent_candidates.append((rem_days, sid, item))

    urgent_candidates.sort(key=lambda x: x[0])
    sent_urgent = 0

    for rem_days, sid, item in urgent_candidates:
        if sent_urgent >= max_urgent:
            break
        page_url = f"{site_base_url}/subsidies/{sid}.html"
        if not args.dry_run and not args.skip_url_check:
            if not is_live_page_ready(page_url):
                continue

        main_text = build_main_post_text(item, urgent_days=rem_days)
        reply_text = build_reply_post_text(item, page_url)

        if args.dry_run:
            print("=" * 60)
            print(f"[DRY-RUN: 締切直前アラート] ID={sid} (残り{rem_days}日)")
            print(f"--- ① 本ポスト ({x_weighted_len(main_text)}/{X_MAX_WEIGHTED_CHARS}) ---")
            print(main_text)
            print(f"--- ② リプ欄用 ({x_weighted_len(reply_text, page_url)}/{X_MAX_WEIGHTED_CHARS}) ---")
            print(reply_text)
            print("=" * 60)
            sent_urgent += 1
            continue

        try:
            title = str(item.get("plain_title") or item.get("official_title") or "締切間近の補助金").strip()
            footer_txt = f"⚠️ 締切直前（残り{rem_days}日）| 締切: {format_end_date(item.get('acceptance_end_datetime'))}"
            send_discord_card(
                webhook_url=webhook_url,
                header_msg=f"⚠️ **締切直前アラート（あと{rem_days}日）のX再告知案が届きました**",
                card_title=f"【締切間近】{title}",
                card_url=page_url,
                color_hex=0xF97316,
                footer_text=footer_txt,
                main_text=main_text,
                reply_text=reply_text,
            )
            urgent_map[sid] = {
                "alerted_at": now_utc.isoformat(),
                "remaining_days": rem_days,
                "url": page_url,
            }
            save_json_dict(ALERTS_PATH, alerts)
            sent_urgent += 1
            print(f"[Discord] Sent urgent alert for {sid} (rem_days={rem_days})")
            time.sleep(2)
        except Exception as e:
            print(f"[Discord] Error sending urgent alert for {sid}: {e}")
            break

    # --- 3. 週1回の保存版まとめポスト（毎週日曜朝 JST / --digest） ---
    sent_digest = 0
    if should_run_weekly_digest(alerts, now_utc, force=args.digest):
        main_digest, reply_digest = build_weekly_digest_posts(active_items, site_base_url)
        top_url = f"{site_base_url}/"

        if args.dry_run:
            print("=" * 60)
            print(f"[DRY-RUN: 週1保存版まとめ] 対象全{len(active_items)}件")
            print(f"--- ① 本ポスト ({x_weighted_len(main_digest)}/{X_MAX_WEIGHTED_CHARS}) ---")
            print(main_digest)
            print(f"--- ② リプ欄用 ({x_weighted_len(reply_digest, top_url)}/{X_MAX_WEIGHTED_CHARS}) ---")
            print(reply_digest)
            print("=" * 60)
            sent_digest = 1
        else:
            try:
                send_discord_card(
                    webhook_url=webhook_url,
                    header_msg="📌 **週1回「保存版まとめ」のX投稿案が届きました（日曜配信）**",
                    card_title=f"今チェックすべき募集中補助金まとめ（全{len(active_items)}件）",
                    card_url=top_url,
                    color_hex=0x10B981,
                    footer_text=f"週次まとめ | 募集中: {len(active_items)}件",
                    main_text=main_digest,
                    reply_text=reply_digest,
                )
                alerts["last_digest_at"] = now_utc.isoformat()
                save_json_dict(ALERTS_PATH, alerts)
                sent_digest = 1
                print("[Discord] Sent weekly digest X draft.")
            except Exception as e:
                print(f"[Discord] Error sending weekly digest: {e}")

    print(f"[Discord] Done. regular={sent_regular}, urgent={sent_urgent}, digest={sent_digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
