#!/usr/bin/env python3
"""Offline test for scraper.process_html: a fake shutdowns page is built from
the real DTEK fact format (statuses taken from the live site on 2027-01-02),
so the processing runs without network, Imperva or a browser.

    python test_scraper.py
"""
import json
import tempfile
from datetime import date
from pathlib import Path

import scraper

FACT_0201 = {
    "1.1": "yes,yes,yes,yes,second,no,no,no,first,yes,yes,yes,yes,yes,second,no,no,no,no,no,no,no,yes,yes",
    "1.2": "no,yes,yes,yes,second,no,no,no,first,yes,yes,yes,yes,yes,second,no,no,no,no,no,yes,yes,yes,yes",
    "2.1": "no,yes,yes,yes,yes,yes,yes,yes,no,no,no,first,yes,yes,yes,second,no,no,no,first,yes,yes,yes,yes",
    "2.2": "yes,yes,yes,yes,second,no,no,no,first,yes,yes,yes,yes,yes,yes,second,no,no,no,first,yes,yes,yes,yes",
    "3.1": "no,no,first,yes,yes,yes,yes,yes,no,no,no,first,yes,yes,yes,yes,yes,yes,yes,no,no,no,no,yes",
    "3.2": "no,no,yes,yes,yes,yes,yes,yes,no,no,no,no,no,no,first,yes,yes,yes,yes,no,no,no,no,yes",
    "4.1": "no,first,yes,yes,yes,yes,yes,yes,no,no,no,no,first,yes,yes,yes,yes,yes,no,no,no,no,no,no",
    "4.2": "no,yes,yes,yes,yes,yes,yes,yes,no,no,no,no,first,yes,yes,yes,yes,yes,no,no,no,no,yes,yes",
    "5.1": "second,no,first,yes,yes,yes,yes,yes,yes,yes,yes,no,no,no,no,no,yes,yes,yes,yes,yes,second,no,no",
    "5.2": "second,no,no,no,no,yes,yes,yes,yes,yes,yes,no,no,no,no,no,yes,yes,yes,yes,yes,second,no,no",
    "6.1": "yes,no,no,no,no,yes,yes,yes,yes,yes,yes,yes,no,no,no,no,no,no,first,yes,yes,yes,second,no",
    "6.2": "yes,no,no,no,no,yes,yes,yes,yes,yes,yes,yes,no,no,no,no,no,no,first,yes,yes,yes,second,no",
}
TODAY_TS = 1798840800  # 2027-01-02 00:00 Kyiv


def hours(line):
    return {str(i + 1): st for i, st in enumerate(line.split(","))}


def fake_page(today_date: date, with_fact=True):
    preset = {
        "days": {"1": "Пн", "6": "Сб", "7": "Нд"},
        "sch_names": {f"GPV{g}": f"Черга {g}" for g in FACT_0201},
        "time_zone": {"1": ["00-01", "00:00", "01:00"]},
        "time_type": {"1": "звичайний"},
        "data": {f"GPV{g}": {str(today_date.isoweekday()): hours(line)} for g, line in FACT_0201.items()},
        "updateFact": "01.01.2027 23:30",
    }
    # nightly window shape (documented DTEK format): data is an empty LIST and "today" is absent
    fact = {"data": {str(TODAY_TS): {f"GPV{g}": hours(line) for g, line in FACT_0201.items()}},
            "update": "01.01.2027 23:30", "today": TODAY_TS} if with_fact else {"data": [], "update": "01.01.2027 23:30"}
    return ("<!DOCTYPE html><html><head><title>Аварійні відключення | Офіційний сайт ДТЕК</title></head>"
            "<body><main><section class='hero-empty'></section><div class='new-design'>"
            "<div class=\"m-attention__text\">Ми проводимо технічні роботи, деякі сервіси тимчасово "
            "недоступні.</div>"
            f"<script>var x = 1; DisconSchedule.preset = {json.dumps(preset, ensure_ascii=False)};\n"
            f"DisconSchedule.fact = {json.dumps(fact, ensure_ascii=False)};</script>"
            "</div></main></body></html>")


def check(cond, name):
    print(("ОК   " if cond else "ПРОВАЛ ") + name)
    return 0 if cond else 1


def main():
    fails = 0
    today = date(2027, 1, 2)
    orig_out = scraper.OUT

    # 1. normal page (data + maintenance popup at once - the 2027-01-02 state)
    with tempfile.TemporaryDirectory() as tmp:
        scraper.OUT = Path(tmp)
        ok = scraper.process_html(fake_page(today))
        sched = json.loads((Path(tmp) / "schedule.json").read_text(encoding="utf-8"))
        raw = sorted(p.name for p in Path(tmp).iterdir())
    fails += check(ok is True, "normal page: returns True")
    fails += check(raw == ["raw_fact.json", "raw_preset.json", "schedule.json"], f"writes 3 files ({raw})")
    fails += check(sched["version"] == 2 and sched["today_date"] == "2027-01-02" and sched["today_ts"] == TODAY_TS,
                   "version/today_date/today_ts")
    fails += check(len(sched["groups"]) == 12 and all(len(g["fact_today"]) == 24 for g in sched["groups"].values()),
                   "12 groups, 24 fact hours each")
    fails += check(sched["groups"]["5.1"]["fact_today"]["1"] == "second" and sched["groups"]["4.2"]["fact_today"]["13"] == "first",
                   "statuses kept verbatim (5.1 h1=second, 4.2 h13=first)")
    fails += check(sched["dtek_updated"] == "01.01.2027 23:30" and sched["groups"]["5.1"]["name"] == "Черга 5.1",
                   "dtek_updated + group names")
    fails += check(sched["groups"]["5.1"]["week"].get("6") == hours(FACT_0201["5.1"]), "week plan for today kept")

    # 2. nightly window: page intact, fact for today absent -> nothing written
    with tempfile.TemporaryDirectory() as tmp:
        scraper.OUT = Path(tmp)
        ok = scraper.process_html(fake_page(today, with_fact=False))
        files = sorted(p.name for p in Path(tmp).iterdir())
    fails += check(ok is False and "schedule.json" not in files, f"nightly window: no schedule.json ({files})")

    # 3. emergency mode: no data globals, popup with the emergency wording -> False, no files
    emerg = ("<html><body><main><div class='m-attention'><span class=\"m-attention__text\">Шановні клієнти! "
             "За наказом НЕК Укренерго введені екстрені відключення електроенергії.</span></div></main></body></html>")
    with tempfile.TemporaryDirectory() as tmp:
        scraper.OUT = Path(tmp)
        ok = scraper.process_html(emerg)
        files = sorted(p.name for p in Path(tmp).iterdir())
    fails += check(ok is False and files == [], f"emergency page: False, no files ({files})")

    # 4. format drift: no data and no emergency popup -> non-zero exit
    try:
        scraper.process_html("<html><body><main>something else</main></body></html>")
        fails += check(False, "format drift: must raise SystemExit")
    except SystemExit:
        fails += check(True, "format drift: raises SystemExit")

    scraper.OUT = orig_out
    print("\nИТОГ test_scraper:", "OK" if not fails else f"БАГ: fails={fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
