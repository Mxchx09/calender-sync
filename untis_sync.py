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
        "colorId": str(cfg.get("colors", {}).get("school", 9)),     # Heidelbeere
    }
    key = str(date_int)
    digest = hashlib.sha1(json.dumps(ev, sort_keys=True).encode()).hexdigest()[:16]
    ev["extendedProperties"] = {"private": {TAG: "1", "untiskey": key, "untishash": digest}}
    return key, ev


# --------------------------------------------------------- ÖBB Scotty --
class Scotty:
    """ÖBB-Fahrplanauskunft über den HAFAS-mgate-Endpunkt (inoffiziell, wie die Scotty-Webapp)."""
    URL = "https://fahrplan.oebb.at/bin/mgate.exe"
    HEAD = {"id": "1", "ver": "1.67", "lang": "deu", "formatted": False,
            "auth": {"type": "AID", "aid": "OWDL4fE4ixNiPBBm"},
            "client": {"id": "OEBB", "type": "WEB", "name": "webapp", "l": "vs_webapp"}}
    TRAIN_CLS = 1 | 2 | 4 | 8 | 16   # Railjet/ICE, IC/EC, D/Nacht, Regional (REX/R), S-Bahn

    def __init__(self):
        self.http = requests.Session()
        self.http.headers["User-Agent"] = "Mozilla/5.0 (untis-sync)"

    def _call(self, meth, req):
        body = dict(self.HEAD, svcReqL=[{"meth": meth, "req": req}])
        r = self.http.post(self.URL, json=body, timeout=10)
        r.raise_for_status()
        res = r.json()["svcResL"][0]
        if res.get("err", "OK") != "OK":
            raise RuntimeError(f"Scotty {meth}: {res.get('err')} {res.get('errTxt', '')}")
        return res["res"]

    def location(self, name):
        locs = self._call("LocMatch", {"input": {"field": "S", "maxLoc": 1,
                                                 "loc": {"name": name, "type": "ALL"}}})["match"]["locL"]
        if not locs:
            raise RuntimeError(f"Scotty: Ort '{name}' nicht gefunden")
        return locs[0]   # enthält 'lid' (für TripSearch) und 'name'

    def trips(self, frm, to, when: dt.datetime, count=6):
        return self._call("TripSearch", {
            "depLocL": [{"lid": frm["lid"]}], "arrLocL": [{"lid": to["lid"]}],
            "outDate": when.strftime("%Y%m%d"), "outTime": when.strftime("%H%M%S"),
            "outFrwd": True, "numF": count, "maxChg": -1, "minChgTime": -1,
            "getPasslist": False, "getPolyline": False, "getTariff": False,
            "jnyFltrL": [{"type": "PROD", "mode": "INC", "value": "1023"}],
        })


def hafas_time(date_str, t, tz):
    """HAFAS-Zeit 'HHMMSS', bei Fahrten über Mitternacht mit Tagesoffset davor ('01003000')."""
    if not t:
        return None
    t = t.zfill(6)
    day, hms = int(t[:-6] or 0), t[-6:]
    base = dt.datetime.strptime(date_str + hms, "%Y%m%d%H%M%S").replace(tzinfo=tz)
    return base + dt.timedelta(days=day)


def parse_cons(res, tz):
    """HAFAS-Antwort -> Liste von Verbindungen {legs, dep, arr}."""
    prods = res.get("common", {}).get("prodL", [])
    locs = res.get("common", {}).get("locL", [])
    out = []
    for con in res.get("outConL", []):
        date = con["date"]
        legs = []
        for s in con.get("secL", []):
            dep, arr = s.get("dep", {}), s.get("arr", {})
            leg = {
                "type": s.get("type"),
                "dep": hafas_time(date, dep.get("dTimeR") or dep.get("dTimeS"), tz),
                "arr": hafas_time(date, arr.get("aTimeR") or arr.get("aTimeS"), tz),
                "from": locs[dep["locX"]]["name"] if "locX" in dep else "",
                "to": locs[arr["locX"]]["name"] if "locX" in arr else "",
                "platform": dep.get("dPlatfR") or dep.get("dPlatfS") or "",
            }
            if s.get("type") == "JNY":
                p = prods[s["jny"]["prodX"]]
                leg["name"] = p.get("name", "").strip()
                leg["cls"] = p.get("cls", 0)
                leg["dir"] = s["jny"].get("dirTxt", "")
            legs.append(leg)
        if legs:
            rides = [l for l in legs if l["type"] == "JNY"]
            out.append({"legs": legs, "rides": rides,
                        "dep": rides[0]["dep"] if rides else legs[0]["dep"],
                        "arr": legs[-1]["arr"]})
    return out


def best(cons):
    """Früheste Ankunft; bei Gleichstand die früher abfahrende (= nächste) Verbindung."""
    return min(cons, key=lambda c: (c["arr"], c["dep"]), default=None)


def pick_trip(res, earliest, tz):
    """Etappe 1: erstes Verkehrsmittel ist ein Zug, fährt ab 'earliest'."""
    return best([c for c in parse_cons(res, tz)
                 if c["rides"] and c["rides"][0]["cls"] & Scotty.TRAIN_CLS
                 and c["dep"] >= earliest])


def pick_last_mile(res, earliest, tz):
    """Etappe 2: beliebig (Fußweg oder Bus), Start ab 'earliest'."""
    return best([c for c in parse_cons(res, tz) if c["legs"][0]["dep"] >= earliest])


def trip_event(date_int, trip, cfg, tcfg):
    rides = [l for l in trip["legs"] if l["type"] == "JNY"]
    lines = [f"{l['dep']:%H:%M} | Gleis {l['platform']} | {l['name']}" if l["platform"]
             else f"{l['dep']:%H:%M} | {l['name']}" for l in rides]
    first = rides[0]
    ev = {
        "summary": f"{first['name']} nach {tcfg.get('title_to', 'Wörgl')}",
        "location": first["from"] + (f", Gleis {first['platform']}" if first["platform"] else ""),
        "description": "\n".join(lines),
        "start": {"dateTime": trip["dep"].isoformat(), "timeZone": cfg["timezone"]},
        "end": {"dateTime": trip["arr"].isoformat(), "timeZone": cfg["timezone"]},
        "reminders": {"useDefault": False, "overrides": []},
        "colorId": str(cfg.get("colors", {}).get("trip", 3)),       # Weintraube
    }
    key = f"trip-{date_int}"
    digest = hashlib.sha1(json.dumps(ev, sort_keys=True).encode()).hexdigest()[:16]
    ev["extendedProperties"] = {"private": {TAG: "1", "untiskey": key, "untishash": digest}}
    return key, ev


def build_trips(days, cfg, tz):
    tcfg = cfg.get("trip") or {}
    if not tcfg.get("enabled"):
        return {}
    tcfg.setdefault("min_after", 15)
    sc = Scotty()
    frm, mid = sc.location(tcfg["from"]), sc.location(tcfg["to"])
    home = sc.location(tcfg["home"]) if tcfg.get("home") else None
    print(f"Scotty: {frm['name']} -> {mid['name']}" + (f" -> {home['name']}" if home else ""))
    transfer = dt.timedelta(minutes=tcfg.get("transfer_minutes", 0))
    now = dt.datetime.now(tz)
    out = {}
    for date_int, day in days.items():
        earliest = day["end"] + dt.timedelta(minutes=tcfg["min_after"])
        if earliest < now - dt.timedelta(hours=12):
            continue                                     # alte Tage nicht mehr abfragen
        print(f"  {date_int}: Schluss {day['end']:%H:%M}, Zug ab {earliest:%H:%M} ...", end=" ", flush=True)
        try:
            trip = pick_trip(sc.trips(frm, mid, earliest, count=tcfg.get("candidates", 6)), earliest, tz)
            if not trip:
                print("kein Zug gefunden")
                continue
            msg = f"{trip['dep']:%H:%M} {trip['rides'][0]['name']}, an {trip['arr']:%H:%M}"
            walk = tcfg.get("walk_minutes")
            walk_arr = trip["arr"] + dt.timedelta(minutes=walk) if walk else None
            last = None
            if home:                                     # Etappe 2: Wörgl Hbf -> Birkenweg
                start2 = trip["arr"] + transfer
                last = pick_last_mile(sc.trips(mid, home, start2, count=4), start2, tz)
            # eigener Bus mit festem Takt (z. B. immer :25 und :55), nicht in Scotty
            bcfg = tcfg.get("bus")
            if bcfg:
                ready = trip["arr"] + dt.timedelta(minutes=bcfg.get("to_stop_minutes", 0))
                cands = [ready.replace(minute=m, second=0, microsecond=0) + dt.timedelta(hours=h)
                         for h in (0, 1, 2) for m in bcfg["minutes"]]
                bdep = min(c for c in cands if c >= ready)
                barr = bdep + dt.timedelta(minutes=bcfg.get("ride_minutes", 7))
                if not last or barr < last["arr"]:
                    leg = {"type": "JNY", "dep": bdep, "arr": barr, "from": "", "to": "",
                           "platform": "", "name": bcfg.get("name", "Bus"), "cls": 32, "dir": ""}
                    last = {"legs": [leg], "rides": [leg], "dep": bdep, "arr": barr}
            if last and (walk_arr is None or last["arr"] < walk_arr):
                trip = {"legs": trip["legs"] + last["legs"],
                        "rides": trip["rides"] + last["rides"],
                        "dep": trip["dep"], "arr": last["arr"]}
                msg += f", Bus, daheim {trip['arr']:%H:%M}"
            elif walk_arr:
                trip["arr"] = walk_arr
                msg += f", zu Fuß, daheim {trip['arr']:%H:%M}"
            print(msg)
        except Exception as e:
            print(f"Fehler: {e}")
            continue
        k, ev = trip_event(date_int, trip, cfg, tcfg)
        out[k] = ev
    return out


# ------------------------------------------------------------- EVE (iCal) --
def build_work(cfg, tz, start, end):
    """Schichten aus dem persönlichen EVE-iCal-Link (Profil -> Own iCal -> Generate iCal url)."""
    from icalendar import Calendar
    wcfg = cfg.get("work") or {}
    if not wcfg.get("enabled") or not wcfg.get("ical_url"):
        return {}
    r = requests.get(wcfg["ical_url"], timeout=20, headers={"User-Agent": "Mozilla/5.0 (untis-sync)"})
    r.raise_for_status()
    cal = Calendar.from_ical(r.content)
    out = {}
    for ve in cal.walk("VEVENT"):
        s, e = ve.decoded("DTSTART"), ve.decoded("DTEND", None)
        if not isinstance(s, dt.datetime):
            continue                                     # Ganztägige Einträge (z. B. Urlaub) überspringen
        s = s.replace(tzinfo=tz) if s.tzinfo is None else s.astimezone(tz)
        if e is None:
            e = s + ve.decoded("DURATION", dt.timedelta(hours=1))
        e = e.replace(tzinfo=tz) if e.tzinfo is None else e.astimezone(tz)
        if not (start <= s.date() <= end):
            continue
        key = f"eve-{s:%Y%m%d%H%M}"                      # Schlüssel aus der echten Schichtzeit
        info = f"Schicht laut EVE: {s:%H:%M}-{e:%H:%M}"
        s -= dt.timedelta(minutes=wcfg.get("buffer_before", 30))   # Anfahrt / Puffer
        e += dt.timedelta(minutes=wcfg.get("buffer_after", 30))    # Heimweg / Puffer
        info = "\n".join([info] + [str(x) for x in (ve.get("SUMMARY"), ve.get("DESCRIPTION")) if x])
        ev = {
            "summary": wcfg.get("title", "Arbeit"),
            "location": "",
            "description": info,
            "start": {"dateTime": s.isoformat(), "timeZone": cfg["timezone"]},
            "end": {"dateTime": e.isoformat(), "timeZone": cfg["timezone"]},
            "reminders": {"useDefault": False, "overrides": []},
            "colorId": str(cfg.get("colors", {}).get("work", 11)),  # Tomate
        }
        digest = hashlib.sha1(json.dumps(ev, sort_keys=True).encode()).hexdigest()[:16]
        ev["extendedProperties"] = {"private": {TAG: "1", "untiskey": key, "untishash": digest}}
        out[key] = ev
    print(f"EVE: {len(out)} Schichten")
    return out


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
    page, found = None, []
    while True:
        res = svc.calendarList().list(pageToken=page).execute()
        found += [c["id"] for c in res.get("items", []) if c.get("summary") == name]
        page = res.get("nextPageToken")
        if not page:
            break
    if len(found) > 1:
        print(f"Warnung: {len(found)} Kalender heißen '{name}', nutze den ersten.", file=sys.stderr)
    if found:
        return found[0]
    cal = svc.calendars().insert(body={"summary": name, "timeZone": tz}).execute()
    print(f"Kalender '{name}' angelegt.")
    return cal["id"]


def existing_events(svc, cal_id, t_min, t_max):
    """Alle eigenen Events im Zeitfenster, gruppiert nach Schlüssel.
    Liest bewusst ALLE Events des Kalenders und filtert lokal (robuster als privateExtendedProperty)."""
    events, page = defaultdict(list), None
    while True:
        res = svc.events().list(
            calendarId=cal_id, timeMin=t_min.isoformat(), timeMax=t_max.isoformat(),
            singleEvents=True, showDeleted=False, maxResults=2500, pageToken=page).execute()
        for e in res.get("items", []):
            priv = e.get("extendedProperties", {}).get("private", {})
            if priv.get(TAG) == "1" and priv.get("untiskey"):
                events[priv["untiskey"]].append(e)
        page = res.get("nextPageToken")
        if not page:
            return events


def sync_calendar(svc, cal_id, wanted, t_min, t_max):
    have = existing_events(svc, cal_id, t_min, t_max)
    created = updated = deleted = 0
    for key, ev in wanted.items():
        olds = have.pop(key, [])
        for dup in olds[1:]:                            # Duplikate aufräumen
            svc.events().delete(calendarId=cal_id, eventId=dup["id"]).execute()
            deleted += 1
        old = olds[0] if olds else None
        if old is None:
            svc.events().insert(calendarId=cal_id, body=ev).execute()
            created += 1
        elif old["extendedProperties"]["private"].get("untishash") != ev["extendedProperties"]["private"]["untishash"]:
            svc.events().update(calendarId=cal_id, eventId=old["id"], body=ev).execute()
            updated += 1
    for olds in have.values():                          # nicht mehr gültig
        for old in olds:
            svc.events().delete(calendarId=cal_id, eventId=old["id"]).execute()
            deleted += 1

    return created, updated, deleted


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

    days = build_days(periods, exams, tz)
    wanted = dict(to_event(k, v, cfg) for k, v in days.items())
    wanted.update(build_trips(days, cfg, tz))

    print("Google Kalender ...", flush=True)
    svc = google_service()
    t_min = dt.datetime.combine(start, dt.time.min, tz)
    t_max = dt.datetime.combine(end + dt.timedelta(days=1), dt.time.min, tz)

    cal_id = get_or_create_calendar(svc, cfg.get("calendar_name", "Stundenplan"), cfg["timezone"])
    c, u_, d = sync_calendar(svc, cal_id, wanted, t_min, t_max)
    print(f"Schule: +{c} ~{u_} -{d} ({len(days)} Schultage, {len(wanted) - len(days)} Heimfahrten)")

    wcfg = cfg.get("work") or {}
    if wcfg.get("enabled"):
        try:
            work = build_work(cfg, tz, start, end)
            wcal = get_or_create_calendar(svc, wcfg.get("calendar_name", "Arbeit"), cfg["timezone"])
            c, u_, d = sync_calendar(svc, wcal, work, t_min, t_max)
            print(f"Arbeit: +{c} ~{u_} -{d} ({len(work)} Schichten)")
        except Exception as e:
            print(f"EVE-Fehler: {e}", file=sys.stderr)

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Fehler: {e}", file=sys.stderr)
        sys.exit(1)
