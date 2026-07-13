# Jira Release → Google Calendar Sync

Reads the versions (releases) of one or more **Jira Cloud** projects and creates/updates
events in the **Google Calendar** of a list of people (same Google Workspace).

For each **unreleased** version that **has a release date**, **two events** are created on
the send day — one from **09:00 to 10:00** and another from **17:00 to 18:00** — each
with the **version name** and the **date**, and a reminder at its start.

**Send day depends on the version name:** if the name contains `central` or `boh`
(case-insensitive), the events are placed **7 days before** the release date (Release Notes
go out ahead of production). Otherwise the events are placed **on the release date** itself.
The event description always shows the actual production/release date.

Designed to run unattended on a server/cron — idempotent (no duplicate events) and it
updates automatically if the version date changes in Jira.

## How it works

- Reads `GET /rest/api/3/project/{key}/versions` from Jira Cloud (basic auth: email + API token).
- Filters versions with `released=false`, `archived=false`, and a `releaseDate`.
- For each email in the list, it impersonates the user (domain-wide delegation) and
  creates/updates the **two events** (morning and afternoon). The event↔version link is
  stored in `extendedProperties.private` (`jiraVersionId` + `slot`), so running daily does
  not create duplicates and each slot is updated independently.
- **Released version or no date:** the already-created event is **kept as is** (not deleted).

## 1. Jira token

Create an API token at https://id.atlassian.com/manage-profile/security/api-tokens and use
it in `JIRA_API_TOKEN`, together with the account email in `JIRA_EMAIL`.

## 2. Service Account + Domain-Wide Delegation (Google)

1. In the **Google Cloud Console**, create a project and enable the **Google Calendar API**.
2. Create a **Service Account** and generate a **JSON key** → save it as `service-account.json`.
3. On the service account, enable **"Enable Google Workspace Domain-wide Delegation"** and
   note the **Client ID** (numeric).
4. In the Workspace **Admin Console** (you are an admin):
   **Security → Access and data control → API controls → Domain-wide delegation**.
5. Add the service account's **Client ID** with the scope:
   ```
   https://www.googleapis.com/auth/calendar
   ```
6. Every email in `CALENDAR_EMAILS` must belong to the Workspace domain.

> Important: the service account will be able to write to those users' calendars.
> Restrict the scope to `calendar` (as above) and store the JSON key securely.

## 3. Install and run

```bash
pip install -r requirements.txt
cp .env.example .env   # fill in the values
set -a && . ./.env && set +a   # load the variables
python3 sync.py
```

## 4. Schedule (daily cron, e.g. 6 AM)

```cron
0 6 * * * cd /path/jira-release-sync && set -a && . ./.env && set +a && /usr/bin/python3 sync.py >> sync.log 2>&1
```

On Lambda/Cloud, use the same environment variables, deploy the `service-account.json`
(or store the JSON in a secrets manager and point `GOOGLE_SA_FILE` to it) and trigger it
with a scheduler (EventBridge / Cloud Scheduler).

## Quick tweaks

- Lead-time rule: edit `LEAD_TIME_KEYWORDS` (which version names get advance notice) and
  `LEAD_DAYS_AHEAD` (how many days before, default 7) at the top of `sync.py`.
- Times of the two events: edit `EVENT_SLOTS` at the top of `sync.py` (start/end hour of
  each one). To add/remove a time, just edit that list.
- Want an email alert too? Replace `"popup"` with `"email"` in `REMINDER_OVERRIDES`.
- Behavior for released versions: it currently keeps the event; easy to change to delete.
