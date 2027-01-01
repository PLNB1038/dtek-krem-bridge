#!/usr/bin/env python3
"""DTEK KREM schedule fetcher for a machine with a real browser (home server).

Why it exists: since 2026-12-29 Imperva rejects GitHub-hosted runner IPs
outright, and plain HTTP clients (curl, curl_cffi) from a residential IP as
well - so scraper.py on Actions never sees the page. What does pass from a
residential IP is a real headful Chrome: the first load gets the block stub,
the second one a few seconds later gets the real page (verified 2027-01-02
on the home server under Xvfb, cold profile, no human). Headless Chrome is
detected and never passes.

Every DTEK_INTERVAL_SEC it loads the page with headful Chrome (persistent
profile), runs the same processing as scraper.py (out/schedule.json +
raw_*.json) and publishes out/ to the repo's data branch through the GitHub
Contents API. The bot reads that branch exactly as before - it needs no
change. Publishing happens when the schedule changed or as a heartbeat
(DTEK_HEARTBEAT_SEC) so the bot's 90-min staleness check keeps passing. When
the branch grows past DTEK_MAX_COMMITS commits it is re-created from the base
branch, keeping the public repo small.

Environment:
  DTEK_GH_TOKEN_FILE   file with a fine-grained PAT (Contents: read+write on
                       this repo); DTEK_GH_TOKEN is the inline alternative
  DTEK_REPO            default PLNB1038/dtek-krem-bridge
  DTEK_BRANCH          default data          DTEK_BASE_BRANCH  default main
  DTEK_INTERVAL_SEC    default 900           DTEK_HEARTBEAT_SEC default 2700
  DTEK_MAX_COMMITS     default 300           DTEK_ATTEMPTS default 4
  DTEK_PROFILE_DIR     default /data/profile (Chrome profile, keep it)
  DTEK_STATE           default /data/state.json
  DTEK_DRY_RUN=1       fetch and process, publish nothing
  DTEK_ONCE=1          one cycle and exit
"""
import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import scraper

API = "https://api.github.com"
FILES = ("schedule.json", "raw_preset.json", "raw_fact.json")
OUT = scraper.OUT


def env(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


# ---------------------------------------------------------------- page
def load_page_browser() -> str:
    """Real page HTML. Headful Chrome only: headless is detected by Imperva."""
    from patchright.sync_api import sync_playwright

    profile = Path(env("DTEK_PROFILE_DIR", "/data/profile"))
    profile.mkdir(parents=True, exist_ok=True)
    args = ["--no-first-run", "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled"]
    if hasattr(os, "geteuid") and os.geteuid() == 0:  # container runs as root
        args.append("--no-sandbox")
    attempts = int(env("DTEK_ATTEMPTS", "4"))
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(profile), headless=False, channel="chrome", args=args,
            viewport={"width": 1366, "height": 900}, locale="uk-UA")
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            last = ""
            for i in range(1, attempts + 1):
                t0 = time.time()
                try:
                    page.goto(scraper.PAGE, wait_until="domcontentloaded", timeout=45000)
                except Exception as e:
                    log(f"goto error on attempt {i}: {str(e)[:140]}")
                page.wait_for_timeout(4000)
                html = page.content()
                if not scraper.is_stub(html):
                    log(f"page ok on attempt {i}: len={len(html)} ({time.time() - t0:.1f}s)")
                    return html
                last = html
                log(f"stub on attempt {i}: len={len(html)} {scraper.imperva_marks(html)}")
                page.wait_for_timeout(3000)
            raise RuntimeError(f"stub after {attempts} attempts ({scraper.imperva_marks(last)})")
        finally:
            ctx.close()


# ---------------------------------------------------------------- GitHub
def gh(method: str, path: str, token: str, body=None):
    req = urllib.request.Request(
        API + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": "dtek-fetcher"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = {"raw": raw[:200].decode("utf-8", "replace")}
        return e.code, data, dict(e.headers)


def put_file(repo: str, branch: str, path: str, local: Path, token: str, msg: str) -> bool:
    content = base64.b64encode(local.read_bytes()).decode()
    for _ in range(2):  # a 409 means someone else moved the file: refetch sha, retry once
        status, cur, _ = gh("GET", f"/repos/{repo}/contents/{path}?ref={branch}", token)
        sha = cur.get("sha") if status == 200 and isinstance(cur, dict) else None
        body = {"message": msg, "content": content, "branch": branch}
        if sha:
            body["sha"] = sha
        status, data, _ = gh("PUT", f"/repos/{repo}/contents/{path}", token, body)
        if status in (200, 201):
            return True
        if status != 409:
            log(f"PUT {path} failed: {status} {str(data)[:160]}")
            return False
    log(f"PUT {path} failed: 409 twice")
    return False


def branch_commits(repo: str, branch: str, token: str) -> int:
    status, data, headers = gh("GET", f"/repos/{repo}/commits?sha={branch}&per_page=1", token)
    if status != 200:
        raise RuntimeError(f"commits list failed: {status} {str(data)[:120]}")
    last = headers.get("Link", "")
    if "rel=\"last\"" in last:
        part = last.split("rel=\"last\"")[0].rsplit("page=", 1)[-1]
        return int("".join(ch for ch in part if ch.isdigit()) or 1)
    return max(1, len(data or []))


def recreate_branch(repo: str, branch: str, base: str, token: str) -> None:
    """Data branch history is throwaway: start it again from the base branch."""
    status, ref, _ = gh("GET", f"/repos/{repo}/git/ref/heads/{base}", token)
    if status != 200:
        raise RuntimeError(f"base ref {base} failed: {status}")
    sha = ref["object"]["sha"]
    status, _, _ = gh("DELETE", f"/repos/{repo}/git/refs/heads/{branch}", token)
    if status not in (204, 422):
        raise RuntimeError(f"delete ref {branch} failed: {status}")
    status, data, _ = gh("POST", f"/repos/{repo}/git/refs", token,
                         {"ref": f"refs/heads/{branch}", "sha": sha})
    if status not in (201, 422):
        raise RuntimeError(f"create ref {branch} failed: {status} {str(data)[:120]}")
    log(f"branch {branch} re-created from {base} ({sha[:7]}): history was over the limit")


def read_token() -> str:
    inline = os.environ.get("DTEK_GH_TOKEN", "").strip()
    if inline:
        return inline
    path = env("DTEK_GH_TOKEN_FILE", "/secrets/bridge_ping_token.txt")
    return Path(path).read_text(encoding="utf-8").strip()


# ---------------------------------------------------------------- cycle
def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def schedule_signature(sched: dict) -> str:
    payload = {k: sched.get(k) for k in ("groups", "time_type", "time_zone", "today_date", "dtek_updated")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def cycle(token: str, dry_run: bool) -> None:
    html = load_page_browser()
    if not scraper.process_html(html):
        log("no new schedule on the page: out/ untouched, nothing to publish")
        return
    sched = json.loads((OUT / "schedule.json").read_text(encoding="utf-8"))
    sig = schedule_signature(sched)
    state_path = Path(env("DTEK_STATE", "/data/state.json"))
    state = load_state(state_path)
    changed = sig != state.get("sig")
    age = time.time() - float(state.get("last_publish_ts") or 0)
    why = "changed" if changed else ("heartbeat" if age >= HEARTBEAT else None)
    if why is None:
        log(f"schedule unchanged ({sched['dtek_updated']}), heartbeat in {int(HEARTBEAT - age)} s")
        return
    if dry_run:
        log(f"DRY RUN: would publish ({why}) {sched['today_date']} dtek {sched['dtek_updated']}")
        return
    repo, branch, base = REPO, BRANCH, BASE_BRANCH
    if branch_commits(repo, branch, token) > MAX_COMMITS:
        recreate_branch(repo, branch, base, token)
    msg = f"schedule {sched['today_date']} dtek {sched['dtek_updated']} ({why}, browser fetcher)"
    if all(put_file(repo, branch, f"out/{name}", OUT / name, token, msg) for name in FILES):
        state.update(sig=sig, last_publish_ts=time.time(), dtek_updated=sched["dtek_updated"])
        state_path.write_text(json.dumps(state), encoding="utf-8")
        log(f"published ({why}): {len(sched['groups'])} groups, dtek {sched['dtek_updated']} -> {repo}:{branch}")
    else:
        raise RuntimeError("publish failed, will retry next cycle")


def main() -> None:
    global REPO, BRANCH, BASE_BRANCH, HEARTBEAT, MAX_COMMITS
    REPO = env("DTEK_REPO", "PLNB1038/dtek-krem-bridge")
    BRANCH = env("DTEK_BRANCH", "data")
    BASE_BRANCH = env("DTEK_BASE_BRANCH", "main")
    interval = float(env("DTEK_INTERVAL_SEC", "900"))
    HEARTBEAT = float(env("DTEK_HEARTBEAT_SEC", "2700"))
    MAX_COMMITS = int(env("DTEK_MAX_COMMITS", "300"))
    dry_run = os.environ.get("DTEK_DRY_RUN", "").strip() == "1"
    token = "" if dry_run else read_token()
    log(f"fetcher start: repo={REPO}:{BRANCH} interval={interval:.0f}s heartbeat={HEARTBEAT:.0f}s "
        f"dry_run={dry_run} once={os.environ.get('DTEK_ONCE', '').strip() == '1'}")
    while True:
        t0 = time.time()
        try:
            cycle(token, dry_run)
        except Exception as e:
            log(f"cycle failed: {type(e).__name__}: {str(e)[:200]}")
        if os.environ.get("DTEK_ONCE", "").strip() == "1":
            return
        time.sleep(max(30.0, interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
