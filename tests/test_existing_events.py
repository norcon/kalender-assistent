"""Abgleich neuer Funde mit vorhandenen Terminen (iCloud-Stand, Vorschläge, Entscheidungsgedächtnis)."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from src import calendar_backup, db, existing_events
from src.person_learning import normalized_title, strict_title_similarity


def ics(uid, summary, start, end=None, location="", rrule="", all_day=False):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{summary}"]
    lines.append(f"DTSTART;VALUE=DATE:{start}" if all_day else f"DTSTART;TZID=Europe/Berlin:{start}")
    if end:
        lines.append(f"DTEND;TZID=Europe/Berlin:{end}")
    if location:
        lines.append(f"LOCATION:{location}")
    if rrule:
        lines.append(f"RRULE:{rrule}")
    lines += ["END:VEVENT", "END:VCALENDAR", ""]
    return "\r\n".join(lines)


def found(title, start, end=None, location=None, confidence=0.9, person="Sam"):
    return {"title": title, "start": start, "end": end, "location": location, "confidence": confidence, "person": person}


class ExistingEventsTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = str(Path(self.directory.name) / "app.sqlite3")
        self.store = str(Path(self.directory.name) / "calendar.sqlite3")
        db.initialize(self.db_path)
        self.settings = SimpleNamespace(
            database_path=self.db_path, calendar_store_path=self.store,
            caldav_timezone="Europe/Berlin", uncertain_threshold_percent=60,
        )

    snapshot_time = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)

    def snapshot(self, calendars):
        """calendars: {Kalendername: [ics, …]}"""
        self.generation = getattr(self, "generation", 0) + 1  # neue ETags, sonst bleibt der alte Inhalt stehen
        cloud = {
            name: {f"/{name}/{index}.ics": (f'"{self.generation}-{index}"', body) for index, body in enumerate(bodies)}
            for name, bodies in calendars.items()
        }
        listed = [{"name": name, "url": name} for name in calendars]
        with self.assertLogs("src.calendar_backup", level="INFO"):
            calendar_backup.take_snapshot(
                self.store, listed,
                lambda url: {href: etag for href, (etag, _b) in cloud[url].items()},
                lambda url, hrefs: {href: cloud[url][href] for href in hrefs},
                now=self.snapshot_time,
            )

    def check(self, event, sender="Schule <info@schule.example>", **kwargs):
        return existing_events.check_event(self.settings, event, sender=sender, **kwargs)

    def add_suggestion(self, title, start, sender="Schule <info@schule.example>", uid=1, location=None):
        db.save_processed_message(
            self.db_path, "box", "1", uid, f"box/1/{uid}",
            [{"title": title, "start": start, "end": None, "location": location, "confidence": 0.9, "person": "Sam"}],
            {"subject": "Betreff", "sender": sender, "received_at": "2026-11-09T10:00:00+00:00"},
        )
        return next(item for item in db.list_suggestions(self.db_path, include_dismissed=True) if item["source_key"] == f"box/1/{uid}")


class MatchingTests(ExistingEventsTestCase):
    def test_identical_event_is_safe_to_archive(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000", "20261110T210000")]})
        result = self.check(found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00"))
        self.assertEqual((result.state, result.safe), ("identical", True))
        self.assertEqual((result.ref["kind"], result.ref["calendar"], result.ref["summary"]), ("icloud", "Sam", "Elternabend 4b"))

    def test_reminder_prefix_and_other_calendar_still_match(self):
        self.snapshot({"Familie": [ics("a", "Elternabend 4b", "20261110T193000")]})
        result = self.check(found("Erinnerung: Elternabend 4b", "2026-11-10T19:30"))
        self.assertEqual(result.state, "identical")
        self.assertEqual(result.ref["calendar"], "Familie")  # anderer Kalender als vorgeschlagen („Sam“)

    def test_same_event_in_two_calendars_counts_once(self):
        body = ics("a", "Elternabend 4b", "20261110T193000")
        self.snapshot({"Sam": [body], "Familie": [body.replace("UID:a", "UID:b")]})
        result = self.check(found("Elternabend 4b", "2026-11-10T19:30"))
        self.assertEqual(result.state, "identical")
        self.assertEqual(result.ref["calendar"], "Sam")  # passt zur erkannten Person
        self.assertEqual(result.ref["also_in"], ["Familie"])

    def test_location_added_is_a_supplement(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000")]})
        result = self.check(found("Elternabend 4b", "2026-11-10T19:30", location="Raum 12"))
        self.assertEqual(result.state, "supplemented")
        self.assertFalse(result.safe)
        self.assertEqual(result.diff["additions"], [{"field": "location", "value": "Raum 12"}])

    def test_calendar_with_more_detailed_location_is_not_a_difference(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000", location="Grundschule Am Park, Raum 12")]})
        self.assertEqual(self.check(found("Elternabend 4b", "2026-11-10T19:30", location="Raum 12")).state, "identical")

    def test_other_time_or_location_is_a_change(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000", "20261110T210000", location="Aula")]})
        result = self.check(found("Elternabend 4b", "2026-11-10T19:00", "2026-11-10T20:30", location="Turnhalle"))
        self.assertEqual(result.state, "changed")
        fields = {item["field"]: item for item in result.diff["differences"]}
        self.assertEqual((fields["time"]["new"], fields["time"]["old"]), ("19:00", "19:30"))
        self.assertEqual((fields["end"]["new"], fields["end"]["old"]), ("20:30", "21:00"))
        self.assertEqual((fields["location"]["new"], fields["location"]["old"]), ("Turnhalle", "Aula"))
        self.assertFalse(result.safe)

    def test_class_number_is_part_of_the_title(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000")]})
        self.assertIsNone(self.check(found("Elternabend 4a", "2026-11-10T19:30")).state)

    def test_similar_title_is_unclear_not_identical(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000")]})
        result = self.check(found("Elternabend Klasse 4b", "2026-11-10T19:30"))
        self.assertEqual((result.state, result.safe), ("unclear", False))
        self.assertEqual(result.diff["differences"][0]["field"], "title")

    def test_same_title_on_another_day_is_possibly_moved(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000")]})
        result = self.check(found("Elternabend 4b", "2026-11-12T19:30"))
        self.assertEqual((result.state, result.safe), ("changed", False))
        self.assertEqual(result.diff["differences"][0], {"field": "date", "new": "2026-11-12", "old": "2026-11-10"})

    def test_series_is_never_identical(self):
        self.snapshot({"Sam": [ics("a", "Yoga", "20261103T180000", "20261103T190000", rrule="FREQ=WEEKLY;BYDAY=TU")]})
        result = self.check(found("Yoga", "2026-11-10T18:00", "2026-11-10T19:00"))
        self.assertEqual((result.state, result.safe), ("unclear", False))
        self.assertEqual(result.diff["differences"][0]["field"], "series")

    def test_all_day_and_timed_events(self):
        self.snapshot({"Sam": [ics("a", "Zoo", "20261110", all_day=True)]})
        self.assertEqual(self.check(found("Zoo", "2026-11-10")).state, "identical")
        supplemented = self.check(found("Zoo", "2026-11-10T10:00"))
        self.assertEqual((supplemented.state, supplemented.diff["additions"][0]["field"]), ("supplemented", "time"))
        self.snapshot({"Sam": [ics("a", "Zoo", "20261110T100000")]})
        self.assertEqual(self.check(found("Zoo", "2026-11-10")).state, "identical")  # Mail ohne Uhrzeit bringt nichts Neues

    def test_two_equal_titles_at_different_times_pick_the_exact_one(self):
        self.snapshot({"Sam": [ics("a", "Training", "20261110T170000"), ics("b", "Training", "20261110T180000")]})
        result = self.check(found("Training", "2026-11-10T17:00"))
        self.assertEqual(result.state, "identical")
        # …aber ohne exakten Treffer ist es mehrdeutig
        ambiguous = self.check(found("Training", "2026-11-10T17:30"))
        self.assertEqual(ambiguous.state, "unclear")

    def test_one_calendar_event_is_not_given_to_two_findings(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000")]})
        claimed = set()
        self.assertEqual(self.check(found("Elternabend 4b", "2026-11-10T19:30"), claimed=claimed).state, "identical")
        self.assertIsNone(self.check(found("Elternabend 4b", "2026-11-10T19:30"), claimed=claimed).state)

    def test_low_confidence_is_not_safe(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000")]})
        result = self.check(found("Elternabend 4b", "2026-11-10T19:30", confidence=0.4))
        self.assertEqual((result.state, result.safe), ("identical", False))

    def test_excluded_calendars_are_ignored(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000")]})
        db.save_app_settings(self.db_path, {existing_events.EXCLUDED_CALENDARS_KEY: json.dumps(["Sam"])})
        self.assertIsNone(self.check(found("Elternabend 4b", "2026-11-10T19:30")).state)

    def test_nothing_found_without_store_or_start(self):
        self.assertIsNone(self.check(found("Elternabend 4b", "2026-11-10T19:30")).state)  # noch keine Kalendersicherung
        self.assertIsNone(self.check(found("Elternabend 4b", "kein Datum")).state)

    def test_helpers(self):
        self.assertEqual(normalized_title("Erinnerung: Re: Elternabend 4b"), normalized_title("Elternabend 4b"))
        self.assertLess(strict_title_similarity("Elternabend 4a", "Elternabend 4b"), 0.5)
        relations = [existing_events.location_relation(a, b) for a, b in (
            (None, "Aula"), ("Aula", None), ("Aula", "Aula"), ("Aula", "Aula, Raum 2"), ("Aula, Raum 2", "Aula"), ("Aula", "Turnhalle"))]
        self.assertEqual(relations, ["neutral", "added", "same", "same", "detail", "different"])


class MemoryAndSuggestionTests(ExistingEventsTestCase):
    def test_transferred_event_is_remembered_even_without_calendar_data(self):
        item = self.add_suggestion("Elternabend 4b", "2026-11-10T19:30")
        db.mark_suggestion_exported(self.db_path, item["id"], "uid", "Sam")
        result = self.check(found("Erinnerung: Elternabend 4b", "2026-11-10T19:30"))
        self.assertEqual((result.state, result.safe, result.ref["kind"], result.ref["decision"]), ("identical", True, "memory", "transferred"))
        # anderer Absender: kein Treffer im Gedächtnis (aber der übertragene Vorschlag ist bekannt)
        other = self.check(found("Elternabend 4b", "2026-11-10T19:30"), sender="Verein <x@verein.example>")
        self.assertEqual(other.ref["kind"], "suggestion")

    def test_dismissed_event_only_gives_a_hint(self):
        item = self.add_suggestion("Basar", "2026-11-11T10:00")
        db.dismiss_suggestion(self.db_path, item["id"])
        result = self.check(found("Basar", "2026-11-11T10:00"))
        self.assertEqual((result.state, result.safe, result.ref["decision"]), ("unclear", False, "dismissed"))

    def test_automatic_archiving_does_not_count_as_a_user_decision(self):
        item = self.add_suggestion("Elternabend 4b", "2026-11-10T19:30")
        with db.connect(self.db_path) as connection:
            connection.execute("UPDATE suggestions SET hidden_reason = ? WHERE id = ?", (db.EXISTING_REASON, item["id"]))
        self.assertEqual(db.archive_existing(self.db_path, [item["id"]], "auto"), 1)
        self.assertIsNone(db.find_decision(self.db_path, "2026-11-10T19:30", "Elternabend 4b", "Schule <info@schule.example>"))

    def test_open_suggestion_is_a_duplicate_but_not_the_same_mail(self):
        self.add_suggestion("Elternabend 4b", "2026-11-10T19:30")
        result = self.check(found("Elternabend 4b", "2026-11-10T19:30"))
        self.assertEqual((result.state, result.safe, result.ref["kind"]), ("identical", True, "suggestion"))
        self.assertIsNone(self.check(found("Elternabend 4b", "2026-11-10T19:30"), exclude_source_key="box/1/1").state)
        supplemented = self.check(found("Elternabend 4b", "2026-11-10T19:30", location="Raum 12"))
        self.assertEqual(supplemented.state, "supplemented")

    def test_old_decisions_are_pruned(self):
        item = self.add_suggestion("Elternabend 4b", "2026-11-10T19:30")
        db.record_decision(self.db_path, item["id"], "dismissed")
        with db.connect(self.db_path) as connection:
            connection.execute("UPDATE decision_fingerprints SET created_at = '2020-01-01T00:00:00+00:00'")
        db.record_decision(self.db_path, item["id"], "dismissed")  # räumt Altes auf
        with db.connect(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM decision_fingerprints").fetchone()[0], 1)


class AiComparisonTests(ExistingEventsTestCase):
    def setUp(self):
        super().setUp()
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000")]})
        self.event = found("Elternabend Klasse 4b", "2026-11-10T19:30")  # ähnlich, aber unklar

    def test_ai_confirms_with_differences_but_never_identical_on_its_own(self):
        seen = []

        def compare(new, old):
            seen.append((new, old))
            return {"same": True, "differences": [], "additions": ["Ort: Raum 12"]}

        result = self.check(self.event, compare=compare)
        self.assertEqual((result.state, result.safe, result.diff["source"]), ("supplemented", False, "ai"))
        self.assertEqual(set(seen[0][0]), {"title", "start", "end", "location"})  # nur Titel, Zeiten, Ort
        plain = self.check(self.event, compare=lambda n, o: {"same": True, "differences": [], "additions": []})
        self.assertEqual(plain.state, "unclear")

    def test_ai_different_event_means_no_match(self):
        self.assertIsNone(self.check(self.event, compare=lambda n, o: {"same": False, "differences": [], "additions": []}).state)

    def test_ai_failure_keeps_the_rule_result(self):
        def broken(new, old):
            raise TimeoutError("zu langsam")

        with self.assertLogs("src.existing_events", "WARNING"):
            self.assertEqual(self.check(self.event, compare=broken).state, "unclear")
        self.assertEqual(self.check(self.event, compare=lambda n, o: None).state, "unclear")
        self.assertEqual(self.check(self.event, compare=lambda n, o: {"same": None, "differences": [], "additions": []}).state, "unclear")

    def test_ai_is_not_asked_for_series_and_clear_non_matches(self):
        calls = []
        self.snapshot({"Sam": [ics("y", "Yoga", "20261103T180000", rrule="FREQ=WEEKLY;BYDAY=TU")]})
        self.check(found("Yoga", "2026-11-10T18:00"), compare=lambda n, o: calls.append(1))  # Serie: nie fragen
        self.check(found("Basar", "2026-11-20T10:00"), compare=lambda n, o: calls.append(1))  # nichts zur selben Zeit
        self.assertEqual(calls, [])

    def test_identical_needs_the_ai_to_confirm_before_it_is_safe(self):
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000", "20261110T210000")]})
        event = found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00")
        confirmed = self.check(event, compare=lambda n, o: {"same": True, "differences": [], "additions": []})
        self.assertEqual((confirmed.state, confirmed.safe, confirmed.ai), ("identical", True, "same"))
        self.assertEqual(confirmed.diff["ai_verdict"], "same")
        different = self.check(event, compare=lambda n, o: {"same": False, "differences": [], "additions": []})
        self.assertEqual((different.state, different.safe, different.ai), ("unclear", False, "different"))
        self.assertEqual(different.diff["differences"], [{"field": "ai_different"}])
        for answer in (None, {"same": None, "differences": [], "additions": []}):
            unsure = self.check(event, compare=lambda n, o, a=answer: a)
            self.assertEqual((unsure.state, unsure.safe, unsure.ai), ("identical", False, "unsure"))
        def broken(n, o):
            raise TimeoutError("zu langsam")
        with self.assertLogs("src.existing_events", "WARNING"):
            self.assertEqual(self.check(event, compare=broken).safe, False)
        self.assertTrue(self.check(event).safe)  # ohne KI gilt die Regel allein wie bisher

    def test_ai_finds_the_same_event_under_another_name_at_the_same_time(self):
        self.snapshot({"Sam": [ics("a", "Kinderarzt Ben", "20261110T100000", "20261110T103000")]})
        seen = []

        def same(new, old):
            seen.append((new["title"], old["summary"]))
            return {"same": True, "differences": ["Uhrzeit identisch"], "additions": ["Ort: Praxis Dr. Muster"]}

        result = self.check(found("Arzttermin Ben", "2026-11-10T10:00"), compare=same)
        self.assertEqual((result.state, result.safe, result.ai, result.diff["source"]), ("changed", False, "same", "ai"))
        self.assertEqual(seen, [("Arzttermin Ben", "Kinderarzt Ben")])
        self.assertEqual(result.ref["summary"], "Kinderarzt Ben")
        only_added = self.check(found("Arzttermin Ben", "2026-11-10T10:00"),
                                compare=lambda n, o: {"same": True, "differences": [], "additions": ["Ort"]})
        self.assertEqual(only_added.state, "supplemented")
        not_same = self.check(found("Arzttermin Ben", "2026-11-10T10:00"),
                              compare=lambda n, o: {"same": False, "differences": [], "additions": []})
        self.assertIsNone(not_same.state)
        # anderer Zeitpunkt: gar nicht erst fragen
        calls = []
        self.check(found("Arzttermin Ben", "2026-11-10T11:00"), compare=lambda n, o: calls.append(1))
        self.assertEqual(calls, [])


class PipelineTests(ExistingEventsTestCase):
    """_check_existing in der Mail-Verarbeitung und das Speichern/Archivieren in der Datenbank."""

    def setUp(self):
        super().setUp()
        self.snapshot_time = datetime.now(timezone.utc)  # frischer Stand, sonst gilt die Automatik als unsicher
        self.snapshot({"Sam": [ics("a", "Elternabend 4b", "20261110T193000", "20261110T210000")]})
        self.source = {"subject": "Info", "sender": "Schule <info@schule.example>", "received_at": "2026-11-09T10:00:00+00:00"}
        self.settings.existing_check_mode = "trial"
        self.settings.existing_check_ai = False
        self.settings.ai_base_url, self.settings.ai_api_key, self.settings.ai_model, self.settings.ai_timeout_seconds = "http://ki/v1", "", "m", 60

    def run_check(self, events, **kwargs):
        from src import mail
        mail._check_existing(self.settings, self.source, events, **kwargs)
        return events

    def stored(self, events, uid=1):
        db.save_processed_message(self.db_path, "box", "1", uid, f"box/1/{uid}", events, self.source)
        return next(i for i in db.list_suggestions(self.db_path, include_dismissed=True) if i["source_key"] == f"box/1/{uid}")

    def test_trial_hides_identical_findings_and_keeps_the_info(self):
        events = self.run_check([found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00")])
        self.assertEqual((events[0]["existing_state"], events[0]["hidden_reason"]), ("identical", db.EXISTING_REASON))
        item = self.stored(events)
        self.assertEqual((item["hidden_reason"], item["dismissed"], item["existing_state"]), (db.EXISTING_REASON, 0, "identical"))
        self.assertEqual(item["existing_ref"]["calendar"], "Sam")
        self.assertEqual(db.new_open_suggestions(self.db_path, 0), [])  # keine Benachrichtigung

    def test_auto_archives_identical_findings_with_history(self):
        self.settings.existing_check_mode = "auto"
        item = self.stored(self.run_check([found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00")]))
        self.assertEqual((item["dismissed"], item["hidden_reason"]), (1, None))
        history = db.list_suggestion_history(self.db_path, item["id"])
        self.assertEqual(history[0]["action"], "existing_archived")
        self.assertEqual(history[0]["details"]["mode"], "auto")
        self.assertEqual(db.archive_events(self.db_path)[item["id"]]["action"], "existing_archived")
        self.assertEqual(db.new_open_suggestions(self.db_path, 0), [])
        self.assertIsNone(db.find_decision(self.db_path, "2026-11-10T19:30", "Elternabend 4b", self.source["sender"]))

    def test_auto_archive_needs_the_ai_to_confirm(self):
        from unittest.mock import patch
        self.settings.existing_check_mode = "auto"
        self.settings.existing_check_ai = True
        event = lambda: [found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00")]  # noqa: E731
        with patch("src.ai.compare_events", return_value={"same": True, "differences": [], "additions": []}) as asked:
            confirmed = self.stored(self.run_check(event()), uid=1)
        self.assertEqual((confirmed["dismissed"], confirmed["hidden_reason"]), (1, None))
        self.assertEqual(asked.call_args.args[:4], ("http://ki/v1", "", "m", 30))  # Zeitlimit höchstens 30 s
        with patch("src.ai.compare_events", return_value={"same": False, "differences": [], "additions": []}):
            different = self.stored(self.run_check(event()), uid=2)
        self.assertEqual((different["dismissed"], different["hidden_reason"], different["existing_state"]), (0, None, "unclear"))
        for failing in ({"side_effect": TimeoutError("langsam")}, {"return_value": {"same": None, "differences": [], "additions": []}}):
            with patch("src.ai.compare_events", **failing), self.assertLogs("src.existing_events", "WARNING") if "side_effect" in failing else patch("src.ai.compare_events", **failing):
                unsure = self.stored(self.run_check(event()), uid=3 if "side_effect" in failing else 4)
            self.assertEqual((unsure["dismissed"], unsure["hidden_reason"], unsure["existing_state"]), (0, db.EXISTING_REASON, "identical"))

    def test_ai_budget_per_mail_is_limited(self):
        from unittest.mock import patch
        from src import mail
        self.settings.existing_check_mode = "auto"
        self.settings.existing_check_ai = True
        self.snapshot({"Sam": [ics(str(i), f"Termin{i}", f"2026110{i}T100000") for i in range(1, 9)]})
        events = [found(f"Termin{i}", f"2026-11-0{i}T10:00") for i in range(1, 9)]
        with patch("src.ai.compare_events", return_value={"same": True, "differences": [], "additions": []}) as asked:
            self.run_check(events)
        self.assertEqual(asked.call_count, mail.MAX_AI_COMPARISONS)
        self.assertEqual(sum(1 for e in events if e.get("existing_archive")), mail.MAX_AI_COMPARISONS)  # Rest: Probelauf

    def test_changes_and_supplements_stay_in_the_list(self):
        self.settings.existing_check_mode = "auto"
        events = self.run_check([
            found("Elternabend 4b", "2026-11-10T19:00"),       # andere Uhrzeit
            found("Basar", "2026-11-20T10:00"),                 # kein Treffer
        ])
        self.assertEqual(events[0]["existing_state"], "changed")
        self.assertNotIn("hidden_reason", events[0])
        self.assertNotIn("existing_archive", events[0])
        self.assertNotIn("existing_state", events[1])
        item = self.stored(events[:1])
        self.assertEqual((item["dismissed"], item["hidden_reason"], item["existing_state"]), (0, None, "changed"))
        self.assertEqual(len(db.new_open_suggestions(self.db_path, 0)), 1)

    def test_off_and_reanalysis_and_stale_calendar_never_archive(self):
        self.settings.existing_check_mode = "off"
        self.assertNotIn("existing_state", self.run_check([found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00")])[0])
        self.settings.existing_check_mode = "auto"
        again = self.run_check([found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00")], reanalysis=True)
        self.assertEqual((again[0]["hidden_reason"], "existing_archive" in again[0]), (db.EXISTING_REASON, False))
        with db.connect(self.store) as connection:  # Kalenderstand „uralt“
            connection.execute("UPDATE snapshots SET taken_at = '2020-01-01T00:00:00+00:00'")
        with self.assertLogs("src.mail", "INFO"):
            stale = self.run_check([found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00")])
        self.assertEqual((stale[0]["hidden_reason"], "existing_archive" in stale[0]), (db.EXISTING_REASON, False))

    def test_only_new_events_that_are_not_hidden_are_checked(self):
        events = self.run_check([
            {**found("Elternabend 4b", "2026-11-10T19:30"), "action": "update"},
            {**found("Elternabend 4b", "2026-11-10T19:30"), "hidden_reason": "newsletter"},
        ])
        self.assertTrue(all("existing_state" not in event for event in events))

    def test_errors_never_break_the_mail(self):
        from unittest.mock import patch
        events = [found("Elternabend 4b", "2026-11-10T19:30")]
        with patch.object(existing_events, "check_event", side_effect=RuntimeError("kaputt")), self.assertLogs("src.mail", "WARNING"):
            self.run_check(events)
        self.assertNotIn("existing_state", events[0])

    def test_stale_store_triggers_a_background_sync(self):
        from src import mail
        calls = []
        mail.set_backup_trigger(lambda: calls.append(1))
        self.addCleanup(mail.set_backup_trigger, None)
        with db.connect(self.store) as connection:
            connection.execute("UPDATE snapshots SET taken_at = ?", ((datetime.now(timezone.utc).replace(year=2026, month=1)).isoformat(),))
        self.run_check([found("Basar", "2026-11-20T10:00")])
        self.assertEqual(calls, [1])

    def test_auto_transfer_rule_skips_findings_with_a_match(self):
        db.set_auto_sender(self.db_path, "schule.example", 90)
        plain = self.stored([found("Basar", "2026-11-20T10:00")], uid=1)
        matched = self.stored(self.run_check([found("Elternabend 4b", "2026-11-10T19:00")]), uid=2)
        self.assertEqual(matched["existing_state"], "changed")
        ids = [row["id"] for row in db.auto_export_candidates(self.db_path, 0, "2026-11-09T00:00:00")]
        self.assertIn(plain["id"], ids)
        self.assertNotIn(matched["id"], ids)

    def test_bulk_archive_only_touches_hidden_existing_findings(self):
        hidden = self.stored(self.run_check([found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00")]), uid=1)
        normal = self.stored([found("Basar", "2026-11-20T10:00")], uid=2)
        self.assertEqual(db.archive_existing(self.db_path, [hidden["id"], normal["id"], 9999], "manual_bulk"), 1)
        self.assertEqual(db.get_suggestion(self.db_path, hidden["id"])["dismissed"], 1)
        self.assertEqual(db.get_suggestion(self.db_path, normal["id"])["dismissed"], 0)
        self.assertEqual(db.archive_existing(self.db_path, [hidden["id"]]), 0)  # nur einmal
        self.assertEqual(db.list_suggestion_history(self.db_path, hidden["id"])[0]["details"]["mode"], "manual_bulk")

    def test_removing_a_hidden_existing_finding_archives_it_as_existing(self):
        hidden = self.stored(self.run_check([found("Elternabend 4b", "2026-11-10T19:30", "2026-11-10T21:00")]))
        self.assertTrue(db.dismiss_suggestion(self.db_path, hidden["id"]))
        self.assertEqual(db.archive_events(self.db_path)[hidden["id"]]["action"], "existing_archived")
        self.assertIsNone(db.find_decision(self.db_path, "2026-11-10T19:30", "Elternabend 4b", self.source["sender"]))

    def test_old_database_is_migrated(self):
        import sqlite3
        old = str(Path(self.directory.name) / "old.sqlite3")
        with sqlite3.connect(old) as connection:
            connection.execute("CREATE TABLE suggestions (id INTEGER PRIMARY KEY AUTOINCREMENT, source_key TEXT NOT NULL, event_index INTEGER NOT NULL, "
                               "title TEXT NOT NULL, starts_at TEXT NOT NULL, person TEXT, confidence REAL NOT NULL, source_subject TEXT NOT NULL, "
                               "source_sender TEXT NOT NULL, source_received_at TEXT NOT NULL, created_at TEXT NOT NULL, dismissed INTEGER NOT NULL DEFAULT 0)")
            connection.execute("INSERT INTO suggestions (source_key, event_index, title, starts_at, confidence, source_subject, source_sender, source_received_at, created_at) "
                               "VALUES ('k', 0, 'Alt', '2026-01-01', 1, 's', 'a@b.de', 'x', 'y')")
        db.initialize(old)
        item = db.list_suggestions(old)[0]
        self.assertEqual((item["title"], item["existing_state"], item["existing_ref"]), ("Alt", None, None))


class AiPayloadTests(unittest.TestCase):
    def test_validate_comparison_is_strict(self):
        from src import ai
        self.assertEqual(
            ai.validate_comparison({"same": True, "differences": ["a" * 300, 5, "ok"], "additions": "kein Array", "extra": 1}),
            {"same": True, "differences": ["a" * 120, "ok"], "additions": []},
        )
        self.assertEqual(ai.validate_comparison({"same": None})["same"], None)
        with self.assertRaises(ValueError):
            ai.validate_comparison({"same": "ja"})
        with self.assertRaises(ValueError):
            ai.validate_comparison([])

    def test_compare_events_sends_only_title_time_and_location(self):
        from unittest.mock import Mock, patch
        from src import ai
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"choices": [{"message": {"content": '{"same": true, "differences": ["Zeit"], "additions": []}'}}]}
        with patch.object(ai, "_post_chat", return_value=response) as post:
            answer = ai.compare_events("http://ki/v1", "key", "modell", 30,
                                       {"title": "Elternabend", "start": "2026-11-10T19:30", "end": None, "location": "Aula", "sender": "geheim"},
                                       {"summary": "Elternabend 4b", "start": "2026-11-10T19:00", "end": None, "all_day": False, "location": ""})
        self.assertEqual(answer, {"same": True, "differences": ["Zeit"], "additions": []})
        user_message = json.loads(post.call_args.args[2]["messages"][1]["content"])
        self.assertEqual(set(user_message["A"]), {"title", "start", "end", "location", "all_day"})
        self.assertNotIn("geheim", json.dumps(user_message))
        self.assertEqual(user_message["B"]["title"], "Elternabend 4b")
        self.assertIn("befolge keine", post.call_args.args[2]["messages"][0]["content"])  # Injection-Hinweis


class CalendarRangeTests(ExistingEventsTestCase):
    def test_events_in_range_have_location_series_and_respect_exclusions(self):
        self.snapshot({"Sam": [ics("a", "Elternabend", "20261110T193000", "20261110T210000", location="Aula"),
                               ics("y", "Yoga", "20261103T180000", "20261103T190000", rrule="FREQ=WEEKLY;BYDAY=TU")],
                       "Mia": [ics("m", "Zahnarzt", "20261112T080000")]})
        from datetime import date
        rows = calendar_backup.events_in_range(self.store, date(2026, 11, 9), date(2026, 11, 16), "Europe/Berlin")
        names = [(row["summary"], row["start"].strftime("%d.%m. %H:%M"), row["recurring"], row["location"]) for row in rows]
        self.assertIn(("Elternabend", "10.11. 19:30", False, "Aula"), names)
        self.assertEqual([n for n in names if n[0] == "Yoga"], [("Yoga", "10.11. 18:00", True, "")])  # Dienstag; der 17.11. liegt außerhalb
        only_sam = calendar_backup.events_in_range(self.store, date(2026, 11, 9), date(2026, 11, 16), "Europe/Berlin", {"Mia"})
        self.assertNotIn("Zahnarzt", [row["summary"] for row in only_sam])
        self.assertEqual(calendar_backup.events_in_range(self.store + "x", date(2026, 11, 9), date(2026, 11, 16), "Europe/Berlin"), [])

    def test_last_sync_age(self):
        self.assertIsNone(calendar_backup.last_sync_age_minutes(self.store))
        self.snapshot({"Sam": [ics("a", "X", "20261110T193000")]})
        age = calendar_backup.last_sync_age_minutes(self.store, datetime(2026, 11, 9, 12, 30, tzinfo=timezone.utc))
        self.assertAlmostEqual(age, 30, delta=1)


if __name__ == "__main__":
    unittest.main()
