import argparse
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
    "開獎",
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

    # 排除無免費層、影音/生圖/專用模型，避免打到 HTTP 429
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

        # 僅保留 helium / hydrogen / flash 系列文字模型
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


_OPEN_JSON_RE = re.compile(r"[\{\[]")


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
                            "facts": {"type": "STRING"},
                            "implication": {"type": "STRING"},
                        },
                        "required": [
                            "source_id",
                            "merged_ids",
                            "category",
                            "title",
                            "facts",
                            "implication",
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
                    if isinstance(sid, (int, str)):
                        if sid not in seen_source_ids:
                            seen_source_ids.add(sid)
                            parsed_items.append(x)
                    else:
                        parsed_items.append(x)
        elif "source_id" in obj:
            flags["saw_items"] = True
            sid = obj.get("source_id")
            if isinstance(sid, (int, str)):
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
                    if isinstance(eid, (int, str)):
                        if eid not in seen_selected_ids:
                            seen_selected_ids.add(eid)
                            parsed_selected.append(x)
                    else:
                        parsed_selected.append(x)
        elif "id" in obj and "event" in obj:
            flags["saw_selected"] = True
            eid = obj.get("id")
            if isinstance(eid, (int, str)):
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
) -> dict:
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
    level = (os.getenv("GEMINI_THINKING_LEVEL", "").strip() or thinking_level).upper()
    max_real_attempts = 8
    real_attempts = 0
    last_err = None

    while real_attempts < max_real_attempts:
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
        req_timeout = httpx.Timeout(55.0 if len(queue) > 1 else 90.0, connect=15.0)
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
                    wait_sec = 12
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

            think_tag = level if model not in model_state["no_thinking_models"] else "default"
            schema_tag = "on" if use_schema else "off"
            print(
                f"  [完成] 模型 {model}（thinking={think_tag}, schema={schema_tag}, "
                f"finish={finish_reason or 'n/a'}）回應並解析成功（耗時 {elapsed:.1f}s）"
            )
            return parsed

        except (httpx.RequestError, ValueError, json.JSONDecodeError) as exc:
            elapsed = time.monotonic() - t0
            real_attempts += 1
            last_err = f"{model} {type(exc).__name__}: {exc}"
            if len(queue) > 1:
                model_state["candidates"] = queue[1:] + [queue[0]]
                wait_sec = 2
            else:
                wait_sec = 10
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
    result = dict(item)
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
        if len(summ) > 140:
            summ = summ[:140] + "…"
        summ_part = f"｜摘要：{summ}" if summ else "｜摘要：(無，僅依標題判斷)"
        lines.append(f"[{idx}] ({item['source']}｜{t_str}) {item['title']}{summ_part}")

    news_block = "\n".join(lines)
    return f"""你是一位專注於台股個股與產業基本面的全職投資者。
現在時間是台北時間 {taipei_now_str}。以下是過去 24～26 小時蒐集到的候選新聞（部分來源無摘要屬正常現象）。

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
- 同一事件若有多家媒體報導，請在初篩就合併，每個事件只保留資訊最完整（或較權威）的 1～2 個編號，避免重複占用名額。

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
            f"內容：{body}"
        )

    all_articles = "\n\n".join(blocks)
    return f"""你是一位專注於台股個股與產業基本面的全職投資者。
現在時間是台北時間 {taipei_now_str}。請根據下列已抓取的候選新聞內容，產出今日最終的投資晨報。

【核心規則】
1. 依影響市場定價與交易決策的程度由高至低排列，最多選出 {MAX_FINAL_ITEMS} 則；不足 {MAX_FINAL_ITEMS} 則如實列出即可，嚴禁湊數。
2. 嚴格執行以下排除標準（讀完正文發現不符就剔除）：
   - 排除例行雜訊、非投資生活科技趣聞、純基金／ETF 受益人數或績效排行。
   - 排除單純描述「某股漲停／創高／爆量」但無實質基本面原因的盤後複盤文。
   - 排除僅引述單一券商喊目標價、缺乏新數據的報告摘要。
   - 排除只有「有望受惠、搶攻商機」等無具體訂單、客戶、金額或出貨時程的公司公關稿。
3. 同一事件必須合併，只留資訊最完整的一則作為 `source_id`，並把其餘重複報導的編號放進 `merged_ids`（若無重複則填空陣列 `[]`）。
4. 所有數字、日期、金額、百分比必須完全忠於上方提供的內文或摘要，嚴禁自行腦補；若某則僅有 RSS 摘要且缺乏具體數據，請在 facts 中如實說明有限資訊，或直接剔除。
5. 全文一律使用台灣繁體中文與台灣金融慣用詞。

【篩選優先級】
1. 總經與政策（央行匯率／利率、國際關稅與半導體管制政策）
2. 供應鏈基本面拐點（關鍵零組件報價漲跌、大廠資本支出調整、法說會展望轉折）
3. 重大公司事件（併購、可轉債／現增、庫藏股、大股東申讓、產線突發事故）
4. 實質法人資金流向（ETF 換股、外資／投信大額買賣超的背後產業原因）

請只回傳合法 JSON，格式如下：
{{
  "items": [
    {{
      "source_id": 1,
      "merged_ids": [],
      "category": "總經與政策 | 供應鏈基本面 | 重大公司事件 | 法人資金流向（四選一）",
      "title": "精確呈現新聞標題（沿用或精煉原標題）",
      "facts": "2句話內列出具體數字、政策內容或事件細節",
      "implication": "1句話點出對大盤或特定供應鏈的潛在影響"
    }}
  ]
}}

【候選文章】
{all_articles}
"""


def build_report_outputs(
    taipei_date_str: str,
    taipei_now_str: str,
    final_items: list[dict],
    stats: dict,
) -> tuple[str, str]:
    total_candidates = stats["total_candidates"]
    picked_stage1 = stats["picked_stage1"]
    fallback_count = stats["fallback_count"]
    model_used = stats["model_used"]

    plain_lines = [
        f"台股個股與產業每日情報（{taipei_date_str}）",
        f"產出時間：{taipei_now_str}（台北）｜候選 {total_candidates} 則 → 初篩 {picked_stage1} 則 → 精選 {len(final_items)} 則",
        "",
    ]

    item_cards = []
    if not final_items:
        plain_lines.append("今日過去 26 小時內，無符合投資篩選條件的新增核心新聞（休市日或無重大拐點屬正常現象）。")
        cards_html = (
            '<div style="padding:20px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;color:#475569;">'
            "今日過去 26 小時內，無符合投資篩選條件的新增核心新聞（休市日或無重大拐點屬正常現象）。"
            "</div>"
        )
    else:
        for i, item in enumerate(final_items, start=1):
            cat = item["category"]
            title = item["title"]
            src = item["source"]
            t_str = item["pub_taipei"]
            facts = item["facts"]
            impl = item["implication"]
            url = item["url"]
            note = item.get("status_note", "")

            plain_lines.append(f"{i}. 【{cat}】{title}（{src}｜{t_str}）")
            plain_lines.append(f"   核心數據與事實：{facts}")
            plain_lines.append(f"   交易意涵／受惠受損族群：{impl}")
            if note:
                plain_lines.append(f"   備註：{note}")
            plain_lines.append(f"   連結：{url}")
            plain_lines.append("")

            note_html = (
                f'<div style="margin-top:6px;font-size:12px;color:#b45309;">※ {html_lib.escape(note)}</div>'
                if note
                else ""
            )
            item_cards.append(
                f"""
                <div style="margin-bottom:16px;padding:16px 18px;border:1px solid #e2e8f0;border-left:4px solid #1d4ed8;border-radius:6px;background:#ffffff;">
                  <div style="font-size:15px;font-weight:700;color:#0f172a;line-height:1.45;">
                    <span style="display:inline-block;margin-right:6px;padding:1px 7px;background:#eff6ff;color:#1d4ed8;border-radius:4px;font-size:12px;font-weight:600;vertical-align:middle;">{html_lib.escape(cat)}</span>
                    {i}. {html_lib.escape(title)}
                    <span style="font-size:12px;font-weight:400;color:#64748b;">（{html_lib.escape(src)}｜{html_lib.escape(t_str)}）</span>
                  </div>
                  <div style="margin-top:10px;font-size:14px;color:#1e293b;line-height:1.65;">
                    <strong>核心數據與事實：</strong>{html_lib.escape(facts)}
                  </div>
                  <div style="margin-top:6px;font-size:14px;color:#1e293b;line-height:1.65;">
                    <strong>交易意涵／受惠受損族群：</strong>{html_lib.escape(impl)}
                  </div>
                  {note_html}
                  <div style="margin-top:8px;font-size:13px;">
                    <a href="{html_lib.escape(url, quote=True)}" style="color:#2563eb;text-decoration:none;">閱讀原始新聞 →</a>
                  </div>
                </div>
                """
            )
        cards_html = "\n".join(item_cards)

    footer_info = (
        f"來源：MoneyDJ（頭條/產業）、TechNews（全站）、工商時報（證券）、經濟日報（產業/證券/個股）｜"
        f"候選 {total_candidates} 則 → 初篩 {picked_stage1} 則（退回摘要 {fallback_count} 則）→ 精選 {len(final_items)} 則｜"
        f"模型：{model_used}"
    )

    html_body = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8">
  <title>台股個股與產業每日情報 {html_lib.escape(taipei_date_str)}</title>
</head>
<body style="margin:0;padding:16px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans TC','Microsoft JhengHei',sans-serif;">
  <div style="max-width:720px;margin:0 auto;">
    <div style="padding:18px 20px;background:#0f172a;color:#ffffff;border-radius:8px 8px 0 0;">
      <div style="font-size:18px;font-weight:700;">台股個股與產業每日情報</div>
      <div style="margin-top:4px;font-size:13px;color:#cbd5e1;">
        {html_lib.escape(taipei_date_str)} 晨報（台北時間 {html_lib.escape(taipei_now_str)} 產出）｜共 {len(final_items)} 則核心新聞
      </div>
    </div>
    <div style="padding:18px 16px;background:#f8fafc;border:1px solid #cbd5e1;border-top:none;border-radius:0 0 8px 8px;">
      {cards_html}
      <div style="margin-top:18px;padding-top:12px;border-top:1px solid #e2e8f0;font-size:12px;color:#64748b;line-height:1.5;">
        {html_lib.escape(footer_info)}<br>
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

    print(f"=== 產出每日晨報（台北時間 {taipei_now_str}）===")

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

    model_state = {
        "model": os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash",
        "auto_discovered": bool(os.getenv("GEMINI_MODEL", "").strip()),
    }

    final_items: list[dict] = []
    new_sent_keys: list[str] = []
    picked_stage1 = 0
    fallback_count = 0

    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
        if candidates:
            print(f"[1/2] 執行 Gemini 初篩（模型預設：{model_state['model']}）...")
            stage1_prompt = build_stage1_prompt(candidates, taipei_now_str)
            stage1_res = call_gemini_json(client, api_key, stage1_prompt, model_state)

            seen_ids = set()
            selected_items = []
            for entry in stage1_res.get("selected", []):
                if not isinstance(entry, dict):
                    continue
                idx = entry.get("id")
                if isinstance(idx, int) and 1 <= idx <= len(candidates) and idx not in seen_ids:
                    seen_ids.add(idx)
                    selected_items.append(candidates[idx - 1])
                if len(selected_items) >= MAX_STAGE1_PICK:
                    break

            picked_stage1 = len(selected_items)
            print(f"  初篩選出 {picked_stage1} 則候選，開始抓取正文...")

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
                print(f"[2/2] 執行 Gemini 終審與合併排序...")
                stage2_prompt = build_stage2_prompt(fetched_articles, taipei_now_str)
                stage2_res = call_gemini_json(client, api_key, stage2_prompt, model_state)

                used_source_keys = set()
                for entry in stage2_res.get("items", []):
                    if not isinstance(entry, dict):
                        continue
                    sid = entry.get("source_id")
                    if not (isinstance(sid, int) and 1 <= sid <= len(fetched_articles)):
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

                    final_items.append(
                        {
                            "category": str(entry.get("category") or "重點新聞").strip(),
                            "title": str(entry.get("title") or art["title"]).strip(),
                            "source": art["source"],
                            "pub_taipei": format_taipei_time(art.get("pub_utc") or art.get("first_seen_utc")),
                            "facts": str(entry.get("facts") or "").strip(),
                            "implication": str(entry.get("implication") or "").strip(),
                            "url": art["url"],
                            "status_note": status_note,
                        }
                    )
                    new_sent_keys.append(art["key"])

                    merged_ids = entry.get("merged_ids") or []
                    if isinstance(merged_ids, list):
                        for mid in merged_ids:
                            if isinstance(mid, int) and 1 <= mid <= len(fetched_articles):
                                new_sent_keys.append(fetched_articles[mid - 1]["key"])

                    if len(final_items) >= MAX_FINAL_ITEMS:
                        break

                print(f"  終審保留 {len(final_items)} 則核心新聞。")

    stats = {
        "total_candidates": len(candidates),
        "picked_stage1": picked_stage1,
        "fallback_count": fallback_count,
        "model_used": model_state["model"],
    }
    html_body, plain_body = build_report_outputs(taipei_date_str, taipei_now_str, final_items, stats)

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORTS_DIR / f"{taipei_date_str}.html"
    report_path.write_text(html_body, encoding="utf-8")
    print(f"已儲存報告備份：{report_path}")

    subject = (
        f"[台股情報] {taipei_date_str} 核心新聞 {len(final_items)} 則"
        if final_items
        else f"[台股情報] {taipei_date_str} 無符合條件新聞"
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
