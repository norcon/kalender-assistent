"""Vorhandenen iCloud-Termin aktualisieren: Änderungen berechnen, iCalendar umschreiben, bedingt zurückschreiben."""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from src import caldav, calendar_backup, db, event_update

TZ = "Europe/Berlin"
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def sample(*, summary="Kinderarzt Ben", start="DTSTART;TZID=Europe/Berlin:20261202T103000", end="DTEND;TZID=Europe/Berlin:20261202T110000",
           extra="", alarm=True, timezone_block=True, sequence="SEQUENCE:2"):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Apple Inc.//iCal//EN"]
    if timezone_block:
        lines += ["BEGIN:VTIMEZONE", "TZID:Europe/Berlin", "BEGIN:STANDARD", "DTSTART:19701025T030000", "TZOFFSETFROM:+0200",
                  "TZOFFSETTO:+0100", "END:STANDARD", "END:VTIMEZONE"]
    lines += ["BEGIN:VEVENT", "UID:abc-123", f"SUMMARY:{summary}", start]
    if end:
        lines.append(end)
    if sequence:
        lines.append(sequence)
    lines.append("X-CUSTOM-PROP:bleibt")
    if extra:
        lines.append(extra)
    if alarm:
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{summary}", "TRIGGER:-PT1H", "END:VALARM"]
    lines += ["END:VEVENT", "END:VCALENDAR", ""]
    return "\r\n".join(lines)


def found(**values):
    base = {"title": "Kinderarzt Ben", "start": "2026-12-02T09:00", "end": "2026-12-02T09:30", "location": "", "notes": ""}
    base.update(values)
    return base


class ChangeTests(unittest.TestCase):
    def changes(self, ics, **values):
        return event_update.compute_changes(found(**values), event_update.snapshot_from_ics(ics, TZ), TZ, 60)

    def test_time_and_end_change(self):
        changes = self.changes(sample())
        self.assertEqual(set(changes), {"time"})
        self.assertEqual((changes["time"]["start"], changes["time"]["end"]),
                         (datetime(2026, 12, 2, 9, 0), datetime(2026, 12, 2, 9, 30)))

    def test_nothing_to_do_when_everything_matches(self):
        self.assertEqual(self.changes(sample(), start="2026-12-02T10:30", end="2026-12-02T11:00"), {})

    def test_title_location_and_notes(self):
        changes = self.changes(sample(extra="LOCATION:Aula"), title="Arzttermin Ben", start="2026-12-02T10:30", end="2026-12-02T11:00",
                               location="Praxis Dr. Muster", notes="Bitte Impfpass mitbringen.")
        self.assertEqual(changes, {"title": "Arzttermin Ben", "location": "Praxis Dr. Muster", "notes": "Bitte Impfpass mitbringen."})

    def test_location_detail_replaces_but_shorter_location_keeps_existing(self):
        self.assertEqual(self.changes(sample(extra="LOCATION:Aula"), start="2026-12-02T10:30", end="2026-12-02T11:00",
                                      location="Aula, Raum 2")["location"], "Aula, Raum 2")
        self.assertNotIn("location", self.changes(sample(extra="LOCATION:Aula, Raum 2"), start="2026-12-02T10:30", end="2026-12-02T11:00", location="Aula"))

    def test_notes_already_present_are_not_added_again(self):
        ics = sample(extra="DESCRIPTION:Bitte Impfpass mitbringen.")
        self.assertNotIn("notes", self.changes(ics, start="2026-12-02T10:30", end="2026-12-02T11:00", notes="bitte impfpass  mitbringen"))

    def test_start_change_without_end_keeps_the_duration(self):
        changes = self.changes(sample(), start="2026-12-02T09:00", end=None)
        self.assertEqual(changes["time"]["end"], datetime(2026, 12, 2, 9, 30))

    def test_moved_to_another_day(self):
        changes = self.changes(sample(), start="2026-12-03T10:30", end=None)
        self.assertEqual((changes["time"]["start"], changes["time"]["end"]), (datetime(2026, 12, 3, 10, 30), datetime(2026, 12, 3, 11, 0)))

    def test_all_day_conversions(self):
        all_day = sample(start="DTSTART;VALUE=DATE:20261202", end="DTEND;VALUE=DATE:20261203", timezone_block=False)
        timed = self.changes(all_day, start="2026-12-02T10:00", end=None)
        self.assertEqual((timed["time"]["all_day"], timed["time"]["start"], timed["time"]["end"]),
                         (False, datetime(2026, 12, 2, 10, 0), datetime(2026, 12, 2, 11, 0)))  # Standarddauer
        self.assertEqual(self.changes(all_day, start="2026-12-02", end=None), {})
        moved = self.changes(all_day, start="2026-12-05", end=None)
        self.assertEqual((moved["time"]["all_day"], moved["time"]["start"], moved["time"]["end"]),
                         (True, datetime(2026, 12, 5), datetime(2026, 12, 6)))
        to_all_day = self.changes(sample(), start="2026-12-02", end=None)
        self.assertTrue(to_all_day["time"]["all_day"])

    def test_refuses_series_attendees_and_multipart_events(self):
        for extra, code in (("RRULE:FREQ=WEEKLY", "series"), ("RDATE:20261210T093000", "series"),
                            ("ORGANIZER:mailto:a@b.de", "attendees"), ("ATTENDEE:mailto:a@b.de", "attendees")):
            with self.assertRaises(event_update.UpdateRefused) as raised:
                event_update.snapshot_from_ics(sample(extra=extra), TZ)
            self.assertEqual(raised.exception.code, code, extra)
        two = sample().replace("END:VCALENDAR", "BEGIN:VEVENT\r\nUID:abc-123\r\nRECURRENCE-ID:20261209T103000\r\nDTSTART:20261209T103000\r\nEND:VEVENT\r\nEND:VCALENDAR")
        with self.assertRaises(event_update.UpdateRefused) as raised:
            event_update.snapshot_from_ics(two, TZ)
        self.assertEqual(raised.exception.code, "multiple")
        with self.assertRaises(event_update.UpdateRefused):
            event_update.apply_to_ics(sample(extra="ATTENDEE:mailto:a@b.de"), {"title": "X"}, TZ)

    def test_snapshot_matching(self):
        live = event_update.snapshot_from_ics(sample(extra="LOCATION:Aula"), TZ)
        ref = {"summary": "Kinderarzt Ben", "start": "2026-12-02T10:30", "end": "2026-12-02T11:00", "all_day": False, "location": "Aula"}
        self.assertTrue(event_update.matches_snapshot(live, ref, TZ))
        self.assertFalse(event_update.matches_snapshot(live, {**ref, "start": "2026-12-02T10:00"}, TZ))
        self.assertFalse(event_update.matches_snapshot(live, {**ref, "summary": "Anders"}, TZ))
        self.assertFalse(event_update.matches_snapshot(live, {**ref, "location": "Turnhalle"}, TZ))

    def test_utc_events_are_compared_in_local_time(self):
        utc = sample(start="DTSTART:20261202T093000Z", end="DTEND:20261202T100000Z", timezone_block=False)
        self.assertEqual(event_update.snapshot_from_ics(utc, TZ).start, datetime(2026, 12, 2, 10, 30))


class WriteTests(unittest.TestCase):
    def apply(self, ics, **changes):
        return event_update.apply_to_ics(ics, changes, TZ, now=NOW)

    def test_only_selected_fields_change_and_everything_else_stays(self):
        original = sample(extra="LOCATION:Aula")
        updated = self.apply(original, time={"all_day": False, "start": datetime(2026, 12, 2, 9, 0), "end": datetime(2026, 12, 2, 9, 30)},
                             title="Arzttermin Ben", location="Praxis, Dr. Muster; Raum 2")
        for kept in ("UID:abc-123", "X-CUSTOM-PROP:bleibt", "BEGIN:VALARM", "TRIGGER:-PT1H", "PRODID:-//Apple Inc.//iCal//EN", "BEGIN:VTIMEZONE"):
            self.assertIn(kept, updated)
        self.assertIn("SUMMARY:Arzttermin Ben", updated)
        self.assertIn("DTSTART;TZID=Europe/Berlin:20261202T090000", updated)
        self.assertIn("DTEND;TZID=Europe/Berlin:20261202T093000", updated)
        self.assertIn("LOCATION:Praxis\\, Dr. Muster\\; Raum 2", updated)
        self.assertNotIn("10:30", updated.replace("T103000", "X"))  # alter Start ist weg
        self.assertIn("SEQUENCE:3", updated)
        self.assertIn("DTSTAMP:20261128T120000Z", updated)
        self.assertTrue(updated.endswith("\r\n") and "\n" not in updated.replace("\r\n", ""))
        snapshot = event_update.snapshot_from_ics(updated, TZ)  # lässt sich wieder lesen
        self.assertEqual((snapshot.summary, snapshot.start, snapshot.location), ("Arzttermin Ben", datetime(2026, 12, 2, 9, 0), "Praxis, Dr. Muster; Raum 2"))
        self.assertEqual(self.apply(original, title="X").count("BEGIN:VALARM"), 1)  # Alarm bleibt im Block

    def test_alarm_description_is_not_touched_and_description_is_appended(self):
        updated = self.apply(sample(extra="DESCRIPTION:Erster Hinweis"), title="Neu", notes="Zweiter Hinweis")
        alarm = updated[updated.index("BEGIN:VALARM"):]
        self.assertIn("DESCRIPTION:Kinderarzt Ben", alarm)
        self.assertIn("DESCRIPTION:Erster Hinweis\\n\\nZweiter Hinweis", updated)
        again = self.apply(updated, notes="zweiter hinweis")  # schon enthalten: nicht doppelt
        self.assertEqual(again.count("Zweiter Hinweis"), 1)

    def test_conversions_and_timezone_block(self):
        all_day = sample(start="DTSTART;VALUE=DATE:20261202", end="DTEND;VALUE=DATE:20261203", timezone_block=False)
        timed = self.apply(all_day, time={"all_day": False, "start": datetime(2026, 12, 2, 10, 0), "end": datetime(2026, 12, 2, 11, 0)})
        self.assertIn("DTSTART;TZID=Europe/Berlin:20261202T100000", timed)
        self.assertIn("BEGIN:VTIMEZONE", timed)  # fehlte → wird ergänzt, vor dem VEVENT
        self.assertLess(timed.index("BEGIN:VTIMEZONE"), timed.index("BEGIN:VEVENT"))
        self.assertNotIn("VALUE=DATE", timed)
        back = self.apply(sample(), time={"all_day": True, "start": datetime(2026, 12, 2), "end": datetime(2026, 12, 3)})
        self.assertIn("DTSTART;VALUE=DATE:20261202", back)
        self.assertIn("DTEND;VALUE=DATE:20261203", back)

    def test_duration_is_replaced_by_dtend_and_missing_properties_are_added(self):
        ics = sample(end="DURATION:PT30M", sequence="")
        updated = self.apply(ics, time={"all_day": False, "start": datetime(2026, 12, 2, 9, 0), "end": datetime(2026, 12, 2, 9, 45)}, location="Aula")
        self.assertNotIn("DURATION:", updated)
        self.assertIn("DTEND;TZID=Europe/Berlin:20261202T094500", updated)
        self.assertIn("SEQUENCE:1", updated)
        self.assertLess(updated.index("LOCATION:Aula"), updated.index("BEGIN:VALARM"))  # nicht im Alarm-Block

    def test_long_lines_are_folded(self):
        updated = self.apply(sample(), title="Sehr langer Titel " * 8)
        self.assertTrue(all(len(line.encode()) <= 75 for line in updated.split("\r\n")))
        self.assertEqual(event_update.snapshot_from_ics(updated, TZ).summary, ("Sehr langer Titel " * 8))


class ResourceWriteTests(unittest.TestCase):
    def client(self, handler):
        return httpx.Client(transport=httpx.MockTransport(handler), base_url="https://p1.example")

    def test_conditional_put_with_the_just_read_etag(self):
        seen = []

        def handler(request):
            seen.append(request)
            if request.method == "GET":
                return httpx.Response(200, text=sample(), headers={"ETag": '"e7"'})
            return httpx.Response(204)

        with self.client(handler) as client:
            result = caldav.update_event_resource(client, "https://p1.example/cal/", "abc.ics", lambda ics: ics.replace("Kinderarzt", "Arzt"))
        self.assertEqual(result, "updated")
        put = seen[-1]
        self.assertEqual((put.method, put.headers["If-Match"]), ("PUT", '"e7"'))
        self.assertIn(b"SUMMARY:Arzt Ben", put.content)

    def test_no_write_when_nothing_changes_or_event_moved_on(self):
        methods = []

        def handler(request):
            methods.append(request.method)
            if request.method == "GET":
                return httpx.Response(200, text=sample(), headers={"ETag": '"e7"'})
            return httpx.Response(412)

        with self.client(handler) as client:
            self.assertEqual(caldav.update_event_resource(client, "https://p1.example/cal/", "abc.ics", lambda ics: None), "unchanged")
            self.assertEqual(methods, ["GET"])
            with self.assertRaises(caldav.EventChanged):  # 412: zwischenzeitlich geändert
                caldav.update_event_resource(client, "https://p1.example/cal/", "abc.ics", lambda ics: ics)

    def test_missing_event_missing_etag_and_server_errors(self):
        with self.client(lambda request: httpx.Response(404)) as client:
            with self.assertRaises(caldav.EventMissing):
                caldav.update_event_resource(client, "https://p1.example/cal/", "x.ics", lambda ics: ics)
        with self.client(lambda request: httpx.Response(200, text=sample())) as client:
            with self.assertRaises(ValueError):
                caldav.update_event_resource(client, "https://p1.example/cal/", "x.ics", lambda ics: ics)

        def failing(request):
            return httpx.Response(200, text=sample(), headers={"ETag": '"e"'}) if request.method == "GET" else httpx.Response(403)

        with self.client(failing) as client:
            with self.assertRaises(httpx.HTTPStatusError):
                caldav.update_event_resource(client, "https://p1.example/cal/", "x.ics", lambda ics: ics)

    def test_transform_errors_stop_before_writing(self):
        methods = []

        def handler(request):
            methods.append(request.method)
            return httpx.Response(200, text=sample(extra="RRULE:FREQ=DAILY"), headers={"ETag": '"e"'})

        with self.client(handler) as client:
            with self.assertRaises(event_update.UpdateRefused):
                caldav.update_event_resource(client, "https://p1.example/cal/", "x.ics", lambda ics: event_update.apply_to_ics(ics, {"title": "X"}, TZ))
        self.assertEqual(methods, ["GET"])


class StoreLookupTests(unittest.TestCase):
    def test_find_current_event(self):
        with tempfile.TemporaryDirectory() as directory:
            store = str(Path(directory) / "calendar.sqlite3")
            self.assertIsNone(calendar_backup.find_current_event(store, "Sam", "abc-123"))
            body = sample(timezone_block=False)
            with self.assertLogs("src.calendar_backup", level="INFO"):
                calendar_backup.take_snapshot(
                    store, [{"name": "Sam", "url": "sam"}],
                    lambda url: {"/sam/abc.ics": '"e1"'}, lambda url, hrefs: {"/sam/abc.ics": ('"e1"', body)},
                    now=NOW,
                )
            entry = calendar_backup.find_current_event(store, "Sam", "abc-123")
            self.assertEqual((entry["href"], entry["etag"]), ("/sam/abc.ics", '"e1"'))
            self.assertIsNone(calendar_backup.find_current_event(store, "Mia", "abc-123"))
            self.assertIsNone(calendar_backup.find_current_event(store, "Sam", ""))


if __name__ == "__main__":
    unittest.main()
