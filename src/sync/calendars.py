"""iCloud Kalender – dateibasierter Sync-Spiegel über **CalDAV**.

Sichert jeden Termin als ``<dest_base_path>/Calendars/<Kalender>_<kurz-id>/<Titel>_<kurz-id>.ics``
— die **Original-iCalendar-Daten von Apple**, byte-genau übernommen. Je Kalender-Sammlung
**ein** ``REPORT`` (``calendar-query``). Wie die Kontakte (CardDAV) läuft das mit dem
**app-spezifischen Passwort** (Keychain-Service ``icloud-sync-mail``) und damit **unabhängig von
der Web-Session/2FA**.

**Mit dem Account geteilte Kalender** (``resourcetype`` enthält ``shared``, nicht ``shared-owner``)
werden **nicht** gesichert: sie liegen beim Besitzer (``shared-owner``), und der Familien-Account
würde sie sonst mehrfach sichern (beobachtet: dieselben drei Kalender mit 2167/2247/2563 Terminen
tauchten bei vier Accounts auf). Das setzt voraus, dass der Besitzer ebenfalls gesichert wird.

**Erinnerungen:** CalDAV liefert nur den *alten* Stand (VTODO-Sammlungen, bei den Accounts 2–6
Einträge); Apples aktuelle Erinnerungen (iOS 13+ Format) stehen dort **nicht** drin. Enthaltene
VTODO-Sammlungen werden mitgesichert, sind aber **kein** vollständiges Erinnerungen-Backup.

**Kein Manifest** — das Dateisystem ist der Zustand. Spiegel: lokal Überzähliges wird entfernt,
aber **nur** nach vollständigem, fehlerfreiem Listing; eine Sammlung, die plötzlich leer
zurückkommt, obwohl lokal Termine liegen, wird als Aussetzer behandelt (nichts löschen).
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from xml.etree import ElementTree as ET

import requests
from requests.auth import HTTPBasicAuth

from . import util

LOGGER = logging.getLogger(__name__)
_PROGRESS_EVERY = 200

_ROOT = "https://caldav.icloud.com"
_TIMEOUT = 180          # Sekunden; große Kalender (2500+ Termine) dürfen dauern
_NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav"}

_RETRY_ATTEMPTS = 5
_RETRY_BASE_DELAY = 3.0
_TITLE_MAX = 60


class CalendarAuthError(Exception):
    """CalDAV-Login abgelehnt — app-spezifisches Passwort fehlt/abgelaufen."""


@dataclass
class CalendarStats:
    downloaded: int = 0     # neu geschriebene Termine
    updated: int = 0        # geänderte Termine
    skipped: int = 0        # unverändert
    deleted: int = 0
    calendars: int = 0      # gesicherte Kalender-Sammlungen
    shared_skipped: int = 0  # mit dem Account geteilte Kalender (liegen beim Besitzer)
    errors: int = 0

    def summary(self) -> str:
        return (f"Calendars: {self.calendars} Kalender, {self.downloaded} neu, {self.updated} geändert, "
                f"{self.skipped} unverändert, {self.deleted} entfernt, "
                f"{self.shared_skipped} geteilte übersprungen, {self.errors} Fehler")


def _emit(stats: CalendarStats, progress_cb) -> None:
    if progress_cb is not None:
        progress_cb({"downloaded": stats.downloaded + stats.updated, "skipped": stats.skipped,
                     "deleted": stats.deleted, "errors": stats.errors})


# --- CalDAV-Zugriff ---------------------------------------------------------

_PROP_PRINCIPAL = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:">'
                   '<d:prop><d:current-user-principal/></d:prop></d:propfind>')
_PROP_HOME = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:" '
              'xmlns:c="urn:ietf:params:xml:ns:caldav">'
              '<d:prop><c:calendar-home-set/></d:prop></d:propfind>')
_PROP_COLLECTIONS = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:" '
                     'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:resourcetype/>'
                     '<d:displayname/><c:supported-calendar-component-set/></d:prop></d:propfind>')


def _report_all(component: str) -> str:
    return ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" '
            'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/><c:calendar-data/></d:prop>'
            '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="%s"/>'
            '</c:comp-filter></c:filter></c:calendar-query>' % component)


def _request(method: str, url: str, auth, body: str, depth: str, session_obj) -> ET.Element:
    """Ein CalDAV-Request mit Retry; liefert den geparsten XML-Baum."""
    def do():
        r = session_obj.request(method, url, data=body.encode("utf-8"),
                                headers={"Depth": depth,
                                         "Content-Type": "application/xml; charset=utf-8"},
                                auth=auth, timeout=_TIMEOUT)
        if r.status_code in (401, 403):
            raise CalendarAuthError(f"{r.status_code} für {url}")
        r.raise_for_status()
        return r.content

    raw = util.with_retries(do, attempts=_RETRY_ATTEMPTS, base_delay=_RETRY_BASE_DELAY,
                            label=f"CalDAV {method}")
    return ET.fromstring(raw)


def _abs(url: str, base: str) -> str:
    """Relative href auf den zuständigen Host beziehen."""
    if url.startswith("http"):
        return url
    m = re.match(r"(https://[^/]+)", base)
    return (m.group(1) if m else _ROOT) + url


@dataclass
class _Collection:
    href: str            # absolute URL
    name: str            # Anzeigename
    component: str       # "VEVENT" oder "VTODO"
    shared: bool         # mit dem Account geteilt (Besitzer = anderer Account)


def _discover(apple_id: str, password: str, session_obj) -> Optional[list[_Collection]]:
    """Listet die Kalender-Sammlungen des Accounts (``None`` bei Fehlern)."""
    auth = HTTPBasicAuth(apple_id, password)

    root = _request("PROPFIND", _ROOT + "/", auth, _PROP_PRINCIPAL, "0", session_obj)
    el = root.find(".//d:current-user-principal/d:href", _NS)
    if el is None or not (el.text or "").strip():
        LOGGER.error("[%s] CalDAV: kein Principal in der Antwort", apple_id)
        return None
    principal = _abs(el.text.strip(), _ROOT)

    root = _request("PROPFIND", principal, auth, _PROP_HOME, "0", session_obj)
    el = root.find(".//c:calendar-home-set/d:href", _NS)
    if el is None or not (el.text or "").strip():
        LOGGER.error("[%s] CalDAV: kein calendar-home-set", apple_id)
        return None
    home = _abs(el.text.strip(), principal)

    root = _request("PROPFIND", home, auth, _PROP_COLLECTIONS, "1", session_obj)
    out: list[_Collection] = []
    for resp in root.findall("d:response", _NS):
        href_el = resp.find("d:href", _NS)
        rt = resp.find(".//d:resourcetype", _NS)
        if href_el is None or not (href_el.text or "").strip() or rt is None:
            continue
        if rt.find("c:calendar", _NS) is None:
            continue   # Home selbst, Inbox/Outbox/Benachrichtigungen o. Ä.
        comps = [c.get("name") for c in resp.findall(".//c:comp", _NS)]
        component = "VTODO" if comps == ["VTODO"] else "VEVENT"
        name = (resp.find(".//d:displayname", _NS).text or "").strip() \
            if resp.find(".//d:displayname", _NS) is not None else ""
        shared = rt.find("d:shared", _NS) is not None or any(
            child.tag.endswith("}shared") for child in rt)
        out.append(_Collection(_abs(href_el.text.strip(), home), name or "Kalender",
                               component, shared))
    return out


def _fetch_events(col: _Collection, apple_id: str, password: str, session_obj) -> list[tuple[str, bytes]]:
    """Holt alle Termine einer Sammlung in EINEM Request. Liefert [(href, ics-bytes)]."""
    auth = HTTPBasicAuth(apple_id, password)
    root = _request("REPORT", col.href, auth, _report_all(col.component), "1", session_obj)
    out: list[tuple[str, bytes]] = []
    for resp in root.findall("d:response", _NS):
        href_el = resp.find("d:href", _NS)
        data_el = resp.find(".//c:calendar-data", _NS)
        if href_el is None or data_el is None or not (data_el.text or "").strip():
            continue
        out.append((href_el.text or "", data_el.text.encode("utf-8")))
    return out


# --- iCalendar-Auswertung (nur fürs Benennen; der Inhalt bleibt unangetastet) --

def _unfold(text: str) -> str:
    return re.sub(r"\r?\n[ \t]", "", text)


def _field(ics: str, name: str) -> str:
    m = re.search(r"^%s(?:;[^:\r\n]*)?:(.*)$" % name, _unfold(ics), re.M | re.I)
    return m.group(1).strip() if m else ""


def _title(ics: str) -> str:
    summary = _field(ics, "SUMMARY").replace("\\,", ",").replace("\\;", ";").replace("\\n", " ")
    return util.safe_component(summary[:_TITLE_MAX].strip() or "Termin")


def _short_id(ics: str, href: str) -> str:
    uid = _field(ics, "UID") or href.rstrip("/").rsplit("/", 1)[-1]
    return hashlib.sha1(uid.encode("utf-8")).hexdigest()[:10]


def _calendar_dir(root: Path, col: _Collection) -> Path:
    short = hashlib.sha1(col.href.rstrip("/").rsplit("/", 1)[-1].encode("utf-8")).hexdigest()[:6]
    return root / f"{util.safe_component(col.name)}_{short}"


def _existing_files(directory: Path) -> set:
    return {p for p in directory.rglob("*") if p.is_file()} if directory.is_dir() else set()


# --- Sync -------------------------------------------------------------------

def sync_calendars(apple_id: str, app_password: str, dest_base_path: str,
                   progress_cb=None) -> CalendarStats:
    """Spiegelt die iCloud-Kalender per CalDAV nach ``dest_base_path/Calendars``.

    Fehler ⇒ **kein** Löschen; ein plötzlich leerer Kalender mit vorhandenen lokalen Terminen
    ⇒ Kopie bleibt (Schutz vor Massenlöschen durch einen API-Aussetzer).
    """
    stats = CalendarStats()
    root = Path(dest_base_path) / "Calendars"
    expected: set = set()
    _emit(stats, progress_cb)

    with requests.Session() as http:
        try:
            collections = _discover(apple_id, app_password, http)
        except CalendarAuthError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("Kalender nicht lesbar für %s: %s", apple_id, util.describe_error(exc))
            stats.errors += 1
            return stats
        if not collections:
            if collections is None:
                stats.errors += 1
            else:
                LOGGER.warning("[%s] Keine Kalender gefunden -> kein Löschen (Sicherheit).", apple_id)
            return stats

        for col in collections:
            if col.shared:
                stats.shared_skipped += 1
                continue
            cal_dir = _calendar_dir(root, col)
            try:
                events = _fetch_events(col, apple_id, app_password, http)
            except CalendarAuthError:
                raise
            except Exception as exc:  # noqa: BLE001 - ein Kalender darf den Lauf nicht kippen
                LOGGER.warning("[%s] Kalender nicht lesbar (%s): %s", apple_id, col.name,
                               util.describe_error(exc))
                expected |= _existing_files(cal_dir)
                stats.errors += 1
                continue
            stats.calendars += 1
            if not events:
                had = _existing_files(cal_dir)
                if had:
                    LOGGER.warning("[%s] Kalender „%s“ plötzlich leer (lokal %d Termine) -> "
                                   "nichts gelöscht.", apple_id, col.name, len(had))
                    expected |= had
                continue
            for i, (href, raw) in enumerate(events, 1):
                try:
                    _sync_one(href, raw, cal_dir, stats, expected)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("Termin nicht sicherbar (%s): %s", href, exc)
                    stats.errors += 1
                if i % _PROGRESS_EVERY == 0:
                    _emit(stats, progress_cb)

    if expected and stats.errors == 0:
        stats.deleted = util.prune_extra(root, expected)
    _emit(stats, progress_cb)
    LOGGER.info("[%s] %s", apple_id, stats.summary())
    return stats


def _sync_one(href: str, raw: bytes, cal_dir: Path, stats: CalendarStats, expected: set) -> None:
    text = raw.decode("utf-8", "replace")
    path = cal_dir / f"{_title(text)}_{_short_id(text, href)}.ics"
    expected.add(path)
    existed_before = path.exists()
    if _write_if_changed(path, raw):
        if existed_before:
            stats.updated += 1
        else:
            stats.downloaded += 1
    else:
        stats.skipped += 1


def _write_if_changed(path: Path, data: bytes) -> bool:
    try:
        if path.exists() and path.read_bytes() == data:
            return False
    except OSError:
        pass
    util.write_bytes(path, data)
    return True
