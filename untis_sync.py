#!/usr/bin/env python3
"""
untis_sync.py – trägt pro Schultag einen Termin "Schule" (Beginn bis Schluss) in Google Kalender ein.

Ablauf:
  1. Login bei WebUntis über die JSON-RPC-API (/WebUntis/jsonrpc.do)
  2. getTimetable für den eigenen Benutzer; entfallene Stunden (code == "cancelled") werden ignoriert
  3. Pro Tag: erste Stunde Beginn -> letzte Stunde Ende. Tag ohne stattfindende Stunden = kein Termin.
  4. Prüfungen (Test/Schularbeit) über /WebUntis/api/exams holen und als Notiz in die Beschreibung
  5. Abgleich mit dem Zielkalender (extendedProperties.private.untissync) -> create/update/delete
"""
import datetime as dt
import hashlib
import json
import sys
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
CREDENTIALS_FILE = BASE_DIR / "credentials.json"
TOKEN_FILE = BASE_DIR / "token.json"
SCOPES = ["https://www.googleapis.com/auth/calendar"]
TAG = "untissync"

# Fallback, falls die Exam-API nichts liefert: Stichwörter in den Stunden-Infos
EXAM_WORDS = ("schularbeit", "test", "prüfung", "pruefung", "klausur", "lzk", "sa ")


# ---------------------------------------------------------------- WebUntis --
class Untis:
    def __init__(self, server, school, user, password):
        # tolerant gegenüber "https://host/WebUntis/..." in der Config
        host = server.split("://", 1)[-1].split("/", 1)[0].strip()
        self.base = f"https://{host}/WebUntis"
        self.school, self.user, self.password = school, user, password
        self.http = requests.Session()          # hält das JSESSIONID-Cookie
        self.person = None

    def _rpc(self, method, params=None):
        payload = {"id": "1", "jsonrpc": "2.0", "method": method, "params": params or {}}
        r = self.http.post(f"{self.base}/jsonrpc.do", params={"school": self.school},
                           json=payload, timeout=20)
        r.raise_for_status()
        data = r.json()
        if "error" in data:
            raise RuntimeError(f"WebUntis {method}: {data['error']}")
        return data["result"]

    def login(self):
        res = self._rpc("authenticate", {"user": self.user, "password": self.password,
                                         "client": "untis-gcal-sync"})
        self.person = {"type": res["personType"], "id": res["personId"]}

    def logout(self):
        try:
            self._rpc("logout")
        except Exception:
            pass

    def timetable(self, start, end):
        return self._rpc("getTimetable", {"options": {
            "element": self.person,
            "startDate": int(start.strftime("%Y%m%d")),
            "endDate": int(end.strftime("%Y%m%d")),
            "showInfo": True, "showSubstText": True, "showLsText": True,
            "subjectFields": ["name", "longname"],
        }})

    def exams(self, start, end):
        """REST-Endpunkt der Web-Oberfläche. Braucht ein Bearer-Token aus der laufenden Sitzung."""
        try:
            tok = self.http.get(f"{self.base}/api/token/new", timeout=20)
            tok.raise_for_status()
            r = self.http.get(f"{self.base}/api/exams", timeout=20,
                              headers={"Authorization": f"Bearer {tok.text.strip()}"},
                              params={"studentId": self.person["id"], "klasseId": -1,
                                      "startDate": start.strftime("%Y%m%d"),
                                      "endDate": end.strftime("%Y%m%d"), "withGrades": "false"})
            r.raise_for_status()
            return r.json().get("data", {}).get("exams", [])
        except Exception as e:
            print(f"Hinweis: Prüfungen über API nicht abrufbar ({e}), nutze Stichwortsuche.",
                  file=sys.stderr)
            return []


def untis_dt(date_int, time_int, tz):
    """20261214, 750 -> 2026-12-14 07:50 (Untis: Datum YYYYMMDD, Zeit HHMM als int)."""
    d = dt.datetime.strptime(str(date_int), "%Y%m%d")
    return d.replace(hour=time_int // 100, minute=time_int % 100, tzinfo=tz)


def hhmm(t):
    return f"{t // 100:02d}:{t % 100:02d}"


# ------------------------------------------------------------ Tage bauen --
def build_days(periods, exams, tz):
    days = defaultdict(lambda: {"start": None, "end": None, "notes": []})

    for p in periods:
        if p.get("code") == "cancelled":
            continue                                   # Entfall = frei
        d = days[p["date"]]
        s, e = untis_dt(p["date"], p["startTime"], tz), untis_dt(p["date"], p["endTime"], tz)
        d["start"] = s if d["start"] is None else min(d["start"], s)
        d["end"] = e if d["end"] is None else max(d["end"], e)

        # Fallback-Erkennung, nur wenn die Exam-API leer war
        if not exams:
            text = " ".join(x for x in (p.get("lstext"), p.get("info"), p.get("substText")) if x)
            if any(w in (text.lower() + " ") for w in EXAM_WORDS):
                subj = ", ".join(s.get("name", "") for s in p.get("su", []))
                d["notes"].append(f"{hhmm(p['startTime'])} {subj}: {text}".strip())

    for ex in exams:
        if ex["examDate"] not in days:
            continue                                   # Prüfung an einem freien Tag -> ignorieren
        typ = ex.get("examType") or "Prüfung"
        subj = ex.get("subject") or ""
        name = ex.get("name") or ""
        extra = ex.get("text") or ""
        line = f"{hhmm(ex['startTime'])}–{hhmm(ex['endTime'])} {typ} {subj}"
        line += "".join(f" – {x}" for x in (name, extra) if x and x != subj)
        days[ex["examDate"]]["notes"].append(line.strip())

    return {k: v for k, v in days.items() if v["start"]}


def to_event(date_int, day, cfg):
    ev = {
        "summary": cfg.get("event_title", "Schule"),
        "description": "\n".join(dict.fromkeys(day["notes"])),   # Duplikate raus, Reihenfolge bleibt
        "start": {"dateTime": day["start"].isoformat(), "timeZone": cfg["timezone"]},
        "end": {"dateTime": day["end"].isoformat(), "timeZone": cfg["timezone"]},
        "reminders": {"useDefault": False, "overrides": []},
    }
    key = str(date_int)
    digest = hashlib.sha1(json.dumps(ev, sort_keys=True).encode()).hexdigest()[:16]
    ev["extendedProperties"] = {"private": {TAG: "1", "untiskey": key, "untishash": digest}}
    return key, ev


# ------------------------------------------------------------------ Google --
def google_service():
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN_FILE.write_text(creds.to_json())
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def get_or_create_calendar(svc, name, tz):
    page = None
    while True:
        res = svc.calendarList().list(pageToken=page).execute()
        for c in res.get("items", []):
            if c.get("summary") == name:
                return c["id"]
        page = res.get("nextPageToken")
        if not page:
            break
    cal = svc.calendars().insert(body={"summary": name, "timeZone": tz}).execute()
    print(f"Kalender '{name}' angelegt.")
    return cal["id"]


def existing_events(svc, cal_id, t_min, t_max):
    events, page = {}, None
    while True:
        res = svc.events().list(
            calendarId=cal_id, timeMin=t_min.isoformat(), timeMax=t_max.isoformat(),
            privateExtendedProperty=f"{TAG}=1", singleEvents=True,
            maxResults=2500, pageToken=page).execute()
        for e in res.get("items", []):
            key = e.get("extendedProperties", {}).get("private", {}).get("untiskey")
            if key:
                events[key] = e
        page = res.get("nextPageToken")
        if not page:
            return events


# -------------------------------------------------------------------- main --
def main():
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    cfg.setdefault("timezone", "Europe/Vienna")
    tz = ZoneInfo(cfg["timezone"])

    today = dt.datetime.now(tz).date()
    start = today - dt.timedelta(days=cfg.get("days_back", 1))
    end = today + dt.timedelta(days=cfg.get("days_ahead", 21))

    u = Untis(cfg["server"], cfg["school"], cfg["username"], cfg["password"])
    u.login()
    try:
        periods = u.timetable(start, end)
        exams = u.exams(start, end)
    finally:
        u.logout()

    wanted = dict(to_event(k, v, cfg) for k, v in build_days(periods, exams, tz).items())

    svc = google_service()
    cal_id = get_or_create_calendar(svc, cfg.get("calendar_name", "Stundenplan"), cfg["timezone"])
    t_min = dt.datetime.combine(start, dt.time.min, tz)
    t_max = dt.datetime.combine(end + dt.timedelta(days=1), dt.time.min, tz)
    have = existing_events(svc, cal_id, t_min, t_max)

    created = updated = deleted = 0
    for key, ev in wanted.items():
        old = have.pop(key, None)
        if old is None:
            svc.events().insert(calendarId=cal_id, body=ev).execute()
            created += 1
        elif old["extendedProperties"]["private"].get("untishash") != ev["extendedProperties"]["private"]["untishash"]:
            svc.events().update(calendarId=cal_id, eventId=old["id"], body=ev).execute()
            updated += 1
    for old in have.values():          # Tag ist jetzt komplett frei
        svc.events().delete(calendarId=cal_id, eventId=old["id"]).execute()
        deleted += 1

    print(f"{dt.datetime.now(tz):%Y-%m-%d %H:%M} | {start}..{end} | "
          f"+{created} ~{updated} -{deleted} ({len(wanted)} Schultage)")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Fehler: {e}", file=sys.stderr)
        sys.exit(1)
