"""Mock-basierte Tests für die Sync-Schicht (kein Netzwerk, kein Apple-Account).

Ausführen::

    .venv/bin/python tests/test_sync.py

``HOME`` wird im Skript auf ein Temp-Verzeichnis gesetzt, damit nichts Echtes berührt wird.
Reiner Datei-Sync (kein sqlite): das Dateisystem ist der Zustand.
"""

from __future__ import annotations

import imaplib
import os
import tempfile
from datetime import datetime, timezone

os.environ["HOME"] = tempfile.mkdtemp(prefix="iclbk_test_home_")
import sys
sys.path.insert(0, os.getcwd())

from pathlib import Path  # noqa: E402
from src.sync import drive, photos, mail, contacts, calendars, notes, reminders, engine, util  # noqa: E402
from src.config.users import User, UserStatus  # noqa: E402

# Tests laufen ohne Netz: Erreichbarkeitsprüfung global auf "online" setzen, damit run_user
# die (gemockten) Syncs ausführt statt offline zu überspringen. Der Offline-Fall wird in
# test_engine_offline_is_transient gezielt umgeschaltet.
engine.is_online = lambda *a, **k: True


# --- Fakes: Drive/Photos ----------------------------------------------------

class FakeResponse:
    def __init__(self, content: bytes):
        self._content = content

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._content), chunk_size):
            yield self._content[i:i + chunk_size]

    def raise_for_status(self):
        pass

    def close(self):
        pass


class FakeDriveNode:
    def __init__(self, name, node_type, *, size=None, content=b"", children=None,
                 date_modified=None, raise_children=False):
        self.name = name
        self.type = node_type
        self.size = size
        self._content = content
        self.data = {"etag": "e"}
        self._children = children or []
        self._raise_children = raise_children
        self.date_modified = date_modified or datetime(2024, 1, 1, tzinfo=timezone.utc)

    def get_children(self):
        if self._raise_children:
            raise RuntimeError("boom: folder unreadable")
        return self._children

    def open(self, stream=True):
        return FakeResponse(self._content)


class FakeDriveService:
    def __init__(self, root_children):
        self._root_children = root_children

    def get_children(self):
        return self._root_children


class FakePhotoAsset:
    def __init__(self, asset_id, filename, *, content=b"PHOTO", is_live=False,
                 video_content=b"VIDEO", created=None):
        self.id = asset_id
        self.filename = filename
        self.is_live_photo = is_live
        self.created = created or datetime(2023, 7, 15, tzinfo=timezone.utc)
        self._urls = {"original": f"https://x/{asset_id}/orig"}
        self._content = {f"https://x/{asset_id}/orig": content}
        self.versions = {"original": {"filename": filename, "url": self._urls["original"]}}
        if is_live:
            vurl = f"https://x/{asset_id}/vid"
            self._urls["original_video"] = vurl
            self._content[vurl] = video_content
            vname = filename.rsplit(".", 1)[0] + ".MOV"
            self.versions["original_video"] = {"filename": vname, "url": vurl}

    def download_url(self, version="original"):
        return self._urls.get(version)

    def download(self, version="original"):
        return self._content.get(self._urls.get(version, ""))


class FakeSession:
    def __init__(self, url_to_content):
        self._map = url_to_content

    def get(self, url, stream=True):
        return FakeResponse(self._map[url])


class _IterFail:
    """Iterierbar, die nach `n` Elementen wirft (für Photos-Guard-Test)."""
    def __init__(self, items, fail_after):
        self._items, self._fail = items, fail_after

    def __iter__(self):
        for i, it in enumerate(self._items):
            if i >= self._fail:
                raise RuntimeError("iteration boom")
            yield it


class FakePhotoLibraryZone:
    """Eine CloudKit-Bibliothek mit Scope + All-Album (für api.photos.libraries)."""
    def __init__(self, assets, scope):
        self.all = assets
        self.scope = scope


class FakePhotosLib:
    def __init__(self, assets, shared_assets=None, libraries_error=False):
        self.all = assets
        self._shared_assets = shared_assets   # None = keine geteilte Mediathek vorhanden
        self._libraries_error = libraries_error

    @property
    def libraries(self):
        if self._libraries_error:
            raise RuntimeError("libraries boom")
        libs = {
            "root": FakePhotoLibraryZone(self.all, "private"),
            "shared": FakePhotoLibraryZone([], "shared-stream"),  # Legacy-Shared-Streams: ignorieren
        }
        if self._shared_assets is not None:
            libs["shared:SharedSync-x"] = FakePhotoLibraryZone(self._shared_assets, "shared-library")
        return libs


class FakeDavResponse:
    def __init__(self, status, body: str):
        self.status_code = status
        self.content = body.encode("utf-8")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("HTTP %d" % self.status_code)


class FakeCardDAV:
    """Minimaler CardDAV-Server: beantwortet die drei PROPFINDs und den REPORT.

    ``vcards`` = Liste von (href, vcard-text). ``auth_ok=False`` -> 401 (Auth-Guard),
    ``report_status`` erlaubt einen Serverfehler beim Abholen (Guard: kein Löschen).
    """

    def __init__(self, vcards, auth_ok=True, report_status=207):
        self.vcards = vcards
        self.auth_ok = auth_ok
        self.report_status = report_status
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def request(self, method, url, data=None, headers=None, auth=None, timeout=None):
        self.calls.append((method, url))
        if not self.auth_ok:
            return FakeDavResponse(401, "")
        if method == "REPORT":
            if self.report_status >= 400:
                return FakeDavResponse(self.report_status, "")
            teile = []
            for href, card in self.vcards:
                # Wie Apple: CR als Zeichenreferenz, sonst normalisiert der XML-Parser
                # CRLF zu LF und die vCard waere nicht mehr byte-genau.
                esc = (card.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                           .replace("\r", "&#13;"))
                teile.append(
                    '<response><href>%s</href><propstat><prop>'
                    '<address-data xmlns="urn:ietf:params:xml:ns:carddav">%s</address-data>'
                    '</prop></propstat></response>' % (href, esc))
            return FakeDavResponse(207,
                                   '<multistatus xmlns="DAV:">%s</multistatus>' % "".join(teile))
        # PROPFIND-Kette: Principal -> Home -> Sammlung
        if url.endswith("contacts.icloud.com/"):
            return FakeDavResponse(207,
                '<multistatus xmlns="DAV:"><response><href>/</href><propstat><prop>'
                '<current-user-principal><href>/42/principal/</href></current-user-principal>'
                '</prop></propstat></response></multistatus>')
        if url.endswith("/principal/"):
            return FakeDavResponse(207,
                '<multistatus xmlns="DAV:"><response><href>/42/principal/</href><propstat><prop>'
                '<addressbook-home-set xmlns="urn:ietf:params:xml:ns:carddav">'
                '<href xmlns="DAV:">https://p1-contacts.icloud.com/42/carddavhome/</href>'
                '</addressbook-home-set></prop></propstat></response></multistatus>')
        return FakeDavResponse(207,
            '<multistatus xmlns="DAV:">'
            '<response><href>/42/carddavhome/</href><propstat><prop><resourcetype>'
            '<collection/></resourcetype></prop></propstat></response>'
            '<response><href>/42/carddavhome/card/</href><propstat><prop><resourcetype>'
            '<collection/><addressbook xmlns="urn:ietf:params:xml:ns:carddav"/>'
            '</resourcetype></prop></propstat></response></multistatus>')


def vcard(uid, fn, extra=""):
    """Baut eine minimale vCard, wie Apple sie liefert (CRLF-Zeilenenden)."""
    zeilen = ["BEGIN:VCARD", "VERSION:3.0", "UID:%s" % uid, "FN:%s" % fn]
    if extra:
        zeilen.append(extra)
    zeilen.append("END:VCARD")
    return "\r\n".join(zeilen) + "\r\n"


class FakeApi:
    def __init__(self, *, drive_service=None, photos_assets=None, url_map=None,
                 shared_assets=None, libraries_error=False):
        self.drive = drive_service
        self.photos = FakePhotosLib(photos_assets if photos_assets is not None else [],
                                    shared_assets=shared_assets, libraries_error=libraries_error)
        self.session = FakeSession(url_map or {})


# --- Fakes: IMAP ------------------------------------------------------------

class FakeIMAP:
    """Minimaler IMAP-Server-Mock. mailboxes: name -> {"uidv": int, "msgs": {uid:int -> bytes}}."""
    good_password = "app-pw"
    instances: list = []

    def __init__(self, host, port, timeout=None):
        self.mailboxes = FakeIMAP._next_mailboxes
        self.search_fail = FakeIMAP._next_search_fail
        self._current = None
        self.selected_readonly = []
        self.fetch_specs = []
        FakeIMAP.instances.append(self)

    def login(self, user, pw):
        if pw != FakeIMAP.good_password:
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
        return ("OK", [b"LOGIN ok"])

    def list(self):
        lines = [f'(\\HasNoChildren) "/" "{name}"'.encode() for name in self.mailboxes]
        return ("OK", lines)

    def select(self, mailbox, readonly=False):
        self._current = mailbox.strip('"')
        self.selected_readonly.append((self._current, readonly))
        return ("OK", [b"1"])

    def status(self, mailbox, what):
        name = mailbox.strip('"')
        uidv = self.mailboxes[name]["uidv"]
        return ("OK", [f"{name} (UIDVALIDITY {uidv})".encode()])

    def uid(self, command, *args):
        msgs = self.mailboxes[self._current]["msgs"]
        if command.upper() == "SEARCH":
            if self._current in self.search_fail:
                raise imaplib.IMAP4.error("SEARCH boom")
            # key=str: erlaubt gemischte int-/str-UIDs (für den Traversal-Test).
            uids = " ".join(str(u) for u in sorted(msgs, key=str))
            return ("OK", [uids.encode()])
        if command.upper() == "FETCH":
            uid = args[0].decode() if isinstance(args[0], (bytes, bytearray)) else str(args[0])
            self.fetch_specs.append(args[1])
            # int- ODER str-gekeyte msgs-Dicts tolerieren.
            raw = msgs.get(uid)
            if raw is None and uid.isdigit():
                raw = msgs.get(int(uid))
            if raw is None:
                raise imaplib.IMAP4.error(f"FETCH unbekannte UID {uid}")
            # INTERNALDATE bewusst NACH dem Body-Literal (eigenes Listenelement) — so liefert
            # ein realer Server, wenn BODY[] vor INTERNALDATE kommt. Prüft, dass der Code ALLE
            # Antwortteile nach INTERNALDATE absucht (nicht nur data[0][0]).
            dates = self.mailboxes[self._current].get("dates", {})
            idate = dates.get(uid) or (dates.get(int(uid)) if uid.isdigit() else None) \
                or "01-Jan-2020 00:00:00 +0000"
            body_hdr = f'{uid} (BODY[] {{{len(raw)}}}'.encode()
            trailer = f' INTERNALDATE "{idate}")'.encode()
            return ("OK", [(body_hdr, raw), trailer])
        raise imaplib.IMAP4.error(f"unknown {command}")

    def logout(self):
        return ("BYE", [b"bye"])


def use_imap(mailboxes, search_fail=()):
    FakeIMAP._next_mailboxes = mailboxes
    FakeIMAP._next_search_fail = set(search_fail)
    FakeIMAP.instances = []
    mail.imaplib.IMAP4_SSL = FakeIMAP


# --- Helpers ----------------------------------------------------------------

PASS = []
def check(cond, msg):
    assert cond, "FAIL: " + msg
    PASS.append(msg)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def listdir(*parts):
    p = os.path.join(*parts)
    return sorted(os.listdir(p)) if os.path.isdir(p) else []


# --- Drive ------------------------------------------------------------------

def test_drive():
    dest = tempfile.mkdtemp(prefix="drivedest_")
    f1 = FakeDriveNode("hello.txt", "file", size=5, content=b"hello")
    f0 = FakeDriveNode("empty.bin", "file", size=0, content=b"")
    top = FakeDriveNode("top.txt", "file", size=3, content=b"abc")
    api = FakeApi(drive_service=FakeDriveService([FakeDriveNode("Sub", "folder", children=[f1]), f0, top]))

    s = drive.sync_drive(api, dest, "d@example.com")
    check(s.downloaded == 3, f"drive: 3 geladen (war {s.downloaded})")
    check(read(os.path.join(dest, "Drive", "Sub", "hello.txt")) == b"hello", "drive nested content")
    check(os.path.exists(os.path.join(dest, "Drive", "empty.bin")), "drive 0-byte angelegt")

    # 2. Lauf: unverändert -> skip (dateibasiert via Größe/mtime)
    s2 = drive.sync_drive(api, dest, "d@example.com")
    check(s2.downloaded == 0 and s2.skipped == 3, f"drive 2. Lauf skip (dl={s2.downloaded}, skip={s2.skipped})")

    # Spiegel: top.txt serverseitig entfernt -> lokal gelöscht
    api2 = FakeApi(drive_service=FakeDriveService([FakeDriveNode("Sub", "folder", children=[f1]), f0]))
    s3 = drive.sync_drive(api2, dest, "d@example.com")
    check(not os.path.exists(os.path.join(dest, "Drive", "top.txt")), "drive Spiegel: entfernte Datei weg")
    check(s3.deleted == 1, f"drive: 1 gelöscht (war {s3.deleted})")

    # Guard: Ordner-Listing-Fehler -> NICHTS löschen
    extra = os.path.join(dest, "Drive", "keepme.txt")
    with open(extra, "wb") as fh:
        fh.write(b"x")
    api3 = FakeApi(drive_service=FakeDriveService([FakeDriveNode("Bad", "folder", raise_children=True)]))
    s4 = drive.sync_drive(api3, dest, "d@example.com")
    check(s4.deleted == 0 and os.path.exists(extra), "drive Guard: Listing-Fehler -> kein Löschen")


def test_drive_excludes():
    """Ausgeschlossene Top-Level-Ordner werden nicht geladen und lokal geprunt; Rest bleibt."""
    dest = tempfile.mkdtemp(prefix="driveexcl_")
    keep = FakeDriveNode("Eigen", "folder", children=[FakeDriveNode("k.txt", "file", size=1, content=b"k")])
    shared = FakeDriveNode("Geteilt", "folder", children=[FakeDriveNode("s.txt", "file", size=1, content=b"s")])
    api = FakeApi(drive_service=FakeDriveService([keep, shared]))

    # 1. Lauf ohne Ausschluss -> beide da
    drive.sync_drive(api, dest, "d@example.com")
    check(os.path.exists(os.path.join(dest, "Drive", "Eigen", "k.txt")), "drive: Eigen geladen")
    check(os.path.exists(os.path.join(dest, "Drive", "Geteilt", "s.txt")), "drive: Geteilt geladen")

    # 2. Lauf mit Ausschluss "Geteilt" -> nicht geladen UND lokal geprunt; Eigen bleibt
    s = drive.sync_drive(api, dest, "d@example.com", excludes=["Geteilt"])
    check(os.path.exists(os.path.join(dest, "Drive", "Eigen", "k.txt")), "drive Ausschluss: Eigen bleibt")
    check(not os.path.exists(os.path.join(dest, "Drive", "Geteilt")), "drive Ausschluss: Geteilt lokal entfernt")
    check(s.deleted == 1, f"drive Ausschluss: 1 geprunt (war {s.deleted})")


def test_drive_excludes_nested():
    """Ausschluss greift auch auf verschachtelte Pfade (a/b)."""
    dest = tempfile.mkdtemp(prefix="driveexcln_")
    sub = FakeDriveNode("b", "folder", children=[FakeDriveNode("x.txt", "file", size=1, content=b"x")])
    other = FakeDriveNode("c", "folder", children=[FakeDriveNode("y.txt", "file", size=1, content=b"y")])
    top = FakeDriveNode("a", "folder", children=[sub, other])
    api = FakeApi(drive_service=FakeDriveService([top]))
    drive.sync_drive(api, dest, "d@example.com", excludes=["a/b"])
    check(not os.path.exists(os.path.join(dest, "Drive", "a", "b")), "drive nested-Ausschluss: a/b weg")
    check(os.path.exists(os.path.join(dest, "Drive", "a", "c", "y.txt")), "drive nested-Ausschluss: a/c bleibt")


# --- Photos -----------------------------------------------------------------

def test_photos():
    dest = tempfile.mkdtemp(prefix="photodest_")
    a = FakePhotoAsset("AAA", "IMG_1.JPG", content=b"img1")
    b = FakePhotoAsset("BBB", "IMG_1.JPG", content=b"img2")  # gleicher Name, anderes Asset
    live = FakePhotoAsset("CCC", "IMG_2.HEIC", content=b"heic", is_live=True, video_content=b"mov")
    url_map = {}
    for asset in (a, b, live):
        url_map.update(asset._content)
    api = FakeApi(photos_assets=[a, b, live], url_map=url_map)

    s = photos.sync_photos(api, dest, "p@example.com")
    check(s.downloaded == 3 and s.components == 4, f"photos: 3 Assets/4 Dateien (dl={s.downloaded}, c={s.components})")
    pdir = os.path.join(dest, "Photos", "2023", "07")
    files = listdir(pdir)
    check(len([f for f in files if f.endswith(".HEIC")]) == 1
          and len([f for f in files if f.endswith(".MOV")]) == 1, f"live -> HEIC+MOV ({files})")
    check(len([f for f in files if f.endswith(".JPG")]) == 2, f"kollision: 2 JPG ({files})")

    # 2. Lauf -> skip (Existenz)
    s2 = photos.sync_photos(api, dest, "p@example.com")
    check(s2.downloaded == 0 and s2.skipped == 3, f"photos 2. Lauf skip (dl={s2.downloaded}, skip={s2.skipped})")

    # Spiegel: Asset BBB entfernt -> dessen Datei weg
    api2 = FakeApi(photos_assets=[a, live], url_map=url_map)
    s3 = photos.sync_photos(api2, dest, "p@example.com")
    check(s3.deleted == 1, f"photos Spiegel: 1 gelöscht (war {s3.deleted})")
    check(len(listdir(pdir)) == 3, "photos: nach Löschen noch 3 Dateien (a + live HEIC+MOV)")

    # Guard: leere Liste -> NICHTS löschen
    api3 = FakeApi(photos_assets=[], url_map=url_map)
    s4 = photos.sync_photos(api3, dest, "p@example.com")
    check(s4.deleted == 0 and len(listdir(pdir)) == 3, "photos Guard: leere Liste -> kein Löschen")

    # Guard: Iterationsfehler -> NICHTS löschen
    api5 = FakeApi(url_map=url_map)
    api5.photos = FakePhotosLib(_IterFail([a, live], fail_after=1))
    s5 = photos.sync_photos(api5, dest, "p@example.com")
    check(s5.deleted == 0, "photos Guard: Iterationsfehler -> kein Löschen")


# --- Photos: geteilte Mediathek --------------------------------------------

def test_photos_shared_library():
    """include_shared trennt private (Photos/) und geteilte (SharedPhotos/) Mediathek sauber."""
    dest = tempfile.mkdtemp(prefix="sharedphotos_")
    p = FakePhotoAsset("PRIV1", "PRIV.JPG", content=b"priv")
    s1 = FakePhotoAsset("SH1", "A.JPG", content=b"sh1")
    s2 = FakePhotoAsset("SH2", "B.JPG", content=b"sh2")
    url_map = {}
    for asset in (p, s1, s2):
        url_map.update(asset._content)
    priv_dir = os.path.join(dest, "Photos", "2023", "07")
    shared_dir = os.path.join(dest, "SharedPhotos", "2023", "07")

    # include_shared=False -> nur Photos/, kein SharedPhotos/
    api = FakeApi(photos_assets=[p], url_map=url_map, shared_assets=[s1, s2])
    photos.sync_photos(api, dest, "x@example.com", include_shared=False)
    check(len([f for f in listdir(priv_dir) if f.endswith(".JPG")]) == 1, "shared aus: privat geladen")
    check(not os.path.isdir(os.path.join(dest, "SharedPhotos")), "shared aus: kein SharedPhotos/")

    # include_shared=True -> beide Ablagen gefüllt
    api2 = FakeApi(photos_assets=[p], url_map=url_map, shared_assets=[s1, s2])
    photos.sync_photos(api2, dest, "x@example.com", include_shared=True)
    check(len([f for f in listdir(priv_dir) if f.endswith(".JPG")]) == 1, "shared an: privat unverändert")
    check(len([f for f in listdir(shared_dir) if f.endswith(".JPG")]) == 2, "shared an: 2 geteilte Dateien")

    # Getrennter Prune: ein geteiltes Asset entfernt -> nur SharedPhotos betroffen, Photos bleibt
    api3 = FakeApi(photos_assets=[p], url_map=url_map, shared_assets=[s1])
    s3 = photos.sync_photos(api3, dest, "x@example.com", include_shared=True)
    check(s3.deleted == 1, f"shared Prune: 1 gelöscht (war {s3.deleted})")
    check(len([f for f in listdir(shared_dir) if f.endswith(".JPG")]) == 1, "shared Prune: noch 1 geteilt")
    check(len([f for f in listdir(priv_dir) if f.endswith(".JPG")]) == 1, "shared Prune: privat unberührt")


def test_photos_private_indexing_shared_ok():
    """Private Bibliothek indiziert noch, geteilte ist fertig: geteilte wird gesichert, Photos/ bleibt."""
    class _Root:
        def _ensure_indexing_ready_strict(self):
            raise RuntimeError("iCloud Photo Library not finished indexing. Please try again.")

    class PrivIdxLib(FakePhotosLib):
        _root_library = _Root()

    p = FakePhotoAsset("PRIV1", "PRIV.JPG", content=b"priv")
    s1 = FakePhotoAsset("SH1", "A.JPG", content=b"sh1")
    s2 = FakePhotoAsset("SH2", "B.JPG", content=b"sh2")
    url_map = {}
    for a in (p, s1, s2):
        url_map.update(a._content)

    def api_mit(shared):
        api = FakeApi(photos_assets=[p], url_map=url_map, shared_assets=shared)
        api.photos = PrivIdxLib([p], shared_assets=shared)
        return api

    echt = photos._sleep
    photos._sleep = lambda d: None
    try:
        dest = tempfile.mkdtemp(prefix="prividx_")
        keep = os.path.join(dest, "Photos", "2023", "07", "bleibt.jpg")
        os.makedirs(os.path.dirname(keep))
        with open(keep, "wb") as fh:
            fh.write(b"x")
        st = photos.sync_photos(api_mit([s1, s2]), dest, "x@example.com", include_shared=True)
        shared_dir = os.path.join(dest, "SharedPhotos", "2023", "07")
        check(len([f for f in listdir(shared_dir) if f.endswith(".JPG")]) == 2,
              "photos-prividx: geteilte Mediathek trotz indizierender privater gesichert")
        check(st.deferred is False and st.errors == 0,
              f"photos-prividx: kein Problem, wenn die geteilte gesichert ist (deferred={st.deferred})")
        check(os.path.exists(keep) and st.deleted == 0, "photos-prividx: Photos/ nicht angefasst")

        # Ohne geteilte Sicherung bleibt es „zurückgestellt" (Eskalation nach 24 h)
        st2 = photos.sync_photos(api_mit(None), tempfile.mkdtemp(prefix="prividx2_"), "x@example.com",
                                 include_shared=False)
        check(st2.deferred is True and st2.errors == 0, "photos-prividx: ohne geteilte -> zurückgestellt")

        # Geteilte Mediathek fehlt/unlesbar -> ebenfalls zurückgestellt (kein falscher Erfolg)
        st3 = photos.sync_photos(api_mit(None), tempfile.mkdtemp(prefix="prividx3_"), "x@example.com",
                                 include_shared=True)
        check(st3.deferred is True, "photos-prividx: geteilte nicht vorhanden -> zurückgestellt")
    finally:
        photos._sleep = echt


def test_photos_tolerance_install():
    """Die pyicloud-Toleranz lässt nur die PRIVATE Bibliothek bei „RUNNING" durch; geteilte bleiben streng."""
    from src.auth import session as sess
    from pyicloud.services.photos_cloudkit import service as pk
    from pyicloud.exceptions import PyiCloudServiceNotActivatedException

    check(sess.install_photos_tolerance() is True and getattr(pk.PhotoLibrary, "_icloud_sync_patched", False),
          "photos-tolerance: installiert und idempotent")
    check(pk.PhotoLibrary._ensure_indexing_ready is not pk.PhotoLibrary._ensure_indexing_ready_strict,
          "photos-tolerance: Methode ersetzt, Original als _strict erhalten")

    class _Resp:
        def json(self):
            return {"records": [{"fields": {"state": {"value": "RUNNING"}}}]}

    class _Session:
        def post(self, **kw):
            return _Resp()

    class _Svc:
        session = _Session()

    def lib(scope):
        l = pk.PhotoLibrary.__new__(pk.PhotoLibrary)
        l._client, l.service, l.zone_id, l.url, l.scope = None, _Svc(), {}, "x", scope
        l._indexing_state = None
        return l

    private = lib("private")
    try:
        private._ensure_indexing_ready()
        check(private._indexing_state == "RUNNING", "photos-tolerance: private Bibliothek RUNNING wird toleriert")
    except PyiCloudServiceNotActivatedException:
        check(False, "photos-tolerance: private Bibliothek darf nicht werfen")
    try:
        lib("private")._ensure_indexing_ready_strict()
        check(False, "photos-tolerance: strikte Prüfung muss bei RUNNING werfen")
    except PyiCloudServiceNotActivatedException:
        check(True, "photos-tolerance: strikte Prüfung wirft weiterhin")
    try:
        lib("shared-library")._ensure_indexing_ready()
        check(False, "photos-tolerance: geteilte Bibliothek muss bei RUNNING werfen")
    except PyiCloudServiceNotActivatedException:
        check(True, "photos-tolerance: geteilte Bibliothek bleibt streng")


def test_photos_shared_resilience():
    """Fehler/Leere bei der geteilten Mediathek dürfen weder den privaten Sync kippen noch löschen."""
    dest = tempfile.mkdtemp(prefix="sharedres_")
    p = FakePhotoAsset("PR1", "P.JPG", content=b"p")
    url_map = dict(p._content)
    priv_dir = os.path.join(dest, "Photos", "2023", "07")

    # libraries-Zugriff wirft -> privat trotzdem ok
    api = FakeApi(photos_assets=[p], url_map=url_map, libraries_error=True)
    photos.sync_photos(api, dest, "x@example.com", include_shared=True)
    check(len(listdir(priv_dir)) == 1, "shared-Fehler: privat dennoch geladen")
    check(not os.path.isdir(os.path.join(dest, "SharedPhotos")), "shared-Fehler: kein SharedPhotos/")

    # leere geteilte Mediathek -> kein Prune (stray-Datei in SharedPhotos bleibt)
    shared_dir = os.path.join(dest, "SharedPhotos")
    os.makedirs(shared_dir, exist_ok=True)
    stray = os.path.join(shared_dir, "stray.bin")
    with open(stray, "wb") as fh:
        fh.write(b"x")
    api2 = FakeApi(photos_assets=[p], url_map=url_map, shared_assets=[])
    s = photos.sync_photos(api2, dest, "x@example.com", include_shared=True)
    check(s.deleted == 0 and os.path.exists(stray), "shared leer -> kein Löschen (Guard)")


def test_photos_open_retry():
    """Photos-Dienst kurz nicht erreichbar -> wiederholen statt sofort Fehler; Ursache loggen."""
    p = FakePhotoAsset("PO1", "O.JPG", content=b"o")
    url_map = dict(p._content)

    class FlakyApi(FakeApi):
        def __init__(self, fails, msg, **kw):
            self.fails, self.msg, self.calls = fails, msg, 0
            super().__init__(**kw)

        @property
        def photos(self):
            self.calls += 1
            if self.calls <= self.fails:
                raise RuntimeError(self.msg)
            return self._real

        @photos.setter
        def photos(self, value):
            self._real = value  # FakeApi.__init__ setzt es einmal

    waits = []
    echt = photos._sleep
    photos._sleep = waits.append
    try:
        # 2 Fehlschlaege, dann ok -> Lauf gerettet, 2 Wartezeiten 20/40
        dest = tempfile.mkdtemp(prefix="photoopen_")
        api = FlakyApi(2, "Photos service not available", photos_assets=[p], url_map=url_map)
        s = photos.sync_photos(api, dest, "x@example.com")
        check(s.errors == 0 and s.downloaded == 1, f"photos-open: gerettet (err={s.errors}, dl={s.downloaded})")
        check(waits == [20.0, 40.0], f"photos-open: Backoff 20/40 ({waits})")

        # dauerhaft weg -> nach 5 Versuchen Fehler, 5 min ueberbrueckt, nichts geloescht
        waits.clear()
        dest2 = tempfile.mkdtemp(prefix="photoopen2_")
        keep = os.path.join(dest2, "Photos", "2023", "07", "bleibt.jpg")
        os.makedirs(os.path.dirname(keep))
        with open(keep, "wb") as fh:
            fh.write(b"x")
        api2 = FlakyApi(99, "Photos service not available",  # ohne "indexing"-Ursache = echter Fehler
                        photos_assets=[p], url_map=url_map)
        s2 = photos.sync_photos(api2, dest2, "x@example.com")
        check(s2.errors == 1, f"photos-open: Dauerausfall = 1 Fehler (war {s2.errors})")
        check(api2.calls == 5, f"photos-open: 5 Versuche (waren {api2.calls})")
        check(waits == [20.0, 40.0, 80.0, 160.0], f"photos-open: ~5 min Fenster ({waits})")
        check(os.path.exists(keep) and s2.deleted == 0, "photos-open: Ausfall loescht nichts")

        # nicht-transienter Fehler -> sofort, ohne Warten
        waits.clear()
        api3 = FlakyApi(99, "ganz anderer Fehler", photos_assets=[p], url_map=url_map)
        s3 = photos.sync_photos(api3, tempfile.mkdtemp(prefix="photoopen3_"), "x@example.com")
        check(s3.errors == 1 and api3.calls == 1 and waits == [],
              f"photos-open: unbekannter Fehler ohne Retry (calls={api3.calls}, waits={waits})")
    finally:
        photos._sleep = echt


def test_photos_indexing_deferred():
    """Apple indiziert die Bibliothek: zurückstellen statt Fehler; andere Ursachen bleiben Fehler."""
    from datetime import datetime, timedelta, timezone
    p = FakePhotoAsset("PI1", "I.JPG", content=b"i")
    url_map = dict(p._content)

    class DownApi(FakeApi):
        def __init__(self, cause_msg, **kw):
            self.cause_msg = cause_msg
            super().__init__(**kw)

        @property
        def photos(self):
            try:
                raise RuntimeError(self.cause_msg)
            except RuntimeError as inner:
                raise RuntimeError("Photos service not available") from inner

        @photos.setter
        def photos(self, value):
            pass

    echt = photos._sleep
    photos._sleep = lambda d: None
    try:
        idx = "iCloud Photo Library not finished indexing. Please try again in a few minutes."
        dest = tempfile.mkdtemp(prefix="photoidx_")
        keep = os.path.join(dest, "Photos", "2023", "07", "bleibt.jpg")
        os.makedirs(os.path.dirname(keep))
        with open(keep, "wb") as fh:
            fh.write(b"x")
        s1 = photos.sync_photos(DownApi(idx, photos_assets=[p], url_map=url_map), dest, "x@example.com")
        check(s1.deferred is True and s1.errors == 0,
              f"photos-idx: zurückgestellt ohne Fehler (deferred={s1.deferred}, err={s1.errors})")
        check(os.path.exists(keep) and s1.deleted == 0, "photos-idx: nichts gelöscht")

        s2 = photos.sync_photos(DownApi("HTTP 503 vom CloudKit", photos_assets=[p], url_map=url_map),
                                tempfile.mkdtemp(prefix="photoidx2_"), "x@example.com")
        check(s2.deferred is False and s2.errors == 1,
              f"photos-idx: andere Ursache bleibt Fehler (deferred={s2.deferred}, err={s2.errors})")

        # --- Eskalation (reine Funktion) ---
        now = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)
        u = User(apple_id="esc@example.com")
        check(engine.photos_deferred_reason(u, now) is None and u.last_photos_ok == now.isoformat(),
              "photos-idx: erster Aufschub startet die 24-h-Uhr, noch kein Fehler")
        u.last_photos_ok = (now - timedelta(hours=23)).isoformat()
        check(engine.photos_deferred_reason(u, now) is None, "photos-idx: nach 23 h noch kein Fehler")
        u.last_photos_ok = (now - timedelta(hours=25)).isoformat()
        check(engine.photos_deferred_reason(u, now) is not None, "photos-idx: nach 25 h Eskalation")
        u.last_photos_ok = (now - timedelta(hours=25)).replace(tzinfo=None).isoformat()
        check(engine.photos_deferred_reason(u, now) is not None, "photos-idx: naive Zeit wird als UTC gelesen")
        u.last_photos_ok = "kaputt"
        check(engine.photos_deferred_reason(u, now) is None, "photos-idx: kaputte Zeit startet Uhr neu")

        # --- durch den echten run_user-Pfad ---
        from src.auth import session as sess, keychain
        keychain.get_password = lambda aid: "secret"
        sess.login = lambda aid, pw: sess.LoginResult(api=DownApi(idx, photos_assets=[p], url_map=url_map))
        d3 = tempfile.mkdtemp(prefix="photoidx3_")
        frisch = User(apple_id="f@example.com", sync_drive=False, sync_photos=True, dest_base_path=d3,
                      last_photos_ok=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
        st = engine.run_user(frisch)
        check(st == UserStatus.OK, f"photos-idx: run_user OK bei Aufschub < 24 h (war {st})")
        alt = User(apple_id="a@example.com", sync_drive=False, sync_photos=True, dest_base_path=d3,
                   last_photos_ok=(datetime.now(timezone.utc) - timedelta(hours=30)).isoformat())
        check(engine.run_user(alt) == UserStatus.ERROR, "photos-idx: run_user ERROR nach > 24 h")

        # sauberer Photos-Lauf setzt die Uhr zurück
        gut = FakeApi(photos_assets=[p], url_map=url_map)
        sess.login = lambda aid, pw: sess.LoginResult(api=gut)
        alt.last_photos_ok = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        check(engine.run_user(alt) == UserStatus.OK, "photos-idx: sauberer Lauf wieder OK")
        age = datetime.now(timezone.utc) - datetime.fromisoformat(alt.last_photos_ok)
        check(age < timedelta(minutes=5), f"photos-idx: last_photos_ok neu gesetzt (Alter {age})")
    finally:
        photos._sleep = echt

    rt = User.from_dict(User(apple_id="r@x", last_photos_ok="2026-10-14T10:00:00+00:00").to_dict())
    check(rt.last_photos_ok == "2026-10-14T10:00:00+00:00", "user: last_photos_ok Roundtrip")
    check(User.from_dict({"apple_id": "alt@example.com"}).last_photos_ok is None,
          "user: last_photos_ok Default None (alte JSON)")


def test_submit_2fa_sms_fallback():
    """Popup-Code und SMS-Code werden beide akzeptiert (Geräte-Route lehnt SMS-Codes ab)."""
    from src.auth import session as sess
    from pyicloud.exceptions import PyiCloudAPIResponseException, PyiCloudNoTrustedNumberAvailable

    class FakeAuth:
        def __init__(self, device_code=None, sms_code=None, sms_raises=None):
            self.device_code, self.sms_code, self.sms_raises = device_code, sms_code, sms_raises
            self.requires_2sa = True
            self.is_trusted_session = False
            self.sms_calls = 0
            self.trusted = 0

        def validate_2fa_code(self, code):
            return code == self.device_code

        def _validate_sms_code(self, code):
            self.sms_calls += 1
            if self.sms_raises:
                raise self.sms_raises
            if code != self.sms_code:
                raise PyiCloudAPIResponseException("falscher Code")

        def trust_session(self):
            self.trusted += 1
            self.requires_2sa = False
            self.is_trusted_session = True
            return True

    a = FakeAuth(device_code="111111", sms_code="222222")
    check(sess.submit_2fa_code(a, "111111") is True and a.sms_calls == 0,
          "2fa: Popup-Code geht ohne SMS-Versuch durch")

    b = FakeAuth(device_code="111111", sms_code="222222")
    check(sess.submit_2fa_code(b, "222222") is True and b.sms_calls == 1 and b.trusted >= 1,
          f"2fa: SMS-Code wird über den Fallback akzeptiert (sms_calls={b.sms_calls}, trusted={b.trusted})")

    c = FakeAuth(device_code="111111", sms_code="222222")
    check(sess.submit_2fa_code(c, "999999") is False, "2fa: falscher Code wird abgelehnt")
    check(c.trusted == 0, "2fa: falscher Code vertraut die Session nicht")

    d = FakeAuth(device_code="111111", sms_raises=PyiCloudNoTrustedNumberAvailable())
    check(sess.submit_2fa_code(d, "222222") is False, "2fa: ohne SMS-Nummer sauber abgelehnt, kein Absturz")

    class NoSms:  # pyicloud-Drift: privater Endpunkt existiert nicht mehr
        requires_2sa = True
        is_trusted_session = False
        def validate_2fa_code(self, code):
            return False
    check(sess.submit_2fa_code(NoSms(), "222222") is False, "2fa: fehlender SMS-Endpunkt wird abgefangen")


def test_mount_flap_retry():
    """Mount-Aussetzer (SMB): Schreibzugriffe warten auf den Mount und wiederholen, statt zu scheitern."""
    flaps = []
    orig = (util._atomic_write, util._mount_ok, util._mount_sleep, util._mount_down_until)
    util._mount_sleep = flaps.append
    util._mount_down_until = 0.0
    try:
        # Klassifikation
        check(util.is_mount_error(PermissionError(13, "Permission denied", "/Volumes/macmini_data")),
              "mount: EACCES auf /Volumes ist Mount-Fehler")
        check(util.is_mount_error(FileNotFoundError(2, "No such file", "/Volumes/macmini_data/x/Mail")),
              "mount: ENOENT auf /Volumes ist Mount-Fehler")
        check(not util.is_mount_error(PermissionError(13, "Permission denied", "/tmp/x")),
              "mount: gleicher Fehler außerhalb /Volumes ist keiner")
        check(not util.is_mount_error(ValueError("x")), "mount: fremde Exception ist keiner")
        check(util.mount_root("/tmp/x") is None and str(util.mount_root("/Volumes/a/b/c")) == "/Volumes/a",
              "mount: mount_root")

        # Aussetzer, der nach 2 Prüfungen vorbei ist -> Schreiben gelingt beim 2. Versuch
        zustand = {"calls": 0, "ok_after": 2, "checks": 0}
        geschrieben = []

        def flaky_write(dest, body):
            zustand["calls"] += 1
            if zustand["calls"] == 1:
                raise PermissionError(13, "Permission denied", "/Volumes/macmini_data")
            geschrieben.append(str(dest))

        def mount_ok(root):
            zustand["checks"] += 1
            return zustand["checks"] > zustand["ok_after"]

        util._atomic_write, util._mount_ok = flaky_write, mount_ok
        n = util.write_bytes(Path("/Volumes/macmini_data/iCloudSync/X/a.vcf"), b"abc")
        check(n == 3 and len(geschrieben) == 1 and zustand["calls"] == 2,
              f"mount: Schreiben nach Aussetzer gelungen (calls={zustand['calls']})")
        check(flaps == [10.0, 10.0, 5.0], f"mount: 2x Poll + Ruhepause ({flaps})")

        # Mount kommt nicht zurück -> Fehler, danach sofort aufgeben (kein Warten pro Datei)
        flaps.clear()
        util._mount_down_until = 0.0
        util._mount_ok = lambda root: False

        def always_fail(dest, body):
            raise PermissionError(13, "Permission denied", "/Volumes/macmini_data")

        util._atomic_write = always_fail
        try:
            util.write_bytes(Path("/Volumes/macmini_data/iCloudSync/X/b.vcf"), b"x")
            check(False, "mount: toter Mount muss Fehler werfen")
        except PermissionError:
            check(True, "mount: toter Mount wirft nach Wartefenster")
        check(sum(flaps) >= util.MOUNT_WAIT_MAX, f"mount: ~5 min gewartet ({sum(flaps)} s)")
        flaps.clear()
        try:
            util.write_bytes(Path("/Volumes/macmini_data/iCloudSync/X/c.vcf"), b"x")
        except PermissionError:
            pass
        check(flaps == [], f"mount: Folgeschreibzugriffe geben sofort auf ({flaps})")

        # Fehler außerhalb /Volumes: kein Warten, keine Wiederholung
        flaps.clear()
        util._mount_down_until = 0.0
        zaehler = {"n": 0}

        def local_fail(dest, body):
            zaehler["n"] += 1
            raise PermissionError(13, "Permission denied", "/tmp/foo")

        util._atomic_write = local_fail
        try:
            util.write_bytes(Path("/tmp/foo/a"), b"x")
        except PermissionError:
            pass
        check(zaehler["n"] == 1 and flaps == [], "mount: lokaler Fehler ohne Retry")

        # with_retries (Streams/Downloads): Mount-Fehler warten, dann erneut
        flaps.clear()
        util._mount_down_until = 0.0
        util._mount_ok = lambda root: True
        stufe = {"n": 0}

        def download():
            stufe["n"] += 1
            if stufe["n"] == 1:
                raise FileNotFoundError(2, "No such file", "/Volumes/macmini_data/iCloudSync/X")
            return "ok"

        check(util.with_retries(download, label="dl") == "ok" and stufe["n"] == 2,
              "mount: with_retries wiederholt Download nach Mount-Fehler")
    finally:
        util._atomic_write, util._mount_ok, util._mount_sleep, util._mount_down_until = orig


def test_describe_error_cause():
    """pyicloud versteckt den echten Grund in __cause__; das Log muss ihn zeigen."""
    try:
        try:
            raise ValueError("HTTP 503 vom CloudKit")
        except ValueError as inner:
            raise RuntimeError("Photos service not available") from inner
    except RuntimeError as outer:
        txt = util.describe_error(outer)
    check("Photos service not available" in txt and "HTTP 503 vom CloudKit" in txt,
          f"describe_error: Ursache sichtbar ({txt})")
    check(util.describe_error(RuntimeError("nur ich")) == "nur ich", "describe_error: ohne Ursache unveraendert")


# --- Contacts ---------------------------------------------------------------

def test_contacts():
    """CardDAV-Spiegel: Apples Original-vCard je Kontakt, nur .vcf (kein JSON mehr)."""
    dest = tempfile.mkdtemp(prefix="contacts_")
    cdir = os.path.join(dest, "Contacts")
    v1 = ("/42/carddavhome/card/a.vcf",
          vcard("UID-1", "Max Mustermann", "TEL;type=CELL:+49 170 1"))
    v2 = ("/42/carddavhome/card/b.vcf", vcard("UID-2", "Erika Musterfrau"))

    def lauf(dav, ziel=dest):
        contacts.requests.Session = lambda: dav          # CardDAV-Server unterschieben
        return contacts.sync_contacts("c@example.com", "app-pw", ziel)

    echt = contacts.requests.Session
    try:
        s = lauf(FakeCardDAV([v1, v2]))
        files = listdir(cdir)
        check(s.downloaded == 2, f"contacts: 2 neu (war {s.downloaded})")
        check(len(files) == 2 and all(f.endswith(".vcf") for f in files),
              f"contacts: nur .vcf, kein JSON mehr ({files})")
        vcf = [f for f in files if f.startswith("Max Mustermann")]
        check(bool(vcf), f"contacts: Dateiname aus FN ({files})")
        # Apples vCard wird UNVERAENDERT uebernommen (byte-genau)
        check(read(os.path.join(cdir, vcf[0])) == v1[1].encode("utf-8"),
              "contacts: vCard byte-genau wie von Apple")

        # 2. Lauf unveraendert -> skip
        s2 = lauf(FakeCardDAV([v1, v2]))
        check(s2.downloaded == 0 and s2.updated == 0 and s2.skipped == 2,
              f"contacts 2. Lauf skip (dl={s2.downloaded}, skip={s2.skipped})")

        # Geaenderter Inhalt -> updated (nicht downloaded)
        v1b = (v1[0], vcard("UID-1", "Max Mustermann", "TEL;type=CELL:+49 170 999"))
        s3 = lauf(FakeCardDAV([v1b, v2]))
        check(s3.updated == 1 and s3.downloaded == 0, f"contacts: Aenderung = updated ({s3.summary()})")

        # Spiegel: v2 weg -> dessen Datei wird entfernt
        s4 = lauf(FakeCardDAV([v1b]))
        check(s4.deleted == 1 and len(listdir(cdir)) == 1,
              f"contacts Spiegel: 1 entfernt (war {s4.deleted})")

        # Guard: Serverfehler beim REPORT -> Fehler, aber NICHTS geloescht
        s5 = lauf(FakeCardDAV([], report_status=500))
        check(s5.errors == 1 and s5.deleted == 0 and len(listdir(cdir)) == 1,
              "contacts Guard: Serverfehler -> kein Loeschen")

        # Guard: leere Kontaktliste -> kein Loeschen
        s6 = lauf(FakeCardDAV([]))
        check(s6.deleted == 0 and len(listdir(cdir)) == 1,
              "contacts Guard: leere Liste -> kein Loeschen")

        # Auth abgelehnt -> ContactsAuthError, nichts geloescht
        try:
            lauf(FakeCardDAV([v1b], auth_ok=False))
            check(False, "contacts: 401 muss ContactsAuthError werfen")
        except contacts.ContactsAuthError:
            check(len(listdir(cdir)) == 1, "contacts Auth-Guard: kein Loeschen bei 401")

        # Punkt im Namen darf Namensrest + Kollisions-Hash nicht abschneiden
        dest2 = tempfile.mkdtemp(prefix="contacts_dot_")
        d1 = ("/c/d1.vcf", vcard("UID-D1", "Arzt Dr. Mueller"))
        d2 = ("/c/d2.vcf", vcard("UID-D2", "Arzt Dr. Schmidt"))
        lauf(FakeCardDAV([d1, d2]), dest2)
        dfiles = sorted(listdir(os.path.join(dest2, "Contacts")))
        check(len(dfiles) == 2, f"contacts Punkt-Name: 2 Dateien statt Kollision ({dfiles})")
        check(all(f.endswith(".vcf") and "_" in f for f in dfiles),
              f"contacts Punkt-Name: voller Name + Hash erhalten ({dfiles})")

        # Kein FN -> Fallback auf N (Vorname Nachname), nicht "Kontakt"
        dest3 = tempfile.mkdtemp(prefix="contacts_nofn_")
        nofn = ("/c/x.vcf", "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:U-X\r\nN:Meier;Anna;;;\r\nEND:VCARD\r\n")
        lauf(FakeCardDAV([nofn]), dest3)
        nf = listdir(os.path.join(dest3, "Contacts"))
        check(nf and nf[0].startswith("Anna Meier_"), f"contacts: Fallback auf N ({nf})")
    finally:
        contacts.requests.Session = echt


# --- Mail -------------------------------------------------------------------

def test_mail():
    dest = tempfile.mkdtemp(prefix="maildest_")
    boxes = {
        "INBOX": {"uidv": 10, "msgs": {1: b"From: a\r\n\r\nHallo", 2: b"From: b\r\n\r\nWelt"}},
        "Archive": {"uidv": 5, "msgs": {7: b"archived"}},
        "Trash": {"uidv": 3, "msgs": {}},
    }
    use_imap(boxes)
    s = mail.sync_mail("u@icloud.com", "app-pw", dest)
    check(s.downloaded == 3, f"mail: 3 geladen (war {s.downloaded})")
    check(read(os.path.join(dest, "Mail", "INBOX", "1.eml")).endswith(b"Hallo"), "mail INBOX/1.eml Inhalt")
    check(os.path.exists(os.path.join(dest, "Mail", "Archive", "7.eml")), "mail Archive/7.eml")
    # readonly + PEEK
    inst = FakeIMAP.instances[0]
    check(all(ro for _n, ro in inst.selected_readonly), "mail: select readonly=True")
    check(all("PEEK" in spec for spec in inst.fetch_specs), "mail: BODY.PEEK[] genutzt (ungelesen)")

    # 2. Lauf -> skip
    use_imap(boxes)
    s2 = mail.sync_mail("u@icloud.com", "app-pw", dest)
    check(s2.downloaded == 0 and s2.skipped == 3, f"mail 2. Lauf skip (dl={s2.downloaded}, skip={s2.skipped})")

    # Move/Delete: INBOX-Mail 2 -> Trash (neue UID); Spiegel zieht nach
    boxes2 = {
        "INBOX": {"uidv": 10, "msgs": {1: b"From: a\r\n\r\nHallo"}},
        "Archive": {"uidv": 5, "msgs": {7: b"archived"}},
        "Trash": {"uidv": 3, "msgs": {9: b"From: b\r\n\r\nWelt"}},
    }
    use_imap(boxes2)
    s3 = mail.sync_mail("u@icloud.com", "app-pw", dest)
    check(not os.path.exists(os.path.join(dest, "Mail", "INBOX", "2.eml")), "mail Move: INBOX/2.eml weg")
    check(os.path.exists(os.path.join(dest, "Mail", "Trash", "9.eml")), "mail Move: Trash/9.eml da")
    check(s3.deleted == 1 and s3.downloaded == 1, f"mail Move: 1 weg/1 neu (del={s3.deleted}, dl={s3.downloaded})")

    # UIDVALIDITY-Wechsel -> Ordner-Resync (stale Datei verschwindet)
    stale = os.path.join(dest, "Mail", "Archive", "999.eml")
    with open(stale, "wb") as fh:
        fh.write(b"stale")
    boxes3 = dict(boxes2)
    boxes3["Archive"] = {"uidv": 6, "msgs": {7: b"archived"}}  # uidv 5 -> 6
    use_imap(boxes3)
    mail.sync_mail("u@icloud.com", "app-pw", dest)
    check(not os.path.exists(stale), "mail UIDVALIDITY-Wechsel: stale Datei weg")
    check(read(os.path.join(dest, "Mail", "Archive", ".uidvalidity")) == b"6", "mail .uidvalidity aktualisiert")

    # Auth-Fehler -> MailAuthError
    use_imap(boxes2)
    try:
        mail.sync_mail("u@icloud.com", "wrong", dest)
        check(False, "mail: falsches PW hätte MailAuthError werfen müssen")
    except mail.MailAuthError:
        check(True, "mail: falsches PW -> MailAuthError")

    # Guard: SEARCH-Fehler in einem Ordner -> NICHTS löschen
    guard_extra = os.path.join(dest, "Mail", "INBOX", "1.eml")  # existiert
    boxes4 = {
        "INBOX": {"uidv": 10, "msgs": {}},   # leer -> würde 1.eml löschen, wenn nicht geguardet
        "Archive": {"uidv": 6, "msgs": {7: b"archived"}},
    }
    use_imap(boxes4, search_fail={"Archive"})
    s5 = mail.sync_mail("u@icloud.com", "app-pw", dest)
    check(s5.deleted == 0 and os.path.exists(guard_extra), "mail Guard: SEARCH-Fehler -> kein Löschen")


# --- Engine -----------------------------------------------------------------

def test_engine_all_services():
    dest = tempfile.mkdtemp(prefix="enginedest_")
    a = FakePhotoAsset("E1", "P.JPG", content=b"x")
    f1 = FakeDriveNode("d.txt", "file", size=3, content=b"abc")
    api = FakeApi(drive_service=FakeDriveService([f1]), photos_assets=[a], url_map=dict(a._content))

    from src.auth import session as sess, keychain
    keychain.get_password = lambda aid: "secret"
    keychain.get_mail_password = lambda aid: "app-pw"
    sess.login = lambda aid, pw: sess.LoginResult(api=api)
    use_imap({"INBOX": {"uidv": 1, "msgs": {1: b"hi"}}})

    user = User(apple_id="e@example.com", sync_drive=True, sync_photos=True,
                sync_mail=True, dest_base_path=dest)
    events = []
    status = engine.run_user(user, progress_cb=lambda aid, ph, c: events.append(ph))
    check(status == UserStatus.OK, f"engine: OK (war {status})")
    check({"drive", "photos", "mail"} <= set(events), f"engine: alle Phasen gemeldet ({set(events)})")
    check(os.path.exists(os.path.join(dest, "Drive", "d.txt")), "engine: Drive-Datei")
    check(os.path.exists(os.path.join(dest, "Mail", "INBOX", "1.eml")), "engine: Mail-Datei")


# --- Notizen -----------------------------------------------------------------

class NotesError(Exception):
    """Gleicher Klassenname wie pyicloud.services.notes.service.NotesError (Erkennung per Name)."""


class NoteLockedError(NotesError):
    pass


class FakeNoteSummary:
    def __init__(self, nid, title, folder="Notes", modified=1, deleted=False, locked=False):
        self.id, self.title, self.folder_name = nid, title, folder
        self.modified_at = datetime(2026, 1, modified, tzinfo=timezone.utc)
        self.is_deleted, self.is_locked = deleted, locked


class FakeNotesService:
    def __init__(self, items, broken=(), unreadable=()):
        self.items, self.broken, self.unreadable = items, set(broken), set(unreadable)
        self.exported = []
        self.list_fails = False

    def iter_all(self, since=None):
        if self.list_fails:
            raise RuntimeError("Apple down")
        return iter(list(self.items))

    def export_note(self, note_id, output_dir):
        if note_id in self.broken:
            raise RuntimeError("Netz weg")
        if note_id in self.unreadable:
            raise NotesError(f"Failed to export note: {note_id}")
        self.exported.append(note_id)
        os.makedirs(os.path.join(output_dir, "assets", note_id), exist_ok=True)
        with open(os.path.join(output_dir, "Titel.html"), "w") as fh:
            fh.write(f"<p>{note_id}</p>")
        with open(os.path.join(output_dir, "assets", note_id, "bild.png"), "wb") as fh:
            fh.write(b"png")
        return os.path.join(output_dir, "Titel.html")


class FakeNotesApi:
    def __init__(self, service):
        self.notes = service


def _note_files(dest):
    root = Path(dest) / "Notes"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_notes():
    dest = tempfile.mkdtemp(prefix="notes_")
    items = [FakeNoteSummary("N1", "Einkauf", "Familie"),
             FakeNoteSummary("N2", "Idee/Plan", "Notes"),
             FakeNoteSummary("N3", "Weg", "Recently Deleted", deleted=True)]
    svc = FakeNotesService(items)
    st = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st.downloaded == 2 and st.errors == 0, f"notes: 2 neu, gelöschte übersprungen ({st.summary()})")
    files = _note_files(dest)
    check(any(f.startswith("Familie/Einkauf_") and f.endswith("Titel.html") for f in files),
          f"notes: HTML im Ordner/Titel-Schema ({files})")
    check(any("assets/N1/bild.png" in f for f in files), "notes: Assets neben dem HTML")
    check(not any("Weg" in f for f in files), "notes: gelöschte Notiz nicht gesichert")
    check(any("Idee_Plan_" in f for f in files), "notes: Slash im Titel entschärft")

    # 2. Lauf: unverändert -> kein Export
    svc.exported.clear()
    st2 = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st2.skipped == 2 and not svc.exported and st2.deleted == 0, f"notes: 2. Lauf unverändert ({st2.summary()})")

    # Änderung -> neu exportiert, nur diese
    items[0] = FakeNoteSummary("N1", "Einkauf", "Familie", modified=5)
    st3 = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st3.updated == 1 and svc.exported == ["N1"], f"notes: nur geänderte Notiz neu ({st3.summary()})")

    # Umbenennen -> alte Kopie weg (Spiegel)
    items[0] = FakeNoteSummary("N1", "Einkauf neu", "Familie", modified=6)
    notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    files = _note_files(dest)
    check(not any("Einkauf_" in f for f in files) and any("Einkauf neu_" in f for f in files),
          "notes: Umbenennung ersetzt alte Kopie")

    # Serverseitig gelöscht -> lokal entfernt
    del items[1]
    st4 = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st4.deleted >= 1 and not any("Idee_Plan" in f for f in _note_files(dest)),
          "notes: serverseitig gelöschte Notiz wird entfernt")


def test_notes_guards():
    dest = tempfile.mkdtemp(prefix="notes_guard_")
    items = [FakeNoteSummary("N1", "Eins"), FakeNoteSummary("N2", "Zwei"),
             FakeNoteSummary("N3", "Drei", locked=True)]
    svc = FakeNotesService(items)
    notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    before = _note_files(dest)
    check(len(before) == 6, f"notes-guard: 2 Notizen je HTML+Asset+Marker ({before})")

    # Listing schlägt fehl -> nichts löschen
    svc.list_fails = True
    st = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st.errors == 1 and _note_files(dest) == before, "notes-guard: Listing-Fehler löscht nichts")
    svc.list_fails = False

    # Leere Liste -> nichts löschen
    svc.items = []
    st = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(_note_files(dest) == before and st.deleted == 0, "notes-guard: leere Liste löscht nichts")
    svc.items = items

    # Export-Fehler einer Notiz -> Fehler, vorhandene Kopie bleibt, kein Prune
    items[0] = FakeNoteSummary("N1", "Eins", modified=9)
    del items[1]
    svc.broken = {"N1"}
    st = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st.errors == 1 and st.deleted == 0 and _note_files(dest) == before,
          f"notes-guard: Einzelfehler -> Kopie bleibt, kein Prune ({st.summary()})")
    svc.broken = set()

    # Nicht exportierbare Notiz ist kein Fehler und blockiert den Prune nicht
    svc.unreadable = {"N1"}
    items.append(FakeNoteSummary("N4", "Vier"))
    st = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st.errors == 0 and st.unreadable == 1, f"notes-guard: unlesbare Notiz zählt, kein Fehler ({st.summary()})")
    check(any("Eins_" in f for f in _note_files(dest)), "notes-guard: unlesbare Notiz behält alte Kopie")
    check(not any("Zwei_" in f for f in _note_files(dest)), "notes-guard: sonst wird weiter gespiegelt")

    # Gesperrte Notiz: nie gelöscht, wird nur gezählt
    st = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st.locked == 1, "notes-guard: gesperrte Notiz gezählt")


def test_notes_engine():
    """sync_notes braucht den Web-Login und läuft in der Engine mit."""
    u = User(apple_id="n@example.com", sync_drive=False, sync_photos=False, sync_notes=True)
    check(engine.needs_web_login(u) is True, "notes: needs_web_login True")
    d = User.from_dict(User(apple_id="n@example.com", sync_notes=True).to_dict())
    check(d.sync_notes is True and User.from_dict({"apple_id": "o@example.com"}).sync_notes is False,
          "notes: sync_notes überlebt Roundtrip, Default aus")

    dest = tempfile.mkdtemp(prefix="notes_engine_")
    from src.auth import session as sess, keychain
    keychain.get_password = lambda aid: "secret"
    sess.login = lambda aid, pw: sess.LoginResult(
        api=FakeNotesApi(FakeNotesService([FakeNoteSummary("N1", "Eins")])))
    u.dest_base_path = dest
    events = []
    status = engine.run_user(u, progress_cb=lambda aid, ph, c: events.append(ph))
    check(status == UserStatus.OK, f"notes-engine: OK (war {status})")
    check("notes" in events, f"notes-engine: Phase gemeldet ({set(events)})")
    check(any("Eins_" in f for f in _note_files(dest)), "notes-engine: Notiz gesichert")


# --- Kalender (CalDAV) --------------------------------------------------------

class FakeCalDAV:
    """Minimaler CalDAV-Server. ``cals`` = [(ordner, name, typen, komponente, [(href, ics)])];
    ``typen`` z. B. "" / "shared" / "shared-owner"; ``fail`` = Ordner, dessen REPORT mit 500 scheitert."""

    def __init__(self, cals, auth_ok=True, fail=()):
        self.cals, self.auth_ok, self.fail = cals, auth_ok, set(fail)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def request(self, method, url, data=None, headers=None, auth=None, timeout=None):
        if not self.auth_ok:
            return FakeDavResponse(401, "")
        if method == "REPORT":
            for ordner, _n, _t, _c, items in self.cals:
                if url.rstrip("/").endswith("/" + ordner):
                    if ordner in self.fail:
                        return FakeDavResponse(500, "")
                    teile = []
                    for href, ics in items:
                        esc = (ics.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                                  .replace("\r", "&#13;"))
                        teile.append('<response><href>%s</href><propstat><prop>'
                                     '<calendar-data xmlns="urn:ietf:params:xml:ns:caldav">%s</calendar-data>'
                                     '</prop></propstat></response>' % (href, esc))
                    return FakeDavResponse(207, '<multistatus xmlns="DAV:">%s</multistatus>' % "".join(teile))
            return FakeDavResponse(404, "")
        if url.endswith("caldav.icloud.com/"):
            return FakeDavResponse(207,
                '<multistatus xmlns="DAV:"><response><href>/</href><propstat><prop>'
                '<current-user-principal><href>/7/principal/</href></current-user-principal>'
                '</prop></propstat></response></multistatus>')
        if url.endswith("/principal/"):
            return FakeDavResponse(207,
                '<multistatus xmlns="DAV:"><response><href>/7/principal/</href><propstat><prop>'
                '<calendar-home-set xmlns="urn:ietf:params:xml:ns:caldav">'
                '<href xmlns="DAV:">https://p1-caldav.icloud.com/7/calendars/</href>'
                '</calendar-home-set></prop></propstat></response></multistatus>')
        teile = ['<response><href>/7/calendars/</href><propstat><prop><resourcetype><collection/>'
                 '</resourcetype></prop></propstat></response>',
                 '<response><href>/7/calendars/inbox/</href><propstat><prop><resourcetype><collection/>'
                 '</resourcetype></prop></propstat></response>']
        for ordner, name, typ, komp, _items in self.cals:
            extra = '<%s/>' % typ if typ else ""
            teile.append('<response><href>/7/calendars/%s/</href><propstat><prop><resourcetype><collection/>'
                         '<calendar xmlns="urn:ietf:params:xml:ns:caldav"/>%s</resourcetype>'
                         '<displayname>%s</displayname>'
                         '<supported-calendar-component-set xmlns="urn:ietf:params:xml:ns:caldav">'
                         '<comp name="%s"/></supported-calendar-component-set></prop></propstat></response>'
                         % (ordner, extra, name, komp))
        return FakeDavResponse(207, '<multistatus xmlns="DAV:">%s</multistatus>' % "".join(teile))


def ics(uid, summary, extra=""):
    zeilen = ["BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", "UID:%s" % uid, "SUMMARY:%s" % summary]
    if extra:
        zeilen.append(extra)
    zeilen += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(zeilen) + "\r\n"


def test_calendars():
    dest = tempfile.mkdtemp(prefix="cal_")
    root = os.path.join(dest, "Calendars")
    e1 = ("/7/calendars/priv/a.ics", ics("U1", "Zahnarzt"))
    e2 = ("/7/calendars/priv/b.ics", ics("U2", "Urlaub/Italien"))
    fam = ("/7/calendars/fam/c.ics", ics("U3", "Familienfeier"))
    todo = ("/7/calendars/todo/d.ics", "BEGIN:VCALENDAR\r\nBEGIN:VTODO\r\nUID:U4\r\nSUMMARY:Milch\r\n"
                                         "END:VTODO\r\nEND:VCALENDAR\r\n")
    geteilt = ("/7/calendars/fremd/e.ics", ics("U5", "Fremdtermin"))

    def cals(priv=(e1, e2)):
        return [("priv", "Privat", "", "VEVENT", list(priv)),
                ("fam", "Familie", "shared-owner", "VEVENT", [fam]),
                ("todo", "Aufgaben", "", "VTODO", [todo]),
                ("fremd", "Fremder Kalender", "shared", "VEVENT", [geteilt])]

    def lauf(dav):
        calendars.requests.Session = lambda: dav
        return calendars.sync_calendars("c@example.com", "app-pw", dest)

    def alle():
        return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*") if p.is_file())

    echt = calendars.requests.Session
    try:
        s = lauf(FakeCalDAV(cals()))
        files = alle()
        check(s.downloaded == 4 and s.calendars == 3 and s.shared_skipped == 1 and s.errors == 0,
              f"calendars: 4 Termine, 3 Kalender, 1 geteilter übersprungen ({s.summary()})")
        check(not any("Fremd" in f for f in files), "calendars: mit dem Account geteilter Kalender nicht gesichert")
        check(any(f.startswith("Familie_") for f in files), "calendars: shared-owner wird gesichert")
        check(any("Zahnarzt_" in f and f.endswith(".ics") for f in files), f"calendars: Titel im Dateinamen ({files})")
        check(any("Urlaub_Italien_" in f for f in files), "calendars: Slash im Titel entschärft")
        f1 = [f for f in files if "Zahnarzt_" in f][0]
        check((Path(root) / f1).read_bytes() == e1[1].encode("utf-8"), "calendars: ICS byte-genau wie von Apple")

        s2 = lauf(FakeCalDAV(cals()))
        check(s2.skipped == 4 and s2.downloaded == 0 and s2.updated == 0 and s2.deleted == 0,
              f"calendars: 2. Lauf unverändert ({s2.summary()})")

        e1b = (e1[0], ics("U1", "Zahnarzt", "LOCATION:Praxis"))
        s3 = lauf(FakeCalDAV(cals((e1b, e2))))
        check(s3.updated == 1 and s3.downloaded == 0, f"calendars: Änderung = updated ({s3.summary()})")

        s4 = lauf(FakeCalDAV(cals((e1b,))))
        check(s4.deleted == 1 and not any("Urlaub" in f for f in alle()),
              f"calendars: serverseitig gelöschter Termin wird entfernt ({s4.summary()})")
        n = len(alle())

        s5 = lauf(FakeCalDAV(cals(), fail=("priv",)))
        check(s5.errors == 1 and s5.deleted == 0 and len(alle()) == n,
              f"calendars Guard: Fehler bei einem Kalender -> nichts gelöscht ({s5.summary()})")

        s6 = lauf(FakeCalDAV(cals(priv=())))
        check(s6.deleted == 0 and len(alle()) == n and s6.errors == 0,
              f"calendars Guard: plötzlich leerer Kalender -> Kopie bleibt ({s6.summary()})")

        try:
            lauf(FakeCalDAV(cals(), auth_ok=False))
            check(False, "calendars: 401 muss CalendarAuthError werfen")
        except calendars.CalendarAuthError:
            check(len(alle()) == n, "calendars Auth-Guard: kein Löschen bei 401")
    finally:
        calendars.requests.Session = echt


def test_calendars_engine():
    u = User(apple_id="k@example.com", sync_drive=False, sync_photos=False, sync_calendars=True)
    check(engine.needs_web_login(u) is False, "calendars: braucht keinen Web-Login")
    check(User.from_dict(u.to_dict()).sync_calendars is True
          and User.from_dict({"apple_id": "o@example.com"}).sync_calendars is False,
          "calendars: sync_calendars überlebt Roundtrip, Default aus")
    dest = tempfile.mkdtemp(prefix="cal_engine_")
    u.dest_base_path = dest
    from src.auth import keychain
    keychain.get_mail_password = lambda aid: "app-pw"
    calendars.requests.Session = lambda: FakeCalDAV([("priv", "Privat", "", "VEVENT",
                                                      [("/7/calendars/priv/a.ics", ics("U1", "Termin"))])])
    events = []
    status = engine.run_user(u, progress_cb=lambda aid, ph, c: events.append(ph))
    check(status == UserStatus.OK, f"calendars-engine: OK (war {status})")
    check("calendars" in events, f"calendars-engine: Phase gemeldet ({set(events)})")
    check(any(Path(dest, "Calendars").rglob("Termin_*.ics")), "calendars-engine: Termin gesichert")


def test_service_ok_und_veraltet():
    """Je Dienst wird der letzte fehlerfreie Lauf gemerkt; >48 h alt -> Fehlergrund."""
    from datetime import timedelta
    from src.auth import session as sess, keychain
    dest = tempfile.mkdtemp(prefix="svcok_")
    keychain.get_mail_password = lambda aid: "app-pw"
    calendars.requests.Session = lambda: FakeCalDAV([("priv", "P", "", "VEVENT",
                                                      [("/7/calendars/priv/a.ics", ics("U1", "T"))])])
    u = User(apple_id="s@example.com", sync_drive=False, sync_photos=False, sync_calendars=True,
             dest_base_path=dest)
    check(engine.run_user(u) == UserStatus.OK, "service_ok: Lauf ok")
    check("calendars" in u.service_ok, f"service_ok: Kalender als fehlerfrei vermerkt ({u.service_ok})")
    check(User.from_dict(u.to_dict()).service_ok == u.service_ok, "service_ok: Roundtrip")

    now = datetime.now(timezone.utc)
    check(engine.stale_services(u, now) == [], "service_ok: frisch -> nicht veraltet")
    check(engine.stale_services(u, now + timedelta(hours=49)) == ["Kalender"], "service_ok: >48 h -> veraltet")
    u.sync_mail = True
    check(engine.stale_services(u, now + timedelta(hours=49)) == ["Kalender"],
          "service_ok: neu aktivierter Dienst ohne Erfolg zählt nicht als veraltet")

    # Veraltet + Lauf mit Fehler -> Grund enthält den Hinweis, Status ERROR
    u2 = User(apple_id="t@example.com", sync_drive=False, sync_photos=False, sync_calendars=True,
              dest_base_path=dest)
    u2.service_ok = {"calendars": (now - timedelta(hours=60)).isoformat()}
    calendars.requests.Session = lambda: FakeCalDAV([], auth_ok=False)
    from src.config.users import UsersStore
    store = UsersStore()
    store.add(u2)
    st = engine.run_user(u2, store)
    u2 = store.get("t@example.com")
    check(st == UserStatus.ERROR, f"service_ok: Fehlerlauf -> ERROR (war {st})")
    check(u2.service_ok["calendars"] == (now - timedelta(hours=60)).isoformat(),
          "service_ok: Fehlerlauf überschreibt den Erfolgszeitpunkt nicht")
    check("Kalender" in (u2.last_error or "") and "48 h" in (u2.last_error or ""),
          f"service_ok: veralteter Dienst im Grund ({u2.last_error})")
    # Web-Dienste werden bei Re-Auth nicht doppelt gemeldet
    u3 = User(apple_id="w@example.com", sync_drive=True, sync_photos=False, dest_base_path=dest)
    u3.service_ok = {"drive": (now - timedelta(hours=80)).isoformat()}
    check(engine.stale_services(u3, now) == ["Drive"], "service_ok: Drive veraltet")
    check(engine.stale_services(u3, now, skip_web=True) == [], "service_ok: skip_web blendet Web-Dienste aus")


# --- Erinnerungen --------------------------------------------------------------

class FakeRem:
    def __init__(self, rid, title, completed=False, desc="", deleted=False, all_day=False):
        self.id, self.title, self.completed, self.desc = rid, title, completed, desc
        self.deleted, self.all_day = deleted, all_day
        self.due_date = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
        self.completed_date = datetime(2026, 12, 1, tzinfo=timezone.utc) if completed else None
        self.start_date = None
        self.priority = 5
        self.parent_reminder_id = None
        self.created = self.modified = datetime(2026, 11, 1, tzinfo=timezone.utc)

    def model_dump(self, mode="json"):
        return {"id": self.id, "title": self.title, "completed": self.completed, "desc": self.desc}


class FakeRemResult:
    def __init__(self, items):
        self.reminders = items

    def model_dump(self, mode="json"):
        return {"reminders": [r.model_dump() for r in self.reminders], "alarms": {}}


class FakeRemList:
    def __init__(self, lid, title):
        self.id, self.title, self.color = lid, title, None


class RemindersApiError(Exception):
    def __init__(self, msg, payload=None):
        super().__init__(msg)
        self.payload = payload


class FakeRemindersService:
    def __init__(self, data, fail=(), lists_error=None):
        self.data, self.fail, self.lists_error = data, set(fail), lists_error  # data: {lid: (titel, [FakeRem])}

    def lists(self):
        if self.lists_error:
            raise self.lists_error
        return iter([FakeRemList(lid, t) for lid, (t, _i) in self.data.items()])

    def list_reminders(self, lid, include_completed=False, results_limit=200):
        if lid in self.fail:
            raise RuntimeError("kaputt")
        return FakeRemResult(self.data[lid][1])


class FakeRemApi:
    def __init__(self, svc):
        self.reminders = svc


def test_reminders():
    dest = tempfile.mkdtemp(prefix="rem_")
    root = Path(dest) / "Reminders"

    def alle():
        return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []

    a = FakeRem("R1", "Milch, Eier; Brot", desc="2 Liter\nbio")
    b = FakeRem("R2", "Erledigt", completed=True)
    c = FakeRem("R3", "Geloescht", deleted=True)
    data = {"L1": ("Einkauf", [a, b, c]), "L2": ("Arbeit/Büro", [FakeRem("R4", "Mail")])}
    svc = FakeRemindersService(data)
    st = reminders.sync_reminders(FakeRemApi(svc), dest, "x@example.com")
    check(st.lists == 2 and st.reminders == 3 and st.written == 4 and st.errors == 0,
          f"reminders: 2 Listen, 3 Erinnerungen (gelöschte ausgenommen) ({st.summary()})")
    files = alle()
    check(any(f.startswith("Einkauf_") and f.endswith("Erinnerungen.json") for f in files)
          and any(f.startswith("Arbeit_Büro_") and f.endswith("Erinnerungen.ics") for f in files),
          f"reminders: Ordner je Liste mit JSON+ICS ({files})")
    ics_txt = (root / [f for f in files if f.startswith("Einkauf_") and f.endswith(".ics")][0]).read_text()
    check(ics_txt.count("BEGIN:VTODO") == 2 and "STATUS:COMPLETED" in ics_txt
          and "SUMMARY:Milch\\, Eier\\; Brot" in ics_txt and "DESCRIPTION:2 Liter\\nbio" in ics_txt,
          "reminders: VTODO mit Escaping, Status und Notiz")
    check("Geloescht" not in ics_txt, "reminders: gelöschte Erinnerung nicht im ICS")

    st2 = reminders.sync_reminders(FakeRemApi(svc), dest, "x@example.com")
    check(st2.written == 0 and st2.skipped == 4 and st2.deleted == 0, f"reminders: 2. Lauf unverändert ({st2.summary()})")

    a.title = "Milch neu"
    st3 = reminders.sync_reminders(FakeRemApi(svc), dest, "x@example.com")
    check(st3.written == 2, f"reminders: Änderung schreibt JSON+ICS der Liste neu ({st3.summary()})")

    # Fehler bei einer Liste -> Kopie bleibt, kein Prune
    del data["L2"]
    svc.fail = {"L1"}
    n = len(alle())
    st4 = reminders.sync_reminders(FakeRemApi(svc), dest, "x@example.com")
    check(st4.errors == 1 and st4.deleted == 0 and len(alle()) == n,
          f"reminders Guard: Listenfehler -> nichts gelöscht ({st4.summary()})")
    svc.fail = set()

    # Plötzlich leere Liste -> Kopie bleibt
    data["L1"] = ("Einkauf", [])
    st5 = reminders.sync_reminders(FakeRemApi(svc), dest, "x@example.com")
    check(any(f.startswith("Einkauf_") and f.endswith(".json") for f in alle())
          and not any("Arbeit" in f for f in alle()) and st5.deleted == 2,
          f"reminders Guard: plötzlich leere Liste bleibt, serverseitig entfernte Liste geht ({st5.summary()})")

    # Liste wieder gefüllt -> unverändert weitergeführt
    data["L1"] = ("Einkauf", [a])
    st6 = reminders.sync_reminders(FakeRemApi(svc), dest, "x@example.com")
    check(st6.errors == 0 and st6.deleted == 0 and any("Einkauf_" in f for f in alle()),
          f"reminders: gefüllte Liste wird normal gesichert ({st6.summary()})")

    # Listing-Fehler -> Fehler, nichts gelöscht
    svc.lists_error = RuntimeError("Apple down")
    st7 = reminders.sync_reminders(FakeRemApi(svc), dest, "x@example.com")
    check(st7.errors == 1 and st7.deleted == 0, "reminders Guard: Listing-Fehler löscht nichts")

    # Account ohne Erinnerungen (ZONE_NOT_FOUND) -> kein Fehler, nichts gelöscht
    svc.lists_error = RemindersApiError("Changes response validation failed",
                                        payload={"zones": [{"serverErrorCode": "ZONE_NOT_FOUND"}]})
    before = alle()
    st8 = reminders.sync_reminders(FakeRemApi(svc), dest, "x@example.com")
    check(st8.errors == 0 and st8.no_zone and alle() == before,
          f"reminders: ZONE_NOT_FOUND ist kein Fehler und löscht nichts ({st8.summary()})")


def test_reminders_engine():
    u = User(apple_id="r@example.com", sync_drive=False, sync_photos=False, sync_reminders=True)
    check(engine.needs_web_login(u) is True, "reminders: braucht Web-Login")
    check(User.from_dict(u.to_dict()).sync_reminders is True
          and User.from_dict({"apple_id": "o@example.com"}).sync_reminders is False,
          "reminders: sync_reminders überlebt Roundtrip, Default aus")
    dest = tempfile.mkdtemp(prefix="rem_engine_")
    u.dest_base_path = dest
    from src.auth import session as sess, keychain
    keychain.get_password = lambda aid: "secret"
    svc = FakeRemindersService({"L1": ("Liste", [FakeRem("R1", "Eins")])})
    sess.login = lambda aid, pw: sess.LoginResult(api=FakeRemApi(svc))
    events = []
    status = engine.run_user(u, progress_cb=lambda aid, ph, c: events.append(ph))
    check(status == UserStatus.OK, f"reminders-engine: OK (war {status})")
    check("reminders" in events and "reminders" in u.service_ok, "reminders-engine: Phase + service_ok")


def test_notes_heilt_luecken():
    """Fehlt von einer Notiz nur das HTML/ein Anhang (Marker noch da), wird sie neu gesichert."""
    dest = tempfile.mkdtemp(prefix="notes_heal_")
    svc = FakeNotesService([FakeNoteSummary("N1", "Eins"), FakeNoteSummary("N2", "Zwei")])
    notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    root = Path(dest) / "Notes"
    html = next(root.rglob("Eins_*/Titel.html"))
    asset = next(root.rglob("Zwei_*/assets/N2/bild.png"))
    html.unlink(); asset.unlink()
    svc.exported.clear()
    st = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(html.exists() and asset.exists(), "notes-heal: fehlendes HTML und fehlender Anhang wiederhergestellt")
    check(sorted(svc.exported) == ["N1", "N2"] and st.updated == 2, f"notes-heal: beide neu exportiert ({st.summary()})")
    svc.exported.clear()
    st = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st.skipped == 2 and not svc.exported, "notes-heal: danach wieder unverändert (kein Dauer-Export)")
    # Alter Marker (nur Zeitstempel) bleibt gültig, solange ein HTML da ist
    m = next(root.rglob("Eins_*/.modified"))
    m.write_text(m.read_text().split("\n")[0])
    svc.exported.clear()
    st = notes.sync_notes(FakeNotesApi(svc), dest, "x@example.com")
    check(st.skipped == 2 and not svc.exported, "notes-heal: alter Marker (nur Zeit) bleibt kompatibel")


def test_needs_web_login():
    """Nur Drive/Photos brauchen den 2FA-pflichtigen Web-Login; Contacts/Mail nicht."""
    only_contacts_mail = User(apple_id="a@example.com", sync_drive=False, sync_photos=False,
                              sync_contacts=True, sync_mail=True)
    check(engine.needs_web_login(only_contacts_mail) is False,
          "needs_web_login: False ohne Drive/Photos")

    with_drive = User(apple_id="b@example.com", sync_drive=True, sync_photos=False)
    check(engine.needs_web_login(with_drive) is True, "needs_web_login: True mit Drive")

    with_photos = User(apple_id="c@example.com", sync_drive=False, sync_photos=True)
    check(engine.needs_web_login(with_photos) is True, "needs_web_login: True mit Photos")

    nothing = User(apple_id="d@example.com", sync_drive=False, sync_photos=False,
                   sync_contacts=False, sync_mail=False)
    check(engine.needs_web_login(nothing) is False, "needs_web_login: False ganz ohne Dienste")


def test_engine_mail_independent_of_web():
    """Mail läuft, auch wenn die Web-Session 2FA braucht."""
    dest = tempfile.mkdtemp(prefix="engineindep_")
    from src.auth import session as sess, keychain
    keychain.get_password = lambda aid: "secret"
    keychain.get_mail_password = lambda aid: "app-pw"
    sess.login = lambda aid, pw: sess.LoginResult(needs_2fa=True)  # Web braucht Re-Auth
    use_imap({"INBOX": {"uidv": 1, "msgs": {1: b"hi"}}})

    user = User(apple_id="x@example.com", sync_drive=True, sync_mail=True, dest_base_path=dest)
    status = engine.run_user(user)
    check(os.path.exists(os.path.join(dest, "Mail", "INBOX", "1.eml")),
          "engine: Mail trotz Web-Re-Auth gesichert")
    check(status == UserStatus.NEEDS_REAUTH, f"engine: Status NEEDS_REAUTH bei Web-2FA (war {status})")


def test_engine_mount_missing():
    bad = User(apple_id="m@example.com", dest_base_path="/nope/missing", sync_mail=True)
    check(engine.run_user(bad) == UserStatus.ERROR, "engine: fehlender Mount -> ERROR")


def test_engine_records_last_error():
    """Fehlschlag schreibt einen Klartext-Grund in user.last_error (für Menü/Notification)."""
    from src.config.users import UsersStore

    store = UsersStore()
    u = User(apple_id="err@example.com", dest_base_path="/nope/missing", sync_mail=True)
    store.add(u)
    status = engine.run_user(u, store)
    got = store.get("err@example.com")
    check(status == UserStatus.ERROR, f"engine: ERROR bei fehlendem Mount (war {status})")
    check(got.last_error and "gemountet" in got.last_error,
          f"engine: last_error nennt den Grund (war {got.last_error!r})")


def test_engine_clears_last_error_on_success():
    """Ein erfolgreicher Lauf löscht einen zuvor gesetzten Fehlergrund."""
    from src.auth import session as sess, keychain
    from src.config.users import UsersStore

    dest = tempfile.mkdtemp(prefix="engineok_")
    a = FakePhotoAsset("Z1", "P.JPG", content=b"x")
    f1 = FakeDriveNode("d.txt", "file", size=3, content=b"abc")
    api = FakeApi(drive_service=FakeDriveService([f1]), photos_assets=[a], url_map=dict(a._content))
    keychain.get_password = lambda aid: "secret"
    keychain.get_mail_password = lambda aid: "app-pw"
    sess.login = lambda aid, pw: sess.LoginResult(api=api)
    use_imap({"INBOX": {"uidv": 1, "msgs": {1: b"hi"}}})

    store = UsersStore()
    u = User(apple_id="ok2@example.com", sync_drive=True, sync_photos=True,
             sync_mail=True, dest_base_path=dest)
    store.add(u)
    store.set_status(u.apple_id, UserStatus.ERROR, last_error="alter Fehler")
    status = engine.run_user(u, store)
    check(status == UserStatus.OK, f"engine: OK bei Erfolg (war {status})")
    check(store.get(u.apple_id).last_error is None, "engine: last_error bei Erfolg gelöscht")


def test_user_last_error_roundtrip():
    """last_error überlebt to_dict/from_dict; alte JSON ohne Feld -> None."""
    u = User(apple_id="r@example.com", last_error="kaputt")
    d = u.to_dict()
    check(d.get("last_error") == "kaputt", "user: last_error in to_dict")
    check(User.from_dict(d).last_error == "kaputt", "user: last_error aus from_dict")
    check(User.from_dict({"apple_id": "old@example.com"}).last_error is None,
          "user: fehlendes last_error -> None")
    # sync_shared_photos: Roundtrip + Default + alte JSON
    check(User.from_dict(User(apple_id="s@x", sync_shared_photos=True).to_dict()).sync_shared_photos is True,
          "user: sync_shared_photos Roundtrip")
    check(User.from_dict({"apple_id": "old@example.com"}).sync_shared_photos is False,
          "user: sync_shared_photos Default False (alte JSON)")
    # drive_excludes: Roundtrip + Default + alte JSON
    check(User.from_dict(User(apple_id="d@x", drive_excludes=["Geteilt"]).to_dict()).drive_excludes == ["Geteilt"],
          "user: drive_excludes Roundtrip")
    check(User.from_dict({"apple_id": "old@example.com"}).drive_excludes == [],
          "user: drive_excludes Default [] (alte JSON)")
    check(User.from_dict(User(apple_id="c@x", sync_contacts=True).to_dict()).sync_contacts is True,
          "user: sync_contacts Roundtrip")
    check(User.from_dict({"apple_id": "old@example.com"}).sync_contacts is False,
          "user: sync_contacts Default False (alte JSON)")


def test_settings_auto_sync_paused_roundtrip():
    """auto_sync_paused/startup_delay überleben save/load; sinnvolle Defaults."""
    from src.config.settings import Settings, load_settings, save_settings

    save_settings(Settings(auto_sync_paused=True, startup_delay_seconds=5))
    loaded = load_settings()
    check(loaded.auto_sync_paused is True, "settings: auto_sync_paused=True persistiert")
    check(loaded.startup_delay_seconds == 5, "settings: startup_delay_seconds persistiert")
    check(Settings().auto_sync_paused is False, "settings: auto_sync_paused-Default False")
    check(Settings().startup_delay_seconds == 90, "settings: startup_delay-Default 90")
    save_settings(Settings())  # zurücksetzen


def test_user_services_summary():
    """Dienste-Kurzliste (Menü + Accounts-Tabelle) bildet aktive Flags korrekt ab."""
    from src.app import user_services_summary
    from src.config.users import User, UserStatus

    u = User(apple_id="x@icloud.com", sync_drive=True, sync_photos=True, sync_shared_photos=True,
             sync_contacts=False, sync_mail=True, dest_base_path="/tmp", status=UserStatus.IDLE)
    check(user_services_summary(u) == "Drive, Photos, +Geteilt, Mail", "ui: services summary aktive Dienste")
    off = User(apple_id="y@icloud.com", sync_drive=False, sync_photos=False, sync_shared_photos=False,
               sync_contacts=False, sync_mail=False, dest_base_path="/tmp", status=UserStatus.IDLE)
    check(user_services_summary(off) == "—", "ui: services summary keine Dienste -> —")


def test_settings_sync_times_roundtrip():
    """sync_times überleben save/load; Default ist leere Liste."""
    from src.config.settings import Settings, load_settings, save_settings

    save_settings(Settings(sync_times=["07:30", "19:30"]))
    loaded = load_settings()
    check(loaded.sync_times == ["07:30", "19:30"], "settings: sync_times persistiert")
    check(Settings().sync_times == [], "settings: sync_times-Default leer")
    save_settings(Settings())  # zurücksetzen


def test_parse_schedule():
    """parse_schedule normalisiert, dedupliziert, sortiert; wirft bei Unsinn."""
    from src.schedule import parse_schedule

    check(parse_schedule("7:30, 19:30") == ["07:30", "19:30"], "schedule: parse normalisiert HH:MM")
    check(parse_schedule("19:30, 07:30, 7:30") == ["07:30", "19:30"], "schedule: parse dedupliziert+sortiert")
    check(parse_schedule("  ") == [], "schedule: parse leer -> []")
    for bad in ("25:00", "abc", "7:60"):
        try:
            parse_schedule(bad)
            check(False, f"schedule: parse('{bad}') hätte ValueError werfen müssen")
        except ValueError:
            check(True, f"schedule: parse('{bad}') -> ValueError")


def test_due_by_schedule():
    """due_by_schedule: pro Slot genau einmal, inkl. Tageswechsel-Catch-up."""
    from datetime import datetime, timezone
    from src.schedule import due_by_schedule

    tz = timezone.utc  # aware-Zeit reicht; Logik ist tz-relativ
    def local(h, m):
        return datetime(2026, 6, 19, h, m, tzinfo=tz)
    def iso(day, h, m):
        return datetime(2026, 6, day, h, m, tzinfo=tz).isoformat()

    check(due_by_schedule(["07:30"], None, local(8, 0)) is True, "schedule: nie gelaufen -> fällig")
    check(due_by_schedule([], iso(18, 1, 0), local(8, 0)) is False, "schedule: keine Zeiten -> nie fällig")
    # Slot 07:30 heute bereits erreicht; last_run davor (gestern) -> fällig, danach (07:31) -> nicht.
    check(due_by_schedule(["07:30"], iso(18, 19, 0), local(8, 0)) is True, "schedule: Slot überschritten -> fällig")
    check(due_by_schedule(["07:30"], iso(19, 7, 31), local(8, 0)) is False, "schedule: nach Lauf im Slot -> nicht erneut")
    # Vor dem heutigen Slot: gestriger 07:30 ist schon abgedeckt -> nicht fällig.
    check(due_by_schedule(["07:30"], iso(18, 7, 35), local(7, 29)) is False, "schedule: vor Slot -> nicht fällig")
    # Zwei Slots: 19:30 fällig, obwohl 07:30 heute schon lief.
    check(due_by_schedule(["07:30", "19:30"], iso(19, 7, 35), local(20, 0)) is True, "schedule: zweiter Slot fällig")


def test_effective_times_pro_account():
    """Eigener Account-Plan schlägt den globalen; leer = global; beides leer = Intervall."""
    from src.schedule import effective_times, due_by_schedule
    from datetime import datetime, timezone

    glob = ["05:15", "09:15", "13:15", "18:15", "22:15"]
    eigen = ["07:00", "12:00", "19:00"]

    check(effective_times(eigen, glob) == eigen, "plan: eigener Plan schlägt globalen")
    check(effective_times([], glob) == glob, "plan: leerer eigener -> globaler Plan")
    check(effective_times(None, glob) == glob, "plan: None -> globaler Plan")
    check(effective_times([], []) == [], "plan: beides leer -> Intervall (leere Liste)")
    check(effective_times(eigen, []) == eigen, "plan: eigener ohne globalen")
    # Kopie, nicht dieselbe Liste — sonst mutiert ein Aufrufer die Settings.
    res = effective_times([], glob)
    res.append("23:59")
    check(glob == ["05:15", "09:15", "13:15", "18:15", "22:15"], "plan: globale Liste unberührt")

    # Zusammenspiel: stündlicher Account ist um 08:00 fällig, der globale Plan nicht.
    tz = timezone.utc
    now = datetime(2026, 7, 29, 8, 0, tzinfo=tz)
    last = datetime(2026, 7, 29, 7, 5, tzinfo=tz).isoformat()
    stuendlich = ["%02d:00" % h for h in range(24)]
    check(due_by_schedule(effective_times(stuendlich, glob), last, now) is True,
          "plan: stündlicher Account um 08:00 fällig")
    check(due_by_schedule(effective_times([], glob), last, now) is False,
          "plan: globaler Account um 08:00 nicht fällig")


def test_user_sync_times_roundtrip():
    """sync_times überlebt to_dict/from_dict; alte users.json ohne Feld bleibt gültig."""
    u = User(apple_id="p@x", sync_times=["07:00", "19:00"])
    back = User.from_dict(u.to_dict())
    check(back.sync_times == ["07:00", "19:00"], f"user: sync_times Roundtrip ({back.sync_times})")
    alt = User.from_dict({"apple_id": "alt@example.com"})
    check(alt.sync_times == [], "user: sync_times Default leer (alte JSON)")
    # Kein geteilter Default zwischen Instanzen (klassische dataclass-Falle).
    a, b = User(apple_id="a@x"), User(apple_id="b@x")
    a.sync_times.append("06:00")
    check(b.sync_times == [], "user: sync_times nicht zwischen Instanzen geteilt")


def test_engine_offline_is_transient():
    """Offline (iCloud nicht erreichbar) ist KEIN Fehler: kein error-Status, keine Mail,
    last_run unverändert -> Retry beim nächsten Tick (nicht erst nach sync_interval_hours)."""
    from src import notify
    from src.config.settings import Settings, save_settings
    from src.config.users import UsersStore

    dest = tempfile.mkdtemp(prefix="offline_")
    save_settings(Settings(error_email_enabled=True, error_email_to="ops@example.com"))
    sent: list = []
    orig_mail, orig_online = notify.send_mail, engine.is_online
    notify.send_mail = lambda *a, **k: (sent.append(a) or True)
    engine.is_online = lambda *a, **k: False
    try:
        store = UsersStore()
        u = User(apple_id="off@example.com", sync_drive=True, sync_photos=True, sync_mail=True,
                 dest_base_path=dest, status=UserStatus.OK, last_run="2026-01-01T00:00:00+00:00")
        store.add(u)
        status = engine.run_user(u, store)
        got = store.get("off@example.com")
        check(status != UserStatus.ERROR, f"offline: kein ERROR-Status (war {status})")
        check(got.last_run == "2026-01-01T00:00:00+00:00", "offline: last_run unverändert (Retry bald, nicht 4h)")
        check(sent == [], "offline: keine Fehler-E-Mail")
    finally:
        notify.send_mail, engine.is_online = orig_mail, orig_online
        save_settings(Settings())


def test_engine_emails_on_new_problem():
    """Fehler-Mail nur bei aktiviertem Setting UND neuem/geändertem Problem (kein Spam)."""
    from src import notify
    from src.config.settings import Settings, save_settings
    from src.config.users import UsersStore

    save_settings(Settings(error_email_enabled=True, error_email_to="ops@example.com"))
    sent: list = []
    orig = notify.send_mail
    notify.send_mail = lambda *a, **k: (sent.append(a) or True)
    try:
        store = UsersStore()
        u = User(apple_id="mailerr@example.com", dest_base_path="/nope/missing", sync_mail=True)
        store.add(u)
        engine.run_user(u, store)   # neuer Fehler -> 1 Mail
        check(len(sent) == 1, f"mail-alert: 1 Mail bei neuem Fehler (war {len(sent)})")
        engine.run_user(u, store)   # identischer Fehler -> keine weitere
        check(len(sent) == 1, f"mail-alert: keine weitere bei gleichem Fehler (war {len(sent)})")

        # deaktiviert -> keine Mail, auch bei frischem Fehler
        save_settings(Settings(error_email_enabled=False, error_email_to="ops@example.com"))
        u2 = User(apple_id="mailerr2@example.com", dest_base_path="/nope/missing")
        store.add(u2)
        engine.run_user(u2, store)
        check(len(sent) == 1, "mail-alert: deaktiviert -> keine Mail")
    finally:
        notify.send_mail = orig
        save_settings(Settings())  # Settings zurücksetzen (andere Tests unbeeinflusst)


# --- Security: UID-Sanitisierung (Path-Traversal-Schutz) --------------------

def test_mail_uid_traversal_blocked():
    """Eine bösartige, nicht-numerische UID darf keine Datei außerhalb von Mail/ schreiben."""
    dest = tempfile.mkdtemp(prefix="mailuid_")
    boxes = {
        # Gültige UID "1" + Angriffs-UID mit Pfad-Traversal (würde nach dest/evil.eml schreiben).
        "INBOX": {"uidv": 1, "msgs": {"1": b"From: a\r\n\r\nok", "../../evil": b"pwn"}},
    }
    use_imap(boxes)
    s = mail.sync_mail("u@icloud.com", "app-pw", dest)
    check(os.path.exists(os.path.join(dest, "Mail", "INBOX", "1.eml")), "mail uid: gültige UID geladen")
    check(s.downloaded == 1, f"mail uid: nur die gültige UID geladen (dl={s.downloaded})")
    # Der Traversal-Pfad Mail/INBOX/../../evil.eml == dest/evil.eml darf NICHT existieren.
    check(not os.path.exists(os.path.join(dest, "evil.eml")), "mail uid: Traversal-Datei NICHT geschrieben")
    eml = [f for f in listdir(dest, "Mail", "INBOX") if f.endswith(".eml")]
    check(eml == ["1.eml"], f"mail uid: nur 1.eml im Ordner ({eml})")


# --- Security: Session-Verzeichnis-Rechte (Token-Schutz) --------------------

def test_session_dir_perms():
    """session_dir ist 0700 und reduziert enthaltene Dateien auf 0600 (Tokens umgehen 2FA)."""
    import stat
    from src.config import paths

    d = paths.session_dir("perm@example.com")
    mode = stat.S_IMODE(os.stat(d).st_mode)
    check(mode == 0o700, f"session_dir 0700 (war {oct(mode)})")

    # pyicloud legt Dateien teils 0644 an -> nächster Aufruf muss sie auf 0600 ziehen.
    f = d / "x.session"
    f.write_bytes(b"token")
    os.chmod(f, 0o644)
    paths.session_dir("perm@example.com")
    fmode = stat.S_IMODE(os.stat(f).st_mode)
    check(fmode == 0o600, f"session-Datei 0600 (war {oct(fmode)})")


def test_mail_sets_mtime_from_internaldate():
    """Die .eml-mtime trägt das IMAP-INTERNALDATE (Empfangszeit), nicht die Download-Zeit."""
    import calendar
    import time

    dest = tempfile.mkdtemp(prefix="mailmtime_")
    boxes = {
        "INBOX": {"uidv": 1,
                  "msgs": {1: b"From: a\r\n\r\nfrueh", 2: b"From: b\r\n\r\nspaet"},
                  "dates": {1: "07-Jun-2026 09:15:00 +0000",
                            2: "09-Jun-2026 18:30:00 +0000"}},
    }
    use_imap(boxes)
    mail.sync_mail("u@icloud.com", "app-pw", dest)

    def expect(idate):
        return calendar.timegm(time.strptime(idate, "%d-%b-%Y %H:%M:%S +0000"))

    import sys

    p1 = os.path.join(dest, "Mail", "INBOX", "1.eml")
    p2 = os.path.join(dest, "Mail", "INBOX", "2.eml")
    e1, e2 = expect("07-Jun-2026 09:15:00 +0000"), expect("09-Jun-2026 18:30:00 +0000")
    m1, m2 = os.path.getmtime(p1), os.path.getmtime(p2)
    check(abs(m1 - e1) < 2, f"mail mtime #1 = INTERNALDATE (war {m1})")
    check(abs(m2 - e2) < 2, f"mail mtime #2 = INTERNALDATE (war {m2})")
    check(m2 > m1, "mail mtime: spätere Mail hat jüngere mtime")
    # Erstellungsdatum (birthtime) ebenfalls gesetzt (nur macOS).
    st1 = os.stat(p1)
    if sys.platform == "darwin" and hasattr(st1, "st_birthtime"):
        check(abs(st1.st_birthtime - e1) < 2, f"mail birthtime = INTERNALDATE (war {st1.st_birthtime})")
    inst = FakeIMAP.instances[0]
    check(all("PEEK" in spec for spec in inst.fetch_specs), "mail mtime: BODY.PEEK[] erhalten (ungelesen)")


def test_config_backup_restore():
    """backup_config_to/restore_config_from kopiert settings+users (ohne Passwörter) hin und zurück."""
    from src.config import backup
    from src.config.settings import Settings, load_settings, save_settings
    from src.config.users import User, UsersStore

    save_settings(Settings(sync_interval_hours=7, error_email_to="ops@example.com"))
    store = UsersStore()
    store.add(User(apple_id="cfg@example.com", dest_base_path="/tmp/x"))

    target = os.path.join(tempfile.mkdtemp(prefix="cfgbackup_"), "icloud-sync-config")
    n = backup.backup_config_to(target)
    check(n == 2, f"config: 2 Dateien gesichert (war {n})")
    check(os.path.exists(os.path.join(target, "settings.json"))
          and os.path.exists(os.path.join(target, "users.json")), "config: beide Dateien da")

    # Aktuelle Config "verlieren", dann zurücksichern.
    save_settings(Settings())  # Intervall zurück auf Default
    restored = backup.restore_config_from(target)
    check(restored == 2, f"config: 2 Dateien wiederhergestellt (war {restored})")
    check(load_settings().sync_interval_hours == 7, "config: settings nach Restore wiederhergestellt")
    check(UsersStore.loaded().get("cfg@example.com") is not None,
          "config: user nach Restore wiederhergestellt")
    save_settings(Settings())  # zurücksetzen


def test_contacts_retry_fenster():
    """Das 420-Retry-Fenster muss den im Feld beobachteten Ausfall (~15 s reichten nicht)
    ueberbrücken: 5 Versuche ab 3 s = 3+6+12+24 = 45 s Wartezeit."""
    class Boom(Exception):
        def __init__(self):
            super().__init__("Client Error (420) (420): Invalid sync token")
            self.code = 420

    wartezeiten = []
    versuche = {"n": 0}

    def immer_420():
        versuche["n"] += 1
        raise Boom()

    try:
        util.with_retries(immer_420, attempts=contacts._RETRY_ATTEMPTS,
                          base_delay=contacts._RETRY_BASE_DELAY,
                          sleep=wartezeiten.append, label="test")
    except Boom:
        pass

    check(versuche["n"] == 5, f"retry-fenster: 5 Versuche (waren {versuche['n']})")
    check(wartezeiten == [3.0, 6.0, 12.0, 24.0], f"retry-fenster: Backoff-Folge ({wartezeiten})")
    check(sum(wartezeiten) == 45.0, f"retry-fenster: ~45s ueberbrueckt (waren {sum(wartezeiten)}s)")

    # Der reale Fall: 4 Fehlschlaege, der 5. Versuch klappt -> Lauf gerettet.
    zaehler = {"n": 0}

    def klappt_beim_fuenften():
        zaehler["n"] += 1
        if zaehler["n"] < 5:
            raise Boom()
        return "ok"

    res = util.with_retries(klappt_beim_fuenften, attempts=contacts._RETRY_ATTEMPTS,
                            base_delay=contacts._RETRY_BASE_DELAY,
                            sleep=lambda _: None, label="test")
    check(res == "ok", "retry-fenster: 5. Versuch rettet den Lauf")


def test_prune_unicode_normalisierung():
    """Dateien mit ä/ö/ü/é dürfen nicht weggeprunt werden, nur weil das Dateisystem
    den Namen in NFD zurückgibt, während ``expected`` ihn in NFC enthält (SMB-Ziel)."""
    import unicodedata
    root = Path(tempfile.mkdtemp(prefix="prune_uni_"))

    # So verhält sich das SMB-Ziel: geschrieben wird NFC, auf der Platte liegt NFD.
    nfc = unicodedata.normalize("NFC", "Müller_abc123.json")
    nfd = unicodedata.normalize("NFD", nfc)
    check(nfc != nfd, "prune-unicode: Testdaten unterscheiden sich in NFC/NFD")
    (root / nfd).write_bytes(b"x")

    # expected enthält den NFC-Pfad — dieselbe Datei, andere Normalform.
    deleted = util.prune_extra(root, {root / nfc})
    check(deleted == 0, f"prune-unicode: NFD-Datei bleibt trotz NFC-expected (gelöscht={deleted})")
    check((root / nfd).exists() or (root / nfc).exists(), "prune-unicode: Datei noch da")

    # Gegenprobe: wirklich Überzähliges wird weiterhin gelöscht.
    (root / "wirklich_ueberzaehlig.json").write_bytes(b"y")
    deleted2 = util.prune_extra(root, {root / nfc})
    check(deleted2 == 1, f"prune-unicode: echter Ueberhang wird geloescht (war {deleted2})")


if __name__ == "__main__":
    test_contacts_retry_fenster()
    test_prune_unicode_normalisierung()
    test_drive()
    test_drive_excludes()
    test_drive_excludes_nested()
    test_photos()
    test_photos_shared_library()
    test_photos_private_indexing_shared_ok()
    test_photos_tolerance_install()
    test_photos_shared_resilience()
    test_photos_open_retry()
    test_photos_indexing_deferred()
    test_describe_error_cause()
    test_mount_flap_retry()
    test_submit_2fa_sms_fallback()
    test_contacts()
    test_mail()
    test_mail_uid_traversal_blocked()
    test_mail_sets_mtime_from_internaldate()
    test_session_dir_perms()
    test_engine_all_services()
    test_needs_web_login()
    test_notes()
    test_notes_guards()
    test_notes_heilt_luecken()
    test_notes_engine()
    test_calendars()
    test_calendars_engine()
    test_service_ok_und_veraltet()
    test_reminders()
    test_reminders_engine()
    test_engine_mail_independent_of_web()
    test_engine_mount_missing()
    test_engine_records_last_error()
    test_engine_clears_last_error_on_success()
    test_user_last_error_roundtrip()
    test_settings_auto_sync_paused_roundtrip()
    test_user_services_summary()
    test_settings_sync_times_roundtrip()
    test_parse_schedule()
    test_due_by_schedule()
    test_effective_times_pro_account()
    test_user_sync_times_roundtrip()
    test_engine_offline_is_transient()
    test_engine_emails_on_new_problem()
    test_config_backup_restore()
    for m in PASS:
        print("  ok:", m)
    print(f"\nALL {len(PASS)} SYNC TESTS PASSED")
