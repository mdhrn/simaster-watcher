#!/usr/bin/env python3
"""
simaster-watcher
-----------------
Logs into SIMASTER UGM via CAS SSO, scrapes the "Mata Kuliah Ditawarkan" page,
diffs it against the last saved snapshot, and pushes a phone notification
(via ntfy.sh) when new course offerings appear.

Env vars required (set as GitHub Actions secrets, or export locally to test):
  SIMASTER_USERNAME   - your UGM ID
  SIMASTER_PASSWORD   - your SIMASTER/SSO password
  SIMASTER_TARGET_URL - full URL of the "mata kuliah ditawarkan" page
                         (see README for how to find this)
  NTFY_TOPIC          - a hard-to-guess topic name, e.g. "vayu-mkditawarkan-x7k2"

Run:  python check_simaster.py
"""

import os
import sys
import json
import hashlib
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

CAS_LOGIN_URL = "https://sso.ugm.ac.id/cas/login"
SNAPSHOT_PATH = os.path.join(os.path.dirname(__file__), "data", "last_snapshot.json")

# Standard browser-ish UA; some campus WAFs block bare python-requests UA
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}


def cas_login(session: requests.Session, service_url: str, username: str, password: str) -> requests.Response:
    """Perform a JASIG/Apereo CAS form login and land back on the service URL."""
    resp = session.get(CAS_LOGIN_URL, params={"service": service_url}, headers=HEADERS)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    form = soup.find("form")
    if form is None:
        raise RuntimeError("Could not find CAS login form — page structure may have changed.")

    payload = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if name:
            payload[name] = inp.get("value", "")

    payload["username"] = username
    payload["password"] = password

    action = form.get("action") or resp.url
    action_url = urljoin(resp.url, action)

    login_resp = session.post(action_url, data=payload, headers=HEADERS)
    login_resp.raise_for_status()

    if "cas/login" in login_resp.url:
        raise RuntimeError(
            "CAS login did not redirect away from the login page — "
            "check username/password, or CAS may be asking for something extra (captcha/2FA)."
        )

    return login_resp


def fetch_course_page(session: requests.Session, target_url: str) -> str:
    resp = session.get(target_url, headers=HEADERS)
    resp.raise_for_status()
    return resp.text


def parse_courses(html: str) -> list[dict]:
    """
    Parse the offered-courses table.

    NOTE: I don't have visibility into the authenticated page's exact HTML,
    so this parses generically (first <table> with more than a couple of
    columns) and normalizes each row into a dict keyed by column index.
    After your first successful login, inspect data/last_snapshot.json and
    adjust the column mapping below (kode/nama/kelas/sks) to match reality.
    """
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    if not tables:
        raise RuntimeError("No <table> found on the target page — did login actually succeed? "
                            "Dump the HTML to debug (see README).")

    # Heuristic: pick the table with the most rows — usually the data table
    table = max(tables, key=lambda t: len(t.find_all("tr")))

    rows = []
    for tr in table.find_all("tr"):
        cells = [td.get_text(strip=True) for td in tr.find_all(["td", "th"])]
        cells = [c for c in cells if c]  # drop empty cells
        if len(cells) >= 3:
            rows.append(cells)

    # Drop a likely header row (first row) if it doesn't look numeric/coded
    if rows and not any(ch.isdigit() for ch in "".join(rows[0])):
        rows = rows[1:]

    courses = []
    for cells in rows:
        key_source = "|".join(cells)
        course_id = hashlib.sha1(key_source.encode("utf-8")).hexdigest()[:12]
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

    session = requests.Session()

    print("Logging in via CAS...")
    cas_login(session, target_url, username, password)

    print("Fetching course-offering page...")
    html = fetch_course_page(session, target_url)

    print("Parsing courses...")
    current = parse_courses(html)
    print(f"Found {len(current)} rows.")

    previous = load_previous_snapshot()
    is_first_run = len(previous) == 0

    new_courses = [c for c in current if c["id"] not in previous]

    save_snapshot(current)

    if is_first_run:
        print("First run — snapshot saved, no notification sent (nothing to diff against yet).")
        return 0

    if new_courses:
        print(f"{len(new_courses)} new entr{'y' if len(new_courses)==1 else 'ies'} detected.")
        lines = ["Mata kuliah ditawarkan baru terdeteksi:"]
        for c in new_courses[:10]:  # cap message length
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