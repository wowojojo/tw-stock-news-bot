from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import re
import time
from zoneinfo import ZoneInfo

import feedparser
import httpx
import trafilatura

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
NOW_UTC = datetime.now(timezone.utc)
CUTOFF_UTC = NOW_UTC - timedelta(hours=24)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

# (顯示名稱, RSS網址, 是否抽樣測 2 篇正文)
RSS_FEEDS = [
    ("MoneyDJ｜頭條 (必選)", "https://www.moneydj.com/KMDJ/RssCenter.aspx?svc=NR&fno=1&arg=MB010000", True),
    ("MoneyDJ｜產業 (必選)", "https://www.moneydj.com/KMDJ/RssCenter.aspx?svc=NR&fno=1&arg=MB07", True),
    ("MoneyDJ｜國際股市 (選配)", "https://www.moneydj.com/KMDJ/RssCenter.aspx?svc=NR&fno=1&arg=MB03", False),
    ("MoneyDJ｜商品原物料 (選配)", "https://www.moneydj.com/KMDJ/RssCenter.aspx?svc=NR&fno=1&arg=MB080000", False),
    ("TechNews｜主站精簡 (推薦)", "https://technews.tw/tn-rss/", True),
    ("TechNews｜全站 (選配)", "https://technews.tw/feed/", False),
    ("工商時報｜證券 stock (必選)", "https://www.ctee.com.tw/rss_web/livenews/stock", True),
    ("工商時報｜要聞 policy (選配)", "https://www.ctee.com.tw/rss_web/livenews/policy", False),
    ("工商時報｜國際 gj (待驗證)", "https://www.ctee.com.tw/rss_web/livenews/gj", False),
    ("經濟日報｜產業 5591 (必選)", "https://money.udn.com/rssfeed/news/1001/5591?ch=money", True),
    ("經濟日報｜產業子類 5591/5612", "https://money.udn.com/rssfeed/news/1001/5591/5612?ch=money", False),
    ("經濟日報｜待測 5590", "https://money.udn.com/rssfeed/news/1001/5590?ch=money", True),
    ("經濟日報｜獲利/上櫃 5590/11074", "https://money.udn.com/rssfeed/news/1001/5590/11074?ch=money", False),
    ("經濟日報｜待測 5595/5944", "https://money.udn.com/rssfeed/news/1001/5595/5944?ch=money", False),
    ("經濟日報｜待測 兩岸 5589", "https://money.udn.com/rssfeed/news/1001/5589?ch=money", False),
    ("經濟日報｜待測 5592", "https://money.udn.com/rssfeed/news/1001/5592?ch=money", False),
]

PAYWALL_HINTS = ("經濟VIP", "經濟彭博", "訂閱", "付費會員", "登入會員", "解鎖全文")
BLOCK_HINTS = ("just a moment", "attention required", "cloudflare", "access denied", "captcha")


def decode_bytes(raw: bytes, content_type: str = "") -> tuple[str, str]:
    m = re.search(r"charset=([^\s;\"']+)", content_type, re.I)
    if m:
        enc = m.group(1).strip().lower()
        enc = "cp950" if enc in ("big5", "big5-hkscs") else enc
        try:
            return raw.decode(enc), enc
        except (LookupError, UnicodeDecodeError):
            pass

    head = raw[:4096].decode("ascii", errors="ignore")
    m = re.search(r"<meta[^>]+charset=[\"']?([^\s\"'/>]+)", head, re.I)
    if m:
        enc = m.group(1).strip().lower()
        enc = "cp950" if enc in ("big5", "big5-hkscs") else enc
        try:
            return raw.decode(enc), enc
        except (LookupError, UnicodeDecodeError):
            pass

    for enc in ("utf-8", "cp950"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8(replace)"


def strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def parse_entry_time(entry) -> tuple[datetime | None, str]:
    raw_str = (entry.get("published") or entry.get("updated") or "").strip()
    if raw_str:
        try:
            dt = parsedate_to_datetime(raw_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc), raw_str
        except (TypeError, ValueError):
            pass
        try:
            dt = datetime.fromisoformat(raw_str.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc), raw_str
        except ValueError:
            pass

    st = entry.get("published_parsed") or entry.get("updated_parsed")
    if st:
        return datetime(*st[:6], tzinfo=timezone.utc), raw_str or "(struct_time)"
    return None, raw_str or "(無時間欄位)"


def main() -> None:
    print(f"探針執行時間 (台北)：{NOW_UTC.astimezone(TAIPEI_TZ).strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"24 小時起算點 (台北)：{CUTOFF_UTC.astimezone(TAIPEI_TZ).strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 72)

    rss_summary = []
    article_targets = []

    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
        print("\n【第一部分：RSS 狀態與內容測試】\n")
        for name, url, sample_body in RSS_FEEDS:
            print(f"▶ {name}")
            print(f"  URL: {url}")
            try:
                resp = client.get(url)
                ctype = resp.headers.get("content-type", "")
                feed = feedparser.parse(resp.content)
                entries = feed.entries or []
                feed_title = (feed.feed.get("title") or "").strip()
                print(
                    f"  HTTP={resp.status_code} | bytes={len(resp.content)} | "
                    f"bozo={int(bool(feed.bozo))} | 條目數={len(entries)} | "
                    f"RSS標題={feed_title or '(無)'}"
                )
                print(f"  Content-Type={ctype}")

                if not entries:
                    snippet, enc = decode_bytes(resp.content, ctype)
                    preview = re.sub(r"\s+", " ", snippet)[:220]
                    print(f"  [空內容預覽 ({enc})]: {preview}")
                    rss_summary.append((name, resp.status_code, 0, 0, "FAIL/空內容", feed_title))
                else:
                    recent_24h = 0
                    latest_dt_str = "(無法解析)"
                    first_sum_len = len(strip_html(entries[0].get("summary", "")))
                    for idx, e in enumerate(entries):
                        dt_utc, raw_dt = parse_entry_time(e)
                        if idx == 0:
                            if dt_utc:
                                latest_dt_str = (
                                    f"{dt_utc.astimezone(TAIPEI_TZ).strftime('%Y-%m-%d %H:%M')} "
                                    f"(原始: {raw_dt})"
                                )
                            else:
                                latest_dt_str = f"解析失敗 (原始: {raw_dt})"
                        if dt_utc and dt_utc >= CUTOFF_UTC:
                            recent_24h += 1

                    print(f"  最新時間={latest_dt_str}")
                    print(f"  24h內篇數={recent_24h} | 首篇RSS摘要長度={first_sum_len} 字")
                    print("  最新 3 則標題：")
                    for e in entries[:3]:
                        print(f"    - {(e.get('title') or '').strip()}")

                    status_label = "OK" if resp.status_code == 200 else f"HTTP {resp.status_code}"
                    rss_summary.append((name, resp.status_code, len(entries), recent_24h, status_label, feed_title))

                    if sample_body:
                        for e in entries[:2]:
                            link = (e.get("link") or "").strip()
                            title = (e.get("title") or "").strip()
                            if link.startswith(("http://", "https://")):
                                article_targets.append((name, title, link))

            except Exception as exc:
                print(f"  [錯誤] {type(exc).__name__}: {exc}")
                rss_summary.append((name, "ERR", 0, 0, type(exc).__name__, ""))

            print("-" * 72)
            time.sleep(1.0)

        print("\n【第二部分：正文抓取與編碼測試（trafilatura）】\n")
        article_summary = []
        for source_name, title, link in article_targets:
            print(f"▶ [{source_name}] {title}")
            print(f"  URL: {link}")
            try:
                resp = client.get(link)
                ctype = resp.headers.get("content-type", "")
                html, enc = decode_bytes(resp.content, ctype)
                html_title_m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
                html_title = re.sub(r"\s+", " ", html_title_m.group(1)).strip()[:80] if html_title_m else "(無)"

                extracted = (trafilatura.extract(html, include_comments=False, include_tables=True) or "").strip()
                clean_preview = re.sub(r"\s+", " ", extracted)[:120]
                char_len = len(extracted)

                low_html = (html[:5000] + " " + extracted).lower()
                if resp.status_code in (403, 429):
                    verdict = f"被擋 (HTTP {resp.status_code})"
                elif any(h in html_title.lower() for h in BLOCK_HINTS) or (
                    char_len < 150 and any(h in low_html for h in BLOCK_HINTS)
                ):
                    verdict = "疑似 Cloudflare/風控攔截"
                elif char_len >= 150:
                    verdict = "OK"
                elif any(h in (extracted + " " + html[:8000]) for h in PAYWALL_HINTS):
                    verdict = "短文/疑似付費牆"
                else:
                    verdict = "短文/抓取不完整"

                print(
                    f"  HTTP={resp.status_code} | 編碼={enc} | bytes={len(resp.content)} | "
                    f"正文字數={char_len} | 判定={verdict}"
                )
                print(f"  最終網址={resp.url}")
                print(f"  HTML標題={html_title}")
                print(f"  正文預覽={clean_preview or '(空)'}")
                article_summary.append((source_name, resp.status_code, enc, char_len, verdict))
            except Exception as exc:
                print(f"  [錯誤] {type(exc).__name__}: {exc}")
                article_summary.append((source_name, "ERR", "-", 0, type(exc).__name__))

            print("-" * 72)
            time.sleep(1.2)

    print("\n【第三部分：總覽摘要】\n")
    print("RSS 結果：")
    for name, code, total, recent, label, ftitle in rss_summary:
        print(f"  - {name} | HTTP={code} | 總數={total} | 24h={recent} | {label} | {ftitle}")

    print("\n正文抽樣結果：")
    for sname, code, enc, clen, verdict in article_summary:
        print(f"  - {sname} | HTTP={code} | {enc} | {clen}字 | {verdict}")


if __name__ == "__main__":
    main()
