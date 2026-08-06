#!/usr/bin/env python3
"""
simaster-watcher (Playwright fallback)
---------------------------------------
Use this instead of check_simaster.py if the course-offering table is
populated via client-side JS (fetch/XHR you couldn't easily identify).
This drives a real headless Chromium, logs in through the CAS form,
navigates to the target page, waits for the table to actually render,
then scrapes the DOM.

Env vars: same as check_simaster.py
  SIMASTER_USERNAME, SIMASTER_PASSWORD, SIMASTER_TARGET_URL, NTFY_TOPIC

Extra local setup (not needed in the GitHub Actions version, that's handled
in the workflow file):
  pip install playwright beautifulsoup4 requests
  playwright install --with-deps chromium
"""

import os
import sys
import json
import hashlib

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

SNAPSHOT_PATH = os.path.join(os.path.dirname(__file__), "data", "last_snapshot.json")
DEBUG_DUMP_PATH = os.path.join(os.path.dirname(__file__), "data", "debug_dump.html")


def login_and_fetch_html(target_url: str, username: str, password: str) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # Navigating to the target URL while logged out should bounce us to CAS
        page.goto(target_url, wait_until="networkidle")

        if "sso.ugm.ac.id/cas/login" in page.url:
            page.fill("input[name='username']", username)
            page.fill("input[name='password']", password)
            page.click("button[type='submit'], input[type='submit']")
            page.wait_for_load_state("networkidle")

        if "sso.ugm.ac.id/cas/login" in page.url:
            browser.close()
            raise RuntimeError(
                "Still on the CAS login page after submitting — check credentials, "
                "or CAS may have shown an extra prompt (captcha/2FA)."
            )

        # If login redirected us somewhere generic, navigate to the real target again
        if page.url.rstrip("/") != target_url.rstrip("/"):
            page.goto(target_url, wait_until="networkidle")

        # Give client-side rendering a moment; adjust selector below once you
        # know the real DOM — waiting on "table" is a reasonable generic bet.
        try:
            page.wait_for_selector("table", timeout=15000)
        except Exception:
            pass  # fall through; parse_courses() will raise a clearer error

        html = page.content()
        browser.close()
        return html


def parse_courses(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    if not tables:
        raise RuntimeError(
            "No <table> found after JS render either. The data may be in a "
            "non-table layout (divs/cards) — dump html to a file locally and "
            "send it over so the parser can target the right elements."
        )

    table = max(tables, key=lambda t: len(t.find_all("tr")))

    rows = []
    for tr in table.find_all("tr"):
        cells = [td.get_text(strip=True) for td in tr.find_all(["td", "th"])]
        cells = [c for c in cells if c]
        if len(cells) >= 3:
            rows.append(cells)

    if rows and not any(ch.isdigit() for ch in "".join(rows[0])):
        rows = rows[1:]

    courses = []
    for cells in rows:
        course_id = hashlib.sha1("|".join(cells).encode("utf-8")).hexdigest()[:12]
        courses.append({"id": course_id, "fields": cells})
    return courses


def load_previous_snapshot() -> dict:
    if not os.path.exists(SNAPSHOT_PATH):
        return {}
    with open(SNAPSHOT_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_snapshot(courses: list[dict]) -> None:
    os.makedirs(os.path.dirname(SNAPSHOT_PATH), exist_ok=True)
    data = {c["id"]: c["fields"] for c in courses}
    with open(SNAPSHOT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def notify_ntfy(topic: str, title: str, message: str) -> None:
    requests.post(
        f"https://ntfy.sh/{topic}",
        data=message.encode("utf-8"),
        headers={"Title": title, "Priority": "high", "Tags": "books"},
        timeout=15,
    )


def main() -> int:
    username = os.environ.get("SIMASTER_USERNAME")
    password = os.environ.get("SIMASTER_PASSWORD")
    target_url = os.environ.get("SIMASTER_TARGET_URL")
    ntfy_topic = os.environ.get("NTFY_TOPIC")

    missing = [n for n, v in [
        ("SIMASTER_USERNAME", username),
        ("SIMASTER_PASSWORD", password),
        ("SIMASTER_TARGET_URL", target_url),
        ("NTFY_TOPIC", ntfy_topic),
    ] if not v]
    if missing:
        print(f"Missing required env vars: {', '.join(missing)}", file=sys.stderr)
        return 1

    print("Launching headless browser, logging in, rendering page...")
    html = login_and_fetch_html(target_url, username, password)

    print("Parsing courses...")
    current = parse_courses(html)
    print(f"Found {len(current)} rows.")

    previous = load_previous_snapshot()
    is_first_run = len(previous) == 0
    new_courses = [c for c in current if c["id"] not in previous]

    save_snapshot(current)

    if is_first_run:
        print("First run — snapshot saved, no notification sent.")
        return 0

    if new_courses:
        print(f"{len(new_courses)} new entries detected.")
        lines = ["Mata kuliah ditawarkan baru terdeteksi:"]
        for c in new_courses[:10]:
            lines.append(" • " + " | ".join(c["fields"][:4]))
        if len(new_courses) > 10:
            lines.append(f"...dan {len(new_courses) - 10} lainnya")
        notify_ntfy(ntfy_topic, "SIMASTER: MK Ditawarkan Update", "\n".join(lines))
        print("Notification sent.")
    else:
        print("No changes.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
