#!/usr/bin/env python3
"""毎日ポストする時と同じタイミングで、いいねすべき事業者ポストURLをDiscordへ通知するスクリプト
（ローカル手動実行・GitHub Actions自動実行の両対応／完全無料・APIキー＆ログイン不要）

特徴:
- Python標準ライブラリのみで動作
- Yahoo!リアルタイム検索 -> 公開Nitter RSS -> DuckDuckGo の3段フォールバックで公開ポスト収集
- FxTwitter公開APIで本文・日時・いいね数を補完し、スパム業者・リポストを自動除外
- data/x_like_picker_history.json で通知済みIDを記録し、重複通知を防止
- GitHub Actions等で公開検索が一時的に弾かれた場合でも、--fallback-to-discord により
  「ワンタップでX最新検索を開けるリンク集」をDiscordへ通知（本体パイプラインは絶対に止めない）
- DISCORD_WEBHOOK_URL 未設定時はエラー終了せず正常スキップ
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
JST = timezone(timedelta(hours=9))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

NITTER_INSTANCES = [
    "https://nitter.net",
    "https://xcancel.com",
    "https://nitter.poast.org",
    "https://nitter.privacyredirect.com",
]

QUERY_CATALOG: dict[str, list[dict[str, str]]] = {
    "startup": [
        {
            "label": "開業・起業報告",
            "simple": "開業届 出した",
            "x_query": '("開業届" OR "法人設立" OR "起業しました") -filter:links -filter:retweets lang:ja',
        },
        {
            "label": "法人設立・個人事業主",
            "simple": "個人事業主 開業",
            "x_query": '("個人事業主" OR "フリーランス") ("開業" OR "独立") -filter:links -filter:retweets lang:ja',
        },
    ],
    "grant": [
        {
            "label": "補助金・助成金の悩み",
            "simple": "補助金 わからない",
            "x_query": '("補助金" OR "助成金") ("わからない" OR "知りたい" OR "使える") -filter:links -filter:retweets lang:ja',
        },
        {
            "label": "会計・HP制作の相談",
            "simple": "クラウド会計 個人事業主",
            "x_query": '("クラウド会計" OR "ホームページ制作" OR "確定申告") ("開業" OR "個人事業主") -filter:links -filter:retweets lang:ja',
        },
    ],
    "pro": [
        {
            "label": "士業・専門家の解説",
            "simple": "中小企業診断士 補助金",
            "x_query": '("中小企業診断士" OR "税理士") ("補助金" OR "公募" OR "採択") -filter:retweets lang:ja',
        },
    ],
}

SPAM_KEYWORDS = [
    "プロフから",
    "プロフ欄",
    "固定ポストから",
    "公式line",
    "line登録",
    "line追加",
    "無料プレゼント",
    "配布中",
    "リプで配布",
    "リポストで",
    "フォロバ",
    "相互フォロー",
    "副業紹介",
    "稼ぐ方法",
    "不労所得",
    "投資案件",
    "仮想通貨",
    "fx自動",
    "dmください",
    "dmでお問い合わせ",
    "無料相談はこちら",
    "pr記事",
    "#pr",
    "アフィリエイト",
    "楽天room",
    "amazon",
    "amzn.to",
]

POSITIVE_KEYWORDS = [
    ("開業届", 25),
    ("法人設立", 25),
    ("起業", 20),
    ("個人事業主", 20),
    ("フリーランス", 15),
    ("補助金", 20),
    ("助成金", 15),
    ("小規模事業者", 20),
    ("持続化補助金", 20),
    ("it導入補助金", 20),
    ("クラウド会計", 18),
    ("弥生", 12),
    ("確定申告", 15),
    ("ホームページ", 15),
    ("中小企業診断士", 18),
    ("税理士", 15),
    ("わからない", 12),
    ("知りたい", 12),
    ("教えて", 12),
    ("申請", 12),
]

STATUS_URL_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,15})/status/(\d{15,22})",
    re.IGNORECASE,
)


@dataclass
class PostCandidate:
    post_id: str
    username: str
    url: str
    category: str
    query_label: str
    source: str
    text: str = ""
    author_name: str = ""
    created_at: datetime | None = None
    likes: int = 0
    retweets: int = 0
    replies: int = 0
    has_external_link: bool = False
    score: int = 0
    reasons: list[str] = field(default_factory=list)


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


def resolve_history_path() -> Path:
    if DATA_DIR.is_dir():
        return DATA_DIR / "x_like_picker_history.json"
    script_dir = Path(__file__).resolve().parent
    return script_dir / "x_like_picker_history.json"


def load_history(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_history(path: Path, history: dict[str, str]) -> None:
    items = list(history.items())[-500:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(dict(items), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def http_get_text(url: str, timeout: int = 10, extra_headers: dict[str, str] | None = None) -> str:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "ja,en-US;q=0.7,en;q=0.3",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def strip_html(raw: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def normalize_x_url(username: str, post_id: str) -> str:
    return f"https://x.com/{username}/status/{post_id}"


def search_via_nitter_rss(query: str, category: str, label: str, limit: int = 12) -> tuple[list[PostCandidate], str]:
    encoded = urllib.parse.quote(query)
    for base in NITTER_INSTANCES:
        rss_url = f"{base}/search/rss?f=tweets&q={encoded}"
        try:
            xml_text = http_get_text(rss_url, timeout=8)
            if "<rss" not in xml_text and "<item>" not in xml_text:
                continue
            root = ET.fromstring(xml_text)
            results: list[PostCandidate] = []
            for item in root.findall(".//item"):
                link = (item.findtext("link") or "").strip()
                title = (item.findtext("title") or "").strip()
                desc = (item.findtext("description") or "").strip()
                pub_date_str = (item.findtext("pubDate") or "").strip()

                m = re.search(r"/([A-Za-z0-9_]{1,15})/status/(\d{15,22})", link)
                if not m:
                    continue
                username, post_id = m.group(1), m.group(2)

                body = strip_html(desc) or strip_html(title)
                if body.startswith("RT by ") or body.startswith("RT @"):
                    continue

                created_at = None
                if pub_date_str:
                    try:
                        created_at = parsedate_to_datetime(pub_date_str)
                        if created_at.tzinfo is None:
                            created_at = created_at.replace(tzinfo=timezone.utc)
                    except Exception:
                        pass

                results.append(
                    PostCandidate(
                        post_id=post_id,
                        username=username,
                        url=normalize_x_url(username, post_id),
                        category=category,
                        query_label=label,
                        source=f"nitter({urllib.parse.urlparse(base).netloc})",
                        text=body,
                        created_at=created_at,
                        has_external_link=("http://" in body or "https://" in body),
                    )
                )
                if len(results) >= limit:
                    break
            if results:
                return results, base
        except Exception:
            continue
    return [], ""


def search_via_yahoo_realtime(query: str, category: str, label: str, limit: int = 12) -> list[PostCandidate]:
    encoded = urllib.parse.quote(query)
    url = f"https://search.yahoo.co.jp/realtime/search?p={encoded}&ei=UTF-8"
    try:
        page = http_get_text(url, timeout=10)
    except Exception:
        return []

    seen: set[str] = set()
    results: list[PostCandidate] = []

    for m in STATUS_URL_RE.finditer(page):
        username, post_id = m.group(1), m.group(2)
        if post_id in seen or username.lower() in ("i", "intent", "search", "share"):
            continue
        seen.add(post_id)
        results.append(
            PostCandidate(
                post_id=post_id,
                username=username,
                url=normalize_x_url(username, post_id),
                category=category,
                query_label=label,
                source="yahoo_realtime",
            )
        )
        if len(results) >= limit:
            break

    if len(results) < limit:
        pair_re = re.compile(
            r'"id"\s*:\s*"(\d{15,22})".{0,400}?"screenName"\s*:\s*"([A-Za-z0-9_]{1,15})"',
            re.DOTALL,
        )
        for m in pair_re.finditer(page):
            post_id, username = m.group(1), m.group(2)
            if post_id in seen:
                continue
            seen.add(post_id)
            results.append(
                PostCandidate(
                    post_id=post_id,
                    username=username,
                    url=normalize_x_url(username, post_id),
                    category=category,
                    query_label=label,
                    source="yahoo_realtime",
                )
            )
            if len(results) >= limit:
                break

    return results


def search_via_ddg_html(query: str, category: str, label: str, limit: int = 10) -> list[PostCandidate]:
    q = urllib.parse.quote(f"site:x.com {query}")
    url = f"https://html.duckduckgo.com/html/?q={q}"
    try:
        page = http_get_text(url, timeout=10)
    except Exception:
        return []

    decoded = urllib.parse.unquote(page)
    seen: set[str] = set()
    results: list[PostCandidate] = []
    for m in STATUS_URL_RE.finditer(decoded):
        username, post_id = m.group(1), m.group(2)
        if post_id in seen or username.lower() in ("i", "intent", "search", "share"):
            continue
        seen.add(post_id)
        results.append(
            PostCandidate(
                post_id=post_id,
                username=username,
                url=normalize_x_url(username, post_id),
                category=category,
                query_label=label,
                source="duckduckgo",
            )
        )
        if len(results) >= limit:
            break
    return results


def enrich_with_fxtwitter(cand: PostCandidate) -> bool:
    api_url = f"https://api.fxtwitter.com/{cand.username}/status/{cand.post_id}"
    try:
        raw = http_get_text(api_url, timeout=8, extra_headers={"Accept": "application/json"})
        data = json.loads(raw)
        tweet = data.get("tweet")
        if not isinstance(tweet, dict):
            return False

        cand.text = str(tweet.get("text") or cand.text).strip()
        author = tweet.get("author") or {}
        if isinstance(author, dict):
            cand.author_name = str(author.get("name") or "").strip()
            if author.get("screen_name"):
                cand.username = str(author["screen_name"]).strip()
                cand.url = normalize_x_url(cand.username, cand.post_id)

        cand.likes = int(tweet.get("likes") or 0)
        cand.retweets = int(tweet.get("retweets") or 0)
        cand.replies = int(tweet.get("replies") or 0)

        created_ts = tweet.get("created_timestamp")
        if created_ts:
            cand.created_at = datetime.fromtimestamp(int(created_ts), tz=timezone.utc)
        elif tweet.get("created_at"):
            try:
                cand.created_at = parsedate_to_datetime(str(tweet["created_at"]))
            except Exception:
                pass

        if "http://" in cand.text or "https://" in cand.text or "t.co/" in cand.text:
            cand.has_external_link = True
        return True
    except Exception:
        return False


def is_spam_or_unwanted(cand: PostCandidate) -> tuple[bool, str]:
    text_lower = cand.text.lower()
    if not cand.text:
        return True, "本文取得不可"
    if cand.text.startswith("RT @") or cand.text.startswith("RT by "):
        return True, "リポスト"
    if len(cand.text) < 12:
        return True, "短文すぎる"
    for kw in SPAM_KEYWORDS:
        if kw in text_lower:
            return True, f"スパム/宣伝語({kw})"
    if cand.text.count("#") >= 4:
        return True, "ハッシュタグ過多"
    return False, ""


def score_candidate(cand: PostCandidate, now_utc: datetime) -> int:
    score = 50
    reasons: list[str] = []
    text_lower = cand.text.lower()

    matched_kws: list[str] = []
    for kw, pts in POSITIVE_KEYWORDS:
        if kw in text_lower:
            score += pts
            matched_kws.append(kw)
    if matched_kws:
        reasons.append("一致:" + "/".join(matched_kws[:3]))

    if cand.created_at:
        age_hours = max(0.0, (now_utc - cand.created_at).total_seconds() / 3600.0)
        if age_hours <= 12:
            score += 30
            reasons.append("12時間以内")
        elif age_hours <= 48:
            score += 20
            reasons.append("48時間以内")
        elif age_hours <= 168:
            score += 10
            reasons.append("1週間以内")
        elif age_hours > 24 * 30:
            score -= 25
            reasons.append("古め")

    if cand.category == "pro":
        if cand.likes >= 5:
            score += 20
            reasons.append(f"有益({cand.likes}いいね)")
    else:
        if 0 <= cand.likes <= 25:
            score += 15
            reasons.append("個人投稿帯")
        elif cand.likes > 300:
            score -= 10

    if not cand.has_external_link:
        score += 15
    else:
        score -= 15

    cand.score = score
    cand.reasons = reasons
    return score


def check_channels() -> int:
    print("=== チャネル疎通チェック ===")
    targets = [
        ("FxTwitter API", "https://api.fxtwitter.com/jack/status/20"),
        ("Yahoo!リアルタイム検索", "https://search.yahoo.co.jp/realtime/search?p=%E8%A3%9C%E5%8A%A9%E9%87%91&ei=UTF-8"),
        ("DuckDuckGo HTML", "https://html.duckduckgo.com/html/?q=site:x.com+%E8%A3%9C%E5%8A%A9%E9%87%91"),
    ] + [
        (f"Nitter ({urllib.parse.urlparse(u).netloc})", f"{u}/search/rss?f=tweets&q=%E8%A3%9C%E5%8A%A9%E9%87%91")
        for u in NITTER_INSTANCES
    ]

    ok_count = 0
    for name, url in targets:
        t0 = time.perf_counter()
        try:
            body = http_get_text(url, timeout=6)
            elapsed = time.perf_counter() - t0
            valid = len(body) > 100
            status = "OK" if valid else "EMPTY"
            if valid:
                ok_count += 1
            print(f"  [{status:5}] {name:<34} ({elapsed:.2f}s)")
        except Exception as e:
            elapsed = time.perf_counter() - t0
            print(f"  [FAIL ] {name:<34} ({elapsed:.2f}s) -> {type(e).__name__}")

    print(f"\n利用可能チャネル: {ok_count}/{len(targets)}")
    return 0


def build_manual_search_urls(categories: list[str]) -> list[tuple[str, str]]:
    urls: list[tuple[str, str]] = []
    for cat in categories:
        for q in QUERY_CATALOG.get(cat, []):
            encoded = urllib.parse.quote(q["x_query"], safe="")
            urls.append((q["label"], f"https://x.com/search?q={encoded}&f=live"))
    return urls


def pick_daily_posts(
    categories: list[str],
    count: int,
    use_history: bool,
    history_path: Path,
    verbose: bool = False,
) -> list[PostCandidate]:
    history = load_history(history_path) if use_history else {}
    now_utc = datetime.now(timezone.utc)
    raw_by_id: dict[str, PostCandidate] = {}

    for cat in categories:
        for q in QUERY_CATALOG.get(cat, []):
            simple_q = q["simple"]
            label = q["label"]
            if verbose:
                print(f"[検索中] {label}: {simple_q}")

            found: list[PostCandidate] = []
            y_res = search_via_yahoo_realtime(simple_q, cat, label, limit=10)
            if verbose:
                print(f"  - Yahoo!リアルタイム: {len(y_res)}件")
            found.extend(y_res)

            if len(found) < 6:
                n_res, used_host = search_via_nitter_rss(simple_q, cat, label, limit=10)
                if verbose:
                    print(f"  - Nitter RSS ({used_host or 'none'}): {len(n_res)}件")
                found.extend(n_res)

            if len(found) < 4:
                d_res = search_via_ddg_html(simple_q, cat, label, limit=8)
                if verbose:
                    print(f"  - DuckDuckGo: {len(d_res)}件")
                found.extend(d_res)

            for cand in found:
                if cand.post_id in history:
                    continue
                if cand.post_id not in raw_by_id:
                    raw_by_id[cand.post_id] = cand

            time.sleep(0.4)

    if not raw_by_id:
        return []

    candidates = list(raw_by_id.values())[:25]
    valid_candidates: list[PostCandidate] = []

    for cand in candidates:
        if not cand.text or cand.created_at is None:
            enrich_with_fxtwitter(cand)
            time.sleep(0.25)

        rejected, reason = is_spam_or_unwanted(cand)
        if rejected:
            if verbose:
                print(f"  [除外] @{cand.username} ({reason})")
            continue

        score_candidate(cand, now_utc)
        valid_candidates.append(cand)

    valid_candidates.sort(key=lambda c: c.score, reverse=True)
    picked: list[PostCandidate] = []
    seen_users: set[str] = set()
    for cand in valid_candidates:
        u_key = cand.username.lower()
        if u_key in seen_users:
            continue
        seen_users.add(u_key)
        picked.append(cand)
        if len(picked) >= count:
            break

    if use_history and picked:
        now_iso = now_utc.isoformat()
        for c in picked:
            history[c.post_id] = now_iso
        save_history(history_path, history)

    return picked


def format_age(dt: datetime | None, now_utc: datetime) -> str:
    if not dt:
        return "日時不明"
    diff = now_utc - dt
    hours = int(diff.total_seconds() // 3600)
    if hours < 1:
        mins = max(1, int(diff.total_seconds() // 60))
        return f"{mins}分前"
    if hours < 24:
        return f"{hours}時間前"
    return f"{hours // 24}日前"


def post_discord_payload(webhook_url: str, payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def send_candidates_to_discord(picked: list[PostCandidate], webhook_url: str, now_utc: datetime) -> None:
    now_jst = now_utc.astimezone(JST).strftime("%Y/%m/%d %H:%M")
    fields: list[dict] = []
    for idx, c in enumerate(picked, 1):
        age = format_age(c.created_at, now_utc)
        snippet = re.sub(r"\s+", " ", c.text)
        if len(snippet) > 90:
            snippet = snippet[:89] + "…"
        fields.append(
            {
                "name": f"{idx}. [{c.query_label}] @{c.username}（{age}｜♥{c.likes}）",
                "value": f"{snippet}\n👉 **[ポストを開いていいねする]({c.url})**",
                "inline": False,
            }
        )

    payload = {
        "username": "補助金Xいいね候補アシスタント",
        "content": f"👍 **ポストついでに「いいね」する事業者ポスト候補（{len(picked)}件）**",
        "embeds": [
            {
                "title": "今回のいいね候補リスト（タップしてそのままいいね）",
                "description": "補助金ポストを投稿したついでに2〜3件ほど自然に「いいね」しておくと、事業者クラスタへ届きやすくなります。",
                "color": 0x0EA5E9,
                "fields": fields,
                "footer": {"text": f"抽出時刻: {now_jst} JST | スパム除外済み"},
            }
        ],
    }
    post_discord_payload(webhook_url, payload)


def send_fallback_links_to_discord(categories: list[str], webhook_url: str, now_utc: datetime) -> None:
    now_jst = now_utc.astimezone(JST).strftime("%Y/%m/%d %H:%M")
    manual_urls = build_manual_search_urls(categories)
    lines = [f"・**[{lbl} の最新ポストを見る]({murl})**" for lbl, murl in manual_urls]

    payload = {
        "username": "補助金Xいいね候補アシスタント",
        "content": "🔎 **いいね候補のX最新検索リンク（ワンタップ用）**",
        "embeds": [
            {
                "title": "X最新検索ショートカット（スパム・RT除外済み）",
                "description": (
                    "自動取得が一時的に制限されたため、そのままXの最新一覧を開けるリンクを送ります。\n"
                    "上から1つ開いて2〜3件いいねするだけでOKです。\n\n"
                    + "\n".join(lines)
                ),
                "color": 0x8B5CF6,
                "footer": {"text": f"配信時刻: {now_jst} JST"},
            }
        ],
    }
    post_discord_payload(webhook_url, payload)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="いいねすべき事業者ポストURLを抽出してコンソール/Discordへ通知します。"
    )
    parser.add_argument("--count", type=int, default=0, help="抽出件数（未指定時は環境変数 LIKE_PICKER_COUNT または 3）")
    parser.add_argument(
        "--category",
        choices=["all", "startup", "grant", "pro"],
        default="all",
        help="対象カテゴリ（既定: all）",
    )
    parser.add_argument("--open", action="store_true", help="抽出したURLをブラウザで一気に開く")
    parser.add_argument("--check", action="store_true", help="各検索チャネルの疎通チェックを実行")
    parser.add_argument("--no-history", action="store_true", help="過去の通知履歴を無視して抽出")
    parser.add_argument("--discord", action="store_true", help="結果を DISCORD_WEBHOOK_URL へ送信")
    parser.add_argument(
        "--fallback-to-discord",
        action="store_true",
        help="自動取得0件のときもX最新検索リンク集をDiscordへ送信する",
    )
    parser.add_argument("--dry-run", action="store_true", help="Discordへ送信せず結果のみ表示")
    parser.add_argument("--verbose", action="store_true", help="検索チャネルごとの詳細ログを表示")
    args = parser.parse_args()

    load_dotenv_file(ROOT / ".env")

    if args.check:
        return check_channels()

    if args.count > 0:
        count = args.count
    else:
        try:
            count = int(os.getenv("LIKE_PICKER_COUNT", "3") or "3")
        except ValueError:
            count = 3
    count = max(1, min(count, 10))

    webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if args.discord and not args.dry_run and not webhook:
        print("[LikePicker] DISCORD_WEBHOOK_URL is not configured yet. Skipping notification.")
        return 0

    categories = ["startup", "grant", "pro"] if args.category == "all" else [args.category]
    history_path = resolve_history_path()

    print(f"[LikePicker] 事業者ポストを検索しています（目標: {count}件）...")
    picked = pick_daily_posts(
        categories=categories,
        count=count,
        use_history=(not args.no_history and not args.dry_run),
        history_path=history_path,
        verbose=args.verbose,
    )

    now_utc = datetime.now(timezone.utc)
    if not picked:
        print("[LikePicker] 公開チャネルから自動取得できませんでした。")
        manual_urls = build_manual_search_urls(categories)
        for idx, (lbl, murl) in enumerate(manual_urls, 1):
            print(f"{idx}. [{lbl}] {murl}")

        if args.discord and args.fallback_to_discord and not args.dry_run and webhook:
            try:
                send_fallback_links_to_discord(categories, webhook, now_utc)
                print("[LikePicker] Sent fallback X search shortcuts to Discord.")
            except Exception as e:
                print(f"[LikePicker] Discord fallback send error: {e}")
        elif args.open:
            for _, murl in manual_urls[:3]:
                webbrowser.open_new_tab(murl)
                time.sleep(0.3)
        return 0

    print(f"\n=== いいねすべき事業者ポスト候補（{len(picked)}件） ===\n")
    for idx, c in enumerate(picked, 1):
        age = format_age(c.created_at, now_utc)
        reason_str = " / ".join(c.reasons) if c.reasons else "通常一致"
        snippet = re.sub(r"\s+", " ", c.text)
        if len(snippet) > 95:
            snippet = snippet[:94] + "…"
        print(f"{idx}. [{c.query_label}] @{c.username} ({age} | ♥{c.likes} | {reason_str})")
        print(f"   {snippet}")
        print(f"   URL: {c.url}\n")

    if args.discord and not args.dry_run and webhook:
        try:
            send_candidates_to_discord(picked, webhook, now_utc)
            print(f"[LikePicker] Sent {len(picked)} like candidate(s) to Discord.")
        except Exception as e:
            print(f"[LikePicker] Discord send error: {e}")

    if args.open:
        for c in picked:
            webbrowser.open_new_tab(c.url)
            time.sleep(0.4)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
