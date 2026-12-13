"""iCloud Notes – dateibasierter Sync-Spiegel über die pyicloud-Notizen-API (CloudKit).

Sichert jede Notiz als eigenen Ordner
``<dest_base_path>/Notes/<Notizen-Ordner>/<Titel>_<kurz-id>/`` mit der exportierten HTML-Datei
(``<Titel>.html``) und – falls vorhanden – ``assets/<record>/…`` (Bilder, PDFs, Audio/Video,
vCards). Der Ordner ist in sich abgeschlossen: die relativen Asset-Links im HTML bleiben gültig.
Eine Marker-Datei ``.modified`` merkt die Änderungszeit, damit unveränderte Notizen nicht neu
geladen werden (das Dateisystem ist der Zustand, kein Manifest).

**Grenzen (bewusst):**

* Nur die **eigene**, private Notizen-Zone des Accounts (pyicloud fragt nur diese ab). Mit dem
  Account *geteilte* Notizen anderer Besitzer sind nicht dabei — sie landen beim Besitzer.
* **Gesperrte** Notizen (Apple-Passwortschutz) sind nicht lesbar; eine vorhandene Kopie bleibt
  erhalten und wird nicht gelöscht.
* Notizen ohne dekodierbaren Inhalt (Apple liefert Titel/Vorschau, aber keinen Text) lassen sich
  nicht exportieren. Das ist kein Lauf-Fehler (sonst würde eine einzelne solche Notiz jeden Lauf
  melden und den Spiegel-Prune blockieren) — sie werden gezählt und geloggt.
* Notizen im Apple-Ordner „Recently Deleted" (Papierkorb, 30 Tage) werden **mitgesichert**
  (Ordnername wie von Apple geliefert, ``is_deleted`` ist dafür nicht gesetzt) — so übersteht
  eine versehentlich gelöschte Notiz auch Apples Aufbewahrungsfrist. Erst wenn Apple sie endgültig
  entfernt (``is_deleted``), entfernt der Spiegel sie lokal.

**Spiegel-Guard:** Gelöscht wird nur nach vollständigem, fehlerfreiem Listing und nicht-leerem
``expected``-Set. Fehler bei einer Notiz schützen deren vorhandene Kopie und verhindern den Prune.

Der HTML-Export braucht das Zusatzpaket ``rich`` (importiert pyicloud im Exporter).
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import util

LOGGER = logging.getLogger(__name__)
_PROGRESS_EVERY = 25
_MARKER = ".modified"
_NO_FOLDER = "Ohne Ordner"
_NAME_MAX = 80  # Zeichen des Titels im Ordnernamen (Dateisystem-Pfadlänge im Zaum halten)


@dataclass
class NoteStats:
    downloaded: int = 0     # neu gesicherte Notizen
    updated: int = 0        # geänderte Notizen
    skipped: int = 0        # unverändert
    locked: int = 0         # gesperrt (nicht lesbar)
    unreadable: int = 0     # Apple liefert keinen Inhalt (nicht exportierbar)
    deleted: int = 0        # lokal entfernte Dateien
    errors: int = 0

    def summary(self) -> str:
        return (f"Notes: {self.downloaded} neu, {self.updated} geändert, {self.skipped} unverändert, "
                f"{self.locked} gesperrt, {self.unreadable} nicht lesbar, "
                f"{self.deleted} entfernt, {self.errors} Fehler")


def _emit(stats: NoteStats, progress_cb) -> None:
    if progress_cb is not None:
        progress_cb({"downloaded": stats.downloaded + stats.updated, "skipped": stats.skipped,
                     "deleted": stats.deleted, "errors": stats.errors})


def _note_dir(root: Path, note) -> Path:
    folder = util.safe_component(note.folder_name or _NO_FOLDER)
    title = util.safe_component((note.title or "Ohne Titel").replace("\n", " "))[:_NAME_MAX].strip() or "_"
    short = hashlib.sha1(note.id.encode("utf-8")).hexdigest()[:8]
    return root / folder / f"{title}_{short}"


def _modified_token(note) -> str:
    when = getattr(note, "modified_at", None)
    return when.isoformat() if when is not None else ""


def _existing_files(directory: Path) -> set:
    """Alle Dateien einer vorhandenen Notiz-Kopie (zum Schützen vor dem Prune)."""
    out: set = set()
    if directory.is_dir():
        for dirpath, _dirs, files in os.walk(directory):
            for name in files:
                out.add(Path(dirpath) / name)
    return out


def _is_complete(target: Path, marker: Path, token: str) -> bool:
    """True, wenn die lokale Kopie zur Änderungszeit passt UND alle vermerkten Dateien noch da sind.

    Alte Marker (nur die Änderungszeit, ohne Dateiliste) gelten, solange mindestens ein HTML da ist.
    """
    try:
        lines = marker.read_text(encoding="utf-8").split("\n")
    except OSError:
        return False
    if lines[0] != token:
        return False
    listed = [l for l in lines[1:] if l]
    if not listed:
        return any(target.glob("*.html"))
    return all((target / rel).is_file() for rel in listed)


def _is_unreadable(exc: BaseException) -> bool:
    """True bei „Notiz ohne dekodierbaren Inhalt" (pyicloud: ``NotesError: Failed to export``)."""
    return type(exc).__name__ == "NotesError" and "Failed to export" in str(exc)


def _is_locked_error(exc: BaseException) -> bool:
    return type(exc).__name__ == "NoteLockedError"


def sync_notes(api, dest_base_path: str, apple_id: str, progress_cb=None) -> NoteStats:
    """Spiegelt die iCloud-Notizen nach ``dest_base_path/Notes``."""
    stats = NoteStats()
    root = Path(dest_base_path) / "Notes"
    expected: set = set()
    _emit(stats, progress_cb)

    try:
        service = api.notes
        summaries = util.with_retries(lambda: list(service.iter_all()), attempts=4,
                                      label="Notes-Liste")
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("Notizen nicht lesbar für %s: %s", apple_id, util.describe_error(exc))
        stats.errors += 1
        return stats  # Fehler -> niemals löschen

    live = [n for n in summaries if not getattr(n, "is_deleted", False)]
    if not live:
        LOGGER.warning("[%s] Notizen-Liste leer -> kein Löschen (Sicherheit).", apple_id)
        _emit(stats, progress_cb)
        LOGGER.info("[%s] %s", apple_id, stats.summary())
        return stats

    for i, note in enumerate(live, 1):
        try:
            _sync_one(service, note, root, stats, expected)
        except Exception as exc:  # noqa: BLE001 - eine Notiz darf den Lauf nicht kippen
            LOGGER.warning("[%s] Notiz nicht sicherbar (%s): %s", apple_id, note.id,
                           util.describe_error(exc))
            expected |= _existing_files(_note_dir(root, note))
            stats.errors += 1
        if i % _PROGRESS_EVERY == 0:
            _emit(stats, progress_cb)

    if expected and stats.errors == 0:
        stats.deleted = util.prune_extra(root, expected)
    _emit(stats, progress_cb)
    LOGGER.info("[%s] %s", apple_id, stats.summary())
    return stats


def _sync_one(service, note, root: Path, stats: NoteStats, expected: set) -> None:
    target = _note_dir(root, note)
    marker = target / _MARKER
    token = _modified_token(note)

    if getattr(note, "is_locked", False):
        stats.locked += 1
        expected |= _existing_files(target)
        return

    existed = marker.exists()
    if existed and token and _is_complete(target, marker, token):
        stats.skipped += 1
        expected |= _existing_files(target)
        return

    with tempfile.TemporaryDirectory(prefix="icloud-note-") as tmp:
        try:
            service.export_note(note.id, tmp)
        except Exception as exc:  # noqa: BLE001
            if _is_locked_error(exc):
                stats.locked += 1
            elif _is_unreadable(exc):
                stats.unreadable += 1
                LOGGER.warning("Notiz ohne exportierbaren Inhalt übersprungen (%s)", note.id)
            else:
                raise
            expected |= _existing_files(target)
            return
        _copy_tree(Path(tmp), target, expected)

    # Marker: 1. Zeile = Änderungszeit, danach die relativen Pfade aller Dateien der Notiz —
    # so erkennt der nächste Lauf auch eine lückenhafte lokale Kopie (z. B. gelöschtes HTML/Anhang).
    names = sorted(str(p.relative_to(target)) for p in expected if target in p.parents)
    util.write_bytes(marker, ("\n".join([token] + names)).encode("utf-8"))
    expected.add(marker)
    if existed:
        stats.updated += 1
    else:
        stats.downloaded += 1


def _copy_tree(src: Path, dest: Path, expected: set) -> None:
    """Kopiert alle Dateien aus dem lokalen Temp-Export auf das (Netz-)Ziel."""
    for dirpath, _dirs, files in os.walk(src):
        for name in files:
            f = Path(dirpath) / name
            out = dest / f.relative_to(src)
            util.write_bytes(out, f.read_bytes())
            expected.add(out)
