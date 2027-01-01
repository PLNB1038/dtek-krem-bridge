#!/usr/bin/env python3
"""DTEK KREM schedule scraper. Runs on a GitHub Actions runner.

The site sits behind Imperva. Besides the normal page it can serve four
states that are NOT page-format problems, and each of them used to turn
the run red and spam mail on every bot ping. All of them now end in a
GREEN soft exit - out/ stays empty, the publish step leaves the data
branch frozen at the last good file, and the bot falls back on staleness
(it checks updated_at itself):

1. Imperva IP block: 403 with a ~0.9KB Incapsula page (edet=15,
   "Request unsuccessful. Incapsula incident ID: ..."). Seen on runner
   IPs since 2026-12-29 ~18:23 UTC. Retrying does not help - the block
   is by visitor/IP reputation, not by fingerprint or curl_cffi version.
2. Imperva challenge stub: 200 with a tiny (<2.5KB) iframe page.
3. DTEK maintenance stub: 200 page whose body is a global-stub section.
4. Emergency mode: normal-sized 200 page WITHOUT DisconSchedule globals
   and with an m-attention popup saying emergency outages were введені -
   DTEK hides the schedules entirely while they are on (seen KEM+KREM
   2026-12-29). Only red on real format drift.

The normal page embeds everything as JS globals (format unchanged):

    DisconSchedule.preset = {days, sch_names, time_zone, time_type,
                             data: {GPVx.x: {weekday: {hour: status}}},
                             updateFact}
    DisconSchedule.fact   = {data: {unix_day: {GPVx.x: {hour: status}}},
                             update, today}

Output: out/schedule.json (normalized) + raw_preset.json / raw_fact.json.

Optional: set the SCRAPER_PROXY_URL secret/env (http://user:pass@host:port)
to route all requests through a proxy with a clean IP - e.g. while runner
IPs are Imperva-blocked. Without it nothing changes.
"""
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from curl_cffi import requests
except ImportError:  # fetch_browser.py imports this module where curl_cffi is absent
    requests = None

BASE = "https://www.dtek-krem.com.ua"
PAGE = f"{BASE}/ua/shutdowns"
AL = "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7"
OUT = Path(__file__).resolve().parent / "out"
OUT.mkdir(exist_ok=True)


class SoftSkip(Exception):
    """Site-side state with no new data: exit green, keep previous files."""


def is_stub(html: str) -> bool:
    # The Imperva stub is a tiny ~800-1000 byte iframe page. The real
    # shutdowns page is ~1MB (or ~0.4MB in emergency mode) and itself
    # references Incapsula resources, so substring checks only make
    # sense on tiny bodies.
    return len(html) < 2500


def is_maintenance(html: str) -> bool:
    # DTEK's own "технічні роботи" page: 200, whole body replaced by a
    # global-stub section, no schedule data underneath.
    return 'class="global-stub"' in html


def imperva_marks(html: str) -> str:
    """Short human-readable marks pulled from an Incapsula block body."""
    m = re.search(r"edet=(\d+)", html)
    i = re.search(r"incident_id=([\d\-]+)", html)
    bits = []
    if m:
        bits.append(f"edet={m.group(1)}")
    if i:
        bits.append(f"incident={i.group(1)}")
    return " ".join(bits)


def emergency_text(html: str):
    """Popup text when DTEK hid the schedules for emergency outages."""
    i = html.find('class="m-attention__text"')
    if i < 0:
        return None
    seg = html[i:i + 3000]
    text = re.sub(r"<[^>]+>|&nbsp;", " ", seg)
    text = re.sub(r"\s+", " ", text).strip()
    if re.search(r"введен[оі] екстрен", text, re.I):
        return text[:200]
    return None


def load_page(s) -> str:
    """Imperva serves a tiny stub first; the next GET with fresh cookies passes.

    After 3 attempts everything site-side maps to SoftSkip so the run
    stays green; only unexpected crashes propagate as real errors."""
    saw_403 = None       # body of a 403 response, if any
    saw_stub = False     # tiny 200 iframe stub
    saw_maint = False    # 200 global-stub page
    saw_err = None       # last transport error
    for delay in (0, 2, 8):
        time.sleep(delay)
        try:
            r = s.get(PAGE, headers={"Accept-Language": AL}, timeout=30)
        except Exception as e:
            saw_err = f"{type(e).__name__}: {str(e)[:120]}"
            print(f"fetch error: {saw_err}", flush=True)
            continue
        body = r.text
        if r.status_code == 200 and not is_stub(body) and not is_maintenance(body):
            return body
        print(f"stub/blocked: status={r.status_code} len={len(body)} "
              f"{imperva_marks(body)}", flush=True)
        if r.status_code == 403:
            saw_403 = body
        elif r.status_code == 200 and is_stub(body):
            saw_stub = True
        elif r.status_code == 200 and is_maintenance(body):
            saw_maint = True
    if saw_403 is not None:
        raise SoftSkip(
            f"IMPERVA IP BLOCK ({imperva_marks(saw_403) or '403 on page'}) - "
            f"runner IP rejected by reputation, retrying soon does not help; "
            f"consider SCRAPER_PROXY_URL or wait for the block to lift")
    if saw_maint:
        raise SoftSkip("DTEK maintenance stub persisting (global-stub)")
    if saw_stub:
        raise SoftSkip("imperva challenge stub persisting (200, tiny iframe)")
    raise SoftSkip(f"page unreachable after retries ({saw_err or 'unknown'})")


def extract_js_blob(html: str, name: str):
    """Pull `DisconSchedule.<name> = {...}` as a JSON string."""
    i = html.find(f"DisconSchedule.{name} =")
    if i < 0:
        return None
    j = html.find("{", i)
    depth = 0
    instr = False
    esc = False
    for k in range(j, len(html)):
        c = html[k]
        if esc:
            esc = False
            continue
        if c == "\\":
            esc = True
            continue
        if instr:
            if c == '"':
                instr = False
            continue
        if c == '"':
            instr = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return html[j:k + 1]
    return None


def process_html(html: str) -> bool:
    """Real-page HTML -> out/raw_*.json and out/schedule.json.

    Returns True when out/schedule.json was written. Site-side states without
    data (emergency popup, nightly fact window) print why and return False so
    the previous files stay untouched; format drift still exits non-zero."""
    blobs = {}
    for name in ("preset", "fact"):
        raw = extract_js_blob(html, name)
        if not raw:
            # Дані зникли зі сторінки. Якщо це екстрений режим ДТЕК -
            # зелений вихід; справжній дрейф формату лишається червоним.
            etext = emergency_text(html)
            if etext:
                print(f"SOFT SKIP: DTEK emergency outages - schedules hidden "
                      f"by DTEK itself ({etext})", flush=True)
                print("keeping previous data: out/ untouched, data branch "
                      "frozen, bot falls back on staleness", flush=True)
                return False
            raise SystemExit(f"DisconSchedule.{name} not found in page "
                             f"(format drift? emergency popup not found either)")
        blobs[name] = json.loads(raw)
        (OUT / f"raw_{name}.json").write_text(
            json.dumps(blobs[name], ensure_ascii=False, indent=1), encoding="utf-8")

    preset, fact = blobs["preset"], blobs["fact"]
    # захист від дрейфу формату: якщо сторінка змінилась і extract_js_blob витягнув
    # чужий JSON (присвоєння не-об'єкта -> find('{') хапає найближчу чужу дужку),
    # валідація структури відсікає його ДО запису у файли, які читає бот
    pdata = preset.get("data") if isinstance(preset, dict) else None
    sch = preset.get("sch_names") if isinstance(preset, dict) else None
    if not isinstance(pdata, dict) or len(pdata) < 6 \
            or not isinstance(sch, dict) or not sch \
            or not all(re.fullmatch(r"GPV\d{1,2}\.\d", str(k)) for k in pdata):
        raise SystemExit(
            f"format drift? preset.data keys={list(pdata)[:6] if isinstance(pdata, dict) else pdata!r}")
    if not isinstance(fact.get("data"), dict) or "today" not in fact:
        # Нічне вікно ДТЕК (після півночі приблизно до 05:00): факт вчорашній
        # уже знято зі сторінки, сьогоднішній ще не опублікований. Це не дрейф
        # формату: сторінка ціла, preset валідний. Виходимо зелено БЕЗ запису
        # schedule.json - крок publish не чіпатиме гілку data, там лишається
        # останній робочий файл, а бот сам бачить протухання (90 хв) і йде на
        # фолбек. Справжній дрейф ламає і preset - той чек вище лишається red.
        print("dtek fact not published yet (nightly window); keeping previous data",
              flush=True)
        return False

    today_ts = fact.get("today")
    fact_today = (fact.get("data") or {}).get(str(today_ts) if today_ts else "", {})

    groups = {}
    for gkey, week in (preset.get("data") or {}).items():
        g = gkey.removeprefix("GPV")
        groups[g] = {
            "name": (preset.get("sch_names") or {}).get(gkey, g),
            "week": week,  # {weekday(1-7): {hour(1-24): status}}
            "fact_today": fact_today.get(gkey) or {},
        }

    now = datetime.now(ZoneInfo("Europe/Kyiv"))  # з розпізнаваним зміщенням
    schedule = {
        "version": 2,
        "updated_at": now.isoformat(timespec="seconds"),
        "source": "dtek-krem.com.ua",
        "region": "kyivska-oblast",
        "dtek_updated": preset.get("updateFact") or fact.get("update"),
        "today_ts": today_ts,
        "today_date": now.strftime("%Y-%m-%d"),
        "tomorrow_date": (now + timedelta(days=1)).strftime("%Y-%m-%d"),
        "time_type": preset.get("time_type") or {},
        "time_zone": preset.get("time_zone") or {},
        "groups": groups,
    }
    (OUT / "schedule.json").write_text(
        json.dumps(schedule, ensure_ascii=False, indent=1), encoding="utf-8")

    filled = sum(1 for g in groups.values() if g["fact_today"])
    print(f"schedule.json: {len(groups)} groups, fact today for {filled}, "
          f"dtek_updated={schedule['dtek_updated']}", flush=True)
    return True


def main():
    if requests is None:
        raise SystemExit("curl_cffi is not installed (pip install -r requirements.txt)")
    proxies = None
    proxy_url = os.environ.get("SCRAPER_PROXY_URL", "").strip()
    if proxy_url:
        proxies = {"http": proxy_url, "https": proxy_url}
        print("using proxy from SCRAPER_PROXY_URL", flush=True)
    s = requests.Session(impersonate="chrome", proxies=proxies)

    try:
        html = load_page(s)
    except SoftSkip as e:
        print(f"SOFT SKIP: {e}", flush=True)
        print("keeping previous data: out/ untouched, data branch frozen, "
              "bot falls back on staleness", flush=True)
        return
    print(f"page ok: len={len(html)}", flush=True)
    process_html(html)


if __name__ == "__main__":
    main()
