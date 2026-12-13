"""iCloud Erinnerungen – dateibasierter Sync-Spiegel über die pyicloud-Reminders-API (CloudKit).

Die Erinnerungen im aktuellen Apple-Format (iOS 13+) stehen **nicht** in CalDAV (dort nur ein alter
Rest, siehe ``sync/calendars.py``) — sie kommen aus der Web-API (``api.reminders``, braucht die
Web-Session/2FA wie Drive/Photos).

Je **Liste** ein Ordner ``<dest_base_path>/Reminders/<Liste>_<kurz-id>/`` mit

* ``Erinnerungen.json`` — vollständiger Datensatz der Liste (Erinnerungen inkl. Erledigte, dazu
  Alarme, Orts-Auslöser, Anhänge, Hashtags, Wiederholungen — so, wie pyicloud sie liefert),
* ``Erinnerungen.ics`` — dieselben Erinnerungen als iCalendar-``VTODO`` (Titel, Notiz, Fälligkeit,
  Status, Priorität), lesbar/importierbar in Kalender-/Erinnerungs-Programmen. **Nicht verlustfrei**
  (Alarme, Wiederholungen, Hashtags stehen nur im JSON).

**Keine Erinnerungen / Zone fehlt:** Hat ein Account Erinnerungen nie benutzt, antwortet Apple mit
``ZONE_NOT_FOUND`` (beobachtet bei einem Account). Das ist kein Fehler, es wird nur nichts gesichert
und **nichts gelöscht**.

**Spiegel-Guard:** Gelöscht wird nur nach vollständigem, fehlerfreiem Listing. Fehler bei einer
Liste ⇒ deren Kopie bleibt, kein Prune; eine Liste, die plötzlich ohne Erinnerungen zurückkommt,
obwohl lokal welche liegen, bleibt ebenfalls unangetastet (API-Aussetzer-Schutz).
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import util

LOGGER = logging.getLogger(__name__)
_RETRY_ATTEMPTS = 3
_RETRY_BASE_DELAY = 3.0
_TRANSIENT_NAMES = {"PyiCloudAPIResponseException", "RemindersApiError"}


@dataclass
class ReminderStats:
    lists: int = 0
    reminders: int = 0
    written: int = 0          # neu/geänderte Dateien
    skipped: int = 0          # unveränderte Dateien
    deleted: int = 0
    no_zone: bool = False     # Account hat keine Erinnerungen (ZONE_NOT_FOUND)
    errors: int = 0

    def summary(self) -> str:
        zone = ", keine Erinnerungen im Account" if self.no_zone else ""
        return (f"Reminders: {self.lists} Listen, {self.reminders} Erinnerungen, {self.written} Dateien "
                f"geschrieben, {self.skipped} unverändert, {self.deleted} entfernt, "
                f"{self.errors} Fehler{zone}")


def _emit(stats: ReminderStats, progress_cb) -> None:
    if progress_cb is not None:
        progress_cb({"downloaded": stats.written, "skipped": stats.skipped,
                     "deleted": stats.deleted, "errors": stats.errors})


def zone_missing(exc: BaseException) -> bool:
    """True, wenn Apple „ZONE_NOT_FOUND" meldet (Account nutzt Erinnerungen nicht)."""
    node = exc
    for _ in range(4):
        payload = getattr(node, "payload", None)
        zones = payload.get("zones") if isinstance(payload, dict) else None
        for z in zones or []:
            if isinstance(z, dict) and z.get("serverErrorCode") == "ZONE_NOT_FOUND":
                return True
        node = node.__cause__
        if node is None:
            break
    return False


def _retryable(exc: BaseException) -> bool:
    if zone_missing(exc):
        return False
    return util.is_retryable(exc) or type(exc).__name__ in _TRANSIENT_NAMES


# --- iCalendar-Bau ------------------------------------------------------------

def _esc(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(";", "\;").replace(",", "\\,")
                .replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n"))


def _fold(line: str) -> str:
    """iCalendar-Zeilenfaltung bei 75 Oktetten (Folgezeilen beginnen mit einem Leerzeichen)."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts, cur, size = [], "", 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > (75 if not parts else 74):
            parts.append(cur)
            cur, size = "", 0
        cur += ch
        size += n
    parts.append(cur)
    return "\r\n ".join(parts)


def _utc(dt) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _vtodo_lines(rem) -> list[str]:
    stamp = getattr(rem, "modified", None) or getattr(rem, "created", None)
    lines = ["BEGIN:VTODO", f"UID:{rem.id}",
             f"DTSTAMP:{_utc(stamp) if stamp else '19700101T000000Z'}",
             f"SUMMARY:{_esc(rem.title or '')}"]
    if getattr(rem, "desc", ""):
        lines.append(f"DESCRIPTION:{_esc(rem.desc)}")
    due = getattr(rem, "due_date", None)
    if due is not None:
        if getattr(rem, "all_day", False):
            lines.append(f"DUE;VALUE=DATE:{due.strftime('%Y%m%d')}")
        else:
            lines.append(f"DUE:{_utc(due)}")
    start = getattr(rem, "start_date", None)
    if start is not None:
        lines.append(f"DTSTART:{_utc(start)}")
    if getattr(rem, "priority", 0):
        lines.append(f"PRIORITY:{int(rem.priority)}")
    if getattr(rem, "completed", False):
        lines.append("STATUS:COMPLETED")
        done = getattr(rem, "completed_date", None)
        if done is not None:
            lines.append(f"COMPLETED:{_utc(done)}")
    else:
        lines.append("STATUS:NEEDS-ACTION")
    parent = getattr(rem, "parent_reminder_id", None)
    if parent:
        lines.append(f"RELATED-TO:{parent}")
    lines.append("END:VTODO")
    return lines


def build_ics(reminders) -> bytes:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//icloud-sync//Reminders//DE"]
    for rem in sorted(reminders, key=lambda r: r.id):
        lines.extend(_vtodo_lines(rem))
    lines.append("END:VCALENDAR")
    return ("\r\n".join(_fold(l) for l in lines) + "\r\n").encode("utf-8")


def build_json(lst, result) -> bytes:
    data = {"list": {"id": lst.id, "title": lst.title, "color": getattr(lst, "color", None)},
            "result": result.model_dump(mode="json")}
    data["result"]["reminders"] = sorted(data["result"].get("reminders", []), key=lambda r: r["id"])
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True,
                      default=str).encode("utf-8")


# --- Sync ---------------------------------------------------------------------

def _list_dir(root: Path, lst) -> Path:
    short = hashlib.sha1(str(lst.id).encode("utf-8")).hexdigest()[:6]
    return root / f"{util.safe_component(lst.title or 'Liste')}_{short}"


def _existing_files(directory: Path) -> set:
    return {p for p in directory.rglob("*") if p.is_file()} if directory.is_dir() else set()


def _write_if_changed(path: Path, data: bytes) -> bool:
    try:
        if path.exists() and path.read_bytes() == data:
            return False
    except OSError:
        pass
    util.write_bytes(path, data)
    return True


def sync_reminders(api, dest_base_path: str, apple_id: str, progress_cb=None) -> ReminderStats:
    """Spiegelt die iCloud-Erinnerungen nach ``dest_base_path/Reminders``."""
    stats = ReminderStats()
    root = Path(dest_base_path) / "Reminders"
    expected: set = set()
    _emit(stats, progress_cb)

    try:
        service = api.reminders
        lists = util.with_retries(lambda: list(service.lists()), attempts=_RETRY_ATTEMPTS,
                                  base_delay=_RETRY_BASE_DELAY, retryable=_retryable,
                                  label="Reminders-Listen")
    except Exception as exc:  # noqa: BLE001
        if zone_missing(exc):
            LOGGER.info("[%s] Keine Erinnerungen im Account (Zone fehlt) -> nichts zu sichern.", apple_id)
            stats.no_zone = True
            return stats  # nichts löschen
        LOGGER.error("Erinnerungen nicht lesbar für %s: %s", apple_id, util.describe_error(exc))
        stats.errors += 1
        return stats

    if not lists:
        LOGGER.warning("[%s] Keine Erinnerungen-Listen -> kein Löschen (Sicherheit).", apple_id)
        return stats

    for lst in lists:
        target = _list_dir(root, lst)
        try:
            result = util.with_retries(
                lambda lst=lst: service.list_reminders(lst.id, include_completed=True),
                attempts=_RETRY_ATTEMPTS, base_delay=_RETRY_BASE_DELAY, retryable=_retryable,
                label="Reminders-Liste")
            items = [r for r in result.reminders if not getattr(r, "deleted", False)]
            json_path, ics_path = target / "Erinnerungen.json", target / "Erinnerungen.ics"
            if not items and json_path.exists():
                LOGGER.warning("[%s] Liste „%s“ plötzlich leer (lokal vorhanden) -> nichts gelöscht.",
                               apple_id, lst.title)
                expected |= _existing_files(target)
                continue
            payload = build_json(lst, result)
            ics_data = build_ics(items)
        except Exception as exc:  # noqa: BLE001 - eine Liste darf den Lauf nicht kippen
            LOGGER.warning("[%s] Erinnerungen-Liste nicht sicherbar: %s", apple_id,
                           util.describe_error(exc))
            expected |= _existing_files(target)
            stats.errors += 1
            continue
        stats.lists += 1
        stats.reminders += len(items)
        for path, data in ((json_path, payload), (ics_path, ics_data)):
            expected.add(path)
            if _write_if_changed(path, data):
                stats.written += 1
            else:
                stats.skipped += 1
        _emit(stats, progress_cb)

    if expected and stats.errors == 0:
        stats.deleted = util.prune_extra(root, expected)
    _emit(stats, progress_cb)
    LOGGER.info("[%s] %s", apple_id, stats.summary())
    return stats
