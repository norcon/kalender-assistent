import asyncio
import json
import logging
import os
import shutil
import signal
import hashlib
import hmac
import secrets
import re
import threading
from collections import Counter, deque
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any
from functools import partial
import time
import zoneinfo
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    Response,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from . import (
    access,
    version,
    backup,
    calendar_backup,
    caldav,
    connections,
    db,
    formatting,
    health,
    mail,
    mail_idle,
    demo,
    event_update,
    i18n,
    notify,
    setup_wizard,
    updates,
    person_learning,
    recurrence,
    settings_store,
)
from .config import Settings
from .i18n import _

# Eingebaute Standards (bzw. Werte aus .env älterer Installationen); die in der
# Datenbank gespeicherten Einstellungen liegen darüber.
_env_settings = Settings.from_env()
settings = _env_settings
logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))
# Filter lesen die aktuelle Zeitzone bei jedem Aufruf (Einstellungen sind änderbar).
templates.env.filters["event_time"] = lambda value: formatting.event_time(
    value, settings.caldav_timezone
)
templates.env.filters["event_range"] = lambda start, end: formatting.event_range(
    start, end, settings.caldav_timezone
)
templates.env.filters["timestamp"] = lambda value: formatting.timestamp(
    value, settings.caldav_timezone
)
templates.env.filters["relative_time"] = formatting.relative_time
templates.env.globals["app_version"] = version.VERSION
templates.env.globals["app_released"] = version.RELEASED
templates.env.globals["demo_mode"] = False  # wird in _reload_settings gesetzt
templates.env.globals["setup_mode"] = False
templates.env.globals["setup_skipped"] = False
SETUP_SKIPPED_KEY = "setup_skipped"
templates.env.globals["_"] = i18n.gettext
templates.env.globals["_n"] = i18n.ngettext
templates.env.globals["current_lang"] = i18n.current
templates.env.globals["languages"] = i18n.LANGUAGES
templates.env.filters["history_label"] = formatting.history_label
templates.env.filters["recurrence_text"] = recurrence.describe
templates.env.filters["sender_address"] = db.sender_address
templates.env.filters["sender_domain"] = db.sender_domain
templates.env.filters["filesize"] = formatting.file_size
templates.env.filters["duration"] = formatting.duration
def _calendar_names() -> list[str]:
    """Zielkalender, in die die App schreiben darf (Einstellungen → Zielkalender)."""
    return [item["name"] for item in db.list_target_calendars(settings.database_path)]
_mail_check_lock = asyncio.Lock()
_suggestion_lock = asyncio.Lock()
_activity_lock = threading.Lock()
_activity_entries: deque[dict[str, object]] = deque(maxlen=200)
_next_activity_id = 1
_check_state: dict[str, object] = {
    "status": "idle",
    "started_at": None,
    "completed_at": None,
}


class _ActivityLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        global _next_activity_id
        if not record.name.startswith(
            (
                "src.app",
                "src.mail",
                "src.backup",
                "src.calendar_backup",
                "src.mail_idle",
                "src.settings_store",
            )
        ):
            return
        try:
            message = record.getMessage()
            message = re.sub(
                r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[Adresse]", message
            )
            message = re.sub(
                r"(://[^:/\s]+:)[^@\s/]+@", r"\1[redacted]@", message
            )
            message = " ".join(message.split())[:500]
            with _activity_lock:
                _activity_entries.append(
                    {
                        "id": _next_activity_id,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "level": record.levelname,
                        "message": message,
                    }
                )
                _next_activity_id += 1
        except Exception:
            self.handleError(record)


logging.getLogger("src").addHandler(_ActivityLogHandler())


def _update_check_state(
    status: str, *, started_at: str | None = None, completed_at: str | None = None
) -> None:
    _check_state["status"] = status
    if started_at is not None:
        _check_state["started_at"] = started_at
    if completed_at is not None:
        _check_state["completed_at"] = completed_at


_mail_recheck_requested = False


def _remember_mail_result(**values: str) -> None:
    try:
        db.set_service_state(settings.database_path, **values)
    except Exception as error:  # Status ist Zusatzinfo, darf Abruf nicht stören
        logger.warning("Abrufstatus konnte nicht gespeichert werden: %s", error)


async def _perform_mail_check(trigger: str) -> bool:
    started_at = datetime.now(timezone.utc).isoformat()
    _update_check_state("running", started_at=started_at)
    logger.info("Postfachprüfung gestartet (%s).", trigger)
    try:
        before_id = await asyncio.to_thread(db.max_suggestion_id, settings.database_path)
    except Exception:  # noqa: BLE001 – nur für Benachrichtigungen
        before_id = None
    try:
        await asyncio.to_thread(mail.poll_mailbox, settings)
    except Exception as error:
        completed_at = datetime.now(timezone.utc).isoformat()
        _update_check_state("error", completed_at=completed_at)
        _remember_mail_result(
            mail_last_error=completed_at, mail_last_error_type=type(error).__name__
        )
        logger.error("Postfachprüfung fehlgeschlagen (%s).", type(error).__name__)
        return False

    completed_at = datetime.now(timezone.utc).isoformat()
    _update_check_state("success", completed_at=completed_at)
    _remember_mail_result(mail_last_success=completed_at)
    logger.info("Postfachprüfung abgeschlossen.")
    if before_id is not None:
        automatic = await _auto_export(before_id)
        await _notify_new_suggestions(before_id, automatic)
    return True


async def _auto_export(before_id: int) -> list[dict[str, Any]]:
    """Neue Vorschläge mit Auto-Übernahme-Regel direkt nach iCloud übertragen."""
    if not _caldav_configured() or settings.demo_mode:
        return []
    try:
        candidates = await asyncio.to_thread(
            db.auto_export_candidates, settings.database_path, before_id,
            datetime.now(ZoneInfo(settings.caldav_timezone)).date().isoformat(),
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Auto-Übernahme: Prüfung fehlgeschlagen (%s).", type(error).__name__)
        return []
    exported = []
    for item in candidates:
        try:
            async with _suggestion_lock:
                await _send_suggestion_to_icloud(item["id"], resend=False)
        except HTTPException as error:
            logger.warning("Auto-Übernahme von „%s“ nicht möglich: %s – bleibt als Vorschlag.", item["title"], error.detail)
            continue
        db.add_suggestion_history(
            settings.database_path, item["id"], "auto_exported",
            {"rule": item["rule"], "min_confidence": item["min_confidence"]},
        )
        logger.info(
            "„%s“ automatisch in „%s“ eingetragen (Regel %s, ab %d %%).",
            item["title"], item["person"], item["rule"], item["min_confidence"],
        )
        exported.append(item)
    return exported


# ---------- Benachrichtigungen ----------

def _in_language(function, *args, **kwargs):
    token = i18n.activate(settings.language if settings.language in i18n.LANGUAGES else "de")
    try:
        return function(*args, **kwargs)
    finally:
        i18n.reset(token)


async def _notify_new_suggestions(before_id: int, automatic: list[dict[str, Any]] | None = None) -> None:
    if settings.notify_suggestions != "1" or not notify.channels(settings):
        return
    automatic = automatic or []
    try:
        auto_ids = {item["id"] for item in automatic}
        items = [item for item in await asyncio.to_thread(db.new_open_suggestions, settings.database_path, before_id)
                 if item["id"] not in auto_ids]
        if not items and not automatic:
            return

        def text() -> tuple[str, str]:
            if items:
                title = i18n.ngettext("{count} neuer Terminvorschlag", "{count} neue Terminvorschläge", len(items))
            else:
                title = i18n.ngettext("{count} Termin automatisch eingetragen", "{count} Termine automatisch eingetragen", len(automatic))
            if settings.notify_detail == "anzahl":
                lines = [_("Zum Prüfen in der App öffnen.")]
                if items and automatic:
                    lines.insert(0, i18n.ngettext("{count} Termin automatisch eingetragen", "{count} Termine automatisch eingetragen", len(automatic)) + ".")
                return title, "\n".join(lines)
            lines = [f"• {item['title']} – {formatting.event_time(item['starts_at'], settings.caldav_timezone)}" for item in items[:8]]
            if len(items) > 8:
                lines.append(_("… und {count} weitere", count=len(items) - 8))
            if automatic:
                if items:
                    lines.append("")
                lines.append(_("Automatisch eingetragen:"))
                lines += [f"• {item['title']} → {item['person']}" for item in automatic[:8]]
            return title, "\n".join(lines)

        title, message = _in_language(text)
        await asyncio.to_thread(notify.send, settings, title, message)
    except Exception as error:  # noqa: BLE001 – Benachrichtigung darf den Abruf nicht stören
        logger.warning("Benachrichtigung über neue Vorschläge fehlgeschlagen: %s", type(error).__name__)


_outage_since: dict[str, float] = {}
OUTAGE_KEYS = {"mail": "Postfach", "ai": "KI-Server", "icloud": "iCloud"}


def _check_outages(now: float | None = None) -> None:
    """Länger andauernde Fehler melden – und die Entwarnung."""
    now = now if now is not None else time.monotonic()
    state = db.get_service_state(settings.database_path)
    items = {item["key"]: item for item in _in_language(_status_summary)}
    for key, label in OUTAGE_KEYS.items():
        item = items.get(key)
        flag = f"notified_outage_{key}"
        if item and item["state"] == "error":
            started = _outage_since.setdefault(key, now)
            if not state.get(flag) and now - started >= settings.notify_outage_minutes * 60:
                _in_language(lambda: notify.send(
                    settings, _("Störung: {name}", name=_(label)),
                    _("{name} ist seit über {minutes} Minuten gestört: {text}", name=_(label),
                      minutes=settings.notify_outage_minutes, text=item["text"]),
                    path="/protokoll", urgent=True,
                ))
                db.set_service_state(settings.database_path, **{flag: "1"})
        else:
            _outage_since.pop(key, None)
            if state.get(flag):
                _in_language(lambda: notify.send(
                    settings, _("Wieder in Ordnung: {name}", name=_(label)),
                    _("{name} funktioniert wieder.", name=_(label)),
                ))
                db.set_service_state(settings.database_path, **{flag: ""})


def _check_new_version() -> None:
    if not settings.update_check:
        return
    available = updates.releases(settings.update_repository)
    current = updates.parse_version(version.VERSION)
    if not available or not current or available[0]["key"] <= current:
        return
    newest = available[0]["version"]
    if db.get_service_state(settings.database_path).get("notified_version") == newest:
        return
    _in_language(lambda: notify.send(
        settings, _("Neue Version {version}", version=newest),
        _("Kalender-Assistent {version} ist verfügbar (installiert: {current}). Update unter Einstellungen → Version und Updates.",
          version=newest, current=version.VERSION),
        path="/einstellungen#version",
    ))
    db.set_service_state(settings.database_path, notified_version=newest)


async def _notification_worker() -> None:
    await asyncio.sleep(60)  # Start abwarten, Status soll erst ermittelt sein
    last_version_check = 0.0
    while True:
        try:
            if notify.channels(settings):
                if settings.notify_outages == "1":
                    await asyncio.to_thread(_check_outages)
                if settings.notify_updates == "1" and time.monotonic() - last_version_check > 6 * 3600:
                    last_version_check = time.monotonic()
                    await asyncio.to_thread(_check_new_version)
        except Exception as error:  # noqa: BLE001
            logger.warning("Prüfung für Benachrichtigungen fehlgeschlagen: %s", type(error).__name__)
        await asyncio.sleep(120)


async def _perform_with_followups(trigger: str) -> bool:
    """Abruf; wurde währenddessen eine neue Mail gemeldet, direkt nochmal."""
    global _mail_recheck_requested
    _mail_recheck_requested = False
    succeeded = await _perform_mail_check(trigger)
    while _mail_recheck_requested:
        _mail_recheck_requested = False
        succeeded = await _perform_mail_check("während des Abrufs neu gemeldet")
    return succeeded


async def _on_new_mail() -> None:
    global _mail_recheck_requested
    if _mail_check_lock.locked():
        _mail_recheck_requested = True
        logger.info("Neue E-Mail wird direkt nach dem laufenden Abruf geprüft.")
        return
    async with _mail_check_lock:
        await _perform_with_followups("neue E-Mail")


async def _run_scheduled_mail_check() -> None:
    if _mail_check_lock.locked():
        logger.info(
            "Automatische Postfachprüfung verschoben; ein anderer Abruf läuft bereits."
        )
        async with _mail_check_lock:
            pass
        return
    async with _mail_check_lock:
        await _perform_with_followups("automatisch")


_mail_worker_interval = [0]


def _poll_seconds() -> int:
    return health.effective_poll_seconds(
        settings, _idle_state()
    )


async def _mail_worker() -> None:
    while True:
        await _run_scheduled_mail_check()
        # In kurzen Schritten warten, damit ein geändertes Intervall und ein
        # Ausfall der IDLE-Verbindung (→ wieder häufiger abrufen) sofort gelten.
        last_run = time.monotonic()
        interval = _poll_seconds()
        if interval != _mail_worker_interval[0]:
            if _mail_worker_interval[0]:
                logger.info(
                    "Automatischer Postfachabruf jetzt alle %d Minuten (%s).",
                    round(interval / 60),
                    "Sofort-Erkennung aktiv"
                    if health.idle_active(_idle_state())
                    else "ohne Sofort-Erkennung",
                )
            _mail_worker_interval[0] = interval
        while time.monotonic() - last_run < _poll_seconds():
            await asyncio.sleep(5)


# Verbindungsdaten aus der verschlüsselten Ablage (None = Ablage nicht lesbar → .env)
_connection_state: dict[str, Any] = {"ok": False, "error": None, "cleanup": {}, "cleanup_message": None}


def _connection_values() -> dict[str, str] | None:
    if _env_settings.demo_mode or not _connection_state["ok"]:
        return None
    try:
        return connections.values(connections.load(_env_settings.database_path))
    except connections.StoreError as error:
        _connection_state.update(ok=False, error=str(error))
        logger.error("Gespeicherte Verbindungen nicht lesbar (%s); es gelten die Werte aus .env.", error)
        return None


def _migrate_connections() -> None:
    """Beim Start: Verbindungsdaten aus .env verschlüsselt übernehmen."""
    if _env_settings.demo_mode:
        return
    try:
        _absorbed, removable = connections.absorb_env(_env_settings.database_path, os.environ)
    except Exception as error:  # noqa: BLE001 – dann gelten die Werte aus .env
        _connection_state.update(ok=False, error=type(error).__name__)
        logger.error("Verbindungsdaten konnten nicht übernommen werden (%s); es gelten die Werte aus .env.",
                     type(error).__name__)
        return
    _connection_state.update(ok=True, error=None, cleanup=removable)


def _migrate_env_settings() -> None:
    """Beim Start: Einstellungswerte aus .env in die Datenbank übernehmen."""
    if _env_settings.demo_mode:
        return
    try:
        _absorbed, removable = settings_store.absorb_env(
            _env_settings.database_path, os.environ,
            targets_set=bool(db.list_target_calendars(_env_settings.database_path)),
        )
        removable.update(access.absorb_env(_env_settings.database_path, os.environ))
    except Exception as error:  # noqa: BLE001 – dann gelten die Werte aus .env
        logger.error("Einstellungen aus .env konnten nicht übernommen werden (%s).", type(error).__name__)
        return
    _connection_state["cleanup"] = {**(_connection_state.get("cleanup") or {}), **removable}
    _reload_settings()


_background_tasks: set[asyncio.Task] = set()


async def _delayed_env_cleanup() -> None:
    await asyncio.sleep(15)  # Updater ggf. erst starten lassen
    try:
        await _cleanup_env_file()
    except Exception as error:  # noqa: BLE001
        logger.warning(".env-Aufräumen fehlgeschlagen: %s", type(error).__name__)


async def _cleanup_env_file() -> None:
    """Übernommene Werte über den Updater aus .env entfernen."""
    removable = dict(_connection_state.get("cleanup") or {})
    if not removable:
        return
    ok, message, removed = await asyncio.to_thread(updates.cleanup_env, settings.updater_url, removable)
    if ok:
        _connection_state.update(cleanup={}, cleanup_message=None)
        if removed:
            logger.info(".env aufgeräumt: %s (gilt jetzt aus der App).", ", ".join(removed))
    else:
        _connection_state["cleanup_message"] = message
        logger.warning(".env konnte nicht aufgeräumt werden (%s); die Werte bleiben dort, gelten aber aus der App.", message)


def _reload_settings() -> None:
    global settings
    stored = _connection_values()
    base = _env_settings if stored is None else Settings.from_env(stored)
    settings = settings_store.apply_overrides(
        base, db.get_app_settings(_env_settings.database_path)
    )
    # Übersprungene Einrichtung: App läuft ohne Postfach, bis es unter Verbindungen eingetragen ist.
    skipped = settings.setup_mode and bool(
        db.get_service_state(settings.database_path).get(SETUP_SKIPPED_KEY)
    )
    if skipped:
        settings = replace(settings, setup_mode=False)
    if not settings.demo_mode:
        settings = replace(settings, password_hash=access.load(_env_settings.database_path))
    logging.getLogger().setLevel(getattr(logging, settings.log_level, logging.INFO))
    i18n.set_service_name(settings.caldav_name)
    caldav.set_auth_mode(settings.caldav_auth)
    templates.env.globals["demo_mode"] = settings.demo_mode
    templates.env.globals["setup_mode"] = settings.setup_mode
    templates.env.globals["setup_skipped"] = skipped


async def _run_backup(*, prune: bool = True) -> Path:
    return await asyncio.to_thread(
        partial(
            backup.create_backup,
            settings.database_path,
            settings.backup_dir,
            settings.backup_keep_days,
            prune=prune,
        )
    )


async def _backup_worker() -> None:
    while True:
        try:
            local_now = datetime.now(ZoneInfo(settings.caldav_timezone))
            due = await asyncio.to_thread(
                backup.backup_due, settings.backup_dir, settings.backup_hour, local_now
            )
            if due:
                await _run_backup()
        except Exception as error:
            logger.error("Datenbanksicherung fehlgeschlagen: %s", error)
            await asyncio.sleep(3600)  # nicht im Minutentakt wiederholen
        await asyncio.sleep(300)


def _local_now() -> datetime:
    return datetime.now(ZoneInfo(settings.caldav_timezone)).replace(tzinfo=None)


def archive_past_suggestions() -> int:
    now_local = _local_now()
    ended = [
        item["id"]
        for item in db.list_suggestions(settings.database_path)
        if not item["keep_active"]
        and formatting.event_has_ended(
            item, now_local, settings.caldav_timezone, settings.default_event_minutes
        )
    ]
    archived = db.auto_archive_suggestions(settings.database_path, ended)
    if archived:
        logger.info(
            "%d vergangene(r) Terminvorschlag/-vorschläge automatisch archiviert.",
            archived,
        )
    return archived


async def _archive_worker() -> None:
    while True:
        try:
            async with _suggestion_lock:
                archive_past_suggestions()
        except Exception as error:
            logger.error("Automatisches Archivieren fehlgeschlagen: %s", error)
        await asyncio.sleep(60)


_calendar_backup_lock = asyncio.Lock()
EXCLUDED_CALENDARS_KEY = "calendar_backup_excluded"


def _caldav_configured() -> bool:
    return settings.demo_mode or bool(settings.caldav_username and settings.caldav_app_password)


def _excluded_calendars() -> set[str]:
    raw = db.get_app_settings(settings.database_path).get(EXCLUDED_CALENDARS_KEY)
    try:
        return set(json.loads(raw)) if raw else set()
    except (ValueError, TypeError):
        return set()


def _calendar_backup_sync() -> dict[str, object]:
    """Kalender ermitteln, ausgewählte sichern, Alte aufräumen (läuft im Thread)."""
    found = caldav.discover_icloud_calendars(
        settings.caldav_url,
        settings.caldav_username,
        settings.caldav_app_password,
        settings.caldav_timeout_seconds,
    )
    calendars = [
        {"name": str(item["name"]), "url": str(item["calendar_url"]), "color": item.get("color")}
        for item in found
    ]
    store = settings.calendar_store_path
    calendar_backup.remember_calendars(store, calendars)
    excluded = _excluded_calendars()
    selected = [item for item in calendars if item["name"] not in excluded]
    with caldav.open_client(
        settings.caldav_username,
        settings.caldav_app_password,
        settings.caldav_timeout_seconds,
    ) as client:
        result = calendar_backup.take_snapshot(
            store,
            selected,
            lambda url: caldav.list_event_etags(client, url),
            lambda url, hrefs: caldav.fetch_events(client, url, hrefs),
        )
    _check_mass_deletion(result)
    calendar_backup.prune(store, settings.calendar_keep_days)
    return result


MASS_DELETE_KEY = "mass_delete_alert"


def _check_mass_deletion(result: dict[str, Any]) -> None:
    """Fehlen plötzlich viele Termine, Warnung merken (Startseite, Sicherungen)."""
    hits = calendar_backup.mass_deletion(result)
    if not hits:
        return
    store = settings.calendar_store_path
    snapshot_id = int(result["snapshot_id"])
    alert = {
        "snapshot_id": snapshot_id,
        "before_id": calendar_backup.previous_snapshot_id(store, snapshot_id),
        "taken_at": datetime.now(timezone.utc).isoformat(),
        "deleted": sum(hit["deleted"] for hit in hits),
        "calendars": hits,
    }
    db.set_service_state(settings.database_path, **{MASS_DELETE_KEY: json.dumps(alert, ensure_ascii=False)})
    logger.warning(
        "Kalendersicherung: auffällig viele Termine fehlen plötzlich (%s).",
        ", ".join(f"{hit['calendar']}: {hit['deleted']} von {hit['before']}" for hit in hits),
    )
    if settings.notify_outages == "1" and notify.channels(settings):
        _in_language(lambda: notify.send(
            settings, _("Auffällig viele Termine fehlen"),
            _("Bei der Kalendersicherung fehlten plötzlich {count} Termine ({calendars}). Wurde versehentlich etwas gelöscht?",
              count=alert["deleted"], calendars=", ".join(hit["calendar"] for hit in hits)),
            path=(_mass_alert() or {}).get("link") or "/sicherungen#kalender", urgent=True,
        ))


def _mass_alert() -> dict[str, Any] | None:
    raw = db.get_service_state(settings.database_path).get(MASS_DELETE_KEY)
    try:
        alert = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not alert or not alert.get("before_id"):
        return alert
    alert["link"] = "/sicherungen?" + urlencode(
        {"stand": alert["before_id"], "status": "gelöscht", "zeitraum": "alle"}
    ) + "#kalender"
    return alert


templates.env.globals["mass_alert"] = _mass_alert


async def _run_calendar_backup() -> dict[str, object]:
    async with _calendar_backup_lock:
        return await asyncio.to_thread(_calendar_backup_sync)


_last_backup_trigger = 0.0


def _trigger_calendar_backup(loop: asyncio.AbstractEventLoop) -> None:
    """Aus dem Mail-Thread: Kalendersicherung im Hintergrund anstoßen (höchstens alle 5 Minuten),
    damit der Abgleich neuer Funde mit iCloud einen frischen Stand hat. Nur Lesen von iCloud."""
    global _last_backup_trigger
    if not _caldav_configured() or _calendar_backup_lock.locked() or time.monotonic() - _last_backup_trigger < 300:
        return
    _last_backup_trigger = time.monotonic()
    asyncio.run_coroutine_threadsafe(_run_calendar_backup_quietly(), loop)


def _calendar_backup_due(now: datetime) -> bool:
    snapshots = calendar_backup.list_snapshots(settings.calendar_store_path, limit=1)
    if not snapshots:
        return True
    last = datetime.fromisoformat(str(snapshots[0]["taken_at"]))
    return now - last >= timedelta(minutes=settings.calendar_backup_minutes)


async def _calendar_backup_worker() -> None:
    try:
        await asyncio.to_thread(calendar_backup.backfill, settings.calendar_store_path)
    except Exception as error:
        logger.warning("Nachträgliche Auswertung der Kalendersicherung fehlgeschlagen: %s", error)
    await asyncio.sleep(20)  # Start nicht mit Netzwerkzugriffen ausbremsen
    while True:
        try:
            if (
                _caldav_configured()
                and not _calendar_backup_lock.locked()
                and await asyncio.to_thread(
                    _calendar_backup_due, datetime.now(timezone.utc)
                )
            ):
                await _run_calendar_backup()
        except Exception as error:
            logger.error(
                "Kalendersicherung fehlgeschlagen: %s",
                f"HTTP {error.response.status_code}"
                if isinstance(error, httpx.HTTPStatusError)
                else type(error).__name__,
            )
            await asyncio.sleep(600)  # nicht im Minutentakt wiederholen
        await asyncio.sleep(60)


_ai_state: dict[str, object] | None = None
_idle_watchers: list[mail_idle.IdleWatcher] = []


def _idle_state() -> dict[str, Any] | None:
    """Zustand der Sofort-Erkennung; bei mehreren Postfächern der ungünstigste."""
    states = [watcher.state for watcher in _idle_watchers]
    if len(states) <= 1:
        return states[0] if states else None
    for status in ("error", "connecting", "starting", "unsupported", "stopped"):
        hit = next((state for state in states if state["status"] == status), None)
        if hit:
            return hit
    return states[0]
_workers: dict[str, asyncio.Task] = {}
_heartbeat = time.monotonic()
_stop_threads = threading.Event()
HANG_SECONDS = 300


async def _ai_check_worker() -> None:
    global _ai_state
    while True:
        try:
            _ai_state = await asyncio.to_thread(health.check_ai_server, settings)
        except Exception as error:
            logger.warning("KI-Server-Prüfung fehlgeschlagen: %s", type(error).__name__)
        await asyncio.sleep(300)


def _start_idle_watcher(loop: asyncio.AbstractEventLoop) -> None:
    boxes = settings.mailboxes()
    for index, box in enumerate(boxes):
        watcher = mail_idle.IdleWatcher(
            lambda index=index: settings.mailboxes()[index],
            lambda: asyncio.run_coroutine_threadsafe(_on_new_mail(), loop),
            _stop_threads,
            label=box.mailbox_label if len(boxes) > 1 else "",
        )
        _idle_watchers.append(watcher)
        threading.Thread(target=watcher.run, name=f"imap-idle-{index + 1}", daemon=True).start()


def _hang_watchdog() -> None:
    """Eigener Thread: Reagiert die App minutenlang nicht, Prozess beenden.

    Docker startet den Container dank restart: unless-stopped neu.
    """
    while not _stop_threads.wait(30):
        if time.monotonic() - _heartbeat > HANG_SECONDS:
            logger.critical(
                "Die Anwendung reagiert seit über %d Sekunden nicht; Neustart.",
                HANG_SECONDS,
            )
            os._exit(1)


async def _heartbeat_worker() -> None:
    """Hält den Watchdog wach und erkennt ausgefallene Hintergrundprozesse."""
    global _heartbeat
    while True:
        _heartbeat = time.monotonic()
        dead = [name for name, task in _workers.items() if task.done()]
        if dead:
            logger.critical(
                "Hintergrundprozess ausgefallen (%s); Dienst wird neu gestartet.",
                ", ".join(dead),
            )
            os.kill(os.getpid(), signal.SIGTERM)
            return
        await asyncio.sleep(10)


def _start_watchdog() -> None:
    threading.Thread(target=_hang_watchdog, name="watchdog", daemon=True).start()


def _start_workers() -> None:
    """Startet die passenden Hintergrundprozesse, die noch nicht laufen."""
    workers = {
        "Datenbanksicherung": _backup_worker,
        "Archivierung": _archive_worker,
    }
    if not (settings.demo_mode or settings.setup_mode):  # Demo/Einrichtung: keine Verbindungen nach außen
        _loop = asyncio.get_running_loop()
        mail.set_backup_trigger(lambda: _trigger_calendar_backup(_loop))
        workers.update({
            "Kalendersicherung": _calendar_backup_worker,
            "KI-Prüfung": _ai_check_worker,
            "Benachrichtigungen": _notification_worker,
        })
        if settings.mail_configured:
            workers["Postfachabruf"] = _mail_worker
    for name, worker in workers.items():
        if name not in _workers:
            _workers[name] = asyncio.create_task(worker())
    if "Postfachabruf" in workers and not _idle_watchers:
        _start_idle_watcher(asyncio.get_running_loop())


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _heartbeat
    db.initialize(settings.database_path)
    _migrate_connections()
    _reload_settings()
    if settings.demo_mode:
        demo_language = "en" if settings.language == "en" else "de"
        demo.install_fakes(demo_language)
        demo.seed(settings.database_path, settings.calendar_store_path, demo_language)
    adopted = db.seed_target_calendars(
        settings.database_path,
        calendar_backup.known_calendars(settings.calendar_store_path),
        settings.target_calendars.split(","),
    )
    if adopted:
        logger.info(
            "Zielkalender aus bisherigen Daten übernommen: %s. Anpassen unter "
            "Einstellungen → Zielkalender.",
            ", ".join(adopted),
        )
    _migrate_env_settings()
    _stop_threads.clear()
    _heartbeat = time.monotonic()
    _workers.clear()
    _idle_watchers.clear()
    _start_workers()
    heartbeat = asyncio.create_task(_heartbeat_worker())
    _start_watchdog()
    if _connection_state.get("cleanup") and not settings.demo_mode:
        _background_tasks.add(asyncio.create_task(_delayed_env_cleanup()))
    try:
        yield
    finally:
        _stop_threads.set()
        heartbeat.cancel()
        tasks = [*_workers.values(), heartbeat, *_background_tasks]
        _background_tasks.clear()
        _workers.clear()
        for worker in tasks:
            worker.cancel()
        for worker in tasks:
            try:
                await worker
            except asyncio.CancelledError:
                pass


app = FastAPI(title="Kalender-Assistent", lifespan=lifespan)
app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).parent.parent / "static")),
    name="static",
)

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _is_same_origin_request(request: Request) -> bool:
    """Schützt vor CSRF: Die Oberfläche hat keinen Login, daher dürfen fremde
    Webseiten im Browser eines Heimnetz-Nutzers keine Aktionen auslösen."""
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site in {"same-origin", "none"}
    origin = request.headers.get("origin")
    if origin is None:
        # Kein Browser-Kontext (z. B. curl) oder sehr alter Browser.
        return True
    return urlsplit(origin).netloc.casefold() == request.headers.get(
        "host", ""
    ).casefold()


@app.middleware("http")
async def reject_cross_site_requests(request: Request, call_next):
    if request.method in _UNSAFE_METHODS and not _is_same_origin_request(request):
        logger.warning(
            "Schreibende Anfrage einer fremden Webseite abgewiesen (%s %s).",
            request.method,
            request.url.path,
        )
        return JSONResponse(
            status_code=403,
            content={"detail": "Anfragen von fremden Webseiten sind nicht erlaubt."},
        )
    return await call_next(request)


@app.middleware("http")
async def select_language(request: Request, call_next):
    language = i18n.negotiate(
        request.cookies.get("lang"), settings.language, request.headers.get("accept-language")
    )
    token = i18n.activate(language)
    try:
        response = await call_next(request)
    finally:
        i18n.reset(token)
    response.headers.setdefault("Content-Language", language)
    response.headers["Vary"] = ", ".join(
        filter(None, [response.headers.get("Vary"), "Cookie, Accept-Language"])
    )
    return response


_SETUP_OPEN = ("/einrichtung", "/api/setup/", "/static/", "/i18n/", "/health", "/api/version")


@app.middleware("http")
async def setup_redirect(request: Request, call_next):
    if settings.setup_mode and request.method == "GET" and not request.url.path.startswith(_SETUP_OPEN):
        return RedirectResponse("/einrichtung", status_code=303)
    return await call_next(request)


# ---------- Zugangsschutz (optional, APP_PASSWORD in .env) ----------

SESSION_COOKIE = "ka_session"
SESSION_LONG = 30 * 24 * 3600
SESSION_SHORT = 12 * 3600
_AUTH_OPEN = ("/anmelden", "/static/", "/i18n/", "/health", "/api/version", "/api/setup/state")
_login_failures: dict[str, tuple[int, float]] = {}  # IP → (Fehlversuche, gesperrt bis)
LOGIN_FAILURE_DELAY = 1.0  # Sekunden Pause nach jedem Fehlversuch


def _session_secret() -> bytes:
    state = db.get_service_state(settings.database_path)
    secret = state.get("session_secret")
    if not secret:
        secret = secrets.token_hex(32)
        db.set_service_state(settings.database_path, session_secret=secret)
    # Das Passwort fließt mit ein: ein neues Passwort meldet alle Geräte ab.
    return hashlib.sha256(f"{secret}:{settings.password_hash}".encode()).digest()


def _session_token(expires: int) -> str:
    signature = hmac.new(_session_secret(), str(expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def _valid_session(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    expires_text, _signature = token.split(".", 1)
    if not expires_text.isdigit() or int(expires_text) < time.time():
        return False
    return hmac.compare_digest(token, _session_token(int(expires_text)))


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _safe_next(target: str) -> str:
    return target if target.startswith("/") and not target.startswith("//") else "/"


@app.middleware("http")
async def require_login(request: Request, call_next):
    if not settings.password_hash or request.url.path.startswith(_AUTH_OPEN):
        return await call_next(request)
    if _valid_session(request.cookies.get(SESSION_COOKIE)):
        return await call_next(request)
    if request.method != "GET" or request.url.path.startswith("/api/"):
        return JSONResponse(status_code=401, content={"detail": _("Bitte zuerst anmelden.")})
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse("/anmelden?" + urlencode({"weiter": target}), status_code=303)


@app.get("/anmelden", response_class=HTMLResponse)
async def login_page(request: Request, weiter: str = Query(default="/", max_length=2000), fehler: str = ""):
    if not settings.password_hash:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request=request, name="login.html", context={
        "weiter": _safe_next(weiter), "fehler": fehler,
    })


@app.post("/anmelden")
async def login_submit(request: Request):
    if not settings.password_hash:
        return RedirectResponse("/", status_code=303)
    form = parse_qs((await request.body()).decode("utf-8", errors="replace"))
    password = (form.get("passwort") or [""])[-1]
    target = _safe_next((form.get("weiter") or ["/"])[-1])
    remember = bool((form.get("bleiben") or [""])[-1])
    ip = _client_ip(request)
    failures, locked_until = _login_failures.get(ip, (0, 0.0))
    now = time.monotonic()
    if locked_until > now:
        wait = int(locked_until - now) + 1
        return RedirectResponse("/anmelden?" + urlencode({"weiter": target, "fehler": _("Zu viele Fehlversuche. Bitte {seconds} Sekunden warten.", seconds=wait)}), status_code=303)
    if not await asyncio.to_thread(access.verify_password, password, settings.password_hash):
        failures += 1
        # Ab dem 5. Fehlversuch zunehmend länger sperren (30 s, 60 s, … bis 15 Min.)
        lock = min(900, 30 * 2 ** (failures - 5)) if failures >= 5 else 0
        _login_failures[ip] = (failures, now + lock)
        await asyncio.sleep(LOGIN_FAILURE_DELAY)
        logger.warning("Fehlgeschlagene Anmeldung von %s (%d. Versuch).", ip, failures)
        return RedirectResponse("/anmelden?" + urlencode({"weiter": target, "fehler": _("Das Passwort stimmt nicht.")}), status_code=303)
    _login_failures.pop(ip, None)
    lifetime = SESSION_LONG if remember else SESSION_SHORT
    response = RedirectResponse(target, status_code=303)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        SESSION_COOKIE, _session_token(int(time.time()) + lifetime),
        max_age=lifetime if remember else None, httponly=True, samesite="lax", secure=secure,
    )
    logger.info("Anmeldung von %s.", ip)
    return response


@app.post("/abmelden")
async def logout():
    response = RedirectResponse("/anmelden", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


templates.env.globals["login_required"] = lambda: bool(settings.password_hash)


def _open_suggestion_count() -> int:
    try:
        return db.count_open_suggestions(settings.database_path)
    except Exception:  # Menü soll nie an der Zahl scheitern
        return 0


templates.env.globals["open_suggestion_count"] = _open_suggestion_count
templates.env.globals["service_name"] = i18n.service_name
templates.env.globals["notify_channels"] = lambda: notify.channels(settings)
templates.env.globals["ai_providers"] = setup_wizard.AI_PROVIDERS


def _require_setup_mode() -> None:
    if not settings.setup_mode:
        raise HTTPException(status_code=404, detail=_("Die Einrichtung ist bereits abgeschlossen."))


class SetupImapRequest(BaseModel):
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(default=993, ge=1, le=65535)
    username: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=500)
    folder: str = Field(default="INBOX", max_length=200)


class SetupAiRequest(BaseModel):
    base_url: str = Field(min_length=8, max_length=500)
    api_key: str = Field(default="", max_length=500)
    model: str = Field(default="", max_length=200)
    language: str = Field(default="de", max_length=5)
    calendars: list[dict] = Field(default_factory=list, max_length=30)


class SetupCaldavRequest(BaseModel):
    url: str = Field(default="https://caldav.icloud.com", max_length=500)
    username: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=500)


class SetupFinishRequest(BaseModel):
    language: str = Field(default="auto", max_length=5)
    timezone: str = Field(default="Europe/Berlin", max_length=64)
    imap_host: str = Field(min_length=1, max_length=253)
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_username: str = Field(min_length=1, max_length=320)
    imap_password: str = Field(min_length=1, max_length=500)
    imap_folder: str = Field(default="INBOX", max_length=200)
    ai_base_url: str = Field(min_length=8, max_length=500)
    ai_api_key: str = Field(default="", max_length=500)
    ai_model: str = Field(min_length=1, max_length=200)
    caldav_url: str = Field(default="https://caldav.icloud.com", max_length=500)
    caldav_username: str = Field(default="", max_length=320)
    caldav_password: str = Field(default="", max_length=500)
    caldav_name: str = Field(default="", max_length=60)
    app_password: str = Field(default="", max_length=200)
    targets: list[dict] = Field(default_factory=list, max_length=30)


def _setup_error(error: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(error))


@app.get("/einrichtung", response_class=HTMLResponse)
async def setup_page(request: Request):
    if not settings.setup_mode:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request=request, name="setup.html", context={
        "timezones": sorted(zone for zone in zoneinfo.available_timezones() if "/" in zone),
        "default_timezone": settings.caldav_timezone,
    })


@app.get("/api/setup/state")
async def setup_state():
    return {"setup_mode": settings.setup_mode, "version": version.VERSION}


@app.post("/api/setup/skip")
async def setup_skip():
    """Assistent überspringen: Die App startet ohne Postfach; Zugangsdaten später nachtragen."""
    _require_setup_mode()
    db.set_service_state(settings.database_path, **{SETUP_SKIPPED_KEY: datetime.now(timezone.utc).isoformat()})
    _reload_settings()
    _start_workers()
    _status_cache.clear()
    logger.info("Einrichtungsassistent übersprungen; das Postfach ist nicht eingerichtet.")
    return {"ok": True}


@app.post("/api/setup/resume")
async def setup_resume():
    """Übersprungenen Assistenten wieder öffnen (nur solange das Postfach fehlt)."""
    if settings.demo_mode or settings.mail_configured:
        raise HTTPException(status_code=404, detail=_("Die Einrichtung ist bereits abgeschlossen."))
    db.set_service_state(settings.database_path, **{SETUP_SKIPPED_KEY: ""})
    _reload_settings()
    return {"ok": True}


@app.post("/api/setup/imap")
async def setup_imap(request: SetupImapRequest):
    _require_setup_mode()
    try:
        folders = await asyncio.to_thread(setup_wizard.imap_test, request.host.strip(), request.port,
                                          request.username.strip(), request.password, request.folder.strip() or "INBOX")
    except setup_wizard.SetupError as error:
        raise _setup_error(error) from error
    return {"ok": True, "folders": folders}


@app.post("/api/setup/ai-models")
async def setup_ai_models(request: SetupAiRequest):
    _require_setup_mode()
    try:
        models = await asyncio.to_thread(setup_wizard.ai_models, request.base_url.strip(), request.api_key)
    except setup_wizard.SetupError as error:
        raise _setup_error(error) from error
    return {"ok": True, "models": models}


@app.post("/api/setup/ai-probe")
async def setup_ai_probe(request: SetupAiRequest):
    _require_setup_mode()
    calendars = [
        {"name": str(c.get("name"))[:100], "description": str(c.get("description") or "")[:500], "shared": bool(c.get("shared"))}
        for c in request.calendars if c.get("name")
    ]
    try:
        events = await asyncio.to_thread(setup_wizard.ai_probe, request.base_url.strip(), request.api_key,
                                         request.model.strip(), calendars, request.language)
    except setup_wizard.SetupError as error:
        raise _setup_error(error) from error
    subject, text = setup_wizard.sample_mail(request.language)
    return {"ok": True, "sample": text, "events": [
        {"title": e["title"], "when": formatting.event_range(e["start"], e.get("end"), settings.caldav_timezone),
         "person": e.get("person"), "confidence": round(float(e.get("confidence", 0)) * 100)}
        for e in events
    ]}


@app.post("/api/setup/caldav")
async def setup_caldav(request: SetupCaldavRequest):
    _require_setup_mode()
    try:
        calendars = await asyncio.to_thread(setup_wizard.caldav_test, request.url.strip(),
                                            request.username.strip(), request.password)
    except setup_wizard.SetupError as error:
        raise _setup_error(error) from error
    return {"ok": True, "calendars": calendars}


@app.post("/api/setup/finish")
async def setup_finish(request: SetupFinishRequest):
    _require_setup_mode()
    if request.app_password and len(request.app_password) < 8:
        raise HTTPException(status_code=422, detail=_("Das Passwort muss mindestens 8 Zeichen haben."))
    if not setup_wizard.valid_timezone(request.timezone):
        raise HTTPException(status_code=422, detail=_("Unbekannte Zeitzone, z. B. Europe/Berlin verwenden."))
    if request.language not in ("auto", "de", "en"):
        raise HTTPException(status_code=422, detail=_("Unbekannte Sprache"))
    targets = [
        {"name": str(t.get("name")).strip()[:100], "description": str(t.get("description") or "")[:500], "shared": bool(t.get("shared"))}
        for t in request.targets if str(t.get("name") or "").strip()
    ]
    stored, chosen = setup_wizard.stored_values(request.model_dump())
    for key, raw in chosen.items():
        try:
            settings_store.parse_value(settings_store.PARAMETERS_BY_KEY[key], raw)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    if any(any(ord(character) < 32 for character in value) for value in stored.values()):
        raise HTTPException(status_code=422, detail=_("Steuerzeichen oder Zeilenumbrüche sind nicht erlaubt."))
    try:
        await asyncio.to_thread(connections.update, settings.database_path, stored)
    except connections.StoreError as error:
        raise HTTPException(status_code=500, detail=_("Die Zugangsdaten ließen sich nicht verschlüsselt speichern.")) from error
    db.save_app_settings(settings.database_path, chosen)
    access.set_password(settings.database_path, request.app_password or None)
    if targets:
        db.save_target_calendars(settings.database_path, targets)
    logger.info("Ersteinrichtung abgeschlossen; die App startet mit den neuen Einstellungen neu.")
    _schedule_restart()
    return {"mode": "restart"}


@app.get("/i18n/{language}.js")
async def translations_script(language: str):
    if language not in i18n.LANGUAGES:
        raise HTTPException(status_code=404, detail=_("Unbekannte Sprache"))
    body = "window.I18N = " + json.dumps(i18n.js_catalog(language), ensure_ascii=False) + ";\n"
    return Response(
        content=body,
        media_type="application/javascript",
        headers={"Cache-Control": "public, max-age=86400"},
    )


class SuggestionUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    start: str = Field(min_length=10, max_length=40)
    end: str | None = Field(default=None, max_length=40)
    location: str | None = Field(default=None, max_length=2000)
    person: str | None = Field(default=None, max_length=2000)
    notes: str | None = Field(default=None, max_length=2000)
    # Nur ändern, wenn ausdrücklich mitgeschickt (model_fields_set).
    recurrence: dict | None = None


class ReminderRequest(BaseModel):
    reminder: str | None = Field(default=None, max_length=10)


class ExportRequest(BaseModel):
    calendar: str | None = Field(default=None, max_length=50)


class ChangeRequestLink(BaseModel):
    suggestion_id: int = Field(gt=0)


def _suggestion_label(suggestion_id: int, title: object) -> str:
    """Vorschlag für Logmeldungen: Nummer und Titel."""
    return f"{suggestion_id} „{title}“"


def _validate_event_time(value: str, field: str) -> datetime:
    try:
        if len(value) == 10:
            return datetime.combine(datetime.fromisoformat(value).date(), datetime.min.time())
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise HTTPException(
            status_code=422, detail=_("{field} muss ein gültiges ISO-Datum sein.", field=_(field))
        ) from error


def _normalize_suggestion_value(field: str, value: object) -> object:
    if field not in {"start", "end"} or value is None:
        return value
    raw_value = str(value).strip()
    try:
        if len(raw_value) == 10:
            return ("date", datetime.fromisoformat(raw_value).date())
        parsed = datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
    except ValueError:
        return raw_value
    parsed = parsed.replace(second=0, microsecond=0)
    if parsed.tzinfo is not None:
        return ("datetime", parsed.astimezone(timezone.utc))
    return ("datetime", parsed)


def _suggestion_day(item: dict[str, object], today: date) -> date | None:
    """Tag des (nächsten) Termins in lokaler Zeit."""
    if item.get("recurrence"):
        return formatting.next_occurrence(item, today, settings.caldav_timezone)
    parsed = formatting.parse_event_value(item["starts_at"], settings.caldav_timezone)
    return parsed[0] if parsed else None


def _suggestion_interval(item: dict[str, object], day: date) -> tuple[datetime, datetime] | None:
    """Zeitraum des Vorschlags an diesem Tag (None bei ganztägigen)."""
    tz = settings.caldav_timezone
    start = formatting.parse_event_value(item["starts_at"], tz)
    if not start or start[1] is None:
        return None
    end = formatting.parse_event_value(item.get("ends_at"), tz) if item.get("ends_at") else None
    duration = (
        (end[1] - start[1]) if end and end[1] else timedelta(minutes=settings.default_event_minutes)
    )
    begin = datetime.combine(day, start[1].time())
    return begin, begin + max(duration, timedelta(0))


def _day_views(suggestions: list[dict[str, object]]) -> dict[int, dict[str, object]]:
    """Je Vorschlag: iCloud-Termine am selben Tag, Überschneidungen, Dubletten."""
    today = _local_now().date()
    views: dict[int, dict[str, object]] = {}
    cache: dict[date, list[dict[str, object]]] = {}
    for item in suggestions:
        if item["icloud_exported_at"]:
            continue
        day = _suggestion_day(item, today)
        if day is None:
            continue
        try:
            if day not in cache:
                cache[day] = calendar_backup.events_on_day(
                    settings.calendar_store_path, day, settings.caldav_timezone
                )
        except Exception as error:  # Zusatzinfo, Seite nie blockieren
            logger.warning("Tagesvorschau aus iCloud nicht möglich: %s", error)
            return {}
        own_uid = caldav.event_uid(int(item["id"]))
        interval = _suggestion_interval(item, day)
        events, matches, overlaps = [], [], 0
        for event in cache[day]:
            if event["uid"] == own_uid:
                continue
            overlap = bool(
                interval
                and not event["all_day"]
                and event["start"] < interval[1]
                and (event["end"] > interval[0] or (event["end"] == event["start"] and event["start"] >= interval[0]))
            )
            same_calendar = event["calendar"] == item.get("person")
            entry = {**event, "overlap": overlap, "same_calendar": same_calendar}
            events.append(entry)
            if overlap:
                overlaps += 1
            if person_learning.title_similarity(str(item["title"]), str(event["summary"])) >= 0.6:
                matches.append(entry)
        views[int(item["id"])] = {
            "day": day,
            "events": events,
            "overlaps": overlaps,
            "overlaps_same_calendar": sum(1 for e in events if e["overlap"] and e["same_calendar"]),
            "matches": matches,
        }
    return views


def _when_label(item: dict[str, object]) -> str:
    """„morgen“, „in 3 Tagen“ … – bei Serien für den nächsten Termin."""
    today = _local_now().date()
    if item.get("recurrence"):
        day = formatting.next_occurrence(item, today, settings.caldav_timezone)
    else:
        parsed = formatting.parse_event_value(item["starts_at"], settings.caldav_timezone)
        day = parsed[0] if parsed else None
    return formatting.relative_day(day, today)


HIDE_HINT_MIN_REMOVED = 3


def _hide_hints(suggestions: list[dict[str, object]]) -> dict[int, dict[str, object]]:
    """Karten, deren Absender-Domain du bisher nur entfernt hast."""
    stats = db.sender_stats(settings.database_path)
    rules = db.list_ignored_senders(settings.database_path, "hide") + db.list_ignored_senders(
        settings.database_path, "show"
    )
    hints: dict[int, dict[str, object]] = {}
    for item in suggestions:
        sender = str(item.get("source_sender") or "")
        domain = db.sender_domain(sender)
        entry = stats.get(domain)
        if (
            not entry
            or entry["exported"]
            or entry["removed"] < HIDE_HINT_MIN_REMOVED
            or any(db.sender_matches(sender, rule["pattern"]) for rule in rules)
        ):
            continue
        hints[int(item["id"])] = {"domain": domain, "removed": entry["removed"]}
    return hints


_EXISTING_LABELS = {
    "identical": "Gleich",
    "supplemented": "Ergänzt",
    "changed": "Weicht ab",
    "unclear": "Ähnlich",
}


def _change_lines(changes: dict[str, Any], before: "event_update.Snapshot") -> list[str]:
    """Vorschau der Änderungen am vorhandenen Termin (für die Rückfrage vor dem Aktualisieren)."""
    tz = settings.caldav_timezone
    lines: list[str] = []
    if "title" in changes:
        lines.append(_("Titel: „{new}“ statt „{old}“", new=changes["title"], old=before.summary))
    if "time" in changes:
        change = changes["time"]
        start, old_start = change["start"], before.start
        if change["all_day"] and not before.all_day:
            lines.append(_("Wird ganztägig am {date} (bisher {old})", date=formatting.event_time(start.date().isoformat(), tz),
                           old=old_start.strftime("%H:%M")))
        elif not change["all_day"] and before.all_day:
            lines.append(_("Uhrzeit: {new} statt ganztägig", new=start.strftime("%H:%M")))
        else:
            if start.date() != old_start.date():
                lines.append(_("Datum: {new} statt {old}", new=formatting.event_time(start.date().isoformat(), tz),
                               old=formatting.event_time(old_start.date().isoformat(), tz)))
            if not change["all_day"]:
                if start.time() != old_start.time():
                    lines.append(_("Uhrzeit: {new} statt {old}", new=start.strftime("%H:%M"), old=old_start.strftime("%H:%M")))
                if before.end is None or change["end"] != before.end:
                    lines.append(_("Ende: {new} statt {old}", new=change["end"].strftime("%H:%M"),
                                   old=before.end.strftime("%H:%M") if before.end else "–"))
    if "location" in changes:
        if before.location:
            lines.append(_("Ort: {new} statt {old}", new=changes["location"], old=before.location))
        else:
            lines.append(_("Ort ergänzt: {value}", value=changes["location"]))
    if "notes" in changes:
        lines.append(_("Hinweise aus der Mail an die Beschreibung anhängen"))
    return lines


def _existing_view(item: dict[str, object]) -> dict[str, object] | None:
    """Anzeige „Schon vorhanden“ zu einem Vorschlag: Überschrift, Unterschiede, Ergänzungen.

    Gespeichert sind strukturierte Angaben (existing_ref/existing_diff); der Text
    entsteht hier in der jeweiligen Sprache.
    """
    state = item.get("existing_state")
    ref = item.get("existing_ref")
    if not state or not isinstance(ref, dict):
        return None
    tz = settings.caldav_timezone
    kind = ref.get("kind")
    if kind == "icloud":
        headline = _(
            "Steht schon in iCloud: „{title}“, Kalender {calendar}, {when}",
            title=ref.get("summary") or "", calendar=ref.get("calendar") or "",
            when=formatting.event_range(ref.get("start"), ref.get("end"), tz),
        )
        if ref.get("also_in"):
            headline += " " + _("(auch in {calendars})", calendars=", ".join(ref["also_in"]))
    elif kind == "suggestion":
        headline = (
            _("Gleicher Termin wurde schon übertragen: „{title}“", title=ref.get("summary") or "")
            if ref.get("exported")
            else _("Gleicher Termin liegt schon als Vorschlag vor: „{title}“", title=ref.get("summary") or "")
        )
    elif kind == "memory":
        when = formatting.timestamp(ref.get("at"), tz) if ref.get("at") else ""
        headline = (
            _("Diesen Termin hast du schon einmal übertragen ({date})", date=when)
            if ref.get("decision") == "transferred"
            else _("Diesen Termin hast du schon einmal entfernt ({date})", date=when)
        )
    else:
        return None
    diff = item.get("existing_diff") or {}

    def line(entry: dict[str, object], addition: bool) -> str:
        field, new, old, value = entry.get("field"), entry.get("new"), entry.get("old"), entry.get("value")
        if field == "time":
            return _("Uhrzeit ergänzt: {value}", value=value) if addition else _("Uhrzeit: {new} statt {old}", new=new, old=old)
        if field == "end":
            return _("Ende ergänzt: {value}", value=value) if addition else _("Ende: {new} statt {old}", new=new, old=old)
        if field == "location":
            return _("Ort ergänzt: {value}", value=value) if addition else _("Ort: {new} statt {old}", new=new, old=old or "–")
        if field == "date":
            return _("Datum: {new} statt {old}", new=formatting.event_time(new, tz), old=formatting.event_time(old, tz))
        if field == "title":
            return _("Titel in iCloud: „{old}“", old=old)
        if field == "series":
            return _("Teil einer Serie „{value}“ – bitte direkt in iCloud prüfen", value=value)
        if field == "ambiguous":
            return _("Mehrere ähnliche Termine in iCloud")
        if field == "ai_different":
            return _("Die KI hält es für einen anderen Termin als den in iCloud")
        return str(value or "")

    update_lines: list[str] = []
    can_update = False
    if state in ("supplemented", "changed") and kind == "icloud" and not ref.get("recurring"):
        try:
            plan_before = event_update.snapshot_from_ref(ref, tz)
            changes = event_update.compute_changes(
                event_update.found_from_suggestion(item), plan_before, tz, settings.default_event_minutes
            )
            update_lines = _change_lines(changes, plan_before)
            can_update = True
        except (ValueError, event_update.UpdateRefused):
            can_update = False
    return {
        "can_update": can_update,
        "update_lines": update_lines,
        "calendar": ref.get("calendar") or "",
        "summary": ref.get("summary") or "",
        "state": state,
        "label": _(_EXISTING_LABELS.get(str(state), "Ähnlich")),
        "kind": kind,
        "headline": headline,
        "differences": [line(entry, False) for entry in diff.get("differences", [])],
        "additions": [line(entry, True) for entry in diff.get("additions", [])],
        "ai": diff.get("source") == "ai",
    }


def _suggestion_context() -> dict[str, object]:
    everything = db.list_suggestions(settings.database_path)
    suggestions = [item for item in everything if not item.get("hidden_reason")]
    hidden = [item for item in everything if item.get("hidden_reason")]
    return {
        "existing_views": {
            item["id"]: view for item in everything if (view := _existing_view(item)) is not None
        },
        "existing_reason": db.EXISTING_REASON,
        "hidden_suggestions": hidden,
        "hide_hints": _hide_hints(suggestions),
        "reminder_options": {
            item["id"]: formatting.reminder_options(
                item.get("reminder"),
                len(str(item["starts_at"])) == 10,
                settings.reminder_minutes,
                settings.allday_reminder_hour,
            )
            for item in suggestions
        },
        "newsletter_reason": db.NEWSLETTER_REASON,
        "day_views": _day_views(suggestions),
        "calendar_colors": calendar_backup.calendar_colors(settings.calendar_store_path),
        "calendar_snapshot": next(
            iter(calendar_backup.list_snapshots(settings.calendar_store_path, limit=1)),
            None,
        ),
        "suggestions": suggestions,
        "suggestion_groups": formatting.group_suggestions(
            suggestions, _local_now().date(), settings.caldav_timezone
        ),
        "history": {
            item["id"]: db.list_suggestion_history(settings.database_path, item["id"])
            for item in suggestions
        },
        "suggestion_version": db.get_suggestion_version(settings.database_path),
        "people": _calendar_names(),
        "caldav_configured": _caldav_configured(),
        "when_labels": {item["id"]: _when_label(item) for item in suggestions},
        "next_occurrences": {
            item["id"]: formatting.next_occurrence(
                item, _local_now().date(), settings.caldav_timezone
            )
            for item in suggestions
            if item.get("recurrence")
        },
        "uncertain_threshold": settings.uncertain_threshold_percent / 100,
        "default_event_minutes": settings.default_event_minutes,
    }


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            **_suggestion_context(),
            "change_requests": db.list_change_requests(settings.database_path),
            "linkable_suggestions": [
                item
                for item in db.list_suggestions(
                    settings.database_path, include_dismissed=True
                )
                if not item["cancelled_at"]
            ],
            "skipped_messages": db.list_skipped_messages(settings.database_path),
            "status_items": _status_summary(),
            "poll_seconds": _poll_seconds(),
        },
    )


@app.post("/api/check")
async def check_mailbox():
    if settings.demo_mode or settings.setup_mode:
        return JSONResponse(
            status_code=200,
            content={"status": "success", "message": _("Demo-Modus: es ist kein Postfach angebunden.")},
        )
    if not settings.mail_configured:
        return JSONResponse(
            status_code=409,
            content={"status": "error", "message": _("Das Postfach ist noch nicht eingerichtet.")},
        )
    if _mail_check_lock.locked():
        return JSONResponse(
            status_code=409,
            content={"status": "running", "message": _("Eine Prüfung läuft bereits.")},
        )
    async with _mail_check_lock:
        succeeded = await _perform_with_followups("manuell")
    return JSONResponse(
        status_code=200 if succeeded else 502,
        content={
            "status": "success" if succeeded else "error",
            "message": (
                _("Postfachprüfung abgeschlossen.")
                if succeeded
                else _("Prüfung fehlgeschlagen. Details stehen im Protokoll.")
            ),
        },
    )


_status_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}  # je Sprache


def _status_summary() -> list[dict[str, str]]:
    global _status_cache
    if settings.demo_mode:
        return [{
            "key": "demo", "label": i18n.gettext("Demo-Modus"), "state": "ok",
            "text": i18n.gettext("Beispieldaten – Postfach, KI und iCloud sind nicht angebunden"),
        }]
    cached = _status_cache.get(i18n.current())
    if cached and time.monotonic() - cached[0] < 5:
        return cached[1]
    try:
        snapshot = next(
            iter(calendar_backup.list_snapshots(settings.calendar_store_path, limit=1)),
            None,
        )
        items = health.status_items(
            settings,
            service_state=db.get_service_state(settings.database_path),
            check_state=dict(_check_state),
            ai_state=_ai_state,
            idle_state=_idle_state(),
            last_calendar_snapshot=snapshot,
            caldav_configured=_caldav_configured(),
        )
    except Exception as error:
        logger.warning("Statusanzeige konnte nicht ermittelt werden: %s", error)
        items = []
    _status_cache[i18n.current()] = (time.monotonic(), items)
    return items


@app.get("/api/version")
async def app_version():
    """Für Seiten im Browser: neu laden, sobald eine neue Version läuft."""
    return JSONResponse(
        content={"version": version.VERSION},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/health")
async def health_check():
    """Für Docker: 503 nur bei Fehlern, die ein Neustart beheben kann."""
    problems = []
    try:
        await asyncio.to_thread(db.get_suggestion_version, settings.database_path)
    except Exception as error:
        problems.append(f"Datenbank: {type(error).__name__}")
    dead = [name for name, task in _workers.items() if task.done()]
    if dead:
        problems.append("Hintergrundprozess ausgefallen: " + ", ".join(dead))
    status_code = 503 if problems else 200
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "error" if problems else "ok",
            "problems": problems,
            "version": version.VERSION,
            "checks": {item["key"]: item["state"] for item in _status_summary()},
        },
    )


@app.get("/api/activity")
async def activity(after: int = Query(default=0, ge=0), include_logs: bool = True):
    with _activity_lock:
        entries = (
            [entry for entry in _activity_entries if entry["id"] > after]
            if include_logs
            else []
        )
        status = dict(_check_state)
    return {
        "status": status,
        "health": _status_summary(),
        "logs": entries[-100:],
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


@app.post("/api/caldav/discover")
async def discover_caldav():
    if not _caldav_configured():
        raise HTTPException(
            status_code=503,
            detail=_(
                "CalDAV ist noch nicht konfiguriert. CALDAV_USERNAME und "
                "CALDAV_APP_PASSWORD müssen auf dem Server gesetzt sein."
            ),
        )
    try:
        calendars = await asyncio.to_thread(
            caldav.discover_icloud_calendars,
            settings.caldav_url,
            settings.caldav_username,
            settings.caldav_app_password,
            settings.caldav_timeout_seconds,
        )
    except httpx.HTTPStatusError as error:
        logger.error("CalDAV-Erkennung fehlgeschlagen: HTTP %s.", error.response.status_code)
        raise HTTPException(
            status_code=502,
            detail=_(
                "iCloud hat die Kalenderabfrage abgelehnt. Bitte Account, "
                "anwendungsspezifisches Passwort und Freigaben prüfen."
            ),
        ) from error
    except httpx.TimeoutException as error:
        logger.error("CalDAV-Erkennung mit Timeout fehlgeschlagen.")
        raise HTTPException(
            status_code=504,
            detail=_("Die iCloud-Kalenderabfrage hat das Zeitlimit überschritten."),
        ) from error
    except httpx.RequestError as error:
        logger.error("CalDAV-Netzwerkfehler: %s.", type(error).__name__)
        raise HTTPException(
            status_code=502,
            detail=_("iCloud konnte nicht erreicht werden. Netzwerk prüfen."),
        ) from error
    except ValueError as error:
        logger.error("CalDAV-Antwort konnte nicht verarbeitet werden: %s.", error)
        raise HTTPException(
            status_code=502,
            detail=_("iCloud lieferte keine verwertbare Kalenderliste."),
        ) from error
    calendar_backup.remember_calendars(
        settings.calendar_store_path,
        [
            {"name": c["name"], "url": c["calendar_url"], "color": c.get("color")}
            for c in calendars
            if c.get("calendar_url")
        ],
    )
    targets = set(_calendar_names())
    return {
        "calendars": [
            {
                "name": calendar["name"],
                "write_access": calendar["write_access"],
                "target": calendar["name"] in targets,
            }
            for calendar in calendars
        ]
    }


@app.get("/suggestions-fragment", response_class=HTMLResponse)
async def suggestions_fragment(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="suggestions.html",
        context=_suggestion_context(),
    )


@app.get("/change-requests-fragment", response_class=HTMLResponse)
async def change_requests_fragment(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="change-requests.html",
        context={
            "change_requests": db.list_change_requests(settings.database_path),
            "linkable_suggestions": [
                item
                for item in db.list_suggestions(
                    settings.database_path, include_dismissed=True
                )
                if not item["cancelled_at"]
            ],
        },
    )


async def _update_suggestion(suggestion_id: int, update: SuggestionUpdate):
    existing = db.get_suggestion(settings.database_path, suggestion_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))

    person = update.person.strip() if update.person else None
    allowed = _calendar_names()
    if person != existing["person"] and person not in allowed:
        raise HTTPException(
            status_code=422,
            detail=_("Bitte einen der Zielkalender wählen: {names}.", names=", ".join(allowed)),
        )

    title = update.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail=_("Der Titel darf nicht leer sein."))

    start = update.start.strip()
    start_value = _validate_event_time(start, "Beginn")
    end = update.end.strip() if update.end else None
    if end:
        end_value = _validate_event_time(end, "Ende")
        if (start_value.tzinfo is None) != (end_value.tzinfo is None):
            raise HTTPException(
                status_code=422,
                detail=_("Beginn und Ende müssen dieselbe Zeitzonenart verwenden."),
            )
        if end_value < start_value:
            raise HTTPException(
                status_code=422, detail=_("Das Ende darf nicht vor dem Beginn liegen.")
            )

    rule = existing["recurrence"]
    if "recurrence" in update.model_fields_set:
        try:
            rule = recurrence.normalize(update.recurrence, start_value.date())
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    elif rule:
        # Beginn verschoben: Regel muss weiterhin passen (z. B. Wochentag).
        try:
            rule = recurrence.normalize(rule, start_value.date())
        except ValueError as error:
            raise HTTPException(
                status_code=422,
                detail=_("{error} Bitte die Wiederholung anpassen.", error=error),
            ) from error

    values = {
        "title": title,
        "start": start,
        "end": end,
        "location": update.location.strip() if update.location else None,
        "person": person,
        "notes": update.notes.strip() if update.notes else None,
        "recurrence": rule,
    }
    values["previous_person"] = existing["person"]
    existing_values = {
        "title": existing["title"],
        "start": existing["starts_at"],
        "end": existing["ends_at"],
        "location": existing["location"],
        "person": existing["person"],
        "notes": existing["notes"],
        "recurrence": existing["recurrence"],
    }
    changed = any(
        _normalize_suggestion_value(field, existing_values[field])
        != _normalize_suggestion_value(field, values[field])
        for field in existing_values
    )
    if changed:
        person_changed = values["person"] != existing_values["person"]
        if not db.update_suggestion(
            settings.database_path,
            suggestion_id,
            values,
            learn_person_correction=person_changed and values["person"] in _calendar_names(),
        ):
            raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
        if existing.get("reminder") and (len(str(existing["starts_at"])) == 10) != (
            len(str(values["start"])) == 10
        ):
            # Ganztägig ↔ mit Uhrzeit: eigene Erinnerung passt nicht mehr
            db.set_suggestion_reminder(settings.database_path, suggestion_id, None)
        db.add_suggestion_history(
            settings.database_path,
            suggestion_id,
            "edited",
            {
                "before": existing_values,
                "after": {
                    key: values[key]
                    for key in (
                        "title", "start", "end", "location", "person", "notes", "recurrence"
                    )
                },
            },
        )
        logger.info(
            "Terminvorschlag %s wurde bearbeitet.",
            _suggestion_label(suggestion_id, values["title"]),
        )
        if person_changed and values["person"] in _calendar_names():
            logger.info(
                "Manuelle Kalenderkorrektur für ähnliche zukünftige Termine gemerkt."
            )
    return {
        "status": "success",
        "changed": changed,
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


@app.put("/api/suggestions/{suggestion_id}")
async def update_suggestion(suggestion_id: int, update: SuggestionUpdate):
    async with _suggestion_lock:
        return await _update_suggestion(suggestion_id, update)


async def _send_suggestion_to_icloud(suggestion_id: int, *, resend: bool):
    suggestion = db.get_suggestion(settings.database_path, suggestion_id)
    if suggestion is None:
        raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
    if suggestion["icloud_exported_at"] and not resend:
        return {
            "status": "already_exported",
            "calendar": suggestion["icloud_calendar"],
            "exported_at": suggestion["icloud_exported_at"],
        }
    if suggestion["dismissed"]:
        raise HTTPException(
            status_code=409, detail=_("Archivierte Vorschläge können nicht übertragen werden.")
        )
    if resend and not suggestion["icloud_exported_at"]:
        raise HTTPException(
            status_code=409,
            detail=_("Dieser Vorschlag wurde noch nicht nach iCloud übertragen."),
        )
    calendar_name = (
        suggestion["icloud_calendar"] if resend else suggestion["person"]
    )
    if not resend and suggestion["person"] not in _calendar_names():
        raise HTTPException(
            status_code=422,
            detail=_("Bitte zuerst einen gültigen Zielkalender auswählen."),
        )
    if not _caldav_configured():
        raise HTTPException(
            status_code=503,
            detail=_("Die iCloud-Verbindung ist nicht vollständig konfiguriert."),
        )

    try:
        result = await asyncio.to_thread(
            (
                caldav.resend_icloud_event
                if resend
                else caldav.create_icloud_event
            ),
            settings.caldav_url,
            settings.caldav_username,
            settings.caldav_app_password,
            settings.caldav_timeout_seconds,
            settings.caldav_timezone,
            calendar_name,
            suggestion,
            default_event_minutes=settings.default_event_minutes,
            reminder_minutes=settings.reminder_minutes,
            allday_reminder_hour=settings.allday_reminder_hour,
        )
    except httpx.HTTPStatusError as error:
        logger.error(
            "iCloud-%s für Vorschlag %s fehlgeschlagen: HTTP %s.",
            "Neuversand" if resend else "Export",
            _suggestion_label(suggestion_id, suggestion["title"]),
            error.response.status_code,
        )
        raise HTTPException(
            status_code=502,
            detail=_(
                "iCloud hat den Termin nicht angenommen. Bitte Verbindung und "
                "Schreibrechte prüfen; der Vorschlag bleibt erhalten."
            ),
        ) from error
    except httpx.TimeoutException as error:
        logger.error(
            "iCloud-%s für Vorschlag %s mit Timeout fehlgeschlagen.",
            "Neuversand" if resend else "Export",
            _suggestion_label(suggestion_id, suggestion["title"]),
        )
        raise HTTPException(
            status_code=504,
            detail=_("Die iCloud-Übertragung hat das Zeitlimit überschritten."),
        ) from error
    except httpx.RequestError as error:
        logger.error(
            "iCloud-Netzwerkfehler beim %s von Vorschlag %s: %s.",
            "Neuversand" if resend else "Export",
            _suggestion_label(suggestion_id, suggestion["title"]),
            type(error).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail=_("iCloud konnte nicht erreicht werden. Der Vorschlag bleibt erhalten."),
        ) from error
    except ValueError as error:
        logger.warning(
            "iCloud-%s von Vorschlag %s nicht möglich: %s",
            "Neuversand" if resend else "Export",
            _suggestion_label(suggestion_id, suggestion["title"]),
            error,
        )
        raise HTTPException(status_code=422, detail=str(error)) from error

    if not resend:
        uid = caldav.event_uid(suggestion_id)
        db.mark_suggestion_exported(
            settings.database_path, suggestion_id, uid, str(calendar_name)
        )
    updated = db.get_suggestion(settings.database_path, suggestion_id)
    if updated is None:
        raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
    if not updated["icloud_exported_at"]:
        raise HTTPException(
            status_code=409,
            detail=_("Der Vorschlag hat sich während der Übertragung geändert. Bitte Status prüfen."),
        )
    if resend:
        db.add_suggestion_history(
            settings.database_path,
            suggestion_id,
            "resent",
            {"calendar": updated["icloud_calendar"]},
        )
    logger.info(
        "Vorschlag %s wurde nach iCloud %s (Ergebnis: %s).",
        _suggestion_label(suggestion_id, updated["title"]),
        "erneut gesendet" if resend else "übertragen",
        result,
    )
    return {
        "status": result,
        "calendar": updated["icloud_calendar"],
        "exported_at": updated["icloud_exported_at"],
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


@app.post("/api/suggestions/{suggestion_id}/export")
async def export_suggestion(suggestion_id: int, request: ExportRequest | None = None):
    async with _suggestion_lock:
        calendar = request.calendar if request else None
        if calendar is not None:
            # Ein Klick: Kalender setzen (inkl. Lernen bei Korrektur) und übertragen.
            allowed = _calendar_names()
            if calendar not in allowed:
                raise HTTPException(
                    status_code=422,
                    detail=_("Unbekannter Zielkalender. Erlaubt: {names}.", names=", ".join(allowed)),
                )
            existing = db.get_suggestion(settings.database_path, suggestion_id)
            if existing is None:
                raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
            if existing["icloud_exported_at"]:
                return await _send_suggestion_to_icloud(suggestion_id, resend=False)
            if existing["person"] != calendar:
                await _update_suggestion(
                    suggestion_id,
                    SuggestionUpdate(
                        title=existing["title"],
                        start=existing["starts_at"],
                        end=existing["ends_at"],
                        location=existing["location"],
                        person=calendar,
                        notes=existing["notes"],
                    ),
                )
        return await _send_suggestion_to_icloud(suggestion_id, resend=False)


@app.post("/api/suggestions/{suggestion_id}/resend")
async def resend_suggestion(suggestion_id: int):
    async with _suggestion_lock:
        return await _send_suggestion_to_icloud(suggestion_id, resend=True)


@app.post("/api/suggestions/{suggestion_id}/dismiss")
async def dismiss_api(suggestion_id: int):
    async with _suggestion_lock:
        if not db.dismiss_suggestion(settings.database_path, suggestion_id):
            raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
    return {
        "status": "dismissed",
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


_UPDATE_REFUSED = {
    "series": "Der Termin in iCloud ist Teil einer Serie. Bitte direkt in iCloud ändern.",
    "attendees": (
        "Der Termin in iCloud hat Teilnehmer oder einen Organisator. Die App ändert ihn nicht, "
        "damit niemand Benachrichtigungen bekommt. Bitte direkt in iCloud ändern."
    ),
    "multiple": "Der Termin in iCloud besteht aus mehreren Teilen (z. B. Ausnahmen einer Serie). Bitte direkt in iCloud ändern.",
    "unreadable": "Der Termin in iCloud ließ sich nicht sicher lesen. Bitte direkt in iCloud ändern.",
}


def _update_existing_sync(item: dict[str, Any], ref: dict[str, Any], href: str) -> tuple[str, dict[str, Any], event_update.Snapshot | None]:
    """Läuft im Thread: Termin frisch aus iCloud holen, prüfen, ändern, bedingt zurückschreiben."""
    tz = settings.caldav_timezone
    calendars = caldav.discover_icloud_calendars(
        settings.caldav_url, settings.caldav_username, settings.caldav_app_password, settings.caldav_timeout_seconds
    )
    matches = [c for c in calendars if c["name"] == ref.get("calendar")]
    if len(matches) != 1:
        raise ValueError(_("Der Kalender „{calendar}“ wurde in iCloud nicht eindeutig gefunden.", calendar=ref.get("calendar")))
    found = event_update.found_from_suggestion(item)
    seen: dict[str, Any] = {}

    def transform(ics: str) -> str | None:
        live = event_update.snapshot_from_ics(ics, tz)  # verweigert Serien, Teilnehmer …
        if not event_update.matches_snapshot(live, ref, tz):
            raise caldav.EventChanged()
        changes = event_update.compute_changes(found, live, tz, settings.default_event_minutes)
        seen["changes"], seen["before"] = changes, live
        return event_update.apply_to_ics(ics, changes, tz) if changes else None

    filename = href.rstrip("/").rsplit("/", 1)[-1]
    with caldav.open_client(settings.caldav_username, settings.caldav_app_password, settings.caldav_timeout_seconds) as client:
        result = caldav.update_event_resource(client, str(matches[0]["calendar_url"]), filename, transform)
    if "changes" not in seen:  # Demo-Modus: keine echte iCloud-Antwort, Änderungen aus dem Abgleich
        before = event_update.snapshot_from_ref(ref, tz)
        seen["changes"], seen["before"] = event_update.compute_changes(found, before, tz, settings.default_event_minutes), before
    return result, seen["changes"], seen["before"]


@app.post("/api/suggestions/{suggestion_id}/update-existing")
async def update_existing_api(suggestion_id: int):
    """Auf Knopfdruck: den vorhandenen iCloud-Termin mit den neu erkannten Angaben aktualisieren."""
    async with _suggestion_lock:
        item = db.get_suggestion(settings.database_path, suggestion_id)
        if item is None:
            raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
        ref = item.get("existing_ref") or {}
        if (
            item["dismissed"]
            or item.get("existing_state") not in ("supplemented", "changed")
            or ref.get("kind") != "icloud"
            or ref.get("recurring")
        ):
            raise HTTPException(status_code=409, detail=_("Dieser Vorschlag lässt sich nicht in einen vorhandenen Termin übernehmen."))
        if not _caldav_configured():
            raise HTTPException(status_code=503, detail=_("Die iCloud-Verbindung ist nicht vollständig konfiguriert."))
        entry = calendar_backup.find_current_event(settings.calendar_store_path, str(ref.get("calendar")), str(ref.get("uid") or ""))
        if entry is None:
            raise HTTPException(
                status_code=409,
                detail=_("Der Termin steht nicht mehr im Kalenderstand. Bitte die Kalendersicherung abwarten und noch einmal prüfen."),
            )
        try:
            result, changes, before = await asyncio.to_thread(_update_existing_sync, item, ref, entry["href"])
        except event_update.UpdateRefused as error:
            raise HTTPException(status_code=409, detail=_(_UPDATE_REFUSED.get(error.code, _UPDATE_REFUSED["unreadable"]))) from error
        except (caldav.EventChanged, caldav.EventMissing) as error:
            asyncio.create_task(_run_calendar_backup_quietly())  # Stand nachziehen
            raise HTTPException(
                status_code=409,
                detail=_("Der Termin wurde in iCloud inzwischen geändert oder gelöscht. Der Kalenderstand wird aktualisiert – bitte danach noch einmal prüfen."),
            ) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except httpx.HTTPStatusError as error:
            logger.error("Aktualisieren des iCloud-Termins zu Vorschlag %s fehlgeschlagen: HTTP %s.",
                         _suggestion_label(suggestion_id, item["title"]), error.response.status_code)
            raise HTTPException(
                status_code=502,
                detail=_("iCloud hat die Änderung nicht angenommen. Bitte Verbindung und Schreibrechte prüfen; der Vorschlag bleibt erhalten."),
            ) from error
        except httpx.RequestError as error:
            raise HTTPException(status_code=502, detail=_("iCloud ist nicht erreichbar.")) from error
        fields = [name for name in ("title", "time", "location", "notes") if name in changes]
        details = {"calendar": ref.get("calendar"), "summary": before.summary if before else ref.get("summary"), "fields": fields}
        if result == "unchanged":  # in iCloud ist schon alles so
            db.archive_existing_direct(settings.database_path, suggestion_id, {"mode": "update_noop", "ref": ref, "diff": item.get("existing_diff")})
        else:
            db.archive_updated(settings.database_path, suggestion_id, details)
            logger.info("iCloud-Termin zu Vorschlag %s aktualisiert (%s).",
                        _suggestion_label(suggestion_id, item["title"]), ", ".join(fields))
            asyncio.create_task(_run_calendar_backup_quietly())
    return {
        "status": result,
        "fields": fields,
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


class ArchiveExistingRequest(BaseModel):
    ids: list[int] = Field(max_length=500)


@app.post("/api/suggestions/archive-existing")
async def archive_existing_api(request: ArchiveExistingRequest):
    """„Alle als vorhanden archivieren“: nur die übergebenen, im Probelauf ausgeblendeten Funde."""
    async with _suggestion_lock:
        count = db.archive_existing(settings.database_path, request.ids, "manual_bulk")
    logger.info("%d schon vorhandene(r) Fund(e) archiviert (Info im Archiv unter „Schon vorhanden“).", count)
    return {
        "status": "archived",
        "count": count,
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


class DismissReasonRequest(BaseModel):
    reason: str = Field(max_length=20)


@app.post("/api/suggestions/{suggestion_id}/reason")
async def dismiss_reason_api(suggestion_id: int, request: DismissReasonRequest):
    if request.reason not in db.DISMISS_REASONS:
        raise HTTPException(status_code=422, detail=_("Unbekannte Auswahl."))
    async with _suggestion_lock:
        if not db.set_dismiss_reason(settings.database_path, suggestion_id, request.reason):
            raise HTTPException(status_code=409, detail=_("Der Vorschlag ist nicht mehr entfernt."))
    return {"status": "ok"}


class IgnoreSenderRequest(BaseModel):
    scope: str = Field(default="address", max_length=20)


class SenderPatternRequest(BaseModel):
    pattern: str = Field(max_length=254)


@app.post("/api/suggestions/{suggestion_id}/ignore-sender")
async def ignore_sender_api(suggestion_id: int, request: IgnoreSenderRequest):
    async with _suggestion_lock:
        item = db.get_suggestion(settings.database_path, suggestion_id)
        if item is None:
            raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
        sender = str(item["source_sender"] or "")
        if request.scope == "domain":
            pattern = db.sender_domain(sender)
        elif request.scope == "address":
            pattern = db.sender_address(sender)
        else:
            raise HTTPException(status_code=422, detail=_("Unbekannte Auswahl."))
        try:
            pattern = db.normalize_sender_pattern(pattern)
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail=_("Für diesen Vorschlag ist kein Absender bekannt.")
            ) from error
        # Erst entfernen, dann Regel anlegen: dieser Vorschlag soll im Archiv
        # landen, nicht zusätzlich als ausgeblendet markiert werden.
        dismissed = bool(item["dismissed"]) is False and db.dismiss_suggestion(
            settings.database_path, suggestion_id
        )
        pattern, created, hidden = db.add_ignored_sender(
            settings.database_path, pattern, sender, str(item["source_subject"] or "")
        )
    logger.info(
        "Absender %s wird künftig ausgeblendet (aus Vorschlag %d „%s“); "
        "%d weitere(r) offene(r) Vorschlag/Vorschläge ausgeblendet.",
        pattern,
        suggestion_id,
        item["title"],
        len(hidden),
    )
    return {
        "status": "ignored",
        "pattern": pattern,
        "created": created,
        "dismissed": dismissed,
        "hidden": len(hidden),
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


@app.post("/api/ignored-senders/remove")
async def remove_ignored_sender_api(request: SenderPatternRequest):
    async with _suggestion_lock:
        removed, shown = db.remove_ignored_sender(
            settings.database_path, request.pattern.strip().casefold()
        )
    if removed:
        logger.info(
            "Absender %s wird wieder zugelassen; %d Vorschlag/Vorschläge "
            "wieder eingeblendet.",
            request.pattern,
            len(shown),
        )
    return {
        "status": "removed" if removed else "missing",
        "shown": len(shown),
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


@app.post("/api/sender-rules/trust")
async def trust_sender_api(request: SenderPatternRequest):
    async with _suggestion_lock:
        try:
            pattern, created, shown = db.add_trusted_sender(
                settings.database_path, request.pattern
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    if created:
        logger.info(
            "Absender %s wird immer angezeigt (kein Ausblende-Hinweis, kein "
            "Newsletter-Filter); %d Vorschlag/Vorschläge eingeblendet.",
            pattern,
            len(shown),
        )
    return {
        "status": "trusted",
        "pattern": pattern,
        "created": created,
        "shown": len(shown),
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


class ReanalysisRequest(BaseModel):
    source_key: str = Field(max_length=1000)


_reanalysis_state: dict[str, dict[str, object]] = {}
_background_tasks: set[asyncio.Task] = set()


async def _run_reanalysis(source_key: str) -> None:
    state = _reanalysis_state[source_key]
    try:
        async with _mail_check_lock:  # nicht parallel zum Postfachabruf
            state["status"] = "running"
            message = await asyncio.to_thread(mail.fetch_for_reanalysis, settings, source_key)
            source = mail.message_source(message)
            logger.info("Erneute Auswertung gestartet: „%s“ von %s.", source["subject"], source["sender"])
            events = await asyncio.to_thread(
                mail.analyze_message, settings, message, source, "Erneute Auswertung",
                source_key=source_key, reanalysis=True,
            )
        async with _suggestion_lock:
            result = db.add_reanalysis_events(settings.database_path, source_key, events, source)
        added = len(result["added"])
        logger.info(
            "Erneute Auswertung von „%s“ abgeschlossen: %d neu, %d schon vorhanden, "
            "%d Änderung(en)/Absage(n) nicht übernommen.",
            source["subject"], added, result["known"], result["changes"],
        )
        parts = [
            _("{count} neue(r) Vorschlag/Vorschläge", count=added) if added else _("keine neuen Vorschläge")
        ]
        if result["known"]:
            parts.append(_("{count} schon vorhanden", count=result["known"]))
        if result["changes"]:
            parts.append(_("{count} Änderung(en)/Absage(n) nicht übernommen", count=result["changes"]))
        state.update(status="done", message=f"„{source['subject']}“: {'; '.join(parts)}.", added=added)
    except mail.ReanalysisError as error:
        logger.warning("Erneute Auswertung nicht möglich: %s", error)
        state.update(status="error", message=str(error))
    except Exception as error:
        logger.error("Erneute Auswertung fehlgeschlagen (%s: %s).", type(error).__name__, error)
        state.update(
            status="error",
            message=_("Auswertung fehlgeschlagen ({error}). Details im Protokoll.", error=type(error).__name__),
        )


@app.post("/api/messages/reanalyze", status_code=202)
async def reanalyze_api(request: ReanalysisRequest):
    source_key = request.source_key
    if settings.demo_mode:
        raise HTTPException(status_code=409, detail=_("Im Demo-Modus gibt es kein Postfach zum erneuten Auswerten."))
    if not db.source_known(settings.database_path, source_key):
        raise HTTPException(status_code=404, detail=_("Mail nicht gefunden."))
    current = _reanalysis_state.get(source_key)
    if current and current["status"] in ("queued", "running"):
        return {"status": current["status"]}
    _reanalysis_state[source_key] = {"status": "queued", "message": _("")}
    task = asyncio.create_task(_run_reanalysis(source_key))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return {"status": "queued", "waiting": _mail_check_lock.locked()}


@app.get("/api/messages/reanalyze")
async def reanalyze_status(source_key: str = Query(max_length=1000)):
    state = _reanalysis_state.get(source_key)
    if state is None:
        raise HTTPException(status_code=404, detail=_("Keine Auswertung gestartet."))
    return {**state, "suggestion_version": db.get_suggestion_version(settings.database_path)}


@app.post("/api/suggestions/{suggestion_id}/reminder")
async def reminder_api(suggestion_id: int, request: ReminderRequest):
    value = (request.reminder or "").strip() or None
    if value not in (None, "none"):
        try:
            minutes = int(value)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=_("Ungültige Erinnerung.")) from error
        if not -1440 < minutes <= 4 * 10080:
            raise HTTPException(status_code=422, detail=_("Erinnerung liegt außerhalb des erlaubten Bereichs."))
        value = str(minutes)
    async with _suggestion_lock:
        item = db.get_suggestion(settings.database_path, suggestion_id)
        if item is None or not db.set_suggestion_reminder(settings.database_path, suggestion_id, value):
            raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
    all_day = len(str(item["starts_at"])) == 10
    label = (
        _("Standard") if value is None else _("keine") if value == "none"
        else formatting.reminder_label(int(value), all_day)
    )
    logger.info("Erinnerung für %s: %s.", _suggestion_label(suggestion_id, item["title"]), label)
    return {
        "status": "saved",
        "reminder": value,
        "label": label,
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


@app.post("/api/suggestions/{suggestion_id}/unhide")
async def unhide_api(suggestion_id: int):
    async with _suggestion_lock:
        if not db.unhide_suggestion(settings.database_path, suggestion_id):
            raise HTTPException(
                status_code=409, detail=_("Der Vorschlag ist nicht ausgeblendet.")
            )
    logger.info("Ausgeblendeten Vorschlag %d wieder eingeblendet.", suggestion_id)
    return {
        "status": "shown",
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


@app.post("/api/suggestions/{suggestion_id}/undo-dismiss")
async def undo_dismiss_api(suggestion_id: int):
    async with _suggestion_lock:
        if not db.restore_suggestion(
            settings.database_path, suggestion_id, keep_active=False
        ):
            raise HTTPException(
                status_code=409,
                detail=_("Der Vorschlag kann nicht mehr zurückgeholt werden."),
            )
    return {
        "status": "restored",
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


@app.post("/api/change-requests/{request_id}/reopen")
async def reopen_change_request(request_id: int):
    async with _suggestion_lock:
        request_data = db.get_change_request(settings.database_path, request_id)
        if request_data is None or not db.reopen_change_request(
            settings.database_path, request_id
        ):
            raise HTTPException(
                status_code=409,
                detail=_("Die Ablehnung kann nicht mehr rückgängig gemacht werden."),
            )
        if request_data["related_suggestion_id"] is not None:
            db.add_suggestion_history(
                settings.database_path,
                request_data["related_suggestion_id"],
                "email_change_reopened",
                {"request_id": request_id},
            )
    return {
        "status": "pending",
        "suggestion_version": db.get_suggestion_version(settings.database_path),
    }


@app.get("/hilfe", response_class=HTMLResponse)
async def help_page(request: Request):
    name = "help_en.html" if i18n.current() == "en" else "help.html"
    return templates.TemplateResponse(request=request, name=name, context={})


MAINTENANCE_DAYS = 14


def _file_size(path: Path) -> int:
    return sum(
        candidate.stat().st_size
        for candidate in path.parent.glob(path.name + "*")
        if candidate.is_file()
    ) if path.parent.exists() else 0


def _maintenance_context() -> dict[str, object]:
    zone = ZoneInfo(settings.caldav_timezone)
    today = datetime.now(zone).date()
    first_day = today - timedelta(days=MAINTENANCE_DAYS - 1)
    since = datetime.combine(first_day - timedelta(days=30), datetime.min.time(), zone)
    rows = db.maintenance_rows(settings.database_path, since.astimezone(timezone.utc).isoformat())

    def local_day(value: str) -> date | None:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(zone).date()

    days = []
    for offset in range(MAINTENANCE_DAYS):
        day = today - timedelta(days=offset)
        runs = [r for r in rows["ai_runs"] if local_day(r["at"]) == day]
        ok_runs = [r["seconds"] for r in runs if r["ok"]]
        days.append({
            "day": day,
            "mails": sum(1 for r in rows["mails"] if local_day(r["at"]) == day),
            "suggestions": sum(1 for r in rows["suggestions"] if local_day(r["at"]) == day),
            "exports": sum(1 for r in rows["exports"] if local_day(r["at"]) == day),
            "ai_runs": len(runs),
            "ai_failed": sum(1 for r in runs if not r["ok"]),
            "ai_avg": round(sum(ok_runs) / len(ok_runs)) if ok_runs else None,
        })

    month_start = today - timedelta(days=29)
    month_runs = [r for r in rows["ai_runs"] if (local_day(r["at"]) or date.min) >= month_start]
    durations = sorted(r["seconds"] for r in month_runs if r["ok"])
    failed = sum(1 for r in month_runs if not r["ok"])
    ai = {
        "runs": len(month_runs),
        "failed": failed,
        "failure_rate": round(100 * failed / len(month_runs)) if month_runs else 0,
        "avg": round(sum(durations) / len(durations)) if durations else None,
        "median": round(durations[len(durations) // 2]) if durations else None,
        "max": round(durations[-1]) if durations else None,
        "models": sorted({r["model"] for r in month_runs if r["model"]}),
        "recorded_since": min((r["at"] for r in rows["ai_runs"]), default=None),
    }
    backups = backup.list_backups(settings.backup_dir)
    calendar_store = calendar_backup.storage_info(settings.calendar_store_path)
    storage = [
        ("Datenbank", _file_size(Path(settings.database_path)), None),
        ("Datenbank-Sicherungen", sum(int(b.get("size_bytes") or 0) for b in backups),
         i18n.ngettext("{count} Datei", "{count} Dateien", len(backups))),
        ("Kalender-Sicherung", calendar_store["bytes"],
         i18n.gettext("{count} Terminstände", count=calendar_store["versions"])),
    ]
    try:
        usage = shutil.disk_usage(settings.backup_dir if Path(settings.backup_dir).exists() else "/")
        disk = {"free": usage.free, "total": usage.total, "percent_free": round(100 * usage.free / usage.total)}
    except OSError:
        disk = None
    return {
        "days": days,
        "ai": ai,
        "storage": storage,
        "disk": disk,
        "inventory": db.inventory(settings.database_path),
        "month_failures": sum(1 for r in rows["failures"] if (local_day(r["at"]) or date.min) >= month_start),
    }


@app.get("/protokoll/wartung", response_class=HTMLResponse)
async def maintenance_page(request: Request):
    return templates.TemplateResponse(
        request=request, name="maintenance.html", context=_maintenance_context()
    )


STAT_SEGMENTS = (  # feste Reihenfolge = feste Farbe
    ("exported", "Übernommen"),
    ("rejected", "Abgelehnt"),
    ("hidden", "Ausgeblendet"),
    ("open", "Offen"),
    ("other", "Verfallen oder abgesagt"),
)
REASON_LABELS = {
    "kein_termin": "Kein Termin",
    "nicht_relevant": "Nicht für uns",
    "doppelt": "Doppelt",
    "falsch": "Angaben falsch",
}


@app.get("/protokoll/statistik", response_class=HTMLResponse)
async def statistics_page(request: Request):
    today = datetime.now(ZoneInfo(settings.caldav_timezone)).date()
    first = date(today.year - 1, today.month, 1)  # 12 Monate inkl. laufendem
    data = await asyncio.to_thread(db.statistics, settings.database_path, first.isoformat())
    by_month = {row["month"]: row for row in data["months"]}
    months = []
    cursor = date(today.year, today.month, 1)
    while cursor > first:
        key = f"{cursor:%Y-%m}"
        row = by_month.get(key, {"total": 0, "exported": 0, "rejected": 0, "hidden": 0, "open": 0, "other": 0})
        months.append({**row, "label": formatting.month_label(cursor)})
        cursor = date(cursor.year - (cursor.month == 1), (cursor.month - 2) % 12 + 1, 1)
    # Monate vor dem ersten Vorschlag weglassen
    while months and not months[-1]["total"]:
        months.pop()
    peak = max((row["total"] for row in months), default=0)
    totals = data["totals"]
    decided = totals["exported"] + totals["rejected"] + totals["hidden"]
    reasons_total = sum(data["reasons"].values())
    return templates.TemplateResponse(request=request, name="statistics.html", context={
        "months": months,
        "peak": peak,
        "totals": totals,
        "rate": round(100 * totals["exported"] / decided) if decided else None,
        "segments": STAT_SEGMENTS,
        "reasons": [
            {"label": label, "count": data["reasons"].get(key, 0),
             "share": round(100 * data["reasons"].get(key, 0) / reasons_total) if reasons_total else 0}
            for key, label in REASON_LABELS.items()
        ],
        "reasons_total": reasons_total,
        "without_reason": max(0, totals["rejected"] - reasons_total),
    })


@app.get("/protokoll", response_class=HTMLResponse)
async def protocol_page(request: Request):
    return templates.TemplateResponse(request=request, name="protocol.html", context={})


@app.post("/suggestions/{suggestion_id}/dismiss")
async def dismiss(suggestion_id: int):
    async with _suggestion_lock:
        if not db.dismiss_suggestion(settings.database_path, suggestion_id):
            raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
    return RedirectResponse("/", status_code=303)


def _render_rules_page(
    request: Request, *, error: str | None = None, value: str = "", status_code: int = 200
):
    rules = db.list_ignored_senders(settings.database_path)
    hidden_counts = Counter(
        item["hidden_reason"]
        for item in db.list_suggestions(settings.database_path)
        if item.get("hidden_reason")
    )
    trusted = db.list_ignored_senders(settings.database_path, "show")
    auto_rules = db.list_auto_senders(settings.database_path)
    sender_rows = []
    for domain, entry in sorted(
        db.sender_stats(settings.database_path).items(),
        key=lambda pair: (-pair[1]["total"], pair[0]),
    )[:50]:
        probe = f"x@{domain}"
        rule = next((r for r in rules if db.sender_matches(probe, r["pattern"])), None)
        trust = next((r for r in trusted if db.sender_matches(probe, r["pattern"])), None)
        sender_rows.append(
            {
                "domain": domain,
                **entry,
                "rate": round(100 * entry["exported"] / entry["total"]) if entry["total"] else 0,
                "rule": "hide" if rule else ("show" if trust else None),
                "auto": next((r for r in auto_rules if db.sender_matches(probe, r["pattern"])), None),
            }
        )
    return templates.TemplateResponse(
        request=request,
        name="corrections.html",
        status_code=status_code,
        context={
            "corrections": db.list_all_person_corrections(settings.database_path),
            "ignored_senders": rules,
            "trusted_senders": trusted,
            "auto_rules": auto_rules,
            "auto_thresholds": db.AUTO_THRESHOLDS,
            "caldav_configured": _caldav_configured(),
            "sender_rows": sender_rows,
            "hidden_counts": hidden_counts,
            "sender_error": error,
            "sender_value": value,
        },
    )


@app.get("/korrekturen", response_class=HTMLResponse)
async def corrections(request: Request):
    return _render_rules_page(request)


@app.post("/regeln/absender", response_class=HTMLResponse)
async def add_ignored_sender_form(request: Request):
    form = await _read_form(request)
    try:
        async with _suggestion_lock:
            pattern, created, hidden = db.add_ignored_sender(
                settings.database_path, form.get("pattern", "")
            )
    except ValueError as error:
        return _render_rules_page(
            request, error=str(error), value=form.get("pattern", ""), status_code=422
        )
    if created:
        logger.info(
            "Absender %s von Hand ausgeblendet; %d offene(r) Vorschlag/Vorschläge "
            "ausgeblendet.",
            pattern,
            len(hidden),
        )
    return RedirectResponse("/korrekturen#absender", status_code=303)


@app.post("/regeln/automatisch")
async def add_auto_sender_form(request: Request):
    form = await _read_form(request)
    try:
        threshold = int(form.get("schwelle", "95"))
        pattern = db.set_auto_sender(settings.database_path, form.get("pattern", ""), threshold)
    except ValueError as error:
        return _render_rules_page(request, error=str(error), status_code=422)
    logger.info("Auto-Übernahme für %s ab %d %% Sicherheit eingerichtet.", pattern, threshold)
    return RedirectResponse("/korrekturen#automatisch", status_code=303)


@app.post("/regeln/automatisch/loeschen")
async def remove_auto_sender_form(request: Request):
    form = await _read_form(request)
    if db.remove_auto_sender(settings.database_path, form.get("pattern", "")):
        logger.info("Auto-Übernahme für %s beendet.", form.get("pattern", ""))
    return RedirectResponse("/korrekturen#automatisch", status_code=303)


@app.post("/regeln/absender/loeschen")
async def remove_ignored_sender_form(request: Request):
    form = await _read_form(request)
    pattern = form.get("pattern", "")
    async with _suggestion_lock:
        removed, shown = db.remove_ignored_sender(settings.database_path, pattern)
    if removed:
        logger.info(
            "Absender %s wird wieder zugelassen; %d Vorschlag/Vorschläge "
            "wieder eingeblendet.",
            pattern,
            len(shown),
        )
    return RedirectResponse("/korrekturen#absender", status_code=303)


@app.post("/person-corrections/{suggestion_id}/delete")
async def delete_person_correction(suggestion_id: int):
    if not db.delete_person_correction(settings.database_path, suggestion_id):
        raise HTTPException(status_code=404, detail=_("Korrektur nicht gefunden"))
    db.add_suggestion_history(
        settings.database_path,
        suggestion_id,
        "learning_rule_deleted",
    )
    return RedirectResponse("/korrekturen", status_code=303)


@app.post("/api/change-requests/{request_id}/reject")
async def reject_change_request(request_id: int):
    async with _suggestion_lock:
        request_data = db.get_change_request(settings.database_path, request_id)
        if request_data is None or request_data["status"] != "pending":
            raise HTTPException(
                status_code=404, detail=_("Änderungsvorschlag nicht gefunden")
            )
        if not db.resolve_change_request(
            settings.database_path, request_id, "rejected"
        ):
            raise HTTPException(
                status_code=409,
                detail=_("Änderungsvorschlag wurde bereits bearbeitet"),
            )
        if request_data["related_suggestion_id"] is not None:
            db.add_suggestion_history(
                settings.database_path,
                request_data["related_suggestion_id"],
                "email_change_rejected",
                {"request_id": request_id, "action": request_data["action"]},
            )
        return {"status": "rejected"}


@app.post("/api/change-requests/{request_id}/link")
async def link_change_request_endpoint(
    request_id: int, link: ChangeRequestLink
):
    async with _suggestion_lock:
        request_data = db.get_change_request(settings.database_path, request_id)
        if request_data is None or request_data["status"] != "pending":
            raise HTTPException(
                status_code=404, detail=_("Änderungsvorschlag nicht gefunden")
            )
        if db.get_suggestion(settings.database_path, link.suggestion_id) is None:
            raise HTTPException(status_code=404, detail=_("Zieltermin nicht gefunden"))
        if not db.link_change_request(
            settings.database_path, request_id, link.suggestion_id
        ):
            raise HTTPException(
                status_code=409,
                detail=_("Änderungsvorschlag oder Zieltermin wurde zwischenzeitlich geändert."),
            )
        db.add_suggestion_history(
            settings.database_path,
            link.suggestion_id,
            "email_change_linked",
            {"request_id": request_id, "action": request_data["action"]},
        )
        return {
            "status": "linked",
            "suggestion_version": db.get_suggestion_version(settings.database_path),
        }


async def _cancel_single_occurrence(
    target: dict[str, object], request_data: dict[str, object]
) -> None:
    """Folge-Mail sagt einen einzelnen Serientermin ab: als Ausnahme eintragen."""
    event = request_data["event_data"]
    try:
        day = date.fromisoformat(str(event.get("start", ""))[:10])
    except ValueError as error:
        raise HTTPException(
            status_code=422, detail=_("Die Absage enthält kein gültiges Datum.")
        ) from error
    parsed = formatting.parse_event_value(target["starts_at"], settings.caldav_timezone)
    rule = target["recurrence"]
    if parsed is None or not recurrence.is_occurrence(rule, parsed[0], day):
        raise HTTPException(
            status_code=409,
            detail=_(
                "Am {date} findet laut Serie „{title}“ kein Termin statt.",
                date=formatting.event_time(day.isoformat(), settings.caldav_timezone),
                title=target["title"],
            ),
        )
    exported = target["icloud_exported_at"] and not target["icloud_deleted_at"]
    if exported and not _caldav_configured():
        raise HTTPException(
            status_code=503,
            detail=_("iCloud-Zugangsdaten fehlen; die Absage wurde nicht übernommen."),
        )
    new_rule = {**rule, "exdates": sorted(set(rule["exdates"]) | {day.isoformat()})}
    db.update_suggestion(
        settings.database_path,
        int(target["id"]),
        {
            "title": target["title"],
            "start": target["starts_at"],
            "end": target["ends_at"],
            "location": target["location"],
            "person": target["person"],
            "notes": target["notes"],
            "previous_person": target["person"],
            "recurrence": new_rule,
        },
    )
    db.add_suggestion_history(
        settings.database_path,
        int(target["id"]),
        "occurrence_cancelled",
        {"date": day.isoformat()},
    )
    logger.info(
        "Einzeltermin am %s aus Serie %s ausgenommen.",
        day.isoformat(),
        _suggestion_label(int(target["id"]), target["title"]),
    )
    if not exported:
        return
    updated = db.get_suggestion(settings.database_path, int(target["id"]))
    try:
        await asyncio.to_thread(
            partial(
                caldav.resend_icloud_event,
                settings.caldav_url,
                settings.caldav_username,
                settings.caldav_app_password,
                settings.caldav_timeout_seconds,
                settings.caldav_timezone,
                str(target["icloud_calendar"]),
                updated,
                default_event_minutes=settings.default_event_minutes,
                reminder_minutes=settings.reminder_minutes,
                allday_reminder_hour=settings.allday_reminder_hour,
            )
        )
    except (httpx.HTTPError, ValueError) as error:
        raise HTTPException(
            status_code=502,
            detail=_(
                "Die Ausnahme ist gespeichert, aber iCloud hat die Aktualisierung "
                "nicht angenommen. Bitte später über „Erneut an iCloud senden“ "
                "übertragen."
            ),
        ) from error


@app.post("/api/change-requests/{request_id}/apply")
async def apply_change_request(request_id: int):
    async with _suggestion_lock:
        request_data = db.get_change_request(settings.database_path, request_id)
        if request_data is None or request_data["status"] != "pending":
            raise HTTPException(
                status_code=404, detail=_("Änderungsvorschlag nicht gefunden")
            )
        target_id = request_data["related_suggestion_id"]
        if target_id is None:
            raise HTTPException(
                status_code=409,
                detail=_(
                    "Die Folge-Mail lässt sich keinem bestehenden Vorschlag "
                    "eindeutig zuordnen und kann deshalb nicht übernommen werden."
                ),
            )
        target = db.get_suggestion(settings.database_path, target_id)
        if target is None:
            raise HTTPException(status_code=404, detail=_("Zieltermin nicht gefunden"))
        if target["cancelled_at"]:
            raise HTTPException(status_code=409, detail=_("Der Zieltermin ist bereits abgesagt."))

        if request_data["action"] == "update":
            event = request_data["event_data"]
            if target["recurrence"] and not event.get("recurrence"):
                raise HTTPException(
                    status_code=409,
                    detail=_(
                        "Die Folge-Mail ändert offenbar nur einen einzelnen Termin der "
                        "Serie „{title}“. Das wird nicht automatisch "
                        "übernommen – bitte direkt in der Kalender-App anpassen und "
                        "den Änderungsvorschlag danach ablehnen.",
                        title=target["title"],
                    ),
                )
            values = {
                "title": event["title"].strip(),
                "start": event["start"].strip(),
                "end": event.get("end"),
                "location": event.get("location") or target["location"],
                "person": target["person"],
                "notes": event.get("notes") or target["notes"],
                "previous_person": target["person"],
            }
            start_value = _validate_event_time(values["start"], "Beginn")
            if event.get("recurrence"):
                try:
                    values["recurrence"] = recurrence.normalize(
                        event["recurrence"], start_value.date(), fix_weekday=True
                    )
                except ValueError as error:
                    raise HTTPException(status_code=422, detail=str(error)) from error
            if values["end"]:
                end_value = _validate_event_time(values["end"], "Ende")
                if (start_value.tzinfo is None) != (end_value.tzinfo is None):
                    raise HTTPException(
                        status_code=422,
                        detail=_("Beginn und Ende müssen dieselbe Zeitzonenart verwenden."),
                    )
                if end_value < start_value:
                    raise HTTPException(
                        status_code=422,
                        detail=_("Das vorgeschlagene Ende liegt vor dem Beginn."),
                    )
            if target["icloud_exported_at"] and not target["icloud_deleted_at"]:
                if not _caldav_configured():
                    raise HTTPException(
                        status_code=503,
                        detail=_("iCloud-Zugangsdaten fehlen; die Änderung wurde nicht übernommen."),
                    )
            before = {
                "title": target["title"],
                "start": target["starts_at"],
                "end": target["ends_at"],
                "location": target["location"],
                "person": target["person"],
                "notes": target["notes"],
                "recurrence": target["recurrence"],
            }
            changed_values = {
                "title": values["title"],
                "start": values["start"],
                "end": values["end"],
                "location": values["location"],
                "person": values["person"],
                "notes": values["notes"],
                "recurrence": values.get("recurrence", target["recurrence"]),
            }
            changed = any(
                _normalize_suggestion_value(field, before[field])
                != _normalize_suggestion_value(field, changed_values[field])
                for field in before
            )
            if changed:
                if not db.update_suggestion(
                    settings.database_path, target_id, values
                ):
                    raise HTTPException(status_code=404, detail=_("Zieltermin nicht gefunden"))
                db.add_suggestion_history(
                    settings.database_path,
                    target_id,
                    "updated_from_email",
                    {"before": before, "after": changed_values},
                )
            updated_target = db.get_suggestion(settings.database_path, target_id)
            if (
                target["icloud_exported_at"]
                and not target["icloud_deleted_at"]
                and updated_target is not None
            ):
                try:
                    await asyncio.to_thread(
                        caldav.resend_icloud_event,
                        settings.caldav_url,
                        settings.caldav_username,
                        settings.caldav_app_password,
                        settings.caldav_timeout_seconds,
                        settings.caldav_timezone,
                        str(target["icloud_calendar"]),
                        updated_target,
                        default_event_minutes=settings.default_event_minutes,
                        reminder_minutes=settings.reminder_minutes,
                        allday_reminder_hour=settings.allday_reminder_hour,
                    )
                except httpx.HTTPStatusError as error:
                    raise HTTPException(
                        status_code=502,
                        detail=_("iCloud hat die bestätigte Änderung nicht angenommen."),
                    ) from error
                except httpx.TimeoutException as error:
                    raise HTTPException(
                        status_code=504,
                        detail=_("Die iCloud-Aktualisierung hat das Zeitlimit überschritten."),
                    ) from error
                except httpx.RequestError as error:
                    raise HTTPException(
                        status_code=502,
                        detail=_("iCloud konnte nicht erreicht werden; die Änderung bleibt zur Prüfung vorgemerkt."),
                    ) from error
                except ValueError as error:
                    raise HTTPException(status_code=422, detail=str(error)) from error
        elif target["recurrence"] and not request_data["event_data"].get("recurrence"):
            await _cancel_single_occurrence(target, request_data)
        else:
            icloud_deleted = False
            if target["icloud_exported_at"] and not target["icloud_deleted_at"]:
                if not _caldav_configured():
                    raise HTTPException(
                        status_code=503,
                        detail=_("iCloud-Zugangsdaten fehlen; der Termin wurde nicht gelöscht."),
                    )
                try:
                    await asyncio.to_thread(
                        caldav.delete_icloud_event,
                        settings.caldav_url,
                        settings.caldav_username,
                        settings.caldav_app_password,
                        settings.caldav_timeout_seconds,
                        str(target["icloud_calendar"]),
                        target,
                    )
                    icloud_deleted = True
                except httpx.HTTPStatusError as error:
                    raise HTTPException(
                        status_code=502,
                        detail=_("iCloud hat die bestätigte Absage nicht angenommen."),
                    ) from error
                except httpx.TimeoutException as error:
                    raise HTTPException(
                        status_code=504,
                        detail=_("Das Löschen in iCloud hat das Zeitlimit überschritten."),
                    ) from error
                except httpx.RequestError as error:
                    raise HTTPException(
                        status_code=502,
                        detail=_("iCloud konnte nicht erreicht werden; der Termin bleibt bestehen."),
                    ) from error
                except ValueError as error:
                    raise HTTPException(status_code=422, detail=str(error)) from error
            if not db.mark_suggestion_cancelled(
                settings.database_path, target_id, icloud_deleted=icloud_deleted
            ):
                raise HTTPException(status_code=409, detail=_("Der Zieltermin wurde bereits abgesagt."))

        if not db.resolve_change_request(settings.database_path, request_id, "applied"):
            raise HTTPException(status_code=409, detail=_("Änderungsvorschlag wurde bereits bearbeitet"))
        db.add_suggestion_history(
            settings.database_path,
            target_id,
            "email_change_accepted",
            {"request_id": request_id, "action": request_data["action"]},
        )
        return {
            "status": "applied",
            "suggestion_version": db.get_suggestion_version(settings.database_path),
        }


ARCHIVE_STATUS = {
    "uebertragen": "Übertragen",
    "entfernt": "Entfernt",
    "automatisch": "Automatisch archiviert",
    "existing": "Schon vorhanden",
    "aktualisiert": "Termin aktualisiert",
    "abgesagt": "Abgesagt",
}
ARCHIVE_PAGE_SIZE = 25


def _archive_status(item: dict[str, object], event: dict[str, str] | None) -> str:
    if item["cancelled_at"]:
        return "abgesagt"
    if item["icloud_exported_at"]:
        return "uebertragen"
    if event and event["action"] == "existing_updated":
        return "aktualisiert"
    if event and event["action"] == "existing_archived":
        return "existing"
    if event and event["action"] == "auto_archived":
        return "automatisch"
    return "entfernt"


@app.get("/archiv", response_class=HTMLResponse)
async def archive(
    request: Request,
    q: str = Query(default="", max_length=200),
    kalender: str = Query(default="", max_length=50),
    status: str = Query(default="", max_length=20),
    seite: int = Query(default=1, ge=1, le=10000),
):
    events = db.archive_events(settings.database_path)
    archived = []
    for item in db.list_suggestions(settings.database_path, include_dismissed=True):
        if not item["dismissed"]:
            continue
        event = events.get(int(item["id"]))
        item["archive_status"] = _archive_status(item, event)
        item["archived_at"] = (event or {}).get("at") or item["created_at"]
        item["archive_calendar"] = item["icloud_calendar"] or item["person"] or ""
        item["existing_view"] = _existing_view(item) if item["archive_status"] in ("existing", "aktualisiert") else None
        archived.append(item)

    counts = {key: 0 for key in ARCHIVE_STATUS}
    query = q.strip().casefold()
    matching = []
    for item in archived:
        if kalender and item["archive_calendar"] != kalender:
            continue
        haystack = " ".join(
            str(item.get(field) or "")
            for field in ("title", "location", "notes", "source_subject", "source_quote")
        ).casefold()
        if query and query not in haystack:
            continue
        counts[item["archive_status"]] += 1
        if status and item["archive_status"] != status:
            continue
        matching.append(item)
    matching.sort(key=lambda item: (str(item["archived_at"]), int(item["id"])), reverse=True)


    pages = max(1, -(-len(matching) // ARCHIVE_PAGE_SIZE))
    page = min(seite, pages)
    shown = matching[(page - 1) * ARCHIVE_PAGE_SIZE : page * ARCHIVE_PAGE_SIZE]
    filters = {"q": q, "kalender": kalender, "status": status}
    field_names = {"title": _("Titel"), "time": _("Zeit"), "location": _("Ort"), "notes": _("Hinweise")}
    for item in shown:
        item["update_note"] = None
        if item["archive_status"] == "aktualisiert":
            entry = next(
                (e for e in db.list_suggestion_history(settings.database_path, item["id"]) if e["action"] == "existing_updated"), None
            )
            if entry:
                details = entry["details"]
                item["update_note"] = _(
                    "Vorhandenen Termin „{title}“ im iCloud-Kalender „{calendar}“ aktualisiert: {fields}",
                    title=details.get("summary") or item["title"], calendar=details.get("calendar") or "",
                    fields=", ".join(field_names.get(name, name) for name in details.get("fields", [])),
                )

    def page_url(number: int) -> str:
        params = {key: value for key, value in filters.items() if value}
        if number > 1:
            params["seite"] = str(number)
        return "/archiv" + (f"?{urlencode(params)}" if params else "")

    def status_url(value: str) -> str:
        params = {key: val for key, val in {**filters, "status": value}.items() if val}
        return "/archiv" + (f"?{urlencode(params)}" if params else "")

    return templates.TemplateResponse(
        request=request,
        name="archive.html",
        context={
            "suggestions": shown,
            "total_archived": len(archived),
            "total_matching": len(matching),
            "history": {
                item["id"]: db.list_suggestion_history(settings.database_path, item["id"])
                for item in shown
            },
            "filters": filters,
            "status_labels": ARCHIVE_STATUS,
            "counts": counts,
            "people": _calendar_names(),
            "page": page,
            "pages": pages,
            "page_url": page_url,
            "status_url": status_url,
            "calendar_colors": calendar_backup.calendar_colors(settings.calendar_store_path),
        },
    )


@app.post("/suggestions/{suggestion_id}/restore")
async def restore(suggestion_id: int):
    if not db.restore_suggestion(settings.database_path, suggestion_id):
        raise HTTPException(status_code=404, detail=_("Vorschlag nicht gefunden"))
    return RedirectResponse("/archiv", status_code=303)


_DEFAULT_SETTINGS = Settings.from_env(environ={})  # eingebaute Standardwerte


def _parameter_fields(
    *,
    form: dict[str, str] | None,
    errors: dict[str, str] | None,
) -> dict[str, list[dict[str, object]]]:
    stored = db.get_app_settings(settings.database_path)
    groups: dict[str, list[dict[str, object]]] = {}
    for parameter in settings_store.PARAMETERS:
        groups.setdefault(parameter.group, []).append(
            {
                "parameter": parameter,
                "value": (form or {}).get(
                    parameter.key,
                    settings_store.display_value(parameter, settings),
                ),
                "env_value": settings_store.display_value(parameter, _DEFAULT_SETTINGS),
                "overridden": parameter.key in stored,
                "error": (errors or {}).get(parameter.key),
            }
        )
    return groups


_MESSAGES = {
    "1": "Einstellungen gespeichert.",
    "kalender": "Zielkalender gespeichert.",
    "backup": "Sicherung erstellt.",
    "deleted": "Sicherung gelöscht.",
    "calendar": "Kalendersicherung abgeschlossen.",
    "calendars": "Auswahl der zu sichernden Kalender gespeichert.",
    "restored": (
        "Sicherung wiederhergestellt. Der vorherige Stand wurde zuvor "
        "als neue Sicherung abgelegt."
    ),
    "passwort": "Passwort gespeichert. Andere Geräte müssen sich neu anmelden.",
    "passwort-aus": "Passwortschutz abgeschaltet. Die Oberfläche ist jetzt ohne Anmeldung erreichbar.",
}


def _target_calendar_rows() -> list[dict[str, object]]:
    """Alle bekannten Kalender mit ihrer Zielkalender-Einstellung, Ziele zuerst."""
    targets = db.list_target_calendars(settings.database_path)
    known = calendar_backup.known_calendars(settings.calendar_store_path)
    rows = [{**item, "target": True} for item in targets]
    rows += [
        {"name": name, "description": "", "shared": False, "target": False}
        for name in known
        if name not in {item["name"] for item in targets}
    ]
    return rows


@app.post("/einstellungen/zielkalender")
async def save_target_calendars(request: Request):
    form = await _read_form(request)
    chosen = []
    index = 0
    while f"cal-{index}-name" in form:
        name = form[f"cal-{index}-name"].strip()
        if name and form.get(f"cal-{index}-target"):
            try:
                position = int(form.get(f"cal-{index}-position") or index + 1)
            except ValueError:
                position = index + 1
            chosen.append({
                "name": name[:100],
                "description": form.get(f"cal-{index}-description", "")[:500],
                "shared": bool(form.get(f"cal-{index}-shared")),
                "position": position,
            })
        index += 1
    chosen.sort(key=lambda item: (item["position"], item["name"].casefold()))
    async with _suggestion_lock:
        db.save_target_calendars(settings.database_path, chosen)
    logger.info(
        "Zielkalender gespeichert: %s.",
        ", ".join(item["name"] for item in chosen) or "keine",
    )
    return RedirectResponse("/einstellungen?saved=kalender#zielkalender", status_code=303)


def _render_settings_page(
    request: Request,
    *,
    form: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    message: str | None = None,
    status_code: int = 200,
    access_error: str | None = None,
):
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        status_code=status_code,
        context={
            "groups": _parameter_fields(form=form, errors=errors),
            "known_calendars": calendar_backup.known_calendars(settings.calendar_store_path),
            "excluded_calendars": _excluded_calendars(),
            "target_rows": _target_calendar_rows(),
            "calendar_colors": calendar_backup.calendar_colors(settings.calendar_store_path),
            "errors": errors or {},
            "message": message,
            "connection_overview": _connection_overview(),
            "connections_editable": _connections_editable()[0],
            "access_error": access_error,
            "password_set": bool(settings.password_hash),
        },
    )


def _connection_overview() -> list[dict[str, Any]]:
    """Kacheln oben auf der Einstellungsseite: was ist wo angebunden?"""
    boxes = settings.mailboxes() if settings.mail_configured else []
    channels = notify.channels(settings)
    calendar_ready = bool(settings.caldav_username and settings.caldav_app_password)
    ai_host = urlsplit(settings.ai_base_url).netloc or settings.ai_base_url
    return [
        {"anchor": "postfaecher", "title": _("Postfächer"), "ok": bool(boxes),
         "value": ", ".join(box.mailbox_label for box in boxes) if boxes else _("nicht eingerichtet"),
         "hint": _("Von wo die App Mails liest")},
        {"anchor": "ki", "title": _("KI-Server"), "ok": bool(ai_host), "value": ai_host or _("nicht eingerichtet"),
         "hint": _("Wer die Mails auswertet")},
        {"anchor": "kalender", "title": _("Kalender-Server"), "ok": calendar_ready,
         "value": f"{i18n.service_name()} · {settings.caldav_username}" if calendar_ready else _("nicht eingerichtet"),
         "hint": _("Wohin Termine geschrieben werden")},
        {"anchor": "benachrichtigungen", "title": _("Benachrichtigungen"), "ok": bool(channels),
         "value": ", ".join(channels) if channels else _("noch kein Kanal"),
         "hint": _("ntfy, Pushover, Home Assistant oder E-Mail")},
    ]


MIN_ROLLBACK_VERSION = (0, 28, 0)
ROLLBACK_LIMIT_TEXT = ("Versionen vor 0.28.0 sind nicht wählbar: Sie lesen die Zugangsdaten nur aus .env, "
                       "die liegen inzwischen verschlüsselt in der App.")


class UpdateRequest(BaseModel):
    version: str = Field(max_length=20)
    restore_data: bool = False


def _update_context() -> dict[str, object]:
    current = updates.parse_version(version.VERSION)
    available = None if settings.demo_mode or not settings.update_check else updates.releases(settings.update_repository)
    state = None if settings.demo_mode else updates.updater_status(settings.updater_url)
    newer = [r for r in (available or []) if current and r["key"] > current]
    # Versionen vor 0.28.0 lesen Zugangsdaten nur aus .env (inzwischen aufgeräumt).
    older = [r for r in (available or []) if current and MIN_ROLLBACK_VERSION <= r["key"] < current]
    last_backup = (state or {}).get("backup") if (state or {}).get("state") in ("done",) else None
    return {
        "current": version.VERSION,
        "available": available,
        "newer": newer,
        "older": older,
        "latest": newer[0] if newer else None,
        "updater": state,
        "update_repository": settings.update_repository,
        "update_check": settings.update_check and not settings.demo_mode,
        "restore_candidate": last_backup,
        "rollback_limit": _(ROLLBACK_LIMIT_TEXT),
    }


@app.get("/sicherungen/update-fragment", response_class=HTMLResponse)
async def update_fragment(request: Request):
    context = await asyncio.to_thread(_update_context)
    return templates.TemplateResponse(request=request, name="_update.html", context=context)


@app.get("/api/update/status")
async def update_status():
    state = None if settings.demo_mode else await asyncio.to_thread(updates.updater_status, settings.updater_url)
    return {"current": version.VERSION, "updater": state}


@app.post("/api/update", status_code=202)
async def start_update(request: UpdateRequest):
    if settings.demo_mode:
        raise HTTPException(status_code=409, detail=_("Im Demo-Modus gibt es keine Updates."))
    target = updates.parse_version(request.version)
    available = await asyncio.to_thread(updates.releases, settings.update_repository)
    if not target or not available or request.version not in {r["version"] for r in available}:
        raise HTTPException(status_code=422, detail=_("Diese Version ist nicht verfügbar."))
    if request.version == version.VERSION:
        raise HTTPException(status_code=409, detail=_("Diese Version läuft bereits."))
    if target < MIN_ROLLBACK_VERSION:
        raise HTTPException(status_code=409, detail=_(ROLLBACK_LIMIT_TEXT))
    state = await asyncio.to_thread(updates.updater_status, settings.updater_url)
    if state is None:
        raise HTTPException(status_code=503, detail=_("Der Updater ist nicht eingerichtet. Anleitung siehe unten."))
    if state.get("state") == "running":
        raise HTTPException(status_code=409, detail=_("Es läuft bereits ein Update."))
    restore = None
    if request.restore_data:
        restore = state.get("backup") if state.get("state") == "done" else None
        if not restore:
            raise HTTPException(status_code=409, detail=_("Es gibt keine Sicherung von vor dem letzten Update."))
    async with _mail_check_lock:  # nicht mitten in einem Postfachabruf
        database_backup = await _run_backup(prune=False)
        await asyncio.to_thread(updates.backup_calendar_store, settings.calendar_store_path, settings.backup_dir)
    ok, message = await asyncio.to_thread(updates.start_update, settings.updater_url, {
        "version": request.version,
        "previous": version.VERSION,
        "backup": database_backup.name,
        "restore_backup": restore,
    })
    if not ok:
        raise HTTPException(status_code=502, detail=_("Der Updater hat abgelehnt: {reason}", reason=message))
    logger.info(
        "Update von %s auf %s gestartet (Sicherung %s%s).",
        version.VERSION, request.version, database_backup.name,
        f", Datenbank wird auf {restore} zurückgesetzt" if restore else "",
    )
    return {"status": "started", "backup": database_backup.name}


def _render_backup_page(
    request: Request,
    *,
    form: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    message: str | None = None,
    problem: str | None = None,
    status_code: int = 200,
    browser: dict[str, Any] | None = None,
):
    return templates.TemplateResponse(
        request=request,
        name="backups.html",
        status_code=status_code,
        context={
            **(browser or {}),
            "errors": errors or {},
            "message": message,
            "problem": problem,
            "backups": backup.list_backups(settings.backup_dir),
            "caldav_configured": _caldav_configured(),
            "calendar_snapshots": calendar_backup.list_snapshots(
                settings.calendar_store_path, limit=48
            ),
            "calendar_storage": calendar_backup.storage_info(
                settings.calendar_store_path
            ),
            "known_calendars": calendar_backup.known_calendars(
                settings.calendar_store_path
            ),
            "excluded_calendars": _excluded_calendars(),
            "calendar_backup_running": _calendar_backup_lock.locked(),
        },
    )


async def _read_form(request: Request) -> dict[str, str]:
    body = (await request.body()).decode("utf-8", errors="replace")
    return {key: values[-1] for key, values in parse_qs(body).items()}


def _store_settings(values: dict[str, object]) -> None:
    changed = {
        key: value for key, value in values.items() if getattr(settings, key) != value
    }
    if not changed:
        return
    db.save_app_settings(settings.database_path, changed)
    _reload_settings()
    logger.info(
        "Einstellungen geändert: %s.",
        ", ".join(settings_store.PARAMETERS_BY_KEY[key].label for key in changed),
    )


@app.get("/einstellungen", response_class=HTMLResponse)
async def settings_page(request: Request, saved: str | None = None):
    return _render_settings_page(request, message=_(_MESSAGES[saved]) if saved in _MESSAGES else None)


@app.post("/einstellungen/zugangsschutz", response_class=HTMLResponse)
async def save_access(request: Request):
    """Passwort setzen, ändern oder abschalten."""
    if settings.demo_mode:
        raise HTTPException(status_code=403, detail=_("Im Demo-Modus nicht verfügbar."))
    form = await _read_form(request)
    action = form.get("aktion", "")
    current = form.get("aktuell", "")
    new = form.get("neu", "")

    def problem(text: str):
        return _render_settings_page(request, access_error=text, status_code=422)

    if action not in ("setzen", "abschalten"):
        return problem(_("Unbekannte Aktion."))
    if settings.password_hash:
        # Ändern und Abschalten nur mit dem bisherigen Passwort – eine offene
        # Sitzung auf einem fremden Gerät allein reicht nicht.
        if not await asyncio.to_thread(access.verify_password, current, settings.password_hash):
            await asyncio.sleep(LOGIN_FAILURE_DELAY)
            logger.warning("Zugangsschutz: falsches bisheriges Passwort von %s.", _client_ip(request))
            return problem(_("Das bisherige Passwort stimmt nicht."))
    if action == "abschalten":
        access.set_password(settings.database_path, None)
        logger.info("Passwortschutz abgeschaltet (von %s).", _client_ip(request))
        _reload_settings()
        return RedirectResponse("/einstellungen?saved=passwort-aus#zugangsschutz", status_code=303)
    if len(new) < access.MIN_LENGTH:
        return problem(_("Das Passwort muss mindestens 8 Zeichen haben."))
    if new != form.get("wiederholung", ""):
        return problem(_("Die beiden Passwörter stimmen nicht überein."))
    if any(ord(character) < 32 for character in new):
        return problem(_("Enthält ungültige Steuerzeichen."))
    await asyncio.to_thread(access.set_password, settings.database_path, new)
    logger.info("Passwort für die Oberfläche %s (von %s).", "geändert" if settings.password_hash else "gesetzt", _client_ip(request))
    _reload_settings()
    # Diese Sitzung bleibt angemeldet, alle anderen sind abgemeldet.
    response = RedirectResponse("/einstellungen?saved=passwort#zugangsschutz", status_code=303)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(SESSION_COOKIE, _session_token(int(time.time()) + SESSION_SHORT),
                        httponly=True, samesite="lax", secure=secure)
    return response


@app.post("/einstellungen", response_class=HTMLResponse)
async def save_settings(request: Request):
    body = (await request.body()).decode("utf-8", errors="replace")
    raw = parse_qs(body)
    form = {
        key: values[-1]
        for key, values in raw.items()
        if key in settings_store.PARAMETERS_BY_KEY
    }
    values, errors = settings_store.parse_form(form)
    if errors:
        return _render_settings_page(
            request, form=form, errors=errors, status_code=422
        )
    _store_settings(values)
    if "backup_calendars_shown" in raw:  # Auswahl der zu sichernden Kalender (Teil des Formulars)
        _save_excluded_calendars(set(raw.get("backup_calendar", [])))
    return RedirectResponse("/einstellungen?saved=1", status_code=303)


@app.get("/sicherungen", response_class=HTMLResponse)
async def backups_page(
    request: Request,
    saved: str | None = None,
    stand: int | None = None,
    bis: int | None = None,
    q: str = Query(default="", max_length=200),
    kalender: str = Query(default="", max_length=200),
    status: str = Query(default="", max_length=20),
    zeitraum: str = Query(default="kommend", max_length=20),
    seite: int = Query(default=1, ge=1, le=1000),
    teil: str = Query(default="", max_length=10),
    verlauf: str = Query(default="", max_length=10),
    restored: str | None = None,
    problem: str | None = None,
):
    browser = await _calendar_browser(
        request, stand=stand, bis=bis, q=q, kalender=kalender, status=status,
        zeitraum=zeitraum, seite=seite, verlauf=verlauf,
    )
    message = _(_MESSAGES[saved]) if saved in _MESSAGES else None
    if restored:
        message = _("„{title}“ wurde in iCloud wiederhergestellt.", title=restored)
    if teil in ("liste", "mehr", "verlauf"):
        name = {"liste": "_calendar_backup_results.html", "mehr": "_calendar_backup_more.html",
                "verlauf": "_calendar_backup_history.html"}[teil]
        return templates.TemplateResponse(
            request=request, name=name,
            context={**browser, "caldav_configured": _caldav_configured()},
        )
    response = _render_backup_page(request, message=message, problem=problem, browser=browser)
    if verlauf in HISTORY_GROUPINGS:  # Wahl pro Gerät merken
        response.set_cookie("verlauf", verlauf, max_age=31536000, samesite="lax")
    return response


async def _backup_problem(request: Request, problem: str, status_code: int):
    """Sicherungsseite mit Fehlermeldung (Terminsuche im Ausgangszustand)."""
    browser = await _calendar_browser(
        request, stand=None, bis=None, q="", kalender="", status="", zeitraum="kommend", seite=1, verlauf="",
    )
    return _render_backup_page(request, problem=problem, status_code=status_code, browser=browser)


@app.post("/sicherungen/erstellen", response_class=HTMLResponse)
async def backup_now(request: Request):
    try:
        await _run_backup()
    except Exception as error:
        logger.error("Datenbanksicherung fehlgeschlagen: %s", error)
        return await _backup_problem(request, _("Sicherung fehlgeschlagen. Details stehen im Live-Log."), 500)
    return RedirectResponse("/sicherungen?saved=backup", status_code=303)


@app.get("/sicherungen/{name}/download")
async def download_backup(name: str):
    try:
        path = backup.backup_path(settings.backup_dir, name)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=_("Sicherung nicht gefunden")) from error
    return FileResponse(path, media_type="application/vnd.sqlite3", filename=name)


@app.post("/sicherungen/{name}/loeschen")
async def delete_backup(name: str):
    try:
        await asyncio.to_thread(backup.delete_backup, settings.backup_dir, name)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=_("Sicherung nicht gefunden")) from error
    return RedirectResponse("/sicherungen?saved=deleted", status_code=303)


@app.post("/sicherungen/{name}/wiederherstellen", response_class=HTMLResponse)
async def restore_backup(request: Request, name: str):
    try:
        backup.backup_path(settings.backup_dir, name)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=_("Sicherung nicht gefunden")) from error
    if _mail_check_lock.locked():
        return await _backup_problem(request, _(
                "Gerade läuft eine Postfachprüfung. Bitte warten, bis sie "
                "abgeschlossen ist, und dann erneut versuchen."
            ), 409)
    # Während der Wiederherstellung keine Mailprüfung und keine Bearbeitung.
    async with _mail_check_lock, _suggestion_lock:
        try:
            # Aktuellen Stand vorher sichern – ohne Aufräumen, damit die
            # wiederherzustellende Sicherung nicht gelöscht wird.
            await _run_backup(prune=False)
            await asyncio.to_thread(
                backup.restore_backup, settings.database_path, settings.backup_dir, name
            )
            db.initialize(settings.database_path)  # ältere Sicherungen nachrüsten
        except Exception as error:
            logger.error("Wiederherstellung fehlgeschlagen: %s", error)
            return await _backup_problem(request, _("Wiederherstellung fehlgeschlagen. Details stehen im Live-Log."), 500)
        _reload_settings()
    return RedirectResponse("/sicherungen?saved=restored", status_code=303)


@app.post("/sicherungen/kalender/abgleichen", response_class=HTMLResponse)
async def calendar_backup_now(request: Request):
    if not _caldav_configured():
        return await _backup_problem(request, _("Keine iCloud-Zugangsdaten eingerichtet (Einstellungen → Verbindungen)."), 503)
    if _calendar_backup_lock.locked():
        return await _backup_problem(request, _("Eine Kalendersicherung läuft bereits. Bitte kurz warten."), 409)
    try:
        await _run_calendar_backup()
    except Exception as error:
        logger.error("Kalendersicherung fehlgeschlagen: %s", type(error).__name__)
        return await _backup_problem(request, _("Kalendersicherung fehlgeschlagen. Details stehen im Live-Log."), 502)
    return RedirectResponse("/sicherungen?saved=calendar", status_code=303)


def _save_excluded_calendars(chosen: set[str]) -> None:
    known = set(calendar_backup.known_calendars(settings.calendar_store_path))
    excluded = sorted(known - chosen)
    db.save_app_settings(
        settings.database_path,
        {EXCLUDED_CALENDARS_KEY: json.dumps(excluded, ensure_ascii=False)},
    )
    logger.info(
        "Auswahl der Kalendersicherung gespeichert; ausgenommen: %s.",
        ", ".join(excluded) or "keine",
    )


@app.post("/sicherungen/kalender/auswahl")
async def save_calendar_selection(request: Request):
    body = (await request.body()).decode("utf-8", errors="replace")
    _save_excluded_calendars(set(parse_qs(body).get("calendar", [])))
    return RedirectResponse("/einstellungen?saved=calendars#kalender-sicherung", status_code=303)


BACKUP_PAGE_SIZE = 100
BACKUP_STATUSES = ("änderungen", "gelöscht", "geändert", "neu", "alle")
HISTORY_GROUPINGS = ("tag", "woche", "monat")


def _history_groups(points: list[dict[str, Any]], grouping: str) -> list[dict[str, Any]]:
    """Änderungspunkte (neueste zuerst) nach Tag, Kalenderwoche oder Monat bündeln.

    Ein Klick auf einen Zeitraum zeigt den Stand vor dessen erster Änderung;
    die erste Sicherung überhaupt steht für sich (es gibt keinen Stand davor).
    """
    tz = ZoneInfo(settings.caldav_timezone)
    groups: list[dict[str, Any]] = []
    for point in points:
        if point["before_id"] is None:
            groups.append({"key": "erste", "first": True, "label": formatting.timestamp(point["taken_at"], settings.caldav_timezone),
                           "before_id": None, "deleted": 0, "changed": 0, "added": 0, "runs": 1})
            continue
        day = datetime.fromisoformat(str(point["taken_at"]).replace("Z", "+00:00")).astimezone(tz).date()
        if grouping == "tag":
            key, label = day.isoformat(), formatting.event_time(day.isoformat(), settings.caldav_timezone)
            period = _("am {date}", date=label)
        elif grouping == "monat":
            key, label = f"{day:%Y-%m}", formatting.month_label(day)
            period = _("im {month}", month=label)
        else:
            monday = day - timedelta(days=day.weekday())
            key, label = monday.isoformat(), formatting.week_label(monday)
            period = _("in {week}", week=label)
        if not groups or groups[-1]["key"] != key:
            # Punkte sind neueste zuerst → der erste Punkt ist das Ende des Zeitraums.
            groups.append({"key": key, "first": False, "label": label, "period": period,
                           "after_id": point["id"], "deleted": 0, "changed": 0, "added": 0, "runs": 0})
        group = groups[-1]
        group["deleted"] += point["deleted"]
        group["changed"] += point["changed"]
        group["added"] += point["added"]
        group["runs"] += 1
        group["before_id"] = point["before_id"]  # Punkte sind neueste zuerst → zuletzt = älteste
    return groups
_BACKUP_FILTERS = ("stand", "bis", "q", "kalender", "status", "zeitraum")


def _backup_groups(items: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """Termine nach Monat und Tag gruppieren; laufende Serien zuerst für sich."""
    tz = settings.caldav_timezone
    colors = calendar_backup.calendar_colors(settings.calendar_store_path)
    groups: list[dict[str, Any]] = []
    for item in items:
        parsed = formatting.parse_event_value(item["dtstart"], tz)
        day = parsed[0] if parsed else None
        item = {
            **item,
            "color": colors.get(item["calendar"]),
            "time": formatting.clock_text(item["dtstart"], tz),
            "when": formatting.event_range(item["dtstart"], item.get("dtend"), tz),
        }
        if item["status"] == "geändert":
            item["current_when"] = formatting.event_range(item["current_dtstart"], item.get("current_dtend"), tz)
            item["diff"] = {
                "summary": (item["summary"] or "") != (item["current_summary"] or ""),
                "when": item["when"] != item["current_when"],
                "location": (item["location"] or "") != (item["current_location"] or ""),
            }
        if item["upcoming"] and item["recurring"] and day is not None and day < today:
            key, label, past = "serien", _("Laufende Serien"), False
            day_key, day_text = "serien", ""
            weekday = formatting.day_label(day).split(" ")[0]
            item["time"] = weekday if item["time"] == _("ganztägig") else f"{weekday} {item['time']}"
            item["series_since"] = formatting.event_time(day.isoformat(), tz)
        elif day is None:
            key, label, past = "ohne-datum", _("Ohne Datum"), not item["upcoming"]
            day_key, day_text = "ohne-datum", ""
        else:
            past = not item["upcoming"]
            key = f"{'v' if past else 'k'}{day:%Y-%m}"
            label = formatting.month_label(day)
            day_key, day_text = f"{key}-{day:%d}", formatting.day_label(day)
        if not groups or groups[-1]["key"] != key:
            groups.append({"key": key, "label": label, "past": past, "days": []})
        days = groups[-1]["days"]
        if not days or days[-1]["key"] != day_key:
            days.append({"key": day_key, "label": day_text, "today": day == today, "entries": []})
        days[-1]["entries"].append(item)
    return groups


@app.get("/sicherungen/kalender")
async def calendar_backup_search(request: Request):
    """Früher eine eigene Seite – die Terminsuche steht jetzt direkt unter Sicherungen."""
    query = request.url.query
    return RedirectResponse("/sicherungen" + (f"?{query}" if query else "") + "#kalender", status_code=303)


async def _calendar_browser(
    request: Request,
    *,
    stand: int | None,
    bis: int | None,
    q: str,
    kalender: str,
    status: str,
    zeitraum: str,
    seite: int,
    verlauf: str,
) -> dict[str, Any]:
    """Änderungsverlauf und Terminsuche der Kalender-Sicherung (Teil der Seite Sicherungen).

    Mit stand und bis: Änderungen innerhalb eines Zeitraums (Stand davor gegen
    Stand am Ende). Nur stand: Vergleich dieses Stands mit heute.
    """
    store = settings.calendar_store_path
    snapshots = calendar_backup.list_snapshots(store)
    newest = snapshots[0] if snapshots else None
    selected = next((item for item in snapshots if item["id"] == stand), newest)
    is_newest = selected is None or newest is None or selected["id"] == newest["id"]
    until = next((item for item in snapshots if item["id"] == bis), None) if not is_newest else None
    if until and selected and until["id"] <= selected["id"]:
        until = None
    period = zeitraum if zeitraum in calendar_backup.PERIODS else "kommend"
    today = datetime.now(ZoneInfo(settings.caldav_timezone)).date()
    filters = {"text": q, "calendar": kalender, "period": period, "today": today,
               "until": until["id"] if until else None}
    empty = {"änderungen": 0, "gelöscht": 0, "geändert": 0, "unverändert": 0, "alle": 0, "neu": 0}
    counts = (
        await asyncio.to_thread(calendar_backup.count_by_status, store, int(selected["id"]), **filters)
        if selected else empty
    )
    if is_newest:
        chosen = "alle"  # im neuesten Stand ist nichts gelöscht oder geändert
    elif status in BACKUP_STATUSES:
        chosen = status
    else:  # Standard: alle Änderungen zusammen
        chosen = "änderungen"
    rows = (
        await asyncio.to_thread(
            calendar_backup.search, store, int(selected["id"]),
            status="" if chosen == "alle" else chosen,
            limit=BACKUP_PAGE_SIZE + 1, offset=(seite - 1) * BACKUP_PAGE_SIZE, **filters,
        )
        if selected else []
    )
    has_more = len(rows) > BACKUP_PAGE_SIZE
    state = {
        "stand": "" if is_newest or not selected else str(selected["id"]),
        "bis": str(until["id"]) if until else "",
        "q": q.strip(), "kalender": kalender,
        "status": "" if is_newest or status not in BACKUP_STATUSES else status,
        "zeitraum": "" if period == "kommend" else period,
    }

    def link(**changes: Any) -> str:
        merged = {**state, **{key: "" if value is None else str(value) for key, value in changes.items()}}
        query = urlencode({key: value for key, value in merged.items() if value})
        return "/sicherungen" + (f"?{query}" if query else "") + "#kalender"

    points = calendar_backup.change_points(snapshots)
    grouping = verlauf if verlauf in HISTORY_GROUPINGS else request.cookies.get("verlauf", "")
    grouping = grouping if grouping in HISTORY_GROUPINGS else "woche"
    history = _history_groups(points, grouping)
    selected_point = next(
        (group for group in history if selected and group["before_id"] == selected["id"]), None
    )
    return {
        "snapshots": snapshots,
        "selected": selected,
        "until": until,
        "is_newest": is_newest,
        "selected_point": selected_point,
        "points": points,
        "history": history,
        "grouping": grouping,
        "counts": counts,
        "chosen": chosen,
        "period": period,
        "groups": _backup_groups(rows[:BACKUP_PAGE_SIZE], today),
        "has_more": has_more,
        "next_page": seite + 1,
        "page": seite,
        "link": link,
        "q": q,
        "kalender": kalender,
        "calendars": calendar_backup.known_calendars(store),
        "calendar_colors": calendar_backup.calendar_colors(store),
    }


# ---------- Verbindungen (Postfächer, KI, Kalender, Benachrichtigungen) ----------

# (Schlüssel, Beschriftung, Art) – Art: text, url, secret, port, choice:<a>|<b>
CONNECTION_SECTIONS: dict[str, list[tuple[str, str, str]]] = {
    "ki": [
        ("AI_BASE_URL", "Adresse", "url"),
        ("AI_API_KEY", "API-Schlüssel (bei Cloud-Diensten nötig, lokal meist leer)", "secret"),
    ],
    "kalender": [
        ("CALDAV_URL", "Adresse", "url"),
        ("CALDAV_NAME", "Anzeigename (leer = aus der Adresse)", "text"),
        ("CALDAV_USERNAME", "Benutzer", "text"),
        ("CALDAV_APP_PASSWORD", "Passwort (meist ein App-Passwort)", "secret"),
        ("CALDAV_AUTH", "Anmeldeverfahren", "choice:basic|digest"),
    ],
    "benachrichtigungen": [
        ("APP_URL", "Adresse der App (z. B. http://192.168.1.10:8080)", "url"),
        ("NTFY_URL", "Thema-Adresse (z. B. https://ntfy.sh/mein-geheimes-thema)", "url"),
        ("NTFY_TOKEN", "Token (nur bei geschützten Themen)", "secret"),
        ("PUSHOVER_TOKEN", "App-Token", "secret"),
        ("PUSHOVER_USER", "User-Key", "text"),
        ("HOMEASSISTANT_URL", "Adresse (z. B. http://homeassistant.local:8123)", "url"),
        ("HOMEASSISTANT_TOKEN", "Langlebiges Zugriffstoken", "secret"),
        ("HOMEASSISTANT_SERVICE", "notify-Dienst (z. B. mobile_app_mein_iphone)", "text"),
        ("SMTP_HOST", "SMTP-Server", "text"),
        ("SMTP_PORT", "Port", "port"),
        ("SMTP_SECURITY", "Verschlüsselung", "choice:starttls|ssl|none"),
        ("SMTP_USERNAME", "Benutzer", "text"),
        ("SMTP_PASSWORD", "Passwort", "secret"),
        ("SMTP_FROM", "Absender (leer = Benutzer)", "text"),
        ("NOTIFY_EMAIL_TO", "Empfänger", "text"),
    ],
}
# Benachrichtigungs-Kanäle auf der Verbindungsseite (Name wie notify.channels).
NOTIFY_CHANNEL_GROUPS: list[tuple[str | None, str, str, tuple[str, ...]]] = [
    (None, "Link in Nachrichten",
     "Optional: Mit der Adresse der App enthalten die Nachrichten einen Link, der direkt zur App führt.",
     ("APP_URL",)),
    ("ntfy", "ntfy", "Kostenlose Push-App für Handy und Desktop. Ein schwer zu erratendes Thema wählen und in der ntfy-App abonnieren.",
     ("NTFY_URL", "NTFY_TOKEN")),
    ("Pushover", "Pushover", "Push-App (einmalig kostenpflichtig). Token einer eigenen Anwendung und dein User-Key aus pushover.net.",
     ("PUSHOVER_TOKEN", "PUSHOVER_USER")),
    ("Home Assistant", "Home Assistant",
     "Meldet über einen notify-Dienst deines Home Assistant, z. B. an die Companion-App. Token unter Profil → Sicherheit anlegen.",
     ("HOMEASSISTANT_URL", "HOMEASSISTANT_TOKEN", "HOMEASSISTANT_SERVICE")),
    ("E-Mail", "E-Mail", "Versand über den SMTP-Server deines Mail-Anbieters.",
     ("SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM", "NOTIFY_EMAIL_TO")),
]
MAILBOX_FIELDS = (("NAME", "Name (optional)", "text"), ("HOST", "IMAP-Server", "text"), ("PORT", "Port", "port"),
                  ("USERNAME", "Benutzer", "text"), ("PASSWORD", "Passwort", "secret"), ("FOLDER", "Ordner", "text"))
MAX_MAILBOXES = 9


def _mailbox_prefix(number: int) -> str:
    return "IMAP_" if number == 1 else f"IMAP{number}_"


def _connections_editable() -> tuple[bool, str]:
    if settings.demo_mode:
        return False, _("Im Demo-Modus nicht verfügbar.")
    if not _connection_state["ok"]:
        return False, _("Die gespeicherten Verbindungen sind nicht lesbar. Fehlt die Datei secret.key im Datenordner?")
    return True, ""


def _stored_connections() -> dict[str, str]:
    return _connection_values() or {}


def _mailbox_rows(stored: dict[str, str]) -> list[dict[str, Any]]:
    rows = []
    for number in range(1, MAX_MAILBOXES + 1):
        prefix = _mailbox_prefix(number)
        if number > 1 and not stored.get(prefix + "HOST"):
            continue
        rows.append({
            "number": number,
            "fields": {field: stored.get(prefix + field, "") for field, _label, kind in MAILBOX_FIELDS if kind != "secret"},
            "password_set": bool(stored.get(prefix + "PASSWORD")),
            "folder": settings.imap_folder if number == 1 else stored.get(prefix + "FOLDER", "") or "INBOX",
        })
    return rows


@app.get("/einstellungen/verbindungen", response_class=HTMLResponse)
async def connections_page(request: Request):
    stored = _stored_connections()
    editable, reason = _connections_editable()
    return templates.TemplateResponse(request=request, name="connections.html", context={
        "editable": editable,
        "reason": reason,
        "sections": CONNECTION_SECTIONS,
        "notify_groups": [
            (channel, title, description, [field for key in keys for field in CONNECTION_SECTIONS["benachrichtigungen"] if field[0] == key])
            for channel, title, description, keys in NOTIFY_CHANNEL_GROUPS
        ],
        "active_channels": notify.channels(settings),
        "ai_model": settings.ai_model,
        "mailbox_fields": MAILBOX_FIELDS,
        "mailboxes": _mailbox_rows(stored),
        "max_mailboxes": MAX_MAILBOXES,
        "stored": {key: value for key, value in stored.items() if key not in connections.SECRET_KEYS},
        "secret_set": {key: True for key in stored if key in connections.SECRET_KEYS},
        "store_error": _connection_state.get("error"),
        "pending_cleanup": sorted(_connection_state.get("cleanup") or {}),
        "cleanup_message": _connection_state.get("cleanup_message"),
    })


def _clean_value(key: str, kind: str, raw: Any) -> str:
    value = "" if raw is None else str(raw)
    if kind != "secret":
        value = value.strip()
    if len(value) > 500 or any(ord(character) < 32 for character in value):
        raise ValueError(_("Ungültiger Wert bei „{field}“.", field=key))
    if value and kind == "url" and not re.match(r"https?://", value):
        raise ValueError(_("„{field}“ muss mit http:// oder https:// beginnen.", field=key))
    if value and kind == "port" and not (value.isdigit() and 1 <= int(value) <= 65535):
        raise ValueError(_("„{field}“ muss eine Portnummer sein.", field=key))
    if value and kind.startswith("choice:") and value not in kind[7:].split("|"):
        raise ValueError(_("Unbekannter Wert bei „{field}“.", field=key))
    return value


def _section_changes(section: str, payload: dict[str, Any], stored: dict[str, str]) -> dict[str, str | None]:
    """Neue Werte eines Abschnitts; leeres Passwortfeld = unverändert, außer „löschen“ ist angehakt."""
    changes: dict[str, str | None] = {}
    if section == "postfaecher":
        entries = payload.get("mailboxes")
        if not isinstance(entries, list) or not entries or len(entries) > MAX_MAILBOXES:
            raise ValueError(_("Ungültige Postfach-Liste."))
        for number in range(1, MAX_MAILBOXES + 1):  # erst alles leeren, dann lückenlos neu schreiben
            for field, _label, _kind in MAILBOX_FIELDS:
                if number == 1 and field == "FOLDER":
                    continue
                changes[_mailbox_prefix(number) + field] = None
        kept = [entry for index, entry in enumerate(entries) if index == 0 or not entry.get("remove")]
        for number, entry in enumerate(kept, start=1):
            prefix = _mailbox_prefix(number)
            original = entry.get("orig")
            original_prefix = _mailbox_prefix(int(original)) if str(original or "").isdigit() and 1 <= int(original) <= MAX_MAILBOXES else None
            for field, _label, kind in MAILBOX_FIELDS:
                if number == 1 and field == "FOLDER":
                    continue
                value = _clean_value(prefix + field, kind, entry.get(field.lower()))
                if kind == "secret" and not value and original_prefix:
                    value = stored.get(original_prefix + field, "")
                changes[prefix + field] = value or None
            if not (changes[prefix + "HOST"] and changes[prefix + "USERNAME"] and changes[prefix + "PASSWORD"]):
                raise ValueError(_("Postfach {number}: Server, Benutzer und Passwort sind Pflicht.", number=number))
        return changes
    for key, _label, kind in CONNECTION_SECTIONS[section]:
        value = _clean_value(key, kind, payload.get(key))
        if kind == "secret" and not value and not payload.get(key + "__clear"):
            value = stored.get(key, "")
        changes[key] = value or None
    return changes


def _changed(changes: dict[str, str | None], stored: dict[str, str], keys) -> bool:
    return any((changes.get(key) or "") != (stored.get(key) or "") for key in keys)


def _check_model(model: str, changes: dict[str, str | None], stored: dict[str, str]) -> None:
    """Das gewählte Modell muss der (neue oder bisherige) KI-Server anbieten."""
    base_url = changes.get("AI_BASE_URL") or stored.get("AI_BASE_URL") or settings.ai_base_url
    api_key = changes.get("AI_API_KEY") if "AI_API_KEY" in changes else stored.get("AI_API_KEY", "")
    models = setup_wizard.ai_models(base_url, api_key or "")
    if model not in models:
        raise setup_wizard.SetupError(_("Der KI-Server bietet das Modell „{model}“ nicht an.", model=model))


def _test_section(section: str, changes: dict[str, str | None], stored: dict[str, str]) -> None:
    """Geänderte Verbindungen vor dem Speichern prüfen (SetupError bei Problemen)."""
    if section == "ki" and _changed(changes, stored, ("AI_BASE_URL", "AI_API_KEY")):
        if not changes.get("AI_BASE_URL"):
            raise setup_wizard.SetupError(_("Die Adresse des KI-Servers ist Pflicht."))
        setup_wizard.ai_models(changes["AI_BASE_URL"], changes.get("AI_API_KEY") or "")
    elif section == "kalender" and _changed(changes, stored, [k for k, _l, _t in CONNECTION_SECTIONS["kalender"]]):
        if changes.get("CALDAV_USERNAME") or changes.get("CALDAV_APP_PASSWORD"):
            if not (changes.get("CALDAV_USERNAME") and changes.get("CALDAV_APP_PASSWORD")):
                raise setup_wizard.SetupError(_("Für den Kalender-Server Benutzer und Passwort angeben – oder beides leeren."))
            setup_wizard.caldav_test(changes.get("CALDAV_URL") or "https://caldav.icloud.com",
                                     changes["CALDAV_USERNAME"], changes["CALDAV_APP_PASSWORD"],
                                     auth_mode=changes.get("CALDAV_AUTH") or "basic")
    elif section == "postfaecher":
        for number in range(1, MAX_MAILBOXES + 1):
            prefix = _mailbox_prefix(number)
            if not changes.get(prefix + "HOST"):
                continue
            keys = [prefix + field for field, _l, _k in MAILBOX_FIELDS if field != "NAME"]
            if _changed(changes, stored, keys) or number > 1 and not stored.get(prefix + "HOST"):
                folder = settings.imap_folder if number == 1 else changes.get(prefix + "FOLDER") or "INBOX"
                try:
                    setup_wizard.imap_test(changes[prefix + "HOST"], int(changes.get(prefix + "PORT") or 993),
                                           changes[prefix + "USERNAME"], changes[prefix + "PASSWORD"] or "", folder)
                except setup_wizard.SetupError as error:
                    raise setup_wizard.SetupError(_("Postfach {number}: {error}", number=number, error=str(error))) from error


def _schedule_restart() -> None:
    """Prozess beenden; Docker startet die App mit den neuen Verbindungen neu."""
    asyncio.get_running_loop().call_later(1.0, os.kill, os.getpid(), signal.SIGTERM)


@app.post("/api/verbindungen/{section}")
async def save_connections(section: str, request: Request):
    if section not in (*CONNECTION_SECTIONS, "postfaecher"):
        raise HTTPException(status_code=404, detail=_("Unbekannter Abschnitt."))
    editable, reason = _connections_editable()
    if not editable:
        raise HTTPException(status_code=403, detail=reason)
    try:
        payload = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=_("Ungültige Anfrage.")) from error
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail=_("Ungültige Anfrage."))
    stored = _stored_connections()
    try:
        changes = _section_changes(section, payload, stored)
        # Das Modell gehört zu den Einstellungen, wird aber hier mit gewählt,
        # weil es zum Anbieter passen muss.
        model = _clean_value("AI_MODEL", "text", payload.get("AI_MODEL")) if section == "ki" else ""
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    connection_changed = _changed(changes, stored, changes)
    model_changed = bool(model) and model != settings.ai_model
    if not connection_changed and not model_changed:
        return {"status": "unchanged"}
    try:
        if connection_changed:
            await asyncio.to_thread(_test_section, section, changes, stored)
        if model_changed:
            await asyncio.to_thread(_check_model, model, changes, stored)
    except setup_wizard.SetupError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if model_changed:
        _store_settings({"ai_model": model})
    if not connection_changed:
        return {"status": "saved", "restarting": False}
    await asyncio.to_thread(connections.update, settings.database_path, changes)
    changed_keys = sorted(key for key in changes if (changes[key] or "") != (stored.get(key) or ""))
    logger.info("Verbindungen geändert (%s): %s. Die App startet neu.", section, ", ".join(changed_keys))
    _schedule_restart()
    return {"status": "saved", "restarting": True}


@app.post("/api/verbindungen/ki/modelle")
async def connection_models(request: Request):
    """Modellliste für die Auswahl; leeres Schlüsselfeld = gespeicherter Schlüssel."""
    editable, reason = _connections_editable()
    if not editable:
        raise HTTPException(status_code=403, detail=reason)
    try:
        payload = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=422, detail=_("Ungültige Anfrage.")) from error
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail=_("Ungültige Anfrage."))
    stored = _stored_connections()
    try:
        base_url = _clean_value("AI_BASE_URL", "url", payload.get("AI_BASE_URL")) or settings.ai_base_url
        api_key = _clean_value("AI_API_KEY", "secret", payload.get("AI_API_KEY")) or stored.get("AI_API_KEY", "")
        models = await asyncio.to_thread(setup_wizard.ai_models, base_url, api_key)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except setup_wizard.SetupError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"models": models}


@app.post("/api/verbindungen-aufraeumen")
async def cleanup_env_now():
    """Erneut versuchen, übernommene Werte aus .env zu entfernen (entfernt nur bereits Gespeichertes)."""
    _migrate_connections()
    await _cleanup_env_file()
    return {"pending": sorted(_connection_state.get("cleanup") or {}), "message": _connection_state.get("cleanup_message")}


@app.post("/api/benachrichtigungen/test")
async def notification_test():
    if not notify.channels(settings):
        raise HTTPException(status_code=409, detail=_("Kein Kanal eingerichtet. Kanäle unter Einstellungen → Verbindungen einrichten."))
    results = await asyncio.to_thread(lambda: _in_language(lambda: notify.send(
        settings, _("Test vom Kalender-Assistenten"),
        _("Wenn du das liest, kommen Benachrichtigungen an."),
    )))
    return {"results": results}


@app.post("/sicherungen/warnung/ausblenden")
async def dismiss_mass_alert(request: Request):
    db.set_service_state(settings.database_path, **{MASS_DELETE_KEY: ""})
    target = urlsplit(request.headers.get("referer") or "/")
    path = target.path if target.path.startswith("/") and not target.path.startswith("//") else "/"
    return RedirectResponse(path, status_code=303)


@app.post("/sicherungen/kalender/eintrag/{presence_id}/wiederherstellen")
async def restore_calendar_event(request: Request, presence_id: int):
    version = calendar_backup.get_version(settings.calendar_store_path, presence_id)
    if version is None:
        raise HTTPException(status_code=404, detail=_("Gesicherter Termin nicht gefunden"))
    # Zurück zur Suche mit denselben Filtern; alte Meldungen entfernen.
    referer = urlsplit(request.headers.get("referer") or "")
    filters = {
        key: values[-1]
        for key, values in parse_qs(referer.query).items()
        if key in set(_BACKUP_FILTERS)
    }

    def with_param(key: str, value: str) -> str:
        return "/sicherungen?" + urlencode({**filters, key: value}) + "#kalender"

    if not _caldav_configured():
        return RedirectResponse(
            with_param("problem", "Keine iCloud-Zugangsdaten eingerichtet (Einstellungen → Verbindungen)."), status_code=303
        )

    def restore() -> str:
        calendars = caldav.discover_icloud_calendars(
            settings.caldav_url,
            settings.caldav_username,
            settings.caldav_app_password,
            settings.caldav_timeout_seconds,
        )
        matches = [c for c in calendars if c["name"] == version["calendar"]]
        if len(matches) != 1:
            raise ValueError(
                f"Der Kalender „{version['calendar']}“ wurde in iCloud nicht "
                "eindeutig gefunden."
            )
        filename = version["href"].rstrip("/").rsplit("/", 1)[-1]
        with caldav.open_client(
            settings.caldav_username,
            settings.caldav_app_password,
            settings.caldav_timeout_seconds,
        ) as client:
            return caldav.restore_event_resource(
                client, str(matches[0]["calendar_url"]), filename, version["ics"]
            )

    try:
        result = await asyncio.to_thread(restore)
    except ValueError as error:
        return RedirectResponse(with_param("problem", str(error)), status_code=303)
    except httpx.HTTPStatusError as error:
        logger.error(
            "Wiederherstellung von „%s“ fehlgeschlagen: HTTP %s.",
            version["summary"],
            error.response.status_code,
        )
        detail = (
            "iCloud hat den Termin abgelehnt. Möglicherweise existiert er inzwischen "
            "in einem anderen Kalender (gleiche Termin-ID)."
            if error.response.status_code in (403, 409, 412)
            else f"iCloud hat den Termin abgelehnt (HTTP {error.response.status_code})."
        )
        return RedirectResponse(with_param("problem", detail), status_code=303)
    except httpx.RequestError:
        return RedirectResponse(
            with_param("problem", "iCloud ist nicht erreichbar."), status_code=303
        )
    logger.info(
        "Termin „%s“ im Kalender „%s“ aus der Sicherung wiederhergestellt (%s).",
        version["summary"],
        version["calendar"],
        "neu angelegt" if result == "created" else "überschrieben",
    )
    # Neuen Stand gleich mitsichern, damit Suche und Status aktuell sind.
    if not _calendar_backup_lock.locked():
        asyncio.create_task(_run_calendar_backup_quietly())
    return RedirectResponse(with_param("restored", version["summary"]), status_code=303)


async def _run_calendar_backup_quietly() -> None:
    try:
        await _run_calendar_backup()
    except Exception as error:
        logger.error("Kalendersicherung fehlgeschlagen: %s", type(error).__name__)
