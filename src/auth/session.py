"""pyicloud-Session-, 2FA- und Re-Auth-Handling.

**Dies ist die einzige Stelle, die ``pyicloud`` importiert.** Damit ein API-Bruch des
inoffiziellen Web-API-Wrappers (Fallstrick #7) nur hier gefixt werden muss, kapselt dieses
Modul den kompletten Auth-Pfad und gibt nach außen nur eigene, stabile Typen zurück
(:class:`LoginResult`, :class:`~src.config.users.UserStatus`).

Auth-Flow (siehe pyicloud-README):

1. ``api = PyiCloudService(apple_id, password, cookie_directory=...)`` — authentifiziert sofort,
   nutzt vorhandene Trusted-Session-Cookies aus ``cookie_directory``.
2. ``api.requires_2fa`` / ``api.requires_2sa`` -> 2FA/2SA nötig.
3. ``api.validate_2fa_code(code)`` und danach ``api.trust_session()`` (falls
   ``not api.is_trusted_session``) verlängert das Trust-Fenster und persistiert die Cookies.

Sessions laufen periodisch ab (~2 Monate); das wird über ``requires_2fa``/``requires_2sa``
bzw. einen Login-Fehler erkannt und nach außen als ``UserStatus.NEEDS_REAUTH`` gemeldet.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloud2SARequiredException,
    PyiCloudException,
    PyiCloudFailedLoginException,
)

from ..config.paths import session_dir
from ..config.users import UserStatus

LOGGER = logging.getLogger(__name__)


@dataclass
class LoginResult:
    """Ergebnis eines Login-Versuchs.

    :param api: die ``PyiCloudService``-Instanz bei erfolgreicher Verbindung (sonst ``None``).
    :param needs_2fa: True, wenn ein 2FA/2SA-Code eingegeben werden muss.
    :param error: menschenlesbare Fehlermeldung bei hartem Fehler (z. B. falsches Passwort).
    """

    api: Optional["PyiCloudService"] = None
    needs_2fa: bool = False
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        """True, wenn eine voll nutzbare, vertrauenswürdige Session besteht."""
        return self.api is not None and not self.needs_2fa and self.error is None


def install_photos_tolerance() -> bool:
    """Lässt das **private** Photos-Library-Indexing (``RUNNING``) das Öffnen des Dienstes nicht mehr kippen.

    pyicloud wirft beim Aufbau von ``api.photos`` ``PyiCloudServiceNotActivatedException`` ("not
    finished indexing"), sobald die *private* Bibliothek noch indiziert wird — und macht damit den
    **ganzen** Photos-Dienst unbenutzbar, obwohl die geteilte Mediathek (eigene Zone, eigener
    Indexstatus) längst ``FINISHED`` und lesbar ist. Beobachtet bei timo ab 2026-12-09: private
    Bibliothek leer (alles liegt in der geteilten Mediathek) und seit Tagen ``RUNNING`` → die
    ~35.600 Fotos der geteilten Mediathek wurden nicht mehr gesichert.

    Die Toleranz gilt **nur** für ``scope == "private"``; geteilte Bibliotheken bleiben streng.
    Die Originalprüfung bleibt als ``_ensure_indexing_ready_strict`` erhalten (der Photos-Sync
    nutzt sie, um die private Bibliothek vor dem Lesen gezielt nachzuprüfen). Idempotent, bei
    API-Drift wirkungslos (``False``) statt kaputt.
    """
    try:
        from pyicloud.exceptions import PyiCloudServiceNotActivatedException
        from pyicloud.services.photos_cloudkit import service as photos_service

        cls = photos_service.PhotoLibrary
        if getattr(cls, "_icloud_sync_patched", False):
            return True
        original = cls._ensure_indexing_ready

        def tolerant(self) -> None:
            try:
                original(self)
            except PyiCloudServiceNotActivatedException:
                if getattr(self, "scope", None) != "private":
                    raise
                LOGGER.warning("Photos: private Bibliothek wird von Apple noch indiziert (Status %s) — "
                               "Dienst bleibt für geteilte Mediathek nutzbar.",
                               getattr(self, "_indexing_state", None))

        cls._ensure_indexing_ready = tolerant
        cls._ensure_indexing_ready_strict = original
        cls._icloud_sync_patched = True
        return True
    except Exception as exc:  # noqa: BLE001 - API-Drift darf den Import nicht kippen
        LOGGER.warning("Photos-Indexing-Toleranz nicht installiert: %s", exc)
        return False


install_photos_tolerance()


def build_service(apple_id: str, password: str) -> PyiCloudService:
    """Erzeugt eine ``PyiCloudService``-Instanz mit Pro-User-Cookie-Verzeichnis.

    ``accept_terms=True`` fängt den bekannten „neue Nutzungsbedingungen"-Login-Fehler ab.
    Kann ``PyiCloud*Exception`` werfen (z. B. falsches Passwort) — Aufrufer fangen das.
    """
    return PyiCloudService(
        apple_id,
        password,
        cookie_directory=str(session_dir(apple_id)),
        accept_terms=True,
    )


def login(apple_id: str, password: str) -> LoginResult:
    """Versucht einen Login und meldet, ob 2FA nötig ist oder ein Fehler auftrat.

    Wirft nicht — alle pyicloud-Fehler werden auf :class:`LoginResult` abgebildet.
    """
    try:
        api = build_service(apple_id, password)
    except PyiCloudFailedLoginException as exc:
        LOGGER.warning("Login fehlgeschlagen für %s: %s", apple_id, exc)
        return LoginResult(error="Login fehlgeschlagen — Apple-ID/Passwort prüfen.")
    except (PyiCloud2FARequiredException, PyiCloud2SARequiredException):
        # Manche Versionen werfen beim Konstruktor statt nur das Flag zu setzen.
        # Service nochmal ohne harten Fehler aufbauen wäre fragil — hier reicht die Meldung,
        # der Re-Auth-Flow baut die Session neu auf und fragt den Code ab.
        return LoginResult(needs_2fa=True)
    except PyiCloudException as exc:
        LOGGER.error("Auth-Fehler für %s: %s", apple_id, exc)
        return LoginResult(error=f"Verbindungsfehler: {exc}")

    if api.requires_2fa or api.requires_2sa:
        return LoginResult(api=api, needs_2fa=True)
    return LoginResult(api=api)


def _validate_sms_fallback(api: PyiCloudService, code: str) -> bool:
    """Prüft ``code`` zusätzlich gegen Apples SMS-Endpunkt.

    Hintergrund: Bei Accounts mit vertrauten Geräten wählt pyicloud für ``validate_2fa_code`` die
    Geräte-Route (Popup-Code). Apple schickt aber parallel einen SMS-Code an die hinterlegte
    Nummer, und der wird an diesem Endpunkt immer abgelehnt (annabell, 2026-10-16: Bridge-Route,
    ``has_trusted_devices``, ``mode == sms``). pyicloud kennt den SMS-Endpunkt
    (``_validate_sms_code``), nutzt ihn aber nur, wenn die Zustellung vorher als "sms" festgelegt
    wurde — das passiert nur über ``request_2fa_code()``, das wir nicht aufrufen.
    Privater pyicloud-Zugriff ist hier erlaubt: dies ist die einzige pyicloud-Stelle (Fallstrick #7).
    """
    validate = getattr(api, "_validate_sms_code", None)
    if validate is None:
        return False
    try:
        validate(code)
        api.trust_session()
        return not api.requires_2sa
    except PyiCloudException as exc:
        LOGGER.info("SMS-Code-Validierung fehlgeschlagen: %s", exc)
        return False


def submit_2fa_code(api: PyiCloudService, code: str) -> bool:
    """Validiert einen 2FA-Code und vertraut anschließend der Session.

    Akzeptiert sowohl den Code vom vertrauten Gerät (Popup) als auch den per SMS: schlägt der
    Geräte-Weg fehl, wird derselbe Code gegen den SMS-Endpunkt geprüft. Ein falscher Code kostet
    so höchstens einen zusätzlichen Fehlversuch bei Apple.

    :return: True, wenn der Code akzeptiert wurde.
    """
    ok = False
    try:
        ok = api.validate_2fa_code(code)
    except PyiCloudException as exc:
        LOGGER.error("2FA-Validierung fehlgeschlagen: %s", exc)
    if not ok:
        ok = _validate_sms_fallback(api, code)
        if ok:
            LOGGER.info("2FA-Code über den SMS-Weg akzeptiert.")
    if not ok:
        return False
    # Trust verlängert das Fenster und persistiert die Cookies -> künftige Starts ohne 2FA.
    try:
        if not api.is_trusted_session:
            api.trust_session()
    except PyiCloudException as exc:
        # Trust optional; Session ist trotzdem für diesen Lauf nutzbar.
        LOGGER.warning("trust_session() fehlgeschlagen: %s", exc)
    return True


def check_session(apple_id: str, password: Optional[str]) -> UserStatus:
    """Prüft anhand gespeicherter Cookies + Keychain-Passwort, ob die Session noch gültig ist.

    Wird vom Scheduler/Status-Refresh genutzt, um ``NEEDS_REAUTH`` früh zu erkennen,
    ohne einen vollen Sync zu starten.

    :return: ``OK`` bei gültiger Session, ``NEEDS_REAUTH`` bei abgelaufener 2FA/2SA,
             ``ERROR`` bei sonstigen Problemen (auch fehlendes Passwort).
    """
    if not password:
        return UserStatus.ERROR
    try:
        api = build_service(apple_id, password)
    except PyiCloudFailedLoginException:
        return UserStatus.NEEDS_REAUTH
    except (PyiCloud2FARequiredException, PyiCloud2SARequiredException):
        return UserStatus.NEEDS_REAUTH
    except PyiCloudException as exc:
        LOGGER.error("Session-Check-Fehler für %s: %s", apple_id, exc)
        return UserStatus.ERROR

    if api.requires_2fa or api.requires_2sa:
        return UserStatus.NEEDS_REAUTH
    return UserStatus.OK


def list_drive_top_level(apple_id: str, password: Optional[str]) -> Optional[list]:
    """Liefert die Namen der **obersten** iCloud-Drive-Ordner (für die Ausschluss-Auswahl).

    Nur Ordner (``type == "folder"``), sortiert. ``None`` bei fehlendem Passwort, 2FA-Bedarf
    oder Fehler. Kapselt den pyicloud-Zugriff (wie der restliche Auth-Pfad)."""
    if not password:
        return None
    try:
        api = build_service(apple_id, password)
        if api.requires_2fa or api.requires_2sa:
            return None
        names = set()
        for child in api.drive.get_children():
            try:
                if getattr(child, "type", None) == "folder" and child.name:
                    names.add(child.name)
            except Exception:  # noqa: BLE001 - einzelner defekter Knoten egal
                continue
        return sorted(names)
    except (PyiCloudException, Exception) as exc:  # noqa: BLE001 - best-effort fürs UI
        LOGGER.warning("Drive-Ordnerliste für %s nicht abrufbar: %s", apple_id, exc)
        return None
