"""Einen vorhandenen iCloud-Termin mit neu erkannten Angaben aktualisieren.

Zwei Teile:
- `compute_changes`: was am vorhandenen Termin geändert würde (Titel, Zeit, Ende, Ort,
  Hinweise) – dieselbe Rechnung für die Vorschau auf der Karte und für das Schreiben.
- `apply_to_ics`: ändert **nur diese Felder** im iCalendar-Text; alles andere
  (Kennung, Erinnerungen, Zeitzonen, unbekannte Eigenschaften) bleibt unverändert.

Verweigert wird bei Serien und bei Terminen mit Organisator oder Teilnehmern
(iCloud würde sonst Einladungs-Mails verschicken) – `UpdateRefused`.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from . import calendar_backup, formatting
from .caldav import _escape_ical_text, _fold_ical_line, _vtimezone_component
from .existing_events import location_relation
from .i18n import _

_REFUSED = {
    "RRULE": "series", "RDATE": "series", "EXRULE": "series", "RECURRENCE-ID": "series",
    "ORGANIZER": "attendees", "ATTENDEE": "attendees",
}


class UpdateRefused(Exception):
    """Der Termin lässt sich nicht sicher ändern; `code`: series | attendees | multiple | unreadable."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Snapshot:
    summary: str
    all_day: bool
    start: datetime  # naive lokale Zeit; bei ganztägig Mitternacht
    end: datetime | None  # bei ganztägig: exklusives Ende (Mitternacht des Folgetags)
    location: str
    description: str | None = None  # None = unbekannt (Vorschau aus dem Abgleich)


# ---------- Lesen ----------

def _unfold(ics: str) -> list[str]:
    lines = calendar_backup._unfold(ics)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _split(line: str) -> tuple[str, dict[str, str], str]:
    head, _sep, value = line.partition(":")
    name, *raw = head.split(";")
    params = dict(part.split("=", 1) for part in raw if "=" in part)
    return name.upper(), {key.upper(): value_ for key, value_ in params.items()}, value


def _event_span(lines: list[str]) -> tuple[int, int]:
    begins = [i for i, line in enumerate(lines) if line.upper() == "BEGIN:VEVENT"]
    if len(begins) != 1:
        raise UpdateRefused("multiple")
    ends = [i for i, line in enumerate(lines) if i > begins[0] and line.upper() == "END:VEVENT"]
    if not ends:
        raise UpdateRefused("unreadable")
    return begins[0], ends[0]


def _top_level(body: list[str]) -> list[tuple[int, str]]:
    """(Index, Eigenschaftsname) der Eigenschaften des VEVENT ohne verschachtelte Blöcke (VALARM …)."""
    result, depth = [], 0
    for index, line in enumerate(body):
        upper = line.upper()
        if upper.startswith("BEGIN:"):
            depth += 1
        elif upper.startswith("END:"):
            depth -= 1
        elif depth == 0 and ":" in line:
            result.append((index, _split(line)[0]))
    return result


def _local(value: str, params: dict[str, str], tz: str) -> tuple[datetime, bool]:
    iso = calendar_backup._ical_datetime(value, params)
    parsed = formatting.parse_event_value(iso, tz)
    if parsed is None:
        raise UpdateRefused("unreadable")
    day, moment = parsed
    return (moment or datetime.combine(day, datetime.min.time())), moment is None


def snapshot_from_ics(ics: str, tz: str) -> Snapshot:
    """Liest den Termin; verweigert Serien, Termine mit Teilnehmern und mehrteilige Termine."""
    lines = _unfold(ics)
    begin, end = _event_span(lines)
    body = lines[begin + 1:end]
    props: dict[str, tuple[dict[str, str], str]] = {}
    for index, name in _top_level(body):
        if name in _REFUSED:
            raise UpdateRefused(_REFUSED[name])
        props.setdefault(name, (_split(body[index])[1], _split(body[index])[2]))
    if "DTSTART" not in props:
        raise UpdateRefused("unreadable")
    start, all_day = _local(props["DTSTART"][1], props["DTSTART"][0], tz)
    finish = None
    if "DTEND" in props:
        finish, _ignored = _local(props["DTEND"][1], props["DTEND"][0], tz)
    elif all_day:
        finish = start + timedelta(days=1)
    return Snapshot(
        summary=calendar_backup._unescape(props.get("SUMMARY", ({}, ""))[1]),
        all_day=all_day,
        start=start,
        end=finish,
        location=calendar_backup._unescape(props.get("LOCATION", ({}, ""))[1]),
        description=calendar_backup._unescape(props.get("DESCRIPTION", ({}, ""))[1]),
    )


def snapshot_from_ref(ref: dict[str, Any], tz: str) -> Snapshot:
    """Stand des Termins zum Zeitpunkt des Abgleichs (existing_ref) – für Vorschau und Prüfung."""
    start = formatting.parse_event_value(ref.get("start"), tz)
    if start is None:
        raise UpdateRefused("unreadable")
    all_day = bool(ref.get("all_day"))
    begin = start[1] or datetime.combine(start[0], datetime.min.time())
    end = formatting.parse_event_value(ref.get("end"), tz) if ref.get("end") else None
    finish = (end[1] or datetime.combine(end[0], datetime.min.time())) if end else None
    if all_day and finish is None:
        finish = begin + timedelta(days=1)
    return Snapshot(ref.get("summary") or "", all_day, begin, finish, ref.get("location") or "", None)


def matches_snapshot(live: Snapshot, ref: dict[str, Any], tz: str) -> bool:
    """Steht der Termin in iCloud noch so da, wie ihn der Abgleich gesehen hat?"""
    try:
        before = snapshot_from_ref(ref, tz)
    except UpdateRefused:
        return False
    return (
        live.summary.strip() == before.summary.strip()
        and live.all_day == before.all_day
        and live.start.replace(second=0, microsecond=0) == before.start.replace(second=0, microsecond=0)
        and location_relation(live.location, before.location) in ("same", "neutral")
        and location_relation(before.location, live.location) in ("same", "neutral")
    )


# ---------- Rechnen ----------

def _norm(text: str) -> str:
    folded = unicodedata.normalize("NFKD", str(text or "").casefold())
    return " ".join(re.sub(r"[^a-z0-9]+", " ", folded.encode("ascii", "ignore").decode("ascii")).split())


def found_from_suggestion(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": item.get("title") or "", "start": item.get("starts_at"), "end": item.get("ends_at"),
        "location": item.get("location") or "", "notes": item.get("notes") or "",
    }


def compute_changes(found: dict[str, Any], existing: Snapshot, tz: str, default_minutes: int = 60) -> dict[str, Any]:
    """Was sich am vorhandenen Termin ändern würde (nur tatsächliche Unterschiede).

    Schlüssel: title, time {all_day, start, end}, location, notes. Leer = nichts zu tun.
    """
    changes: dict[str, Any] = {}
    title = str(found.get("title") or "").strip()
    if title and title != existing.summary.strip():
        changes["title"] = title

    start_value = str(found.get("start") or "")
    parsed = formatting.parse_event_value(start_value, tz)
    if parsed is not None:
        f_all_day = parsed[1] is None
        f_start = parsed[1] or datetime.combine(parsed[0], datetime.min.time())
        f_end = None
        if found.get("end"):
            end_parsed = formatting.parse_event_value(found["end"], tz)
            if end_parsed is not None:
                f_end = end_parsed[1] or datetime.combine(end_parsed[0], datetime.min.time())
                if f_all_day:
                    f_end += timedelta(days=1)  # Ende ist inklusive → ICS-Ende exklusiv
        if f_all_day:
            new_end = f_end or f_start + timedelta(days=1)
            if not existing.all_day or existing.start != f_start or (
                f_end is not None and existing.end is not None and existing.end != new_end
            ):
                if new_end <= f_start:
                    new_end = f_start + timedelta(days=1)
                changes["time"] = {"all_day": True, "start": f_start, "end": new_end}
        else:
            if f_end is not None:
                new_end = f_end
            elif not existing.all_day and existing.end is not None and existing.end > existing.start:
                new_end = f_start + (existing.end - existing.start)  # Dauer bleibt
            else:
                new_end = f_start + timedelta(minutes=default_minutes)
            changed = (
                existing.all_day
                or existing.start != f_start
                or (f_end is not None and existing.end != new_end)
            )
            if changed:
                if new_end < f_start:
                    raise ValueError(_("Das Terminende liegt vor dem Beginn."))
                changes["time"] = {"all_day": False, "start": f_start, "end": new_end}

    location = str(found.get("location") or "").strip()
    if location and location_relation(location, existing.location) in ("added", "detail", "different"):
        changes["location"] = location

    notes = str(found.get("notes") or "").strip()
    if notes and not (existing.description and _norm(notes) in _norm(existing.description)):
        changes["notes"] = notes
    return changes


# ---------- Schreiben ----------

def _set(body: list[str], name: str, line: str | None) -> None:
    """Eigenschaft ersetzen, einfügen oder (line=None) entfernen – nur auf oberster Ebene."""
    top = [(index, prop) for index, prop in _top_level(body) if prop == name]
    if line is None:
        for index, _prop in reversed(top):
            del body[index]
        return
    if top:
        body[top[0][0]] = line
        for index, _prop in reversed(top[1:]):
            del body[index]
        return
    nested = next((i for i, text in enumerate(body) if text.upper().startswith("BEGIN:")), len(body))
    body.insert(nested, line)


def apply_to_ics(ics: str, changes: dict[str, Any], tz: str, now: datetime | None = None) -> str:
    """Ändert nur die Felder in `changes`; erhöht SEQUENCE und setzt DTSTAMP."""
    lines = _unfold(ics)
    begin, end = _event_span(lines)
    body = lines[begin + 1:end]
    for _index, name in _top_level(body):
        if name in _REFUSED:
            raise UpdateRefused(_REFUSED[name])
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    needs_timezone = False

    if "title" in changes:
        _set(body, "SUMMARY", f"SUMMARY:{_escape_ical_text(changes['title'])}")
    if "time" in changes:
        change = changes["time"]
        if change["all_day"]:
            _set(body, "DTSTART", f"DTSTART;VALUE=DATE:{change['start'].strftime('%Y%m%d')}")
            _set(body, "DTEND", f"DTEND;VALUE=DATE:{change['end'].strftime('%Y%m%d')}")
        else:
            zone = _escape_ical_text(tz)
            _set(body, "DTSTART", f"DTSTART;TZID={zone}:{change['start'].strftime('%Y%m%dT%H%M%S')}")
            _set(body, "DTEND", f"DTEND;TZID={zone}:{change['end'].strftime('%Y%m%dT%H%M%S')}")
            needs_timezone = True
        _set(body, "DURATION", None)
    if "location" in changes:
        _set(body, "LOCATION", f"LOCATION:{_escape_ical_text(changes['location'])}")
    if "notes" in changes:
        current = next(
            (calendar_backup._unescape(_split(body[i])[2]) for i, name in _top_level(body) if name == "DESCRIPTION"), ""
        )
        if not (current and _norm(changes["notes"]) in _norm(current)):
            joined = f"{current}\n\n{changes['notes']}" if current.strip() else changes["notes"]
            _set(body, "DESCRIPTION", f"DESCRIPTION:{_escape_ical_text(joined)}")

    sequence = next((_split(body[i])[2] for i, name in _top_level(body) if name == "SEQUENCE"), "")
    _set(body, "SEQUENCE", f"SEQUENCE:{int(sequence) + 1 if sequence.strip().isdigit() else 1}")
    _set(body, "DTSTAMP", f"DTSTAMP:{stamp}")
    if any(name == "LAST-MODIFIED" for _i, name in _top_level(body)):
        _set(body, "LAST-MODIFIED", f"LAST-MODIFIED:{stamp}")

    result = lines[:begin + 1] + body + lines[end:]
    if needs_timezone and not any(line.upper() == f"TZID:{_escape_ical_text(tz)}".upper() for line in result):
        years = {changes["time"]["start"].year, changes["time"]["end"].year}
        position = next(i for i, line in enumerate(result) if line.upper() == "BEGIN:VEVENT")
        result[position:position] = _vtimezone_component(tz, years)
    return "\r\n".join(_fold_ical_line(line) for line in result) + "\r\n"
