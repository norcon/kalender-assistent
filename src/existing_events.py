"""Gibt es diesen Termin schon? Abgleich neuer Funde mit iCloud und früheren Vorschlägen.

Jeder neue Fund aus einer Mail wird geprüft gegen
1. das Entscheidungsgedächtnis (was der Nutzer schon übertragen oder entfernt hat),
2. die iCloud-Termine aus der Kalendersicherung (alle gesicherten Kalender),
3. offene und übertragene Vorschläge.

Ergebnis (`MatchResult.state`):
- identical    genau derselbe Termin – nichts Neues
- supplemented derselbe Termin, die Mail bringt aber etwas dazu (z. B. Ort)
- changed      derselbe Termin, aber etwas weicht ab (Uhrzeit, Ort, Ende, Datum)
- unclear      ähnlich, aber nicht eindeutig (Serie, mehrere Treffer, anderer Titel)
- None         kein Treffer

Alle Kriterien für „identical“ sind absichtlich streng: Ein Fehlalarm würde einen
Termin stillschweigend verschwinden lassen. Gespeichert werden strukturierte
Unterschiede (kein fertiger Text), damit die Oberfläche sie in jeder Sprache zeigt.
"""

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable

from . import calendar_backup, db, formatting
from .person_learning import strict_title_similarity, strict_title_tokens

logger = logging.getLogger(__name__)

IDENTICAL_SIMILARITY = 0.9  # Titel gelten als gleich
SIMILAR_SIMILARITY = 0.6  # Titel ähnlich genug für „anderer Zeitpunkt“
POSSIBLE_SIMILARITY = 0.5  # darunter wird nichts verglichen
WINDOW_DAYS = 14  # „verschoben?“ – gleicher Titel an einem anderen Tag
COMPETITOR_MARGIN = 0.15  # ein zweiter Treffer so nah dran macht es mehrdeutig
EXCLUDED_CALENDARS_KEY = "calendar_backup_excluded"

STATES = ("identical", "supplemented", "changed", "unclear")


@dataclass
class MatchResult:
    state: str | None = None
    ref: dict[str, Any] | None = None
    diff: dict[str, Any] = field(default_factory=lambda: {"differences": [], "additions": [], "source": "rule"})
    safe: bool = False  # eindeutig genug für automatisches Archivieren
    reason: str = ""
    candidate: dict[str, Any] | None = None  # bester iCloud-Treffer (für die KI-Nachfrage)
    ai: str | None = None  # same | different | unsure – Urteil der KI-Zweitprüfung (None = nicht gefragt)


def excluded_calendars(database_path: str) -> set[str]:
    raw = db.get_app_settings(database_path).get(EXCLUDED_CALENDARS_KEY)
    try:
        return set(json.loads(raw)) if raw else set()
    except (ValueError, TypeError):
        return set()


# ---------- Hilfen ----------

def _normalized_location(text: str | None) -> str:
    folded = unicodedata.normalize("NFKD", str(text or "").casefold())
    ascii_text = folded.encode("ascii", "ignore").decode("ascii")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", ascii_text).split())


def location_relation(found: str | None, existing: str | None) -> str:
    """same | added (Mail liefert einen Ort) | detail (Mail ist genauer) | different | neutral."""
    new, old = _normalized_location(found), _normalized_location(existing)
    if not new:
        return "neutral"
    if not old:
        return "added"
    if new == old or new in old:
        return "same"
    if old in new:
        return "detail"
    return "different"


def _clock(moment: datetime) -> str:
    return moment.strftime("%H:%M")


def _ref_from_candidate(cand: dict[str, Any], also_in: list[str]) -> dict[str, Any]:
    return {
        "kind": "icloud",
        "calendar": cand["calendar"],
        "uid": cand.get("uid"),
        "summary": cand.get("summary") or "",
        "start": cand["start"].isoformat(timespec="minutes") if not cand["all_day"] else cand["start"].date().isoformat(),
        "end": None if cand["all_day"] or cand["end"] == cand["start"] else cand["end"].isoformat(timespec="minutes"),
        "all_day": bool(cand["all_day"]),
        "location": cand.get("location") or "",
        "recurring": bool(cand.get("recurring")),
        "also_in": also_in,
    }


def _claim_key(cand: dict[str, Any]) -> tuple[str, str, str]:
    return (str(cand["calendar"]), str(cand.get("uid") or cand.get("href") or ""), cand["start"].isoformat())


# ---------- Hauptfunktion ----------

def check_event(
    settings: Any,
    event: dict[str, Any],
    *,
    sender: str,
    claimed: set[tuple[str, str, str]] | None = None,
    exclude_source_key: str | None = None,
    compare: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None] | None = None,
) -> MatchResult:
    """Prüft einen neuen Fund. `claimed` verhindert, dass ein iCloud-Termin zwei Funden
    derselben Mail zugeordnet wird; `compare` ist die optionale KI-Nachfrage."""
    claimed = claimed if claimed is not None else set()
    tz = settings.caldav_timezone
    start = formatting.parse_event_value(event.get("start"), tz)
    if start is None or not str(event.get("title") or "").strip():
        return MatchResult()
    title = str(event["title"])
    found_day, found_begin = start
    safe_confidence = _confident_enough(settings, event)

    # 1. Entscheidungsgedächtnis: schon einmal übertragen → derselbe Termin
    memory = db.find_decision(settings.database_path, str(event["start"]), title, sender)
    if memory and memory["decision"] == "transferred":
        return MatchResult(
            state="identical",
            ref={"kind": "memory", "decision": "transferred", "at": memory["created_at"], "summary": title,
                 "start": str(event["start"])},
            safe=True,
            reason="memory_transferred",
        )

    # 2. iCloud
    result = _check_icloud(settings, event, title, found_day, found_begin, claimed, safe_confidence, tz)
    if result.state in ("identical", "supplemented", "changed") and result.candidate:
        claimed.add(_claim_key(result.candidate))

    # 2b. KI-Nachfrage nur bei Unklarem und nur mit nicht-seriellem iCloud-Treffer
    if result.state == "unclear" and compare is not None and result.candidate and not result.candidate.get("recurring"):
        result = _ask_ai(result, event, title, compare)

    # 2c. KI-Zweitprüfung: „identisch“ nach den Regeln muss die KI bestätigen, sonst nie automatisch
    if result.state == "identical" and compare is not None and (result.ref or {}).get("kind") == "icloud":
        result = _confirm_identical(result, event, title, compare)

    # 3. Frühere Vorschläge (nur wenn iCloud nichts gefunden hat)
    if result.state is None:
        found = _check_suggestions(settings, event, title, exclude_source_key, safe_confidence)
        if found is not None:
            result = found

    # 3b. Kein Regel-Treffer, aber ein Termin zur selben Uhrzeit mit anderem Titel: KI fragen
    if result.state is None and compare is not None and found_begin is not None:
        result = _ask_same_time(settings, event, title, found_day, found_begin, claimed, compare) or result

    # 4. Früher schon einmal entfernt: nur ein Hinweis, nie automatisch
    if result.state is None and memory and memory["decision"] == "dismissed":
        result = MatchResult(
            state="unclear",
            ref={"kind": "memory", "decision": "dismissed", "at": memory["created_at"], "summary": title,
                 "start": str(event["start"])},
            reason="memory_dismissed",
        )
    return result


def _confident_enough(settings: Any, event: dict[str, Any]) -> bool:
    threshold = getattr(settings, "uncertain_threshold_percent", 0) / 100
    return not threshold or float(event.get("confidence", 1)) >= threshold


# ---------- iCloud ----------

def _check_icloud(
    settings: Any,
    event: dict[str, Any],
    title: str,
    found_day: date,
    found_begin: datetime | None,
    claimed: set[tuple[str, str, str]],
    safe_confidence: bool,
    tz: str,
) -> MatchResult:
    candidates = calendar_backup.events_in_range(
        settings.calendar_store_path,
        found_day - timedelta(days=WINDOW_DAYS),
        found_day + timedelta(days=WINDOW_DAYS),
        tz,
        excluded_calendars(settings.database_path),
    )
    same_day: list[tuple[float, dict[str, Any]]] = []
    moved: list[tuple[float, dict[str, Any]]] = []
    for cand in candidates:
        if _claim_key(cand) in claimed:
            continue
        similarity = strict_title_similarity(title, cand.get("summary") or "")
        if similarity < POSSIBLE_SIMILARITY:
            continue
        cand_day = cand["start"].date()
        on_day = cand_day == found_day or (cand["all_day"] and cand_day <= found_day < cand["end"].date())
        if on_day:
            same_day.append((similarity, cand))
        elif similarity >= IDENTICAL_SIMILARITY:
            moved.append((similarity, cand))
    if same_day:
        return _assess(settings, event, title, found_day, found_begin, same_day, safe_confidence, moved_tier=False)
    if moved:
        return _assess(settings, event, title, found_day, found_begin, moved, safe_confidence, moved_tier=True)
    return MatchResult()


def _group_key(cand: dict[str, Any]) -> tuple[frozenset[str], str]:
    """Derselbe Termin in zwei Kalendern zählt als einer."""
    return frozenset(strict_title_tokens(cand.get("summary") or "")), cand["start"].isoformat()


def _assess(
    settings: Any,
    event: dict[str, Any],
    title: str,
    found_day: date,
    found_begin: datetime | None,
    scored: list[tuple[float, dict[str, Any]]],
    safe_confidence: bool,
    *,
    moved_tier: bool,
) -> MatchResult:
    tz = settings.caldav_timezone
    groups: dict[tuple[frozenset[str], str], list[tuple[float, dict[str, Any]]]] = {}
    for similarity, cand in scored:
        groups.setdefault(_group_key(cand), []).append((similarity, cand))

    def rank(item: tuple[tuple[frozenset[str], str], list[tuple[float, dict[str, Any]]]]) -> tuple[float, int]:
        similarity = item[1][0][0]
        cand = item[1][0][1]
        same_start = found_begin is not None and not cand["all_day"] and cand["start"] == found_begin
        return similarity, int(same_start)

    ordered = sorted(groups.items(), key=rank, reverse=True)
    best_key, members = ordered[0]
    similarity = members[0][0]
    # bevorzugt den Kalender, der zur erkannten Person passt
    members.sort(key=lambda item: item[1]["calendar"] != event.get("person"))
    cand = members[0][1]
    also_in = sorted({item[1]["calendar"] for item in members} - {cand["calendar"]})
    if moved_tier and len(ordered) > 1:
        return MatchResult()  # mehrere mögliche „verschobene“ Termine: zu vage
    # Mehrdeutig nur, wenn ein zweiter Treffer ebenso gut passt (gleiche Startzeit-Übereinstimmung);
    # zwei gleiche Titel zu verschiedenen Uhrzeiten sind nicht mehrdeutig, wenn einer exakt passt.
    best_rank, second_rank = rank(ordered[0]), (rank(ordered[1]) if len(ordered) > 1 else None)
    ambiguous = (
        second_rank is not None
        and second_rank[1] == best_rank[1]
        and second_rank[0] >= best_rank[0] - COMPETITOR_MARGIN
    )

    ref = _ref_from_candidate(cand, also_in)
    differences: list[dict[str, Any]] = []
    additions: list[dict[str, Any]] = []
    if moved_tier:
        differences.append({"field": "date", "new": found_day.isoformat(), "old": cand["start"].date().isoformat()})

    cand_timed = not cand["all_day"]
    if found_begin is not None and cand_timed:
        if cand["start"] != found_begin:
            differences.append({"field": "time", "new": _clock(found_begin), "old": _clock(cand["start"])})
    elif found_begin is not None and not cand_timed:
        additions.append({"field": "time", "value": _clock(found_begin)})

    found_end = formatting.parse_event_value(event.get("end"), tz) if event.get("end") else None
    if found_begin is not None and cand_timed and found_end and found_end[1] is not None:
        if cand["end"] > cand["start"]:
            if cand["end"] != found_end[1]:
                differences.append({"field": "end", "new": _clock(found_end[1]), "old": _clock(cand["end"])})
        else:
            additions.append({"field": "end", "value": _clock(found_end[1])})

    relation = location_relation(event.get("location"), cand.get("location"))
    if relation in ("added", "detail"):
        additions.append({"field": "location", "value": str(event.get("location") or "")})
    elif relation == "different":
        differences.append({"field": "location", "new": str(event.get("location") or ""), "old": cand.get("location") or ""})

    if similarity < IDENTICAL_SIMILARITY:
        differences.insert(0, {"field": "title", "new": title, "old": cand.get("summary") or ""})

    diff = {"differences": differences, "additions": additions, "source": "rule"}

    if cand.get("recurring"):
        diff["differences"] = [{"field": "series", "value": cand.get("summary") or ""}]
        diff["additions"] = []
        return MatchResult("unclear", ref, diff, False, "series", cand)
    if ambiguous:
        return MatchResult("unclear", ref, {**diff, "differences": differences + [{"field": "ambiguous"}]},
                           False, "ambiguous", cand)
    time_differs = any(item["field"] in ("time", "date") for item in differences)
    if similarity >= IDENTICAL_SIMILARITY:
        if differences:
            return MatchResult("changed", ref, diff, False, "changed", cand)
        if additions:
            return MatchResult("supplemented", ref, diff, False, "supplemented", cand)
        return MatchResult("identical", ref, diff, safe_confidence, "identical", cand)
    if similarity >= SIMILAR_SIMILARITY and time_differs:
        return MatchResult("changed", ref, diff, False, "changed_similar_title", cand)
    return MatchResult("unclear", ref, diff, False, "similar_title", cand)


# ---------- KI-Nachfrage ----------

def _compare(
    compare: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None],
    event: dict[str, Any],
    title: str,
    ref: dict[str, Any],
) -> dict[str, Any] | None:
    """Fragt die KI (nur Titel, Zeiten, Ort). Jeder Fehler ⇒ None – die KI ist nur Zusatz."""
    found = {"title": title, "start": event.get("start"), "end": event.get("end"), "location": event.get("location") or ""}
    existing = {key: ref.get(key) for key in ("summary", "start", "end", "all_day", "location")}
    try:
        return compare(found, existing)
    except Exception as error:
        logger.warning("KI-Vergleich zu einem möglichen vorhandenen Termin fehlgeschlagen: %s", type(error).__name__)
        return None


def _verdict(answer: dict[str, Any] | None) -> str:
    if not answer or answer.get("same") is None:
        return "unsure"
    return "same" if answer["same"] else "different"


def _from_ai_answer(ref: dict[str, Any], answer: dict[str, Any], candidate: dict[str, Any] | None, fallback: dict[str, Any] | None = None) -> MatchResult:
    """Die KI bestätigt nur: nie allein „identical“ – höchstens „ergänzt“/„abweichend“, sonst „ähnlich“."""
    differences = [{"field": "text", "value": text} for text in answer.get("differences", [])]
    additions = [{"field": "text", "value": text} for text in answer.get("additions", [])]
    diff = {"differences": differences or (fallback or {}).get("differences", []), "additions": additions,
            "source": "ai", "ai_verdict": "same"}
    state = "changed" if differences else ("supplemented" if additions else "unclear")
    return MatchResult(state, ref, diff, False, "ai", candidate, "same")


def _ask_ai(
    result: MatchResult,
    event: dict[str, Any],
    title: str,
    compare: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None],
) -> MatchResult:
    answer = _compare(compare, event, title, result.ref or {})
    verdict = _verdict(answer)
    if verdict == "different":
        return MatchResult()
    if verdict != "same":
        return result
    return _from_ai_answer(result.ref or {}, answer or {}, result.candidate, result.diff)


def _confirm_identical(
    result: MatchResult,
    event: dict[str, Any],
    title: str,
    compare: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None],
) -> MatchResult:
    """Zweitprüfung: Automatisch archiviert wird nur, wenn die KI „derselbe Termin“ bestätigt."""
    verdict = _verdict(_compare(compare, event, title, result.ref or {}))
    result.diff["ai_verdict"] = verdict
    result.ai = verdict
    if verdict == "same":
        return result
    result.safe = False  # unsicher oder Fehler: bleibt sichtbar (Probelauf), nie lautlos weg
    if verdict == "different":
        return MatchResult(
            "unclear", result.ref,
            {"differences": [{"field": "ai_different"}], "additions": [], "source": "ai", "ai_verdict": "different"},
            False, "ai_different", result.candidate, "different",
        )
    return result


def _ask_same_time(
    settings: Any,
    event: dict[str, Any],
    title: str,
    found_day: date,
    found_begin: datetime,
    claimed: set[tuple[str, str, str]],
    compare: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None],
) -> MatchResult | None:
    """Termin zur selben Uhrzeit, aber mit ganz anderem Titel („Arzttermin Ben“ ↔ „Kinderarzt Ben“)."""
    rows = calendar_backup.events_in_range(
        settings.calendar_store_path, found_day, found_day, settings.caldav_timezone,
        excluded_calendars(settings.database_path),
    )
    candidates = [
        cand for cand in rows
        if not cand["all_day"] and not cand.get("recurring") and cand["start"] == found_begin
        and _claim_key(cand) not in claimed
        and strict_title_similarity(title, cand.get("summary") or "") < POSSIBLE_SIMILARITY
    ]
    candidates.sort(key=lambda cand: cand["calendar"] != event.get("person"))
    for cand in candidates[:2]:
        ref = _ref_from_candidate(cand, [])
        answer = _compare(compare, event, title, ref)
        if _verdict(answer) == "same":
            claimed.add(_claim_key(cand))
            return _from_ai_answer(ref, answer or {}, cand)
    return None


# ---------- Frühere Vorschläge ----------

def _check_suggestions(
    settings: Any,
    event: dict[str, Any],
    title: str,
    exclude_source_key: str | None,
    safe_confidence: bool,
) -> MatchResult | None:
    """Gleicher Termin schon als offener oder übertragener Vorschlag vorhanden (Titel, Start gleich)."""
    start_key = db._normalized_start(str(event["start"]))
    title_tokens = strict_title_tokens(title)
    if not title_tokens:
        return None
    with db.connect(settings.database_path) as connection:
        rows = connection.execute(
            "SELECT id, title, starts_at, ends_at, location, person, icloud_calendar, icloud_exported_at, "
            "source_key FROM suggestions WHERE cancelled_at IS NULL "
            "AND (dismissed = 0 OR icloud_exported_at IS NOT NULL) ORDER BY id DESC LIMIT 500"
        ).fetchall()
    for row in rows:
        if exclude_source_key and row["source_key"] == exclude_source_key:
            continue
        if db._normalized_start(str(row["starts_at"])) != start_key:
            continue
        if strict_title_tokens(row["title"]) != title_tokens:
            continue
        if location_relation(event.get("location"), row["location"]) == "different":
            continue
        additions = []
        if location_relation(event.get("location"), row["location"]) in ("added", "detail"):
            additions.append({"field": "location", "value": str(event.get("location") or "")})
        ref = {
            "kind": "suggestion",
            "id": int(row["id"]),
            "summary": row["title"],
            "start": row["starts_at"],
            "calendar": row["icloud_calendar"] or row["person"] or "",
            "exported": bool(row["icloud_exported_at"]),
        }
        diff = {"differences": [], "additions": additions, "source": "rule"}
        if additions:
            return MatchResult("supplemented", ref, diff, False, "suggestion_supplemented")
        return MatchResult("identical", ref, diff, safe_confidence, "suggestion")
    return None
