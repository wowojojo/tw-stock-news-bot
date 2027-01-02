import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
import html as html_lib
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import httpx
import trafilatura

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
NOW_UTC = datetime.now(timezone.utc)

DATA_DIR = Path("data")
INBOX_PATH = DATA_DIR / "inbox.json"
SENT_PATH = DATA_DIR / "sent_urls.json"
REPORTS_DIR = Path("reports")

INBOX_RETENTION_HOURS = 48
DIGEST_WINDOW_HOURS = 26
SENT_RETENTION_DAYS = 14
MAX_STAGE1_INPUT = 280
MAX_STAGE1_PICK = 18
MAX_FINAL_ITEMS = 10
MAX_ARTICLE_CHARS = 2500

SOURCE_ORDER = ("MoneyDJ", "TechNews", "工商時報", "經濟日報")
CANONICAL_CATEGORIES = ("總經與政策", "供應鏈基本面", "重大公司事件", "法人資金流向")

CATEGORY_STYLES = {
    "總經與政策": {"border": "#b91c1c", "bg": "#fef2f2", "text": "#b91c1c"},
    "供應鏈基本面": {"border": "#1d4ed8", "bg": "#eff6ff", "text": "#1d4ed8"},
    "重大公司事件": {"border": "#b45309", "bg": "#fffbeb", "text": "#b45309"},
    "法人資金流向": {"border": "#047857", "bg": "#ecfdf5", "text": "#047857"},
}
DEFAULT_CATEGORY_STYLE = {"border": "#475569", "bg": "#f1f5f9", "text": "#475569"}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

RSS_FEEDS = [
    {
        "name": "MoneyDJ｜頭條",
        "source": "MoneyDJ",
        "url": "https://www.moneydj.com/KMDJ/RssCenter.aspx?svc=NR&fno=1&arg=MB010000",
        "naive_tz": "Asia/Taipei",
    },
    {
        "name": "MoneyDJ｜產業",
        "source": "MoneyDJ",
        "url": "https://www.moneydj.com/KMDJ/RssCenter.aspx?svc=NR&fno=1&arg=MB07",
        "naive_tz": "Asia/Taipei",
    },
    {
        "name": "TechNews｜全站",
        "source": "TechNews",
        "url": "https://technews.tw/feed/",
        "naive_tz": "UTC",
    },
    {
        "name": "工商時報｜證券",
        "source": "工商時報",
        "url": "https://www.ctee.com.tw/rss_web/livenews/stock",
        "naive_tz": "Asia/Taipei",
    },
    {
        "name": "經濟日報｜產業",
        "source": "經濟日報",
        "url": "https://money.udn.com/rssfeed/news/1001/5591?ch=money",
        "naive_tz": "Asia/Taipei",
    },
    {
        "name": "經濟日報｜證券",
        "source": "經濟日報",
        "url": "https://money.udn.com/rssfeed/news/1001/5590?ch=money",
        "naive_tz": "Asia/Taipei",
    },
    {
        "name": "經濟日報｜個股",
        "source": "經濟日報",
        "url": "https://money.udn.com/rssfeed/news/1001/5590/11074?ch=money",
        "naive_tz": "Asia/Taipei",
    },
]

# 明確屬於例行洗版或非投資雜訊的標題關鍵字（寧可保守，邊界案例交給 Gemini 判斷）
HARD_EXCLUDE_KEYWORDS = (
    "美股指數期貨最新報價",
    "證交所標借證券彙總表",
    "標借證券彙總表",
    "跌勢美股特報",
    "強勢美股特報",
    "美股特報",
    "大樂透",
    "威力彩",
    "今彩539",
    "雙贏彩",
    "三星彩",
    "四星彩",
    "開獎號碼",
    "獎號",
    "統一發票",
    "星座",
    "運勢",
    "元旦寶寶",
    "買一送一",
    "咖啡優惠",
    "美食優惠",
    "抽免費",
)

PAYWALL_HINTS = (
    "經濟VIP",
    "經濟彭博",
    "付費會員",
    "訂閱經濟日報",
    "解鎖全文",
    "成為訂閱會員",
    "登入會員",
)

BLOCK_HINTS = (
    "just a moment",
    "attention required",
    "cloudflare",
    "access denied",
    "captcha",
)

_OPEN_JSON_RE = re.compile(r"[\{\[]")


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[警告] 讀取 {path} 失敗，改用預設值：{exc}")
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def decode_bytes(raw: bytes, content_type: str = "") -> str:
    m = re.search(r"charset=([^\s;\"']+)", content_type, re.I)
    if m:
        enc = m.group(1).strip().lower()
        enc = "cp950" if enc in ("big5", "big5-hkscs") else enc
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass

    head = raw[:4096].decode("ascii", errors="ignore")
    m = re.search(r"<meta[^>]+charset=[\"']?([^\s\"'/>]+)", head, re.I)
    if m:
        enc = m.group(1).strip().lower()
        enc = "cp950" if enc in ("big5", "big5-hkscs") else enc
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass

    for enc in ("utf-8", "cp950"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def strip_html(text: str) -> str:
    unescaped = html_lib.unescape(text or "")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", unescaped)).strip()


def clean_article_text(text: str, source: str) -> str:
    cleaned = (text or "").strip()
    if source == "經濟日報":
        cleaned = re.sub(r"^本文共\s*\d+\s*字\s*", "", cleaned)
        cleaned = re.sub(
            r"※\s*歡迎用「轉貼」或「分享」的方式轉傳文章連結.*$",
            "",
            cleaned,
            flags=re.S,
        )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def normalize_url_and_key(url: str) -> tuple[str, str]:
    raw_url = (url or "").strip()
    parts = urlsplit(raw_url)
    scheme = (parts.scheme or "https").lower()
    host = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"

    qs = parse_qs(parts.query, keep_blank_values=False)
    filtered_qs = {
        k: v
        for k, v in qs.items()
        if not k.lower().startswith("utm_")
        and k.lower() not in ("fbclid", "gclid", "mc_cid", "mc_eid")
    }
    clean_query = urlencode(sorted(filtered_qs.items()), doseq=True)
    clean_url = urlunsplit((scheme, host, path, clean_query, ""))

    if "moneydj.com" in host and "a" in filtered_qs:
        return clean_url, f"mdj:{filtered_qs['a'][0].lower()}"
    if "money.udn.com" in host:
        m = re.search(r"/story/\d+/(\d+)", path)
        if m:
            return clean_url, f"udn:{m.group(1)}"
    if "ctee.com.tw" in host:
        m = re.search(r"/news/([0-9-]+)", path)
        if m:
            return clean_url, f"ctee:{m.group(1)}"
    return clean_url, clean_url


def parse_entry_time(entry, naive_tz_name: str) -> datetime | None:
    raw_str = (entry.get("published") or entry.get("updated") or "").strip()
    naive_tz = ZoneInfo(naive_tz_name)
    if raw_str:
        try:
            dt = parsedate_to_datetime(raw_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=naive_tz)
            return dt.astimezone(timezone.utc)
        except (TypeError, ValueError):
            pass
        try:
            dt = datetime.fromisoformat(raw_str.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=naive_tz)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass

    st = entry.get("published_parsed") or entry.get("updated_parsed")
    if st:
        return datetime(*st[:6], tzinfo=timezone.utc)
    return None


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def is_hard_excluded(title: str) -> bool:
    return any(kw in (title or "") for kw in HARD_EXCLUDE_KEYWORDS)


def format_taipei_time(iso_utc: str | None) -> str:
    dt = parse_iso_utc(iso_utc)
    if not dt:
        return "時間未知"
    return dt.astimezone(TAIPEI_TZ).strftime("%m/%d %H:%M")


def resolve_stage_thinking_level(stage_env_name: str, default_level: str) -> str:
    stage_val = os.getenv(stage_env_name, "").strip()
    if stage_val:
        return stage_val.upper()
    legacy_val = os.getenv("GEMINI_THINKING_LEVEL", "").strip()
    if legacy_val:
        return legacy_val.upper()
    return default_level.upper()


def normalize_category(raw: str) -> str:
    text = (raw or "").strip()
    if text in CANONICAL_CATEGORIES:
        return text
    if "總經" in text or "政策" in text or "央行" in text or "關稅" in text:
        return "總經與政策"
    if "供應鏈" in text or "基本面" in text or "產業" in text:
        return "供應鏈基本面"
    if "公司" in text or "事件" in text or "併購" in text:
        return "重大公司事件"
    if "法人" in text or "資金" in text or "籌碼" in text or "外資" in text:
        return "法人資金流向"
    return text or "重點新聞"


def normalize_basis(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if "延伸" in text and "原文" in text:
        return "原文提及＋合理延伸"
    if "延伸" in text or "推論" in text:
        return "產業鏈延伸"
    if "原文" in text:
        return "原文提及"
    return text


def parse_tickers(raw) -> list[str]:
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw]
    elif isinstance(raw, str):
        items = [x.strip() for x in re.split(r"[、,，;；/]+", raw)]
    else:
        return []
    result = []
    for item in items:
        if item and item not in result:
            result.append(item)
        if len(result) >= 12:
            break
    return result


def parse_relevance(raw) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(1, min(5, val))


def get_edition_label(taipei_hour: int) -> str:
    if 5 <= taipei_hour <= 10:
        return "晨報"
    if 11 <= taipei_hour <= 16:
        return "午報"
    return "快報"


def format_source_counts(items: list[dict]) -> str:
    cnt = Counter(x.get("source", "其他") for x in items)
    keys = list(SOURCE_ORDER) + [k for k in sorted(cnt) if k not in SOURCE_ORDER]
    return "｜".join(f"{k} {cnt.get(k, 0)}" for k in keys if k in SOURCE_ORDER or cnt.get(k, 0) > 0)


def format_source_funnel(
    cand_items: list[dict],
    stage1_items: list[dict],
    final_items: list[dict],
) -> str:
    c_cnt = Counter(x.get("source", "其他") for x in cand_items)
    s_cnt = Counter(x.get("source", "其他") for x in stage1_items)
    f_cnt = Counter(x.get("source", "其他") for x in final_items)
    keys = list(SOURCE_ORDER) + [
        k for k in sorted(set(c_cnt) | set(s_cnt) | set(f_cnt)) if k not in SOURCE_ORDER
    ]
    return "｜".join(f"{k} {c_cnt.get(k, 0)}→{s_cnt.get(k, 0)}→{f_cnt.get(k, 0)}" for k in keys)


def cmd_collect() -> None:
    print(f"=== 收割 RSS（台北時間 {NOW_UTC.astimezone(TAIPEI_TZ).strftime('%Y-%m-%d %H:%M:%S')}）===")
    inbox_data = load_json(INBOX_PATH, {"updated_at": "", "items": []})
    existing_items = inbox_data.get("items", [])

    by_key: dict[str, dict] = {}
    retention_cutoff = NOW_UTC - timedelta(hours=INBOX_RETENTION_HOURS)

    for item in existing_items:
        dt = parse_iso_utc(item.get("pub_utc")) or parse_iso_utc(item.get("first_seen_utc"))
        if dt and dt >= retention_cutoff and item.get("key"):
            by_key[item["key"]] = item

    kept_old = len(by_key)
    new_count = 0

    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
        for feed_cfg in RSS_FEEDS:
            name = feed_cfg["name"]
            url = feed_cfg["url"]
            try:
                resp = client.get(url)
                if resp.status_code != 200:
                    print(f"[警告] {name} HTTP={resp.status_code}，略過")
                    time.sleep(1.0)
                    continue

                parsed = feedparser.parse(resp.content)
                entries = parsed.entries or []
                added_here = 0

                for e in entries:
                    raw_link = (e.get("link") or "").strip()
                    title = strip_html(e.get("title") or "")
                    if not raw_link.startswith(("http://", "https://")) or not title:
                        continue

                    clean_url, key = normalize_url_and_key(raw_link)
                    summary = strip_html(e.get("summary") or e.get("description") or "")
                    if summary == "內文連結":
                        summary = ""
    
                    pub_dt = parse_entry_time(e, feed_cfg["naive_tz"])
                    effective_dt = pub_dt or NOW_UTC
                    if effective_dt < retention_cutoff:
                        continue

                    if key in by_key:
                        if len(summary) > len(by_key[key].get("summary", "")):
                            by_key[key]["summary"] = summary[:600]
                        if pub_dt and not by_key[key].get("pub_utc"):
                            by_key[key]["pub_utc"] = pub_dt.isoformat()
                        continue

                    by_key[key] = {
                        "key": key,
                        "source": feed_cfg["source"],
                        "feed_name": name,
                        "title": title,
                        "url": clean_url,
                        "summary": summary[:600],
                        "pub_utc": pub_dt.isoformat() if pub_dt else "",
                        "first_seen_utc": NOW_UTC.isoformat(),
                    }
                    added_here += 1
                    new_count += 1

                print(f"  - {name}: 讀取 {len(entries)} 則，新增 {added_here} 則")
            except Exception as exc:
                print(f"[警告] {name} 抓取失敗：{type(exc).__name__}: {exc}")

            time.sleep(1.0)

    all_items = sorted(
        by_key.values(),
        key=lambda x: x.get("pub_utc") or x.get("first_seen_utc") or "",
        reverse=True,
    )
    save_json(
        INBOX_PATH,
        {
            "updated_at": NOW_UTC.isoformat(),
            "items": all_items,
        },
    )
    print(f"暫存更新完成：原有保留 {kept_old} 則，本次新增 {new_count} 則，總計 {len(all_items)} 則。")


def discover_flash_models(client: httpx.Client, api_key: str) -> list[str]:
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    resp = client.get(url, headers={"x-goog-api-key": api_key}, timeout=20.0)
    resp.raise_for_status()
    models = resp.json().get("models", [])

    # 排除無免費層、影音／生圖／專用模型，避免打到 HTTP 429
    banned = (
        "omni",
        "carbon",
        "neon",
        "argon",
        "titanium",
        "nano-banana",
        "image",
        "tts",
        "audio",
        "live",
        "transcribe",
        "embedding",
        "robotics",
        "computer-use",
        "veo",
        "imagen",
        "genie",
        "lyria",
        "deep-research",
        "customtools",
        "decision",
        "pro",
    )

    preferred_rank = {
        "gemini-helium": 100,
        "gemini-4-hydrogen": 95,
        "gemini-3.6-flash": 90,
        "gemini-3.5-flash-lite": 85,
        "gemini-3.1-flash-lite": 80,
        "gemini-3.5-flash": 70,
        "gemini-3.7-flash": 60,
        "gemini-3.8-flash": 55,
        "gemini-flash-latest": 40,
    }

    candidates = []
    for m in models:
        full_name = m.get("name", "")
        if not full_name.startswith("models/gemini-"):
            continue
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue

        short_name = full_name.removeprefix("models/")
        low = short_name.lower()
        if any(b in low for b in banned):
            continue
        if not ("helium" in low or "hydrogen" in low or "flash" in low):
            continue
        if "preview" in low or "exp" in low:
            continue

        rank = preferred_rank.get(low, 20)
        candidates.append((rank, -len(short_name), short_name))

    if not candidates:
        available = [m.get("name", "") for m in models[:15]]
        raise RuntimeError(f"找不到可用的免費層文字模型。回傳範例：{available}")

    candidates.sort(reverse=True)
    ordered = []
    for item in candidates:
        name = item[-1]
        if name not in ordered:
            ordered.append(name)

    print(f"[提示] 偵測到 {len(ordered)} 個候選文字模型（依序）：{', '.join(ordered[:10])}")
    return ordered


def _build_response_schema(prompt: str) -> dict | None:
    if "### 編號 [1]" in prompt and '"source_id"' in prompt:
        return {
            "type": "OBJECT",
            "properties": {
                "items": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "source_id": {"type": "INTEGER"},
                            "merged_ids": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                            "category": {"type": "STRING"},
                            "title": {"type": "STRING"},
                            "tw_relevance": {"type": "INTEGER"},
                            "tickers": {"type": "ARRAY", "items": {"type": "STRING"}},
                            "facts": {"type": "STRING"},
                            "implication": {"type": "STRING"},
                            "implication_basis": {"type": "STRING"},
                        },
                        "required": [
                            "source_id",
                            "merged_ids",
                            "category",
                            "title",
                            "tw_relevance",
                            "tickers",
                            "facts",
                            "implication",
                            "implication_basis",
                        ],
                    },
                }
            },
            "required": ["items"],
        }
    if "【候選新聞清單】" in prompt and '"selected"' in prompt:
        return {
            "type": "OBJECT",
            "properties": {
                "selected": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "id": {"type": "INTEGER"},
                            "event": {"type": "STRING"},
                        },
                        "required": ["id", "event"],
                    },
                }
            },
            "required": ["selected"],
        }
    return None


def _collect_stage_entries(
    obj,
    parsed_items: list[dict],
    parsed_selected: list[dict],
    seen_source_ids: set,
    seen_selected_ids: set,
    flags: dict,
) -> None:
    if isinstance(obj, dict):
        if isinstance(obj.get("items"), list):
            flags["saw_items"] = True
            for x in obj["items"]:
                if isinstance(x, dict):
                    sid = x.get("source_id")
                    if isinstance(sid, (int, str)) and not isinstance(sid, bool):
                        if sid not in seen_source_ids:
                            seen_source_ids.add(sid)
                            parsed_items.append(x)
                    else:
                        parsed_items.append(x)
        elif "source_id" in obj:
            flags["saw_items"] = True
            sid = obj.get("source_id")
            if isinstance(sid, (int, str)) and not isinstance(sid, bool):
                if sid not in seen_source_ids:
                    seen_source_ids.add(sid)
                    parsed_items.append(obj)
            else:
                parsed_items.append(obj)

        if isinstance(obj.get("selected"), list):
            flags["saw_selected"] = True
            for x in obj["selected"]:
                if isinstance(x, dict):
                    eid = x.get("id")
                    if isinstance(eid, (int, str)) and not isinstance(eid, bool):
                        if eid not in seen_selected_ids:
                            seen_selected_ids.add(eid)
                            parsed_selected.append(x)
                    else:
                        parsed_selected.append(x)
        elif "id" in obj and "event" in obj:
            flags["saw_selected"] = True
            eid = obj.get("id")
            if isinstance(eid, (int, str)) and not isinstance(eid, bool):
                if eid not in seen_selected_ids:
                    seen_selected_ids.add(eid)
                    parsed_selected.append(obj)
            else:
                parsed_selected.append(obj)
    elif isinstance(obj, list):
        for x in obj:
            if isinstance(x, dict) and ("source_id" in x or ("id" in x and "event" in x)):
                _collect_stage_entries(
                    x, parsed_items, parsed_selected, seen_source_ids, seen_selected_ids, flags
                )


def extract_json_object(raw_text: str) -> dict:
    txt = (raw_text or "").strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.I)
    txt = re.sub(r"\s*```$", "", txt).strip()
    if not txt:
        raise ValueError("Gemini 回傳空白內容")

    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
        if isinstance(obj, list):
            if any(isinstance(x, dict) and "source_id" in x for x in obj):
                return {"items": [x for x in obj if isinstance(x, dict)]}
            if any(isinstance(x, dict) and "id" in x for x in obj):
                return {"selected": [x for x in obj if isinstance(x, dict)]}
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    pos = 0
    length = len(txt)
    parsed_items: list[dict] = []
    parsed_selected: list[dict] = []
    seen_source_ids: set = set()
    seen_selected_ids: set = set()
    flags = {"saw_items": False, "saw_selected": False}
    fallback_dict: dict | None = None

    while pos < length:
        m = _OPEN_JSON_RE.search(txt, pos)
        if not m:
            break
        start = m.start()
        try:
            obj, end = decoder.raw_decode(txt, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue

        _collect_stage_entries(
            obj, parsed_items, parsed_selected, seen_source_ids, seen_selected_ids, flags
        )
        if isinstance(obj, dict) and fallback_dict is None:
            fallback_dict = obj
        pos = max(end, start + 1)

    if parsed_items or flags["saw_items"]:
        return {"items": parsed_items}
    if parsed_selected or flags["saw_selected"]:
        return {"selected": parsed_selected}
    if fallback_dict is not None:
        return fallback_dict
    raise ValueError(f"Gemini 回傳內容無法解析為 JSON：{txt[:300]}")


def call_gemini_json(
    client: httpx.Client,
    api_key: str,
    prompt: str,
    model_state: dict,
    thinking_level: str = "LOW",
    timeout_sec: float = 55.0,
    stage_budget_sec: float = 210.0,
    max_real_attempts: int = 6,
) -> tuple[dict, dict]:
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }

    manual_model = os.getenv("GEMINI_MODEL", "").strip()
    if "dead_models" not in model_state:
        model_state["dead_models"] = set()
    if "no_thinking_models" not in model_state:
        model_state["no_thinking_models"] = set()
    if "no_schema_models" not in model_state:
        model_state["no_schema_models"] = set()

    if "candidates" not in model_state:
        if manual_model:
            model_state["candidates"] = [manual_model]
            model_state["auto_discovered"] = True
        else:
            discovered = discover_flash_models(client, api_key)
            model_state["candidates"] = discovered
            model_state["auto_discovered"] = True

    schema = _build_response_schema(prompt)
    level = thinking_level.strip().upper()
    real_attempts = 0
    last_err = None
    stage_start = time.monotonic()

    while real_attempts < max_real_attempts:
        if real_attempts > 0 and (time.monotonic() - stage_start) >= stage_budget_sec:
            print(f"[警告] 本階段已達時間預算上限（{stage_budget_sec:.0f}s），停止重試。")
            break

        queue = [m for m in model_state["candidates"] if m not in model_state["dead_models"]]
        if not queue:
            break

        model = queue[0]
        model_state["model"] = model
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

        gen_config: dict = {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        }
        use_schema = schema is not None and model not in model_state["no_schema_models"]
        if use_schema:
            gen_config["responseSchema"] = schema
        if level and model not in model_state["no_thinking_models"]:
            gen_config["thinkingConfig"] = {"thinkingLevel": level}

        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": gen_config,
        }
        read_timeout = timeout_sec if len(queue) > 1 else max(timeout_sec, 120.0)
        req_timeout = httpx.Timeout(read_timeout, connect=15.0)
        t0 = time.monotonic()
        raw_preview = ""
        finish_reason = ""

        try:
            resp = client.post(endpoint, headers=headers, json=payload, timeout=req_timeout)
            elapsed = time.monotonic() - t0

            if resp.status_code == 400:
                low_err = resp.text.lower()
                if "thinking" in low_err and model not in model_state["no_thinking_models"]:
                    print(f"[提示] {model} 不支援 thinkingLevel={level}，改用預設思考重試...")
                    model_state["no_thinking_models"].add(model)
                    continue
                if use_schema and ("schema" in low_err or "responseschema" in low_err):
                    print(f"[提示] {model} 不支援 responseSchema，改用純 JSON 模式重試...")
                    model_state["no_schema_models"].add(model)
                    continue

            if resp.status_code == 404:
                print(f"[提示] {model} 回傳 404（耗時 {elapsed:.1f}s），改換下一個模型...")
                model_state["dead_models"].add(model)
                last_err = f"{model} HTTP 404"
                continue

            if resp.status_code == 429:
                real_attempts += 1
                print(
                    f"[警告] {model} 回傳 HTTP=429（配額不足或無免費層，耗時 {elapsed:.1f}s），"
                    f"本次略過並切換（{real_attempts}/{max_real_attempts}）..."
                )
                model_state["dead_models"].add(model)
                last_err = f"{model} HTTP 429: {resp.text[:250]}"
                if real_attempts < max_real_attempts:
                    time.sleep(2)
                continue

            if resp.status_code in (500, 502, 503, 504):
                real_attempts += 1
                last_err = f"{model} HTTP {resp.status_code}: {resp.text[:250]}"
                if len(queue) > 1:
                    model_state["candidates"] = queue[1:] + [queue[0]]
                    wait_sec = 2
                else:
                    wait_sec = 10
                print(
                    f"[警告] {model} 回傳 HTTP={resp.status_code}（耗時 {elapsed:.1f}s），"
                    f"{wait_sec} 秒後切換／重試（{real_attempts}/{max_real_attempts}）..."
                )
                if real_attempts < max_real_attempts:
                    time.sleep(wait_sec)
                continue

            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Gemini API 錯誤（{model}）HTTP={resp.status_code}: {resp.text[:500]}"
                )

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError(
                    f"Gemini 未回傳候選答案：{json.dumps(data, ensure_ascii=False)[:400]}"
                )

            cand = candidates[0]
            finish_reason = str(cand.get("finishReason") or "")
            parts = cand.get("content", {}).get("parts", [])
            texts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
            combined_text = "\n".join(texts)
            raw_preview = combined_text

            parsed = None
            if len(texts) > 1:
                for part_txt in texts:
                    try:
                        parsed = extract_json_object(part_txt)
                        break
                    except ValueError:
                        continue
            if parsed is None:
                parsed = extract_json_object(combined_text)

            think_tag = level if (level and model not in model_state["no_thinking_models"]) else "default"
            schema_tag = "on" if use_schema else "off"
            print(
                f"  [完成] 模型 {model}（thinking={think_tag}, schema={schema_tag}, "
                f"finish={finish_reason or 'n/a'}）回應並解析成功（耗時 {elapsed:.1f}s）"
            )
            meta = {
                "model": model,
                "thinking": think_tag,
                "schema": schema_tag,
                "finish": finish_reason or "n/a",
                "elapsed": round(elapsed, 1),
            }
            return parsed, meta

        except (httpx.RequestError, ValueError, json.JSONDecodeError) as exc:
            elapsed = time.monotonic() - t0
            real_attempts += 1
            last_err = f"{model} {type(exc).__name__}: {exc}"
            if len(queue) > 1:
                model_state["candidates"] = queue[1:] + [queue[0]]
                wait_sec = 2
            else:
                wait_sec = 8
            print(
                f"[警告] {model} 呼叫或解析失敗（{type(exc).__name__}: {exc}，耗時 {elapsed:.1f}s），"
                f"{wait_sec} 秒後切換／重試（{real_attempts}/{max_real_attempts}）..."
            )
            if raw_preview:
                head = raw_preview[:500].replace("\n", "\\n")
                tail = raw_preview[-200:].replace("\n", "\\n") if len(raw_preview) > 500 else ""
                print(
                    f"  [診斷] finish={finish_reason or 'n/a'} | len={len(raw_preview)} | "
                    f"開頭：{head}"
                )
                if tail:
                    print(f"  [診斷] 結尾：{tail}")
            if real_attempts < max_real_attempts:
                time.sleep(wait_sec)

    raise RuntimeError(f"Gemini 多次重試與切換模型後仍失敗：{last_err}")


def fetch_article_content(client: httpx.Client, item: dict) -> dict:
    url = item["url"]
    source = item["source"]
    rss_summary = (item.get("summary") or "").strip()
    if rss_summary == "內文連結":
        rss_summary = ""    
    result = dict(item)
    result["summary"] = rss_summary
    result["content"] = rss_summary
    result["content_status"] = "rss_only"

    for attempt in range(2):
        try:
            resp = client.get(url)
            ctype = resp.headers.get("content-type", "")
            raw_html = decode_bytes(resp.content, ctype)
            title_m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.I | re.S)
            html_title = (title_m.group(1) if title_m else "").lower()

            extracted = trafilatura.extract(
                raw_html,
                include_comments=False,
                include_tables=True,
            ) or ""
            extracted = clean_article_text(extracted, source)

            low_head = (html_title + " " + raw_html[:5000].lower())
            is_blocked = resp.status_code in (403, 429) or (
                len(extracted) < 150 and any(h in low_head for h in BLOCK_HINTS)
            )
            is_paywall = len(extracted) < 400 and any(
                h in (extracted + " " + raw_html[:10000]) for h in PAYWALL_HINTS
            )

            if resp.status_code == 200 and not is_blocked and not is_paywall:
                if len(extracted) >= 150:
                    result["content"] = extracted[:MAX_ARTICLE_CHARS]
                    result["content_status"] = "full_text"
                    return result
                if len(extracted) >= len(rss_summary) and len(extracted) >= 40:
                    result["content"] = extracted[:MAX_ARTICLE_CHARS]
                    result["content_status"] = "short_text"
                    return result

            if rss_summary:
                result["content"] = rss_summary
                result["content_status"] = (
                    "paywall_fallback" if is_paywall else "rss_fallback"
                )
            elif extracted:
                result["content"] = extracted[:MAX_ARTICLE_CHARS]
                result["content_status"] = "partial_fallback"
            return result

        except Exception as exc:
            if attempt == 0:
                time.sleep(1.5)
            else:
                print(f"  [警告] 內文抓取失敗，改用摘要：{url} ({type(exc).__name__})")
                result["content_status"] = "rss_fallback"
    return result


def build_stage1_prompt(candidates: list[dict], taipei_now_str: str) -> str:
    lines = []
    for idx, item in enumerate(candidates, start=1):
        t_str = format_taipei_time(item.get("pub_utc") or item.get("first_seen_utc"))
        summ = item.get("summary", "").strip()
        if summ == "內文連結":
            summ = ""        
        if len(summ) > 140:
            summ = summ[:140] + "…"
        summ_part = f"｜摘要：{summ}" if summ else "｜摘要：(無，請依標題公平判斷)"
        lines.append(f"[{idx}] ({item['source']}｜{t_str}) {item['title']}{summ_part}")

    news_block = "\n".join(lines)
    return f"""你是一位專注於台股個股與產業基本面的全職投資者。
現在時間是台北時間 {taipei_now_str}。以下是過去 24～26 小時蒐集到的候選新聞。
提醒：MoneyDJ 等部分來源原本就無 RSS 摘要，請僅依標題投資含金量公平評估，不要只因缺少摘要就刷掉。

請執行「第一段初篩」：
從中挑出最多 {MAX_STAGE1_PICK} 則最可能影響台股大盤、產業或個股定價的候選新聞編號，以利下一步抓取全文精讀。

【優先入選】
1. 總經與政策（央行匯率／利率、國際關稅與半導體管制政策）
2. 供應鏈基本面拐點（關鍵零組件報價漲跌、大廠資本支出調整、法說會展望轉折）
3. 重大公司事件（併購、可轉債／現增、庫藏股、大股東申讓、產線突發事故）
4. 實質法人資金流向（ETF 換股、外資／投信大額買賣超的背後產業原因）

【強制排除】
- 非台股／非科技產業的社會、政治口水、娛樂、消費生活或體育新聞
- 單純商品原物料行情（黃金、原油、農產品）或純基金／ETF 受益人數與績效排行
- 例行盤後自動報價、漲停創高但明顯無實質基本面原因的盤後複盤
- 僅引述單一券商喊目標價、缺乏新數據的報告摘要
- 明顯的「有望受惠、搶攻商機」公關稿
- 同一事件若有多家媒體報導，請在初篩先合併，每個事件只保留資訊最完整（且優先考慮有明確台股連結或財經數據）的 1～2 個編號，避免重複占用名額。

若合格候選不足 {MAX_STAGE1_PICK} 則，如實挑選即可，嚴禁湊數。

請只回傳合法 JSON，格式如下：
{{
  "selected": [
    {{"id": 1, "event": "事件簡稱"}}
  ]
}}

【候選新聞清單】
{news_block}
"""


def build_stage2_prompt(articles: list[dict], taipei_now_str: str) -> str:
    blocks = []
    for idx, art in enumerate(articles, start=1):
        t_str = format_taipei_time(art.get("pub_utc") or art.get("first_seen_utc"))
        status_map = {
            "full_text": "全文",
            "short_text": "短文(已抓全文)",
            "paywall_fallback": "僅RSS摘要(疑為訂戶付費牆)",
            "rss_fallback": "僅RSS摘要(未能抓到全文)",
            "rss_only": "僅RSS摘要",
            "partial_fallback": "不完整內容",
        }
        status_label = status_map.get(art.get("content_status", ""), "未知")
        body = (art.get("content") or art.get("summary") or "(無內文)").strip()
        blocks.append(
            f"### 編號 [{idx}]\n"
            f"來源：{art['source']}｜時間：{t_str}｜內容狀態：{status_label}\n"
            f"標題：{art['title']}\n"
            f"網址：{art['url']}\n"
            f"內容：{body}"
        )

    all_articles = "\n\n".join(blocks)
    return f"""你是一位專注於台股個股與產業基本面的全職投資者。
現在時間是台北時間 {taipei_now_str}。請根據下列已抓取的候選新聞內容，產出今日最終的投資簡報。

【核心規則】
1. 排序方式：請依「**對台股盤面與交易決策的直接影響力由高至低**」排列（不要只依外電篇幅或標題聳動度排序；直接影響台股權值股、核心供應鏈、重大公司事件與法人籌碼者可排在僅屬間接關聯的海外消息之前）。最多選出 {MAX_FINAL_ITEMS} 則；不足 {MAX_FINAL_ITEMS} 則如實列出即可，嚴禁湊數。
2. 嚴格執行排除標準（讀完正文發現不符就剔除）：
   - 排除例行雜訊、非投資生活科技趣聞、純基金／ETF 受益人數或績效排行。
   - 排除單純描述「某股漲停／創高／爆量」但無實質基本面原因的盤後複盤文。
   - 排除僅引述單一券商喊目標價、缺乏新數據的報告摘要。
   - 排除只有「有望受惠、搶攻商機」等無具體訂單、客戶、金額或出貨時程的公司公關稿。
3. 同一事件必須合併：優先選擇**數據最齊全且明確點名受影響台股公司**的一則作為 `source_id`，並把其餘重複報導的編號放進 `merged_ids`（無重複填空陣列 `[]`）。
4. **數字核實四檢查（非常重要）**：
   寫下每個關鍵數字前，必須逐一核對原文中的：
   - **主詞**：是單一公司、兩家公司，還是整個族群／產業合計？（嚴禁將多家合計縮寫成少數幾家）
   - **指標**：是營收、營業利益、稅後淨利、毛利、資本支出，還是預估值？（嚴禁把營收寫成「賺進／淨利」）
   - **期間**：是單月、單季、前三季、全年，還是某特定年度預估？
   - **單位**：元、百萬元、億元、兆元、美元或百分比，不得混用或自行換算猜測。
   - **方向與限定詞**：`title` 與 `facts` 的時間及幅度限定詞（如最快／最慢、逾／低於、至少／至多、預計／已確定）必須與原文完全一致，嚴禁互換或誇大。
   - **明確年份**：凡季別、累計數據與「今年／去年／明年」等相對時間詞，一律在 `title` 與 `facts` 改寫為明確西元年（如 `2026年前三季`、`2027年`）。   
   若僅有 RSS 摘要且缺乏具體數據，請如實說明資訊有限，或直接剔除。
5. **台股標的落地（tickers）**：
   - 只要原文正文（含表格或點名段落）有提及具體台股上市櫃公司，必須列入 `tickers`，格式如 `台積電(2330)`（若原文沒給代號且你確定該公司代號，可直接補上；若為興櫃／未上市櫃或無法確定代號，寫如 `景美科技(未上市/興櫃或待查)`，切勿亂猜數字代號）。
   - 若原文完全沒點名具體台股公司，請填 `[]`，不要憑空硬塞個股進 `tickers`。
6. **交易意涵區分原文與延伸（implication / implication_basis）**：
   - `implication` 用 1 句話點出對台股大盤或特定供應鏈的潛在影響。
   - 嚴禁把原文沒提過的細分概念偽裝成原文事實。
   - `implication_basis` 只能從以下三項擇一：
     - `原文提及`：影響與族群均直接來自原文敘述。
     - `原文提及＋合理延伸`：主軸來自原文，並補充產業鏈連動判斷。
     - `產業鏈延伸`：原文未直接點名台股或特定族群，此句屬於依產業結構的合理延伸。
7. `tw_relevance` 請填 1～5 的整數：5 = 直接衝擊台股核心權值／指標族群或含具體資本支出與財務數據；3 = 中度影響特定次產業或具間接外溢效應；1 = 偏國際背景訊息。
8. 全文一律使用台灣繁體中文與台灣金融慣用詞。

【四大分類（category 四選一）】
- `總經與政策`（央行匯率／利率、國際關稅與半導體管制政策、重大稅制）
- `供應鏈基本面`（關鍵零組件報價漲跌、大廠資本支出調整、法說會展望轉折）
- `重大公司事件`（併購、私募、可轉債／現增、庫藏股、大股東申讓、產線突發事故）
- `法人資金流向`（ETF 換股、外資／投信大額買賣超的背後產業原因）

請只回傳合法 JSON，格式如下：
{{
  "items": [
    {{
      "source_id": 1,
      "merged_ids": [],
      "category": "供應鏈基本面",
      "title": "精確呈現新聞標題（沿用或精煉原標題）",
      "tw_relevance": 5,
      "tickers": ["台積電(2330)"],
      "facts": "2句話內列出經四檢查核實的具體數字、主詞、期間與事件細節",
      "implication": "1句話點出對台股大盤或特定供應鏈的潛在影響",
      "implication_basis": "原文提及＋合理延伸"
    }}
  ]
}}

【候選文章】
{all_articles}
"""


def _format_stage_meta(label: str, meta: dict | None) -> str:
    if not meta:
        return f"{label}：未執行"
    return f"{label}：{meta['model']}（thinking={meta['thinking']}, {meta['elapsed']}s）"


def build_report_outputs(
    taipei_date_str: str,
    taipei_now_str: str,
    edition_label: str,
    final_items: list[dict],
    stats: dict,
) -> tuple[str, str]:
    total_candidates = stats["total_candidates"]
    picked_stage1 = stats["picked_stage1"]
    fallback_count = stats["fallback_count"]
    source_funnel = stats["source_funnel"]
    stage1_meta_str = _format_stage_meta("初篩", stats.get("stage1_meta"))
    stage2_meta_str = _format_stage_meta("終審", stats.get("stage2_meta"))

    plain_lines = [
        f"台股個股與產業每日情報（{taipei_date_str} {edition_label}）",
        f"產出時間：{taipei_now_str}（台北）｜候選 {total_candidates} 則 → 初篩 {picked_stage1} 則 → 精選 {len(final_items)} 則",
        "",
    ]

    overview_html = ""
    if final_items:
        grouped: dict[str, list[str]] = {}
        for i, item in enumerate(final_items, start=1):
            cat = item["category"]
            short_title = item["title"][:28] + ("…" if len(item["title"]) > 28 else "")
            grouped.setdefault(cat, []).append(f"#{i} {short_title}")

        ordered_cats = list(CANONICAL_CATEGORIES) + [
            c for c in grouped if c not in CANONICAL_CATEGORIES
        ]
        overview_rows = []
        plain_lines.append("【今日分類快覽】")
        for cat in ordered_cats:
            if cat not in grouped:
                continue
            style = CATEGORY_STYLES.get(cat, DEFAULT_CATEGORY_STYLE)
            entries_str = "、".join(grouped[cat])
            plain_lines.append(f"  - {cat}（{len(grouped[cat])}）：{entries_str}")
            overview_rows.append(
                f'<div style="margin:4px 0;font-size:13px;line-height:1.55;color:#1e293b;">'
                f'<span style="display:inline-block;min-width:92px;margin-right:6px;padding:1px 6px;'
                f'background:{style["bg"]};color:{style["text"]};border-radius:4px;font-size:12px;'
                f'font-weight:600;text-align:center;">{html_lib.escape(cat)} ({len(grouped[cat])})</span>'
                f'{html_lib.escape(entries_str)}'
                f"</div>"
            )
        plain_lines.append("")
        overview_html = (
            '<div style="margin-bottom:18px;padding:12px 14px;background:#ffffff;'
            'border:1px solid #cbd5e1;border-radius:6px;">'
            '<div style="margin-bottom:6px;font-size:12px;font-weight:700;color:#475569;">'
            "今日分類快覽（下方卡片依對台股直接影響力由高至低排列）</div>"
            + "\n".join(overview_rows)
            + "</div>"
        )

    item_cards = []
    if not final_items:
        plain_lines.append("今日過去 26 小時內，無符合投資篩選條件的新增核心新聞（休市日、無重大拐點或已寄送過屬正常現象）。")
        cards_html = (
            '<div style="padding:20px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;color:#475569;">'
            "今日過去 26 小時內，無符合投資篩選條件的新增核心新聞（休市日、無重大拐點或已寄送過屬正常現象）。"
            "</div>"
        )
    else:
        for i, item in enumerate(final_items, start=1):
            cat = item["category"]
            style = CATEGORY_STYLES.get(cat, DEFAULT_CATEGORY_STYLE)
            title = item["title"]
            src = item["source"]
            t_str = item["pub_taipei"]
            facts = item["facts"]
            impl = item["implication"]
            basis = item.get("implication_basis", "")
            tickers = item.get("tickers") or []
            relevance = item.get("tw_relevance", 0)
            merged_sources = item.get("merged_sources") or []
            url = item["url"] if item["url"].startswith(("http://", "https://")) else ""
            note = item.get("status_note", "")

            tickers_text = "、".join(tickers) if tickers else "原文未點名具體台股"
            merged_label = ""
            if merged_sources:
                src_names = []
                for ms in merged_sources:
                    sn = ms["source"]
                    if sn not in src_names:
                        src_names.append(sn)
                merged_label = f"已整合 {1 + len(merged_sources)} 則報導（另含 {'、'.join(src_names)}）"

            rel_text = f"台股關聯 {relevance}/5" if relevance else ""
            basis_prefix = f"〔{basis}〕" if basis else ""

            meta_line_plain = "｜".join(p for p in (f"{src}｜{t_str}", rel_text, merged_label) if p)
            plain_lines.append(f"{i}. 【{cat}】{title}（{meta_line_plain}）")
            plain_lines.append(f"   涉及台股標的：{tickers_text}")
            plain_lines.append(f"   核心數據與事實：{facts}")
            plain_lines.append(f"   交易意涵／受惠受損族群：{basis_prefix}{impl}")
            if note:
                plain_lines.append(f"   備註：{note}")
            if url:
                plain_lines.append(f"   連結：{url}")
            plain_lines.append("")

            rel_html = (
                f'<span style="display:inline-block;margin-left:6px;padding:1px 6px;background:#f1f5f9;'
                f'color:#334155;border-radius:4px;font-size:11px;font-weight:600;vertical-align:middle;">'
                f"{html_lib.escape(rel_text)}</span>"
                if rel_text
                else ""
            )
            merged_html = (
                f'<span style="display:inline-block;margin-left:6px;padding:1px 6px;background:#f8fafc;'
                f'border:1px solid #cbd5e1;color:#475569;border-radius:4px;font-size:11px;vertical-align:middle;">'
                f"{html_lib.escape(merged_label)}</span>"
                if merged_label
                else ""
            )
            basis_html = (
                f'<span style="display:inline-block;margin-right:4px;padding:0 5px;background:#f1f5f9;'
                f'color:#475569;border-radius:3px;font-size:11px;font-weight:600;">'
                f"{html_lib.escape(basis)}</span>"
                if basis
                else ""
            )
            note_html = (
                f'<div style="margin-top:6px;font-size:12px;color:#b45309;">※ {html_lib.escape(note)}</div>'
                if note
                else ""
            )
            link_html = (
                f'<div style="margin-top:8px;font-size:13px;">'
                f'<a href="{html_lib.escape(url, quote=True)}" style="color:#2563eb;text-decoration:none;">閱讀原始新聞 →</a>'
                f"</div>"
                if url
                else ""
            )

            item_cards.append(
                f"""
                <div style="margin-bottom:16px;padding:16px 18px;border:1px solid #e2e8f0;border-left:4px solid {style['border']};border-radius:6px;background:#ffffff;">
                  <div style="margin-bottom:6px;line-height:1.4;">
                    <span style="display:inline-block;margin-right:6px;padding:1px 7px;background:{style['bg']};color:{style['text']};border-radius:4px;font-size:12px;font-weight:600;vertical-align:middle;">{html_lib.escape(cat)}</span>{rel_html}{merged_html}
                  </div>
                  <div style="font-size:15px;font-weight:700;color:#0f172a;line-height:1.45;">
                    {i}. {html_lib.escape(title)}
                    <span style="font-size:12px;font-weight:400;color:#64748b;">（{html_lib.escape(src)}｜{html_lib.escape(t_str)}）</span>
                  </div>
                  <div style="margin-top:8px;font-size:13px;color:#334155;line-height:1.5;">
                    <strong>涉及台股標的：</strong>{html_lib.escape(tickers_text)}
                  </div>
                  <div style="margin-top:8px;font-size:14px;color:#1e293b;line-height:1.65;">
                    <strong>核心數據與事實：</strong>{html_lib.escape(facts)}
                  </div>
                  <div style="margin-top:6px;font-size:14px;color:#1e293b;line-height:1.65;">
                    <strong>交易意涵／受惠受損族群：</strong>{basis_html}{html_lib.escape(impl)}
                  </div>
                  {note_html}
                  {link_html}
                </div>
                """
            )
        cards_html = "\n".join(item_cards)

    footer_line_1 = (
        f"漏斗統計：候選 {total_candidates} 則 → 初篩 {picked_stage1} 則（退回摘要 {fallback_count} 則）→ 精選 {len(final_items)} 則"
    )
    footer_line_2 = f"來源分布（候選→初篩→精選）：{source_funnel}"
    footer_line_3 = f"{stage1_meta_str}｜{stage2_meta_str}"
    plain_lines.append(footer_line_1)
    plain_lines.append(footer_line_2)
    plain_lines.append(footer_line_3)

    html_body = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8">
  <title>台股個股與產業每日情報 {html_lib.escape(taipei_date_str)} {html_lib.escape(edition_label)}</title>
</head>
<body style="margin:0;padding:16px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans TC','Microsoft JhengHei',sans-serif;">
  <div style="max-width:720px;margin:0 auto;">
    <div style="padding:18px 20px;background:#0f172a;color:#ffffff;border-radius:8px 8px 0 0;">
      <div style="font-size:18px;font-weight:700;">台股個股與產業每日情報</div>
      <div style="margin-top:4px;font-size:13px;color:#cbd5e1;">
        {html_lib.escape(taipei_date_str)} {html_lib.escape(edition_label)}（台北時間 {html_lib.escape(taipei_now_str)} 產出）｜共 {len(final_items)} 則核心新聞
      </div>
    </div>
    <div style="padding:18px 16px;background:#f8fafc;border:1px solid #cbd5e1;border-top:none;border-radius:0 0 8px 8px;">
      {overview_html}
      {cards_html}
      <div style="margin-top:18px;padding-top:12px;border-top:1px solid #e2e8f0;font-size:12px;color:#64748b;line-height:1.6;">
        {html_lib.escape(footer_line_1)}<br>
        {html_lib.escape(footer_line_2)}<br>
        {html_lib.escape(footer_line_3)}<br>
        來源：MoneyDJ（頭條/產業）、TechNews（全站）、工商時報（證券）、經濟日報（產業/證券/個股）<br>
        註：內容由 AI 依公開新聞自動彙整，僅供資訊整理參考，投資決策前請核對原始公告與法說數據。
      </div>
    </div>
  </div>
</body>
</html>
"""
    return html_body, "\n".join(plain_lines)


def send_gmail(subject: str, html_body: str, plain_body: str) -> None:
    gmail_user = os.getenv("GMAIL_USER", "").strip()
    gmail_pass = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    mail_to = os.getenv("MAIL_TO", gmail_user).strip() or gmail_user

    if not gmail_user or not gmail_pass:
        raise RuntimeError("缺少 GMAIL_USER 或 GMAIL_APP_PASSWORD 環境變數（請檢查 GitHub Secrets）。")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = mail_to
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as server:
        server.login(gmail_user, gmail_pass)
        server.send_message(msg)
    print(f"已成功寄出信件至 {mail_to}")


def cmd_digest(dry_run: bool = False) -> None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少 GEMINI_API_KEY 環境變數（請檢查 GitHub Secrets）。")

    taipei_now = NOW_UTC.astimezone(TAIPEI_TZ)
    taipei_date_str = taipei_now.strftime("%Y-%m-%d")
    taipei_now_str = taipei_now.strftime("%Y-%m-%d %H:%M")
    edition_label = get_edition_label(taipei_now.hour)

    stage1_thinking = resolve_stage_thinking_level("GEMINI_STAGE1_THINKING_LEVEL", "LOW")
    stage2_thinking = resolve_stage_thinking_level("GEMINI_STAGE2_THINKING_LEVEL", "MEDIUM")

    print(f"=== 產出每日{edition_label}（台北時間 {taipei_now_str}）===")

    inbox_data = load_json(INBOX_PATH, {"items": []})
    sent_data = load_json(SENT_PATH, {"sent": {}})
    sent_map: dict[str, str] = sent_data.get("sent", {})

    sent_cutoff = NOW_UTC - timedelta(days=SENT_RETENTION_DAYS)
    sent_map = {
        k: v
        for k, v in sent_map.items()
        if (parse_iso_utc(v) or NOW_UTC) >= sent_cutoff
    }

    digest_cutoff = NOW_UTC - timedelta(hours=DIGEST_WINDOW_HOURS)
    candidates = []
    skipped_hard = 0
    skipped_sent = 0
    for item in inbox_data.get("items", []):
        dt = parse_iso_utc(item.get("pub_utc")) or parse_iso_utc(item.get("first_seen_utc"))
        if not dt or dt < digest_cutoff:
            continue
        if item.get("key") in sent_map:
            skipped_sent += 1
            continue
        if is_hard_excluded(item.get("title", "")):
            skipped_hard += 1
            continue
        candidates.append(item)

    candidates.sort(
        key=lambda x: x.get("pub_utc") or x.get("first_seen_utc") or "",
        reverse=True,
    )
    if len(candidates) > MAX_STAGE1_INPUT:
        candidates = candidates[:MAX_STAGE1_INPUT]

    print(
        f"候選新聞統計：{len(candidates)} 則待篩（已剔除硬篩雜訊 {skipped_hard} 則、"
        f"跨日重複 {skipped_sent} 則）"
    )
    print(f"候選來源分布：{format_source_counts(candidates)}")

    model_state: dict = {
        "model": os.getenv("GEMINI_MODEL", "gemini-helium").strip() or "gemini-helium",
    }

    selected_items: list[dict] = []
    final_items: list[dict] = []
    new_sent_keys: list[str] = []
    fallback_count = 0
    stage1_meta: dict | None = None
    stage2_meta: dict | None = None

    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
        if candidates:
            print(f"[1/2] 執行 Gemini 初篩（目標思考等級：{stage1_thinking}，單次逾時 55s）...")
            stage1_prompt = build_stage1_prompt(candidates, taipei_now_str)
            stage1_res, stage1_meta = call_gemini_json(
                client,
                api_key,
                stage1_prompt,
                model_state,
                thinking_level=stage1_thinking,
                timeout_sec=55.0,
                stage_budget_sec=210.0,
                max_real_attempts=6,
            )

            seen_ids = set()
            for entry in stage1_res.get("selected", []):
                if not isinstance(entry, dict):
                    continue
                idx = entry.get("id")
                if (
                    isinstance(idx, int)
                    and not isinstance(idx, bool)
                    and 1 <= idx <= len(candidates)
                    and idx not in seen_ids
                ):
                    seen_ids.add(idx)
                    selected_items.append(candidates[idx - 1])
                if len(selected_items) >= MAX_STAGE1_PICK:
                    break

            print(f"  初篩選出 {len(selected_items)} 則候選（{format_source_counts(selected_items)}），開始抓取正文...")

            fetched_articles = []
            for art in selected_items:
                fetched = fetch_article_content(client, art)
                status = fetched["content_status"]
                if status in ("paywall_fallback", "rss_fallback", "rss_only", "partial_fallback"):
                    fallback_count += 1
                print(f"    - [{art['source']}] {status} ({len(fetched.get('content', ''))}字) {art['title'][:36]}")
                fetched_articles.append(fetched)
                time.sleep(1.0)

            if fetched_articles:
                print(f"[2/2] 執行 Gemini 終審與合併排序（目標思考等級：{stage2_thinking}，單次逾時 120s）...")
                stage2_prompt = build_stage2_prompt(fetched_articles, taipei_now_str)
                stage2_res, stage2_meta = call_gemini_json(
                    client,
                    api_key,
                    stage2_prompt,
                    model_state,
                    thinking_level=stage2_thinking,
                    timeout_sec=120.0,
                    stage_budget_sec=270.0,
                    max_real_attempts=5,
                )

                used_source_keys = set()
                for entry in stage2_res.get("items", []):
                    if not isinstance(entry, dict):
                        continue
                    sid = entry.get("source_id")
                    if not (
                        isinstance(sid, int)
                        and not isinstance(sid, bool)
                        and 1 <= sid <= len(fetched_articles)
                    ):
                        continue
                    art = fetched_articles[sid - 1]
                    if art["key"] in used_source_keys:
                        continue
                    used_source_keys.add(art["key"])

                    status = art.get("content_status", "")
                    status_note = ""
                    if status == "paywall_fallback":
                        status_note = "僅取得 RSS 摘要（疑似訂戶付費牆限制）"
                    elif status in ("rss_fallback", "rss_only", "partial_fallback"):
                        status_note = "僅取得 RSS 摘要，完整數字請以原文為準"

                    merged_sources = []
                    merged_keys_seen = {art["key"]}
                    merged_ids = entry.get("merged_ids") or []
                    if isinstance(merged_ids, list):
                        for mid in merged_ids:
                            if (
                                isinstance(mid, int)
                                and not isinstance(mid, bool)
                                and 1 <= mid <= len(fetched_articles)
                            ):
                                m_art = fetched_articles[mid - 1]
                                if m_art["key"] not in merged_keys_seen:
                                    merged_keys_seen.add(m_art["key"])
                                    merged_sources.append(
                                        {"source": m_art["source"], "title": m_art["title"]}
                                    )
                                    new_sent_keys.append(m_art["key"])

                    final_items.append(
                        {
                            "category": normalize_category(str(entry.get("category") or "")),
                            "title": str(entry.get("title") or art["title"]).strip(),
                            "source": art["source"],
                            "pub_taipei": format_taipei_time(art.get("pub_utc") or art.get("first_seen_utc")),
                            "tw_relevance": parse_relevance(entry.get("tw_relevance")),
                            "tickers": parse_tickers(entry.get("tickers")),
                            "facts": str(entry.get("facts") or "").strip(),
                            "implication": str(entry.get("implication") or "").strip(),
                            "implication_basis": normalize_basis(str(entry.get("implication_basis") or "")),
                            "merged_sources": merged_sources,
                            "url": art["url"],
                            "status_note": status_note,
                        }
                    )
                    new_sent_keys.append(art["key"])

                    if len(final_items) >= MAX_FINAL_ITEMS:
                        break

                print(f"  終審保留 {len(final_items)} 則核心新聞（{format_source_counts(final_items)}）。")

    source_funnel = format_source_funnel(candidates, selected_items, final_items)
    print(f"來源漏斗（候選→初篩→精選）：{source_funnel}")

    stats = {
        "total_candidates": len(candidates),
        "picked_stage1": len(selected_items),
        "fallback_count": fallback_count,
        "source_funnel": source_funnel,
        "stage1_meta": stage1_meta,
        "stage2_meta": stage2_meta,
    }
    html_body, plain_body = build_report_outputs(
        taipei_date_str,
        taipei_now_str,
        edition_label,
        final_items,
        stats,
    )

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORTS_DIR / f"{taipei_date_str}.html"
    report_path.write_text(html_body, encoding="utf-8")
    print(f"已儲存報告備份：{report_path}")

    subject = (
        f"[台股情報] {taipei_date_str} {edition_label} 核心新聞 {len(final_items)} 則"
        if final_items
        else f"[台股情報] {taipei_date_str} {edition_label} 無新增符合條件新聞"
    )
    if dry_run:
        print("[Dry-Run] 已略過寄信與更新已寄送紀錄。")
    else:
        send_gmail(subject, html_body, plain_body)
        for key in set(new_sent_keys):
            sent_map[key] = NOW_UTC.isoformat()
        save_json(SENT_PATH, {"updated_at": NOW_UTC.isoformat(), "sent": sent_map})
        print(f"已更新去重紀錄 {SENT_PATH}（累計追蹤 {len(sent_map)} 則）。")


def main() -> None:
    parser = argparse.ArgumentParser(description="台股個股與產業每日情報機器人")
    parser.add_argument("--mode", choices=["collect", "digest"], required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    try:
        if args.mode == "collect":
            cmd_collect()
        else:
            cmd_digest(dry_run=args.dry_run)
    except Exception as exc:
        print(f"[錯誤] 執行失敗：{exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
