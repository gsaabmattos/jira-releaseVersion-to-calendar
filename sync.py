#!/usr/bin/env python3
"""
Sync the versions (releases) of one or more Jira Cloud projects to the Google
Calendars of a list of people.

For each UNRELEASED version that has a releaseDate, two events are created on the
release day (morning and afternoon) in each listed user's calendar, each with a
reminder at its start. The operation is idempotent: running daily does not
duplicate events, and if a version's date changes in Jira, the events are updated.

Behavior decisions (as agreed):
- Version marked as 'released' or with no date: the existing event is KEPT as is.
- Google auth: Service Account with domain-wide delegation (impersonation).
- Two events per version: 09:00-10:00 and 17:00-18:00, each with a start reminder.
"""

import os
import sys
import datetime as dt

import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# ---------------------------------------------------------------------------
# Configuration (via environment variables)
# ---------------------------------------------------------------------------

JIRA_BASE_URL = os.environ["JIRA_BASE_URL"].rstrip("/")      # e.g. https://yourcompany.atlassian.net
JIRA_EMAIL = os.environ["JIRA_EMAIL"]                         # email of the account that created the API token
JIRA_API_TOKEN = os.environ["JIRA_API_TOKEN"]                # Jira API token
JIRA_PROJECT_KEYS = [p.strip() for p in os.environ["JIRA_PROJECT_KEYS"].split(",") if p.strip()]

# Path to the service account JSON key
GOOGLE_SA_FILE = os.environ.get("GOOGLE_SA_FILE", "service-account.json")

# Emails that should receive the calendar events (comma-separated)
CALENDAR_EMAILS = [e.strip() for e in os.environ["CALENDAR_EMAILS"].split(",") if e.strip()]

# Time zone used for the events / reminders
TIMEZONE = os.environ.get("TIMEZONE", "America/Sao_Paulo")

# Two events are created per version on the release day: one in the morning and
# one in the afternoon. Each has a reminder at its own start (minutes=0), which
# the Google API accepts (reminder is "minutes before start", 0 to 40320, positive).
#
# Each slot: (stable_key, start_hour, end_hour). The key is stored in
# extendedProperties so we can locate/update the right event without duplicating.
EVENT_SLOTS = [
    {"key": "morning", "start_hour": 9,  "end_hour": 10},   # 09:00-10:00
    {"key": "evening", "start_hour": 17, "end_hour": 18},   # 17:00-18:00
]

# Reminder at the start of each event.
REMINDER_OVERRIDES = [
    {"method": "popup", "minutes": 0},
]

# Lead time: some products send the Release Notes ahead of the production date.
# If a version name contains any of these keywords (case-insensitive), the event
# is created LEAD_DAYS_AHEAD days before the release date. Otherwise the event is
# created on the release date itself.
LEAD_TIME_KEYWORDS = ["central", "boh"]
LEAD_DAYS_AHEAD = 7

SCOPES = ["https://www.googleapis.com/auth/calendar"]

# Tag used to mark/find our events via extendedProperties
APP_TAG = "jira-release-sync"


# ---------------------------------------------------------------------------
# Jira
# ---------------------------------------------------------------------------

def fetch_jira_versions(project_key):
    """Return the versions of a Jira Cloud project."""
    url = f"{JIRA_BASE_URL}/rest/api/3/project/{project_key}/versions"
    resp = requests.get(
        url,
        auth=(JIRA_EMAIL, JIRA_API_TOKEN),
        headers={"Accept": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def relevant_versions():
    """Versions across all projects that should become events:
    not released, not archived, and with a releaseDate."""
    out = []
    for key in JIRA_PROJECT_KEYS:
        for v in fetch_jira_versions(key):
            if v.get("released"):
                continue
            if v.get("archived"):
                continue
            if not v.get("releaseDate"):
                continue
            out.append({
                "id": str(v["id"]),
                "name": v["name"],
                "project": key,
                "release_date": v["releaseDate"],  # YYYY-MM-DD format
                "description": v.get("description", ""),
            })
    return out


# ---------------------------------------------------------------------------
# Google Calendar
# ---------------------------------------------------------------------------

def calendar_service_for(user_email):
    """Build a Calendar client impersonating the user (domain-wide delegation)."""
    creds = service_account.Credentials.from_service_account_file(
        GOOGLE_SA_FILE, scopes=SCOPES, subject=user_email
    )
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def event_date(version):
    """Return the date on which the event should be placed.

    If the version name contains any LEAD_TIME_KEYWORDS (case-insensitive), the
    event is placed LEAD_DAYS_AHEAD days before the release date; otherwise it is
    placed on the release date itself.
    """
    release_day = dt.date.fromisoformat(version["release_date"])
    name = version["name"].lower()
    if any(keyword in name for keyword in LEAD_TIME_KEYWORDS):
        return release_day - dt.timedelta(days=LEAD_DAYS_AHEAD)
    return release_day


def build_event(version, slot):
    """Build the body of a single event (one slot: morning or afternoon) for a version."""
    day = event_date(version)
    start_dt = dt.datetime(day.year, day.month, day.day, slot["start_hour"], 0)
    end_dt = dt.datetime(day.year, day.month, day.day, slot["end_hour"], 0)
    title = f"Release Notes: {version['name']} ({version['project']})"

    desc_parts = [
        f"Send Release Notes for version {version['name']} of project {version['project']}.",
        f"Production/release date: {version['release_date']}",
        f"Jira version ID: {version['id']}",
    ]
    if version["description"]:
        desc_parts.append("")
        desc_parts.append(version["description"])
    desc_parts.append("")
    desc_parts.append(f"[{APP_TAG}] event generated automatically from Jira.")

    return {
        "summary": title,
        "description": "\n".join(desc_parts),
        "start": {"dateTime": start_dt.isoformat(), "timeZone": TIMEZONE},
        "end": {"dateTime": end_dt.isoformat(), "timeZone": TIMEZONE},
        "reminders": {"useDefault": False, "overrides": REMINDER_OVERRIDES},
        "transparency": "transparent",  # does not mark the person as busy
        "extendedProperties": {
            "private": {
                "app": APP_TAG,
                "jiraVersionId": version["id"],
                "jiraProject": version["project"],
                "slot": slot["key"],
            }
        },
    }


def find_existing_event(service, calendar_id, version_id, slot_key):
    """Look up the event already created for this version+slot (via extendedProperties)."""
    try:
        resp = service.events().list(
            calendarId=calendar_id,
            privateExtendedProperty=[
                f"app={APP_TAG}",
                f"jiraVersionId={version_id}",
                f"slot={slot_key}",
            ],
            showDeleted=False,
            singleEvents=True,
            maxResults=5,
        ).execute()
    except HttpError as e:
        print(f"  ! error listing events in {calendar_id}: {e}", file=sys.stderr)
        return None
    items = resp.get("items", [])
    return items[0] if items else None


def _same_instant(a, b):
    """Compare two ISO dateTimes, tolerating format/offset differences."""
    if not a or not b:
        return a == b
    try:
        da = dt.datetime.fromisoformat(a)
        db = dt.datetime.fromisoformat(b)
        # If one has tz info and the other doesn't, compare wall-clock fields only.
        if (da.tzinfo is None) != (db.tzinfo is None):
            return da.replace(tzinfo=None) == db.replace(tzinfo=None)
        return da == db
    except ValueError:
        return a == b


def needs_update(existing, desired):
    """Check whether the existing event differs from the desired one (date/time or title)."""
    if existing.get("summary") != desired["summary"]:
        return True
    if not _same_instant(existing.get("start", {}).get("dateTime"),
                         desired["start"]["dateTime"]):
        return True
    if not _same_instant(existing.get("end", {}).get("dateTime"),
                         desired["end"]["dateTime"]):
        return True
    return False


def sync_user(user_email, versions):
    service = calendar_service_for(user_email)
    calendar_id = "primary"  # primary calendar of the impersonated user
    created = updated = unchanged = 0

    for version in versions:
        for slot in EVENT_SLOTS:
            desired = build_event(version, slot)
            existing = find_existing_event(
                service, calendar_id, version["id"], slot["key"]
            )

            if existing is None:
                service.events().insert(calendarId=calendar_id, body=desired).execute()
                created += 1
            elif needs_update(existing, desired):
                service.events().update(
                    calendarId=calendar_id, eventId=existing["id"], body=desired
                ).execute()
                updated += 1
            else:
                unchanged += 1

    print(f"[{user_email}] created={created} updated={updated} unchanged={unchanged}")


def main():
    versions = relevant_versions()
    print(f"{len(versions)} relevant version(s) in Jira: "
          + ", ".join(f"{v['name']}@{v['release_date']}" for v in versions))

    if not versions:
        print("Nothing to sync.")
        return

    for email in CALENDAR_EMAILS:
        try:
            sync_user(email, versions)
        except Exception as e:  # noqa: BLE001 - don't let one user break the rest
            print(f"[{email}] FAILED: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
