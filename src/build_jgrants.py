import argparse
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google import genai
from google.genai import types
from jinja2 import Environment, FileSystemLoader
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# --- 検索・実行設定（.env または GitHub Secrets / Variables で上書き可能） ---
JGRANTS_BASE = "https://api.jgrants-portal.go.jp/exp/v1/public"
SEARCH_KEYWORDS = [
    kw.strip()
    for kw in os.getenv("JGRANTS_KEYWORDS", "IT,DX").split(",")
    if len(kw.strip()) >= 2
]
TARGET_AREA = os.getenv("JGRANTS_AREA", "").strip()             # 例: "福岡県", "新潟県"（空なら全国）
INDUSTRY = os.getenv("JGRANTS_INDUSTRY", "").strip()            # 例: "情報通信業"（空なら指定なし）
EMPLOYEES = os.getenv("JGRANTS_EMPLOYEES", "").strip()          # 例: "20名以下"（空なら指定なし）

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
MAX_NEW_PER_RUN = int(os.getenv("MAX_NEW_PER_RUN", "5"))        # 無料枠保護のため1回のAI処理上限を設定
SITE_BASE_URL = os.getenv("SITE_BASE_URL", "https://example.pages.dev").rstrip("/")
SITE_TITLE = os.getenv("SITE_TITLE", "IT・小規模事業者向け 補助金かみ砕き速報")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()

JST = timezone(timedelta(hours=9))
DATA_PATH = ROOT / "data" / "subsidies.json"
PUBLIC_DIR = ROOT / "public"
TEMPLATE_DIR = ROOT / "src" / "templates"


# --- 1. Gemini出力スキーマ（出力崩れ防止＆ASPカテゴリ自動振り分け） ---
class SubsidyDigest(BaseModel):
    plain_title: str = Field(description="お役所言葉を噛み砕いた分かりやすい日本語見出し（38文字以内）")
    one_liner: str = Field(description="何にいくら使えるかが一瞬で分かる1文要約（90文字以内）")
    eligible_targets: list[str] = Field(description="対象となる事業者・要件（箇条書き3点以内）", max_length=3)
    eligible_expenses: list[str] = Field(description="補助対象になりやすい経費の例（箇条書き3点以内）", max_length=3)
    caution_point: str = Field(description="申請時に見落としやすい条件・注意点（1文）")
    cta_category: Literal["accounting", "it_tool", "card"] = Field(
        description="この補助金の読者に最も相性が良い商材カテゴリ（会計・決算管理=accounting / IT・Web導入=it_tool / 資金繰り・立替用法人カード=card）"
    )


# --- ASPアフィリエイト枠（もしもアフィリエイト広告HTML無改変組み込み） ---
MOSHIMO_ADS = {
    "yayoi_series": {
        "title": "弥生シリーズ（青色申告・弥生会計Next・Misoca・給与Next）",
        "caption": "補助金申請に必要な決算書・帳簿・請求書づくりをクラウドで効率化",
        "wide": False,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975314&p_id=914&pc_id=1138&pl_id=32451" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/0275/000000032451.png" width="300" height="300" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975314&p_id=914&pc_id=1138&pl_id=32451" width="1" height="1" style="border:none;" loading="lazy">',
    },
    "venture_tax": {
        "title": "ベンチャーライフ｜法人の税務申告・税理士紹介",
        "caption": "法人決算や補助金・融資に強い税理士を無料で相談・紹介",
        "wide": False,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975319&p_id=1348&pc_id=2262&pl_id=20450" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/0559/000000020450.jpg" width="336" height="280" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975319&p_id=1348&pc_id=2262&pl_id=20450" width="1" height="1" style="border:none;" loading="lazy">',
    },
    "yayoi_navi": {
        "title": "弥生株式会社｜起業・開業ナビ",
        "caption": "個人開業・法人設立の手続きや補助金準備をまとめてサポート",
        "wide": False,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975313&p_id=5148&pc_id=13952&pl_id=96582" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/0275/000000096582.jpg" width="300" height="300" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975313&p_id=5148&pc_id=13952&pl_id=96582" width="1" height="1" style="border:none;" loading="lazy">',
    },
    "sogyo0": {
        "title": "『0円創業くん』法人設立支援",
        "caption": "起業・法人化の初期コストを抑えてスムーズに設立",
        "wide": False,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975321&p_id=5879&pc_id=16327&pl_id=89689" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/3400/000000089689.png" width="300" height="250" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975321&p_id=5879&pc_id=16327&pl_id=89689" width="1" height="1" style="border:none;" loading="lazy">',
    },
    "labol": {
        "title": "ラボル｜フリーランス・事業者向け請求書買取",
        "caption": "補助金は「後払い（精算払）」が基本。立替資金・つなぎ資金の確保に",
        "wide": True,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975318&p_id=3964&pc_id=9924&pl_id=55797" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/3486/000000055797.png" width="728" height="90" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975318&p_id=3964&pc_id=9924&pl_id=55797" width="1" height="1" style="border:none;" loading="lazy">',
    },
    "conoha_wing": {
        "title": "ConoHa WING（国内最速・初期費用無料レンタルサーバー）",
        "caption": "ホームページ制作・ECサイト立ち上げの定番サーバー環境",
        "wide": True,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975341&p_id=2312&pc_id=4967&pl_id=80063" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/1762/000000080063.png" width="468" height="60" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975341&p_id=2312&pc_id=4967&pl_id=80063" width="1" height="1" style="border:none;" loading="lazy">',
    },
    "shin_server": {
        "title": "シンレンタルサーバー（新世代高速サーバー）",
        "caption": "DX・Web集客基盤を低コスト＆高スペックで運用",
        "wide": False,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975336&p_id=4942&pc_id=13183&pl_id=65512" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/4520/000000065512.gif" width="336" height="280" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975336&p_id=4942&pc_id=13183&pl_id=65512" width="1" height="1" style="border:none;" loading="lazy">',
    },
    "conoha_vps": {
        "title": "ConoHa VPS / ConoHa for Windows Server",
        "caption": "社内システム・業務アプリ・リモート環境の構築に",
        "wide": False,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975340&p_id=2540&pc_id=5631&pl_id=61325" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/1762/000000061325.png" width="250" height="250" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975340&p_id=2540&pc_id=5631&pl_id=61325" width="1" height="1" style="border:none;" loading="lazy">',
    },
    "mirai_server": {
        "title": "ミライサーバー（Windows専用レンタルサーバー）",
        "caption": "Windows業務ソフトやテレワーク環境のクラウド化に",
        "wide": False,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975338&p_id=4499&pc_id=11726&pl_id=60627" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/0437/000000060627.png" width="336" height="280" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975338&p_id=4499&pc_id=11726&pl_id=60627" width="1" height="1" style="border:none;" loading="lazy">',
    },
    "winserver": {
        "title": "Winserver（Windows Server専門ホスティング）",
        "caption": "中小企業の基幹システム・リモートデスクトップ導入に",
        "wide": False,
        "html": '<a href="//af.moshimo.com/af/c/click?a_id=5975339&p_id=1293&pc_id=2114&pl_id=81402" rel="nofollow" referrerpolicy="no-referrer-when-downgrade" attributionsrc><img src="//image.moshimo.com/af-img/0437/000000081402.png" width="300" height="250" style="border:none;"></a><img src="//i.moshimo.com/af/i/impression?a_id=5975339&p_id=1293&pc_id=2114&pl_id=81402" width="1" height="1" style="border:none;" loading="lazy">',
    },
}

INDEX_AFFILIATE_GROUPS = [
    {
        "title": "経理・税務・創業・資金繰りサポート（PR）",
        "items": [
            MOSHIMO_ADS["labol"],
            MOSHIMO_ADS["yayoi_series"],
            MOSHIMO_ADS["venture_tax"],
            MOSHIMO_ADS["yayoi_navi"],
            MOSHIMO_ADS["sogyo0"],
        ],
    },
    {
        "title": "IT導入・ホームページ・サーバー環境構築（PR）",
        "items": [
            MOSHIMO_ADS["conoha_wing"],
            MOSHIMO_ADS["shin_server"],
            MOSHIMO_ADS["conoha_vps"],
            MOSHIMO_ADS["mirai_server"],
            MOSHIMO_ADS["winserver"],
        ],
    },
]


def build_cta_item(heading: str, label: str, html_env: str, url_env: str, default_ad_keys: list[str]) -> dict:
    raw_html = os.getenv(html_env, "").strip()
    raw_url = os.getenv(url_env, "").strip()
    is_valid_url = bool(raw_url) and ("example.com" not in raw_url)
    banners = [MOSHIMO_ADS[k] for k in default_ad_keys if k in MOSHIMO_ADS]
    return {
        "heading": heading,
        "label": label,
        "html": raw_html,
        "url": raw_url if is_valid_url else "",
        "banners": banners,
        "enabled": bool(raw_html) or is_valid_url or bool(banners),
    }


CTA_MAP = {
    "accounting": build_cta_item(
        "補助金申請に必須の決算書・税務・会計準備を効率化（PR）",
        "クラウド会計・税理士相談をチェック",
        "AFF_HTML_ACCOUNTING",
        "AFF_URL_ACCOUNTING",
        ["yayoi_series", "venture_tax"],
    ),
    "it_tool": build_cta_item(
        "IT導入・Webサイト・サーバー環境を低コストで構築（PR）",
        "おすすめサーバー・IT環境をチェック",
        "AFF_HTML_IT_TOOL",
        "AFF_URL_IT_TOOL",
        ["conoha_wing", "shin_server", "conoha_vps"],
    ),
    "card": build_cta_item(
        "補助金は「後払い（精算払）」が基本。立替資金・創業コスト対策に（PR）",
        "資金繰り・創業支援サービスをチェック",
        "AFF_HTML_CARD",
        "AFF_URL_CARD",
        ["labol", "sogyo0"],
    ),
}


def strip_html(raw_html: str | None) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text(separator="\n")
    return re.sub(r"\n{2,}", "\n", text).strip()


def format_yen(amount: int | float | str | None) -> str:
    if amount is None or amount == "":
        return "公式要領を確認"
    try:
        val = int(float(amount))
    except (ValueError, TypeError):
        return str(amount)
    if val <= 0:
        return "公式要領を確認"
    if val >= 100_000_000:
        return f"最大 {val / 100_000_000:.1f}億円"
    if val >= 10_000:
        return f"最大 {val // 10_000:,}万円"
    return f"最大 {val:,}円"


def parse_dt(dt_str: str | None) -> datetime | None:
    if not dt_str:
        return None
    try:
        return datetime.fromisoformat(dt_str.replace("Z", "+00:00")).astimezone(JST)
    except ValueError:
        return None


def safe_id(raw_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", raw_id or "")


# --- 2. JグランツAPIクライアント ---
def fetch_subsidy_list(keywords: list[str]) -> list[dict]:
    seen: set[str] = set()
    merged: list[dict] = []

    for kw in keywords:
        params = {
            "keyword": kw,
            "sort": "acceptance_end_datetime",
            "order": "ASC",
            "acceptance": "1",
        }
        if TARGET_AREA:
            params["target_area_search"] = TARGET_AREA
        if INDUSTRY:
            params["industry"] = INDUSTRY
        if EMPLOYEES:
            params["target_number_of_employees"] = EMPLOYEES

        resp = requests.get(f"{JGRANTS_BASE}/subsidies", params=params, timeout=25)
        resp.raise_for_status()
        items = resp.json().get("result") or []
        for row in items:
            sid = safe_id(row.get("id", ""))
            if sid and sid not in seen:
                seen.add(sid)
                merged.append(row)
        time.sleep(0.25)

    return merged


def fetch_subsidy_detail(subsidy_id: str) -> dict | None:
    resp = requests.get(f"{JGRANTS_BASE}/subsidies/id/{subsidy_id}", timeout=25)
    resp.raise_for_status()
    result = resp.json().get("result")
    if isinstance(result, list):
        item = result[0] if result else None
    elif isinstance(result, dict):
        item = result
    else:
        return None

    if not item:
        return None

    # 大容量BASE64添付ファイルはJSON保存前に破棄
    for heavy_key in ("application_guidelines", "outline_of_grant", "application_form"):
        item.pop(heavy_key, None)
    return item


# --- 3. Gemini要約（リトライ付き） ---
def summarize_subsidy(client: genai.Client, detail: dict, retries: int = 2) -> SubsidyDigest:
    body_text = strip_html(detail.get("detail"))[:3500]
    prompt = f"""あなたは中小企業・個人事業主向けの補助金アドバイザーです。
以下のJグランツ公式データだけに基づき、専門用語を避けて分かりやすく構造化してください。
記載のない金額や条件を推測で補ってはいけません。

補助金名: {detail.get("title", "")}
制度名: {detail.get("institution_name", "")}
補助上限額: {format_yen(detail.get("subsidy_max_limit"))}
補助率: {detail.get("subsidy_rate") or "記載なし"}
対象地域: {detail.get("target_area_search") or "記載なし"}
対象業種: {detail.get("industry") or "記載なし"}
従業員数条件: {detail.get("target_number_of_employees") or "記載なし"}
利用目的: {detail.get("use_purpose") or "記載なし"}

公式詳細本文:
{body_text}
"""
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            res = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=SubsidyDigest,
                    temperature=0.1,
                ),
            )
            return SubsidyDigest.model_validate_json(res.text)
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                wait_sec = 5 * (attempt + 1)
                print(f"  [retry {attempt + 1}/{retries}] Gemini error: {exc}. Waiting {wait_sec}s...")
                time.sleep(wait_sec)
    raise RuntimeError(f"Gemini summarization failed: {last_err}")


def notify_discord(new_records: list[dict]) -> None:
    if not DISCORD_WEBHOOK_URL or not new_records:
        return
    lines = [f"**新着補助金を {len(new_records)} 件追加しました**"]
    for rec in new_records[:5]:
        page_url = f"{SITE_BASE_URL}/subsidies/{rec['id']}.html"
        lines.append(
            f"- **{rec['plain_title']}** ({format_yen(rec.get('subsidy_max_limit'))})\n"
            f"  {rec['one_liner']}\n"
            f"  {page_url}"
        )
    try:
        requests.post(DISCORD_WEBHOOK_URL, json={"content": "\n".join(lines)[:1900]}, timeout=10)
    except Exception as exc:
        print(f"Discord notification skipped: {exc}")


# --- 4. 静的HTML・sitemap・robots.txt 生成 ---
def render_site(records: dict[str, dict]) -> None:
    now_jst = datetime.now(JST)
    active_items: list[dict] = []

    for item in records.values():
        end_dt = parse_dt(item.get("acceptance_end_datetime"))
        if end_dt and end_dt < now_jst:
            continue

        days_left = (end_dt.date() - now_jst.date()).days if end_dt else None
        active_items.append({
            **item,
            "end_date_label": end_dt.strftime("%Y年%m月%d日 %H:%M") if end_dt else "公式要領を確認",
            "days_left": days_left,
            "max_limit_label": format_yen(item.get("subsidy_max_limit")),
            "cta": CTA_MAP.get(item.get("cta_category", "accounting"), CTA_MAP["accounting"]),
        })

    active_items.sort(key=lambda x: (x["days_left"] is None, x["days_left"] if x["days_left"] is not None else 9999))

    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    detail_dir = PUBLIC_DIR / "subsidies"
    detail_dir.mkdir(parents=True, exist_ok=True)

    # 期限切れの古い個別HTMLを整理
    active_ids = {item["id"] for item in active_items}
    for old_file in detail_dir.glob("*.html"):
        if old_file.stem not in active_ids:
            old_file.unlink(missing_ok=True)

    env = Environment(loader=FileSystemLoader(TEMPLATE_DIR), autoescape=True)
    updated_label = now_jst.strftime("%Y-%m-%d %H:%M JST")

    # 一覧ページ
    index_html = env.get_template("index.html").render(
        affiliate_groups=INDEX_AFFILIATE_GROUPS,
        site_title=SITE_TITLE,
        site_base_url=SITE_BASE_URL,
        updated_at=updated_label,
        items=active_items,
        search_keywords=" / ".join(SEARCH_KEYWORDS),
        target_area=TARGET_AREA or "全国",
    )
    (PUBLIC_DIR / "index.html").write_text(index_html, encoding="utf-8")

    # 個別ページ＋sitemap
    detail_tpl = env.get_template("detail.html")
    sitemap_urls = [f"{SITE_BASE_URL}/"]

    for item in active_items:
        sid = item["id"]
        page_html = detail_tpl.render(
            site_title=SITE_TITLE,
            site_base_url=SITE_BASE_URL,
            updated_at=updated_label,
            item=item,
        )
        (detail_dir / f"{sid}.html").write_text(page_html, encoding="utf-8")
        sitemap_urls.append(f"{SITE_BASE_URL}/subsidies/{sid}.html")

    # プライバシーポリシー・免責事項ページ
    if (TEMPLATE_DIR / "privacy.html").exists():
        privacy_html = env.get_template("privacy.html").render(
            site_title=SITE_TITLE,
            site_base_url=SITE_BASE_URL,
            updated_at=updated_label,
        )
        (PUBLIC_DIR / "privacy.html").write_text(privacy_html, encoding="utf-8")
        sitemap_urls.append(f"{SITE_BASE_URL}/privacy.html")

    sitemap_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "".join(f"  <url><loc>{html.escape(u)}</loc></url>\n" for u in sitemap_urls)
        + "</urlset>\n"
    )
    (PUBLIC_DIR / "sitemap.xml").write_text(sitemap_xml, encoding="utf-8")
    (PUBLIC_DIR / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\nSitemap: {SITE_BASE_URL}/sitemap.xml\n",
        encoding="utf-8",
    )
    print(f"Rendered {len(active_items)} active subsidies into {PUBLIC_DIR}")


def main() -> None:
    parser = argparse.ArgumentParser(description="J-Grants auto-summarizer and static site builder")
    parser.add_argument("--dry-run", action="store_true", help="JグランツAPIの取得件数のみ確認（Gemini未使用）")
    parser.add_argument("--render-only", action="store_true", help="既存のdata/subsidies.jsonからHTMLのみ再生成")
    args = parser.parse_args()

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    records: dict[str, dict] = (
        json.loads(DATA_PATH.read_text(encoding="utf-8")) if DATA_PATH.exists() else {}
    )

    if args.render_only:
        render_site(records)
        return

    if not SEARCH_KEYWORDS:
        sys.exit("Error: JGRANTS_KEYWORDS には2文字以上のキーワードを1つ以上指定してください。")

    listed = fetch_subsidy_list(SEARCH_KEYWORDS)
    new_candidates = [row for row in listed if safe_id(row.get("id", "")) not in records]
    print(f"Fetched {len(listed)} active subsidies ({len(new_candidates)} new).")

    if args.dry_run:
        for row in new_candidates[:10]:
            print(f"  - [{row.get('id')}] {row.get('title')} (締切: {row.get('acceptance_end_datetime')})")
        return

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        sys.exit("Error: GEMINI_API_KEY が未設定です。.env または環境変数に設定してください。")

    client = genai.Client(api_key=api_key)
    newly_added: list[dict] = []

    for row in new_candidates:
        if len(newly_added) >= MAX_NEW_PER_RUN:
            break

        sid = safe_id(row.get("id", ""))
        if not sid:
            continue

        try:
            detail = fetch_subsidy_detail(sid)
            time.sleep(0.3)
            if not detail:
                continue

            digest = summarize_subsidy(client, detail)
            official_url = (
                detail.get("front_subsidy_detail_page_url")
                or f"https://www.jgrants-portal.go.jp/grants/view/{sid}"
            )
            record = {
                "id": sid,
                "official_title": detail.get("title", ""),
                "official_url": official_url,
                "subsidy_max_limit": detail.get("subsidy_max_limit"),
                "subsidy_rate": detail.get("subsidy_rate") or "要確認",
                "target_area": detail.get("target_area_search") or "全国",
                "industry": detail.get("industry") or "指定なし",
                "employees": detail.get("target_number_of_employees") or "指定なし",
                "acceptance_end_datetime": detail.get("acceptance_end_datetime"),
                **digest.model_dump(),
            }
            records[sid] = record
            newly_added.append(record)
            print(f"[{len(newly_added)}/{MAX_NEW_PER_RUN}] Summarized: {sid} - {digest.plain_title}")
            time.sleep(1.0)  # 無料枠RPM制限への配慮
        except Exception as exc:
            print(f"[skip] {sid} failed: {exc}")

    DATA_PATH.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    render_site(records)
    notify_discord(newly_added)


if __name__ == "__main__":
    main()
