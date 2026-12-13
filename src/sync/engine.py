"""Sync-Orchestrierung pro User.

Eigenständig (auch ohne UI) aufrufbar – für Tests/Debug und vom Scheduler in ``app.py``.

Ablauf je User: Mount prüfen -> Passwort aus Keychain -> Login (ggf. Re-Auth nötig) ->
Drive- und/oder Photos-Sync gemäß User-Flags -> Status/last_run aktualisieren.
Ein Fehler bei einem User darf die anderen nicht stoppen.
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from .. import notify
from ..auth import keychain, session
from ..config.backup import BACKUP_DIRNAME, backup_config_to
from ..config.paths import logs_dir
from ..config.settings import load_settings
from ..config.users import _UNSET, User, UsersStore, UserStatus
from . import calendars, contacts, drive, mail, notes, photos, reminders, util
from .calendars import CalendarAuthError
from .contacts import ContactsAuthError
from .mail import MailAuthError

LOGGER = logging.getLogger(__name__)

# Vor einem großen Lauf warnen, wenn weniger als das frei ist (reine Warnung, kein Abbruch).
_LOW_SPACE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB

# Erreichbarkeitsprüfung (DNS + TCP) für die Offline-Erkennung direkt nach dem Boot.
_REACHABILITY_HOST = "www.icloud.com"
_REACHABILITY_PORT = 443
_REACHABILITY_TIMEOUT = 4.0


def is_mount_available(dest_base_path: str) -> bool:
    """Prüft, ob der Ziel-Basispfad existiert/erreichbar ist (Fallstrick #5: UNAS-Mount fehlt)."""
    return bool(dest_base_path) and os.path.isdir(dest_base_path)


def is_online(host: str = _REACHABILITY_HOST, port: int = _REACHABILITY_PORT,
              timeout: float = _REACHABILITY_TIMEOUT) -> bool:
    """True, wenn iCloud per DNS+TCP erreichbar ist (grobe Online-Prüfung).

    Fängt den häufigsten Reboot-Fall ab: Netz/DNS ist beim Autostart noch nicht oben
    (`Request failed to iCloud`, `[Errno 8] nodename nor servname`). Dann lieber still
    überspringen statt als Fehler zu werten.
    """
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# Apple indiziert Fotobibliotheken zeitweise neu und lässt sie dann nicht öffnen. Das ist bis zu
# dieser Dauer kein Fehler (nächster Lauf holt es nach); hält es länger an, wird eskaliert.
PHOTOS_DEFERRED_MAX = timedelta(hours=24)


def photos_deferred_reason(user: User, now: datetime) -> Optional[str]:
    """Fehlergrund, wenn Photos zu lange nur "zurückgestellt" war; sonst ``None``.

    Die 24-h-Uhr startet beim ersten zurückgestellten Lauf (``last_photos_ok`` noch leer) und
    wird bei jedem sauberen Photos-Lauf neu gesetzt.
    """
    try:
        ref = datetime.fromisoformat(user.last_photos_ok) if user.last_photos_ok else None
    except ValueError:
        ref = None
    if ref is None:
        user.last_photos_ok = now.isoformat()
        return None
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    if now - ref > PHOTOS_DEFERRED_MAX:
        return "Photos seit über 24 h nicht abrufbar (Apple indiziert die Bibliothek)"
    return None


# Ein aktivierter Dienst, der so lange nicht mehr fehlerfrei durchlief, gilt als Problem — auch wenn
# jeder einzelne Lauf nur „übersprungen/zurückgestellt" meldet. Neu aktivierte Dienste (noch kein
# Eintrag) zählen erst nach dem ersten Erfolg.
SERVICE_STALE_MAX = timedelta(hours=48)
SERVICE_LABELS = {"drive": "Drive", "photos": "Photos", "notes": "Notizen",
                  "reminders": "Erinnerungen", "contacts": "Kontakte", "calendars": "Kalender", "mail": "Mail"}
_WEB_SERVICES = ("drive", "photos", "notes", "reminders")


def enabled_services(user: User) -> list[str]:
    """Schlüssel der für den Account aktivierten Dienste (feste Reihenfolge)."""
    flags = {"drive": user.sync_drive, "photos": user.sync_photos, "notes": user.sync_notes,
             "reminders": user.sync_reminders, "contacts": user.sync_contacts, "calendars": user.sync_calendars, "mail": user.sync_mail}
    return [k for k in SERVICE_LABELS if flags[k]]


def stale_services(user: User, now: datetime, *, skip_web: bool = False) -> list[str]:
    """Labels der aktivierten Dienste, deren letzter fehlerfreier Lauf länger als 48 h zurückliegt."""
    out = []
    for key in enabled_services(user):
        if skip_web and key in _WEB_SERVICES:
            continue
        raw = (user.service_ok or {}).get(key)
        if not raw:
            continue
        try:
            ref = datetime.fromisoformat(raw)
        except ValueError:
            continue
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        if now - ref > SERVICE_STALE_MAX:
            out.append(SERVICE_LABELS[key])
    return out


def needs_web_login(user: User) -> bool:
    """True, wenn der Account den 2FA-pflichtigen Web-Login braucht (Drive/Photos/Notizen/Erinnerungen).

    Contacts (CardDAV) und Mail (IMAP) laufen mit dem app-spezifischen Passwort
    unabhängig davon — ein Account ohne Drive/Photos/Notizen hat mit dem Web-Login-Status
    (und damit auch mit "Re-Auth nötig") nichts zu tun.
    """
    return user.sync_drive or user.sync_photos or user.sync_notes or user.sync_reminders


def _check_free_space(dest_base_path: str) -> None:
    """Loggt eine Warnung bei wenig freiem Speicher (Fallstrick #6)."""
    try:
        usage = shutil.disk_usage(dest_base_path)
        if usage.free < _LOW_SPACE_BYTES:
            LOGGER.warning("Wenig freier Speicher auf %s: %.1f GiB",
                           dest_base_path, usage.free / 1024 ** 3)
    except OSError:
        pass


def run_user(user: User, store: Optional[UsersStore] = None, progress_cb=None) -> UserStatus:
    """Führt einen kompletten Sync-Lauf für *einen* User aus.

    Setzt Status auf ``RUNNING`` und am Ende ``OK``/``ERROR``/``NEEDS_REAUTH`` und
    aktualisiert ``last_run`` bei Erfolg.

    :param progress_cb: optionaler Callback ``cb(apple_id, phase, counts)`` für Live-Fortschritt.
    """
    def _phase_cb(phase: str):
        if progress_cb is None:
            return None
        return lambda counts: progress_cb(user.apple_id, phase, counts)
    # Zustand VOR dem Lauf merken (für „nur bei neuem/geändertem Problem"-Mail).
    prev_status, prev_error = user.status, user.last_error

    def _set(status: UserStatus, last_run: Optional[str] = None,
             last_error: object = _UNSET) -> UserStatus:
        if store is not None:
            store.set_status(user.apple_id, status, last_run=last_run, last_error=last_error)
        return status

    def _finalize(status: UserStatus, last_error: Optional[str], last_run: Optional[str]) -> UserStatus:
        _set(status, last_run=last_run, last_error=last_error)
        _maybe_send_problem_email(user, status, last_error, prev_status, prev_error)
        return status

    _set(UserStatus.RUNNING)
    t0 = time.monotonic()
    LOGGER.info("[%s] Sync gestartet", user.apple_id)

    # 1) Ziel-Volume gemountet?
    if not is_mount_available(user.dest_base_path) and not (
            util.wait_for_mount(user.dest_base_path, max_wait=120.0) and is_mount_available(user.dest_base_path)):
        msg = f"Ziel-Volume nicht gemountet: {user.dest_base_path}"
        LOGGER.warning("[%s] %s", user.apple_id, msg)
        notify.notify("iCloud Sync – Ziel fehlt",
                    f"{user.apple_id}: {user.dest_base_path} ist nicht gemountet.")
        return _finalize(UserStatus.ERROR, msg, last_run=None)

    _check_free_space(user.dest_base_path)
    # Config-Kopie aufs Ziel-Volume (ohne Passwörter) — UNAS-Snapshots versionieren sie.
    backup_config_to(os.path.join(user.dest_base_path, BACKUP_DIRNAME))

    # iCloud erreichbar? Direkt nach dem Boot ist das Netz/DNS oft noch nicht oben.
    # Dann ist das KEIN echter Fehler: Lauf still überspringen (kein error-Status, keine
    # Fehler-E-Mail) UND last_run NICHT setzen -> beim nächsten Tick erneut versuchen
    # (nicht erst in `sync_interval_hours`).
    if (user.sync_drive or user.sync_photos or user.sync_notes or user.sync_reminders or user.sync_contacts or user.sync_calendars or user.sync_mail) and not is_online():
        LOGGER.warning("[%s] iCloud nicht erreichbar -> Lauf übersprungen (Retry beim nächsten Tick).",
                       user.apple_id)
        return _set(UserStatus.IDLE)  # last_run/last_error unverändert, kein _finalize -> keine Mail

    reasons: list[str] = []   # gesammelte Klartext-Fehlergründe (-> last_error)

    def _mark_ok(service: str) -> None:
        if user.service_ok is None:
            user.service_ok = {}
        user.service_ok[service] = _now_iso()

    web_reauth = False

    # 2) Web-API (Drive/Photos) – nur wenn benötigt. Contacts/Mail laufen davon unabhängig.
    if needs_web_login(user):
        password = keychain.get_password(user.apple_id)
        if not password:
            msg = "Kein Apple-ID-Passwort im Keychain (Drive/Photos/Notizen)"
            LOGGER.error("[%s] %s", user.apple_id, msg)
            reasons.append(msg)
        else:
            result = session.login(user.apple_id, password)
            if result.needs_2fa:
                web_reauth = True
                notify.notify("iCloud Sync – Re-Auth nötig",
                              f"{user.apple_id}: bitte erneut anmelden (Drive/Photos/Notizen).")
            elif result.error or result.api is None:
                msg = result.error or "Login fehlgeschlagen (Drive/Photos)"
                LOGGER.error("[%s] %s", user.apple_id, msg)
                reasons.append(msg)
            else:
                api = result.api
                try:
                    if user.sync_drive:
                        s = drive.sync_drive(api, user.dest_base_path, user.apple_id,
                                             _phase_cb("drive"), excludes=user.drive_excludes)
                        if s.errors > 0:
                            detail = f" (z. B. {s.error_paths[0]})" if s.error_paths else ""
                            msg = f"Drive: {s.errors} Datei-Fehler{detail}"
                            reasons.append(msg)
                            notify.notify("iCloud Sync – Drive-Fehler", f"{user.apple_id}: {msg}")
                        else:
                            _mark_ok("drive")
                    if user.sync_photos:
                        ps = photos.sync_photos(api, user.dest_base_path, user.apple_id,
                                                _phase_cb("photos"), include_shared=user.sync_shared_photos)
                        if ps.errors > 0:
                            msg = f"Photos: {ps.errors} Fehler"
                            reasons.append(msg)
                            notify.notify("iCloud Sync – Photos-Fehler", f"{user.apple_id}: {msg}")
                        elif ps.deferred:
                            msg = photos_deferred_reason(user, datetime.now(timezone.utc))
                            if msg:
                                reasons.append(msg)
                                notify.notify("iCloud Sync – Photos-Fehler", f"{user.apple_id}: {msg}")
                        else:
                            user.last_photos_ok = _now_iso()
                            _mark_ok("photos")
                    if user.sync_notes:
                        ns = notes.sync_notes(api, user.dest_base_path, user.apple_id,
                                              _phase_cb("notes"))
                        if ns.errors > 0:
                            msg = f"Notizen: {ns.errors} Fehler"
                            reasons.append(msg)
                            notify.notify("iCloud Sync – Notizen-Fehler", f"{user.apple_id}: {msg}")
                        else:
                            _mark_ok("notes")
                    if user.sync_reminders:
                        rs = reminders.sync_reminders(api, user.dest_base_path, user.apple_id,
                                                      _phase_cb("reminders"))
                        if rs.errors > 0:
                            msg = f"Erinnerungen: {rs.errors} Fehler"
                            reasons.append(msg)
                            notify.notify("iCloud Sync – Erinnerungen-Fehler", f"{user.apple_id}: {msg}")
                        else:
                            _mark_ok("reminders")
                except Exception as exc:  # noqa: BLE001 - harter, unerwarteter Fehler
                    LOGGER.exception("Drive/Photos-Sync für %s abgebrochen", user.apple_id)
                    reasons.append(f"Drive/Photos-Sync abgebrochen: {exc}")

    # 2b) Contacts (CardDAV) – app-spezifisches Passwort, unabhängig von der Web-Session.
    #     Die frühere Web-API lieferte zeitweise dauerhaft eingefrorene Daten (siehe
    #     sync/contacts.py); CardDAV ist das Protokoll der Kontakte-App.
    if user.sync_contacts:
        app_pw = keychain.get_mail_password(user.apple_id)
        if not app_pw:
            msg = "Kein app-spezifisches Passwort im Keychain (Contacts)"
            LOGGER.error("[%s] %s", user.apple_id, msg)
            notify.notify("iCloud Sync – App-Passwort fehlt",
                          f"{user.apple_id}: app-spezifisches Passwort für Kontakte setzen.")
            reasons.append(msg)
        else:
            try:
                cs = contacts.sync_contacts(user.apple_id, app_pw, user.dest_base_path,
                                            _phase_cb("contacts"))
                if cs.errors > 0:
                    msg = f"Contacts: {cs.errors} Fehler"
                    reasons.append(msg)
                    notify.notify("iCloud Sync – Contacts-Fehler", f"{user.apple_id}: {msg}")
                else:
                    _mark_ok("contacts")
            except ContactsAuthError as exc:
                msg = "Contacts-Login abgelehnt (App-Passwort prüfen/neu erzeugen)"
                LOGGER.error("[%s] %s: %s", user.apple_id, msg, exc)
                notify.notify("iCloud Sync – Contacts-Login", f"{user.apple_id}: {msg}")
                reasons.append(msg)
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("Contacts-Sync für %s abgebrochen", user.apple_id)
                reasons.append(f"Contacts-Sync abgebrochen: {exc}")

    # 2c) Kalender (CalDAV) – wie Contacts: app-spezifisches Passwort, unabhängig von der Web-Session.
    if user.sync_calendars:
        app_pw = keychain.get_mail_password(user.apple_id)
        if not app_pw:
            msg = "Kein app-spezifisches Passwort im Keychain (Kalender)"
            LOGGER.error("[%s] %s", user.apple_id, msg)
            notify.notify("iCloud Sync – App-Passwort fehlt",
                          f"{user.apple_id}: app-spezifisches Passwort für Kalender setzen.")
            reasons.append(msg)
        else:
            try:
                cl = calendars.sync_calendars(user.apple_id, app_pw, user.dest_base_path,
                                              _phase_cb("calendars"))
                if cl.errors > 0:
                    msg = f"Kalender: {cl.errors} Fehler"
                    reasons.append(msg)
                    notify.notify("iCloud Sync – Kalender-Fehler", f"{user.apple_id}: {msg}")
                else:
                    _mark_ok("calendars")
            except CalendarAuthError as exc:
                msg = "Kalender-Login abgelehnt (App-Passwort prüfen/neu erzeugen)"
                LOGGER.error("[%s] %s: %s", user.apple_id, msg, exc)
                notify.notify("iCloud Sync – Kalender-Login", f"{user.apple_id}: {msg}")
                reasons.append(msg)
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("Kalender-Sync für %s abgebrochen", user.apple_id)
                reasons.append(f"Kalender-Sync abgebrochen: {exc}")

    # 3) Mail (IMAP) – eigene Credentials, unabhängig von der Web-Session.
    if user.sync_mail:
        app_pw = keychain.get_mail_password(user.apple_id)
        if not app_pw:
            msg = "Kein Mail-App-Passwort im Keychain"
            LOGGER.error("[%s] %s", user.apple_id, msg)
            notify.notify("iCloud Sync – Mail-Passwort fehlt",
                          f"{user.apple_id}: app-spezifisches Passwort setzen.")
            reasons.append(msg)
        else:
            try:
                ms = mail.sync_mail(user.apple_id, app_pw, user.dest_base_path, _phase_cb("mail"))
                if ms.errors > 0:
                    reasons.append(f"Mail: {ms.errors} Fehler")
                else:
                    _mark_ok("mail")
            except MailAuthError as exc:
                msg = "Mail-Login abgelehnt (App-Passwort prüfen/neu erzeugen)"
                LOGGER.error("[%s] %s: %s", user.apple_id, msg, exc)
                notify.notify("iCloud Sync – Mail-Login", f"{user.apple_id}: {msg}")
                reasons.append(msg)
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("Mail-Sync für %s abgebrochen", user.apple_id)
                reasons.append(f"Mail-Sync abgebrochen: {exc}")

    # Veralteter Dienst (länger als 48 h nicht fehlerfrei)? Web-Dienste nicht mitzählen, solange
    # ohnehin Re-Auth gemeldet wird.
    stale = stale_services(user, datetime.now(timezone.utc), skip_web=web_reauth)
    if stale:
        reasons.append("Seit über 48 h nicht erfolgreich gesichert: " + ", ".join(stale))

    # Status-Priorität: harte Fehler > Re-Auth > OK. last_run + last_error am Ende setzen.
    if reasons:
        status = UserStatus.ERROR
        last_error: Optional[str] = "; ".join(reasons)
    elif web_reauth:
        status = UserStatus.NEEDS_REAUTH
        last_error = "Re-Auth nötig (2FA für Drive/Photos)"
    else:
        status = UserStatus.OK
        last_error = None  # Erfolg -> alten Grund löschen
    LOGGER.info("[%s] Sync fertig in %.0fs (Status %s)",
                user.apple_id, time.monotonic() - t0, status.value)
    return _finalize(status, last_error, last_run=_now_iso())


def _maybe_send_problem_email(user: User, status: UserStatus, last_error: Optional[str],
                              prev_status: UserStatus, prev_error: Optional[str]) -> None:
    """Schickt bei einem **neuen oder geänderten** Problem (ERROR/NEEDS_REAUTH) eine Mail.

    Nur wenn in den Settings aktiviert und ein Empfänger gesetzt ist. „Neu/geändert" =
    Status hat zuvor nicht schon mit identischem Grund vorgelegen → kein Spam bei mehreren
    fehlgeschlagenen Läufen in Folge. Versand best-effort über das lokale Relay (notify.send_mail).
    """
    if status not in (UserStatus.ERROR, UserStatus.NEEDS_REAUTH):
        return
    if status == prev_status and last_error == prev_error:
        return  # unverändertes Problem -> nicht erneut mailen
    try:
        settings = load_settings()
    except Exception:  # noqa: BLE001
        return
    if not settings.error_email_enabled or not settings.error_email_to:
        return
    sender = settings.error_email_from or settings.error_email_to
    subject = f"iCloud Sync: Problem bei {user.apple_id} ({status.value})"
    body = (
        "iCloud Sync meldet ein Problem.\n\n"
        f"Account: {user.apple_id}\n"
        f"Status:  {status.value}\n"
        f"Grund:   {last_error or '—'}\n"
        f"Zeit:    {_now_iso()}\n"
        f"Ziel:    {user.dest_base_path}\n\n"
        f"Details im Log: {logs_dir() / 'icloud-sync.log'}\n"
    )
    notify.send_mail(settings.smtp_host, int(settings.smtp_port), sender,
                     settings.error_email_to, subject, body)


def run_all(store: UsersStore, progress_cb=None) -> None:
    """Sequenziell alle aktiven User durchlaufen. Ein Fehler stoppt die anderen nicht."""
    for user in store.list():
        try:
            run_user(user, store, progress_cb)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Sync-Lauf für %s abgebrochen", user.apple_id)
            store.set_status(user.apple_id, UserStatus.ERROR,
                             last_error=f"Lauf abgebrochen: {exc}")
