"""Geteilte Helfer für die Sync-Module: Pfad-Hygiene, Retry/Backoff, Streaming-Download.

Bewusst ohne pyicloud-Import — diese Funktionen arbeiten nur mit bereits übergebenen
Objekten (requests-Response, bytes) und generischen Exceptions, damit der pyicloud-Zugriff
auf ``auth.session`` (und die Aufrufer in ``drive``/``photos``) beschränkt bleibt.
"""

from __future__ import annotations

import errno
import logging
import os
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional, TypeVar

LOGGER = logging.getLogger(__name__)

T = TypeVar("T")

# Standard-Chunkgröße fürs Streaming (1 MiB) — speicherschonend auch bei großen Videos.
CHUNK_SIZE = 1 << 20

# HTTP-Statuscodes, bei denen wir mit Backoff erneut versuchen (Throttling/transient).
# 420 = Apples "Invalid sync token" (Contacts): der gerade von /co/startup ausgestellte
# syncToken wird beim Folge-Request abgelehnt. Serverseitig, transient — ein neuer Versuch
# holt einen frischen Token und läuft durch.
_RETRYABLE_STATUS = {420, 429, 500, 502, 503, 504}


def safe_component(name: str) -> str:
    """Macht einen einzelnen Pfadbestandteil dateisystemtauglich.

    Entfernt Separatoren und problematische Zeichen, ohne den Namen unkenntlich zu machen.
    """
    cleaned = name.replace(os.sep, "_").replace("/", "_").replace("\0", "")
    cleaned = cleaned.strip().strip(".") or "_"
    return cleaned


def _status_of(exc: BaseException) -> Optional[int]:
    """Versucht, aus einer Exception einen HTTP-Statuscode zu lesen (pyicloud/requests)."""
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    resp = getattr(exc, "response", None)
    if resp is not None:
        return getattr(resp, "status_code", None)
    return None


# --- Aussetzer des Netzlaufwerks (SMB) --------------------------------------------------
# Der Ziel-Mount (/Volumes/macmini_data) bricht gelegentlich für Sekunden bis Minuten weg;
# Schreibzugriffe scheitern dann mit EACCES/ENOENT/EIO auf den Mount-Pfad. Beobachtet u. a.
# 2026-11-01 19:02 (familie: 261 Kontakte "Permission denied", Mail-Ordner nicht anlegbar,
# Lauf = error), davor bei timo mehrfach mitten im Drive-Lauf. Statt den Fehler sofort zu
# zählen, wartet die betroffene Operation auf den Mount und versucht es erneut.
_MOUNT_ERRNOS = {errno.EACCES, errno.ENOENT, errno.EIO, errno.ENXIO, errno.ENOTCONN,
                 errno.ETIMEDOUT, errno.ESTALE, errno.EHOSTDOWN, errno.ENETDOWN,
                 errno.ENETUNREACH}
MOUNT_WAIT_MAX = 300.0     # so lange auf die Rückkehr des Mounts warten (s)
MOUNT_POLL = 10.0          # Abstand der Prüfungen (s)
MOUNT_SETTLE = 5.0         # Ruhepause nach der Rückkehr, bevor weitergeschrieben wird (s)
_MOUNT_COOLDOWN = 60.0     # kam der Mount nicht zurück: so lange danach sofort aufgeben
_mount_down_until = 0.0    # monotonic-Zeit; davor wird gar nicht erst gewartet
_mount_sleep = time.sleep  # für Tests ersetzbar


def mount_root(path: object) -> Optional[Path]:
    """``/Volumes/<name>`` zu einem Pfad — ``None``, wenn der Pfad nicht auf einem Mount liegt."""
    parts = Path(str(path)).parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        return Path("/", "Volumes", parts[2])
    return None


def is_mount_error(exc: BaseException) -> bool:
    """True bei Dateifehlern, die zu einem Mount-Aussetzer passen (nur Pfade unter /Volumes)."""
    return (isinstance(exc, OSError) and exc.errno in _MOUNT_ERRNOS
            and mount_root(exc.filename) is not None)


def _mount_ok(root: Path) -> bool:
    """Mount erreichbar? Echter Zugriff (Auflisten), nicht nur ``isdir`` — ein hängender Mount
    kann als Ordner sichtbar bleiben und trotzdem Permission denied liefern."""
    try:
        os.listdir(root)
        return True
    except OSError:
        return False


def wait_for_mount(path: object, max_wait: Optional[float] = None) -> bool:
    """Wartet, bis der Mount zu ``path`` wieder erreichbar ist.

    :return: True, wenn er erreichbar ist (auch sofort); False, wenn er nicht zurückkam oder
        kürzlich schon ein Wartefenster ergebnislos ablief (Schutz: bei dauerhaft totem Mount
        nicht für jede einzelne Datei erneut minutenlang warten).
    """
    global _mount_down_until
    root = mount_root(path)
    if root is None:
        return False
    if time.monotonic() < _mount_down_until:
        return False
    limit = MOUNT_WAIT_MAX if max_wait is None else max_wait
    waited = 0.0
    while not _mount_ok(root):
        if waited >= limit:
            LOGGER.error("Mount %s nach %.0f s nicht zurück — gebe auf.", root, waited)
            _mount_down_until = time.monotonic() + _MOUNT_COOLDOWN
            return False
        if waited == 0.0:
            LOGGER.warning("Mount %s nicht erreichbar — warte bis zu %.0f s.", root, limit)
        _mount_sleep(MOUNT_POLL)
        waited += MOUNT_POLL
    if waited:
        LOGGER.warning("Mount %s nach %.0f s wieder da.", root, waited)
        _mount_sleep(MOUNT_SETTLE)
    return True


def is_retryable(exc: BaseException) -> bool:
    """True, wenn die Exception auf ein transientes/Throttling-Problem hindeutet."""
    status = _status_of(exc)
    if status in _RETRYABLE_STATUS:
        return True
    if is_mount_error(exc):
        return True
    text = str(exc).lower()
    return any(s in text for s in ("throttl", "rate limit", "timeout", "temporarily"))


def describe_error(exc: BaseException) -> str:
    """Fehlertext inkl. der Ursache (``__cause__``/``__context__``), falls vorhanden.

    pyicloud wandelt manche Apple-Fehler in eine allgemeine Meldung um (z. B. "Photos service
    not available") und hängt den echten Grund nur als Ursache an — ohne sie sieht das Log
    weder HTTP-Status noch Apples Begründung.
    """
    cause = exc.__cause__ or exc.__context__
    if cause is None or cause is exc:
        return str(exc)
    return f"{exc} (Ursache: {type(cause).__name__}: {cause})"


def with_retries(
    func: Callable[[], T],
    *,
    attempts: int = 4,
    base_delay: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    label: str = "operation",
    retryable: Callable[[BaseException], bool] = is_retryable,
) -> T:
    """Führt ``func`` aus und wiederholt bei retrybaren Fehlern mit exponentiellem Backoff.

    Nicht-retrybare Exceptions werden sofort weitergereicht (``retryable`` entscheidet,
    Default :func:`is_retryable`). ``sleep`` ist injizierbar (für Tests). Apple nicht hämmern — daher konservative Defaults.
    """
    last: Optional[BaseException] = None
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001 - bewusst breit, Klassifizierung via is_retryable
            last = exc
            if attempt == attempts or not retryable(exc):
                raise
            if is_mount_error(exc):
                LOGGER.warning("%s fehlgeschlagen (Versuch %d/%d): %s — warte auf den Mount",
                               label, attempt, attempts, describe_error(exc))
                if not wait_for_mount(exc.filename):
                    raise
                continue
            delay = base_delay * (2 ** (attempt - 1))
            LOGGER.warning("%s fehlgeschlagen (Versuch %d/%d): %s — warte %.1fs",
                           label, attempt, attempts, describe_error(exc), delay)
            sleep(delay)
    # Unerreichbar, aber für den Typchecker:
    assert last is not None
    raise last


def _atomic_write(dest: Path, write_body: Callable[[object], None]) -> None:
    """Schreibt nach ``dest`` resumebar: erst ``.part``, dann atomarer Rename.

    Ein Abbruch hinterlässt höchstens eine ``.part``-Datei, nie eine halbe Zieldatei —
    der nächste Lauf lädt sauber neu.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        with open(part, "wb") as fh:
            write_body(fh)
        os.replace(part, dest)
    except BaseException:
        # Teil-Datei aufräumen, damit kein Müll zurückbleibt.
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def stream_to_file(response, dest: Path, chunk_size: int = CHUNK_SIZE) -> int:
    """Streamt eine requests-Response in eine Datei (resumebar) und liefert die Byte-Anzahl.

    ``response`` muss ``iter_content`` (echte requests-Response) oder zumindest ein
    ``raw.read``-fähiges Objekt bereitstellen.
    """
    written = 0

    def body(fh) -> None:
        nonlocal written
        if hasattr(response, "iter_content"):
            for chunk in response.iter_content(chunk_size=chunk_size):
                if chunk:
                    fh.write(chunk)
                    written += len(chunk)
        else:  # Fallback: rohes Read-Objekt (z. B. BytesIO bei 0-Byte-Dateien)
            raw = getattr(response, "raw", response)
            while True:
                chunk = raw.read(chunk_size)
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)

    _atomic_write(dest, body)
    return written


def write_empty_file(dest: Path) -> None:
    """Legt eine leere Datei an (für 0-Byte-iCloud-Dateien, die kein Download erlauben)."""
    with_retries(lambda: _atomic_write(dest, lambda fh: None), attempts=3,
                 retryable=is_mount_error, label=f"write:{dest.name}")


def write_bytes(dest: Path, data: bytes) -> int:
    """Schreibt ``data`` atomar (`.part`+rename) nach ``dest`` und liefert die Byte-Anzahl."""
    with_retries(lambda: _atomic_write(dest, lambda fh: fh.write(data)), attempts=3,
                 retryable=is_mount_error, label=f"write:{dest.name}")
    return len(data)


# Toleranz beim mtime-Vergleich (Dateisysteme/SMB runden teils auf ganze Sekunden).
_MTIME_TOLERANCE_S = 2.0


def needs_download(dest: Path, size: Optional[int], date_modified: Optional[datetime]) -> bool:
    """Dateibasierte Entscheidung (rsync-artig), ob ``dest`` (neu) geladen werden muss.

    True, wenn die Zieldatei fehlt, die Größe abweicht oder die Änderungszeit mehr als
    :data:`_MTIME_TOLERANCE_S` von ``date_modified`` abweicht. Ohne Server-Metadaten
    (``size``/``date_modified`` ``None``) entscheidet allein die Existenz.
    """
    try:
        st = dest.stat()
    except OSError:
        return True  # fehlt -> laden
    if size is not None and st.st_size != size:
        return True
    if date_modified is not None:
        try:
            if abs(st.st_mtime - date_modified.timestamp()) > _MTIME_TOLERANCE_S:
                return True
        except (ValueError, OverflowError, OSError):
            return True
    return False


def _norm_path(path: Path) -> str:
    """Pfad als Unicode-normalisierter String — Vergleichsform für Datei-Mengen.

    Namen mit zerlegbaren Zeichen (ä, ö, ü, é …) kommen aus ``os.listdir`` je nach
    Dateisystem in **NFD** zurück, während wir sie in **NFC** erzeugen (so liefert Apple
    sie). Ein reiner String-/Path-Vergleich schlägt dann fehl, obwohl dieselbe Datei
    gemeint ist — beim SMB-Ziel real beobachtet: ``prune_extra`` hat die gerade selbst
    geschriebene Datei wieder gelöscht (jeder Lauf: neu schreiben -> löschen -> ...).
    Der Lookup selbst (``exists``/``stat``) ist normalisierungstolerant, der Vergleich nicht.
    """
    return unicodedata.normalize("NFC", str(path))


def prune_extra(root: Path, expected: set[Path]) -> int:
    """Spiegel-Helfer: löscht unter ``root`` alle Dateien, die NICHT in ``expected`` liegen.

    Entfernt anschließend leer gewordene Verzeichnisse. Liefert die Anzahl gelöschter Dateien.
    ``.part``-Reste werden ebenfalls entfernt.

    **Sicherheit:** Nur mit einem *vollständigen* ``expected``-Set aufrufen (der Aufrufer muss
    sichergestellt haben, dass das Server-Listing fehlerfrei und vollständig war) — sonst würde
    legitim vorhandener Inhalt gelöscht.
    """
    if not root.is_dir():
        return 0
    expected_resolved = {_norm_path(p.resolve()) for p in expected}
    deleted = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            fpath = Path(dirpath) / name
            if _norm_path(fpath.resolve()) in expected_resolved:
                continue
            try:
                fpath.unlink()
                deleted += 1
            except OSError as exc:
                LOGGER.warning("Konnte überzählige Datei nicht löschen %s: %s", fpath, exc)
    _remove_empty_dirs(root)
    return deleted


def _remove_empty_dirs(root: Path) -> None:
    """Entfernt leere Unterverzeichnisse unter ``root`` (``root`` selbst bleibt erhalten)."""
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        d = Path(dirpath)
        if d == root:
            continue
        try:
            next(d.iterdir())
        except StopIteration:
            try:
                d.rmdir()
            except OSError:
                pass
        except OSError:
            pass


def set_mtime(dest: Path, when: Optional[datetime]) -> None:
    """Setzt Änderungs-/Zugriffszeit (mtime/atime) auf ``when`` und – auf macOS – auch die
    Erstellungszeit (birthtime, Finders „Erstellungsdatum").

    ``os.utime`` setzt nur atime/mtime; die birthtime bleibt sonst der Schreibzeitpunkt
    (= Sync-Zeit). Auf macOS wird sie zusätzlich per ``setattrlist`` gesetzt. Alles
    best-effort — Fehler werden ignoriert."""
    if when is None:
        return
    try:
        ts = when.timestamp()
        os.utime(dest, (ts, ts))
    except (OSError, ValueError, OverflowError):
        pass
    _set_btime_darwin(dest, when)


def _set_btime_darwin(dest: Path, when: datetime) -> None:
    """Setzt die Erstellungszeit (ATTR_CMN_CRTIME) einer Datei auf macOS via ``setattrlist``.

    No-op auf anderen Plattformen / bei jedem Fehler (z. B. Netz-FS ohne Unterstützung).
    """
    if sys.platform != "darwin":
        return
    try:
        import ctypes

        libc = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True)

        class _Attrlist(ctypes.Structure):
            _fields_ = [("bitmapcount", ctypes.c_ushort), ("reserved", ctypes.c_ushort),
                        ("commonattr", ctypes.c_uint), ("volattr", ctypes.c_uint),
                        ("dirattr", ctypes.c_uint), ("fileattr", ctypes.c_uint),
                        ("forkattr", ctypes.c_uint)]

        class _Timespec(ctypes.Structure):
            _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]

        libc.setattrlist.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p,
                                     ctypes.c_size_t, ctypes.c_ulong]
        libc.setattrlist.restype = ctypes.c_int

        ATTR_BIT_MAP_COUNT = 5
        ATTR_CMN_CRTIME = 0x00000200
        al = _Attrlist(ATTR_BIT_MAP_COUNT, 0, ATTR_CMN_CRTIME, 0, 0, 0, 0)
        ts = _Timespec(int(when.timestamp()), 0)
        libc.setattrlist(os.fsencode(str(dest)), ctypes.byref(al),
                         ctypes.byref(ts), ctypes.sizeof(ts), 0)  # rc ignoriert (best-effort)
    except Exception:  # noqa: BLE001 - rein kosmetisch, nie den Sync gefährden
        pass


def iter_dir_components(parts: Iterable[str]) -> str:
    """Verbindet bereits bereinigte Komponenten zu einem relativen Pfad."""
    return os.path.join(*[safe_component(p) for p in parts]) if parts else ""
