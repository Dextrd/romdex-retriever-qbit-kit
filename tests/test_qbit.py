"""The qBittorrent kit against a fake qBittorrent: torrents, fetching a dump's files, settings and checks.

Most of these were the Prowlarr retriever's own tests, from before this was taken out of it.
"""

from __future__ import annotations

import errno
import hashlib
import re
import stat
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from romdex_retriever import Cancelled, Job, Retriever

import romdex_retriever_qbit as qbit
from romdex_retriever_qbit import fetch as fetching
from romdex_retriever_qbit import qbittorrent, reflinks


def bencode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(bencode(v) for v in value) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(value[k]) for k in sorted(value)) + b"e"


def make_torrent(name: str, files: list[tuple[str, int]]) -> tuple[bytes, str]:
    info = {"name": name, "piece length": 16384, "pieces": b"\0" * 20,
            "files": [{"path": path.split("/"), "length": size} for path, size in files]}
    return bencode({"announce": "http://tracker.invalid/announce", "info": info}), hashlib.sha1(bencode(info)).hexdigest()


# Made-up games: a system's whole set, and a disc.
SET = [("Frog Racer (Europe).gb", 65536), ("Pixel Pond (Japan).gb", 32768), ("Pixel Pond (USA).gb", 32768),
       ("Zap Lily (USA).gb", 16384)]
SET_TORRENT, SET_HASH = make_torrent("Made-up Handheld - Complete Set", SET)
DISC = [("Lily Leap (Europe)/Lily Leap (Europe).cue", 300), ("Lily Leap (Europe)/Lily Leap (Europe) (Track 1).bin", 9_000_000),
        ("Lily Leap (Europe)/Lily Leap (Europe) (Track 2).bin", 1_000_000), ("Lily Leap (Europe)/scans/front.jpg", 5000)]
DISC_TORRENT, DISC_HASH = make_torrent("Lily Leap", DISC)


class FakeQBittorrent:
    """qBittorrent with torrents that finish downloading as soon as they're started."""

    def __init__(self, folder: Path, torrents: dict[str, bytes]):
        self.folder, self.known, self.added, self.deleted, self.priorities = folder, torrents, {}, [], {}
        self.magnets: dict[str, bytes] = {}  # a magnet link, and the torrent its peers would send
        self.forms: list[dict[str, list[str]]] = []
        self.default_save = "/downloads"
        self.unlisted = 0  # how many times a torrent just added isn't listed yet, as qBittorrent adds it in the background
        self.tag_list: set[str] = set()  # qBittorrent keeps every tag ever used until it's deleted

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v2")
        form = parse_qs(request.content.decode(errors="replace")) if request.method == "POST" and b"Content-Disposition" not in request.content else {}
        if path == "/app/version":
            return httpx.Response(200, text="v5.1.4")
        if path == "/app/defaultSavePath":
            return httpx.Response(200, text=self.default_save)
        if path == "/torrents/add":
            body = request.content
            self.forms.append(form)
            if "urls" in form:
                data = self.magnets[form["urls"][0]]
            else:
                data = next(t for t in self.known.values() if t in body)
            info_hash, files = qbit.read(data)
            # Like qBittorrent, a stopped magnet link never fetches its file list.
            metadata = "urls" not in form or (form["stopped"] == ["false"] and form.get("stopCondition") == ["MetadataReceived"])
            tags = form["tags"][0] if "tags" in form else re.search(rb'name="tags"\r\n\r\n(.*?)\r\n', body)[1].decode()
            self.added[info_hash] = {"files": files, "started": False, "body": body, "tags": set(tags.split(",")),
                                     "metadata": metadata, "unlisted": self.unlisted}
            self.tag_list |= set(tags.split(","))
            return httpx.Response(200, text="Ok.")
        if path in ("/torrents/addTags", "/torrents/removeTags"):
            t = self.added[form["hashes"][0]]
            named = set(form["tags"][0].split(","))
            t["tags"] = t["tags"] | named if path.endswith("addTags") else t["tags"] - named
            if path.endswith("addTags"):
                self.tag_list |= named
            return httpx.Response(200)
        if path == "/torrents/deleteTags":
            named = set(form["tags"][0].split(","))
            self.tag_list -= named
            for t in self.added.values():
                t["tags"] -= named
            return httpx.Response(200)
        if path == "/torrents/tags":
            return httpx.Response(200, json=sorted(self.tag_list - {""}))
        if path == "/torrents/info" and "hashes" not in request.url.params:
            return httpx.Response(200, json=[{"hash": h, "name": "Pond", "tags": ", ".join(sorted(t["tags"] - {""}))} for h, t in self.added.items()])
        if path == "/torrents/info":
            h = request.url.params["hashes"]
            t = self.added.get(h)
            if t and t.get("unlisted"):
                t["unlisted"] -= 1
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[{"hash": h, "name": "Pond", "state": t.get("state") or ("uploading" if t["started"] else "stoppedDL"),
                                              "save_path": "/downloads/romdex", "tags": ", ".join(sorted(t["tags"] - {""}))}] if t else [])
        if path == "/log/main":
            return httpx.Response(200, json=[{"id": 1, "message": 'File error alert. Torrent: "Pond". Reason: "Permission denied"',
                                              "timestamp": 0, "type": 4}])
        if path == "/torrents/files":
            t = self.added.get(request.url.params["hash"])
            if not t or t.get("unlisted"):
                return httpx.Response(404)
            if not t["metadata"]:
                return httpx.Response(200, json=[])
            prio = self.priorities.get(request.url.params["hash"], {})
            return httpx.Response(200, json=[{"index": f.index, "name": f.path, "size": f.size, "priority": prio.get(f.index, 1),
                                              "progress": 1 if t["started"] and prio.get(f.index, 1) else 0} for f in t["files"]])
        if path == "/torrents/filePrio":
            h = form["hash"][0]
            for i in form["id"][0].split("|"):
                self.priorities.setdefault(h, {})[int(i)] = int(form["priority"][0])
            return httpx.Response(200)
        if path == "/torrents/start":
            t = self.added[form["hashes"][0]]
            t["started"] = True
            for f in t["files"]:
                if self.priorities.get(form["hashes"][0], {}).get(f.index, 1):
                    (self.folder / f.path).parent.mkdir(parents=True, exist_ok=True)
                    (self.folder / f.path).write_bytes(b"data " + f.path.encode())
            return httpx.Response(200)
        if path == "/torrents/delete":
            self.deleted.append((form["hashes"][0], form["deleteFiles"][0]))
            self.added.pop(form["hashes"][0], None)
            return httpx.Response(200)
        return httpx.Response(404)


def named(*names: str, dump: str | None = None):
    """Picks the files with these names, wherever they are in the torrent."""
    def pick(files):
        found = [f.index for f in files if PurePosixPath(f.path).name in names]
        if not found:
            raise RuntimeError("The torrent doesn't have the dump.")
        return dump, found
    return pick


@pytest.fixture
def fakes(monkeypatch, tmp_path):
    monkeypatch.setattr(fetching, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(fetching, "_tidied", set())  # each test's qBittorrent is new, so tidied afresh
    qb = FakeQBittorrent(tmp_path / "downloads", {"set": SET_TORRENT, "disc": DISC_TORRENT})
    monkeypatch.setattr(qbittorrent, "http", lambda base_url, headers: httpx.Client(
        base_url=base_url, headers=headers, transport=httpx.MockTransport(qb)))
    (tmp_path / "staging").mkdir()
    settings = {"qbittorrentUrl": "http://qbittorrent:8080", "downloadsFolder": str(tmp_path / "downloads")}
    return qb, settings, tmp_path / "staging"


def run(staging: Path, job_id: str, info_hash: str, source, pick, settings) -> list[dict]:
    directory = staging / job_id
    directory.mkdir()
    return qbit.fetch_torrent(Job(job_id), info_hash, source, pick, directory, settings)


@pytest.mark.parametrize("answer, problem", [
    (httpx.Response(200, text="Ok."), None),
    (httpx.Response(204), None),
    (httpx.Response(200, text="Fails."), "refused the username and password"),
    (httpx.Response(401), "refused the username and password"),
    (httpx.Response(403), "too many failed sign-ins"),
])
def test_signing_in_to_qbittorrent_understands_old_and_new_answers(monkeypatch, answer, problem):
    # qBittorrent 5.2 answers a sign-in with 204 and nothing else, where earlier versions said "Ok.".
    def handler(request):
        return answer if request.url.path.endswith("/auth/login") else httpx.Response(200, text="v5.2.0")
    monkeypatch.setattr(qbittorrent, "http", lambda base_url, headers: httpx.Client(base_url=base_url, transport=httpx.MockTransport(handler)))
    settings = {"qbittorrentUrl": "http://qbittorrent:8080", "qbittorrentUsername": "admin", "qbittorrentPassword": "secret"}
    if problem is None:
        assert qbit.QBittorrent(settings).version() == "v5.2.0"
    else:
        with pytest.raises(PermissionError, match=problem):
            qbit.QBittorrent(settings)


def test_reading_a_torrent_numbers_its_files_as_qbittorrent_does():
    info_hash, files = qbit.read(SET_TORRENT)
    assert info_hash == SET_HASH
    assert [(f.index, f.path, f.size) for f in files][2] == (2, "Made-up Handheld - Complete Set/Pixel Pond (USA).gb", 32768)


def test_reading_a_torrent_of_one_file():
    info = {"name": "Pixel Pond (USA).gb", "piece length": 16384, "pieces": b"\0" * 20, "length": 32768}
    info_hash, files = qbit.read(bencode({"info": info}))
    assert info_hash == hashlib.sha1(bencode(info)).hexdigest()
    assert [(f.index, f.path, f.size) for f in files] == [(0, "Pixel Pond (USA).gb", 32768)]


def test_what_is_not_a_torrent():
    with pytest.raises(qbit.BencodeError):
        qbit.read(b"<html>Not found</html>")


def test_magnet_links_give_their_hash():
    assert qbit.magnet_hash("magnet:?xt=urn:btih:" + "AB" * 20) == "ab" * 20
    assert qbit.magnet_hash("magnet:?xt=urn:btih:VPVPVPVPVPVPVPVPVPVPVPVPVPVPVPVP") == "abeaf" * 8  # the same hash in base32
    assert qbit.magnet_hash("magnet:?dn=nothing") is None


def test_a_game_is_downloaded_with_just_its_file_and_left_seeding(fakes):
    qb, settings, staging = fakes
    files = run(staging, "job-1", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), settings)

    assert files == [{"path": "Pixel Pond (USA).gb", "size": len(b"data Made-up Handheld - Complete Set/Pixel Pond (USA).gb")}]
    assert qb.priorities[SET_HASH] == {0: 0, 1: 0, 3: 0}  # the rest of the set isn't downloaded
    assert SET_HASH in qb.added and qb.deleted == []
    assert b"romdex-job-1" in qb.added[SET_HASH]["body"]
    assert stat.S_IMODE((staging / "job-1" / "Pixel Pond (USA).gb").stat().st_mode) == 0o666


def test_the_source_is_only_got_when_qbittorrent_has_not_the_torrent(fakes):
    qb, settings, staging = fakes
    got = []

    def source():
        got.append(1)
        return SET_TORRENT

    run(staging, "job-a", SET_HASH, source, named("Pixel Pond (USA).gb"), settings)
    run(staging, "job-b", SET_HASH, source, named("Zap Lily (USA).gb"), settings)
    assert got == [1]


def test_a_disc_keeps_its_cue_sheet_and_tracks_together_in_a_folder(fakes):
    qb, settings, staging = fakes
    pick = named("Lily Leap (Europe).cue", "Lily Leap (Europe) (Track 1).bin", "Lily Leap (Europe) (Track 2).bin",
                 dump="Lily Leap (Europe)")
    files = run(staging, "job-disc", DISC_HASH, DISC_TORRENT, pick, settings)

    assert [f["path"] for f in files] == [
        "Lily Leap (Europe)/Lily Leap (Europe).cue", "Lily Leap (Europe)/Lily Leap (Europe) (Track 1).bin",
        "Lily Leap (Europe)/Lily Leap (Europe) (Track 2).bin"]
    assert qb.priorities[DISC_HASH] == {3: 0}  # not the scans
    assert stat.S_IMODE((staging / "job-disc" / "Lily Leap (Europe)").stat().st_mode) == 0o777


def test_a_dump_of_several_files_with_no_name_is_named_after_its_first(fakes):
    qb, settings, staging = fakes
    files = run(staging, "job-n", DISC_HASH, DISC_TORRENT,
                named("Lily Leap (Europe).cue", "Lily Leap (Europe) (Track 1).bin"), settings)
    assert files[0]["path"] == "Lily Leap (Europe)/Lily Leap (Europe).cue"


def test_a_finished_fetch_leaves_no_tag_of_its_own_behind(fakes):
    qb, settings, staging = fakes
    run(staging, "job-tags", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), settings)
    assert qb.added[SET_HASH]["tags"] == {"romdex"}
    assert qb.tag_list == {"romdex"}


def test_the_category_and_save_folder_are_the_settings(fakes):
    qb, settings, staging = fakes
    run(staging, "job-c", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"),
        {**settings, "category": "games", "savePath": "/downloads/romdex/"})
    body = qb.added[SET_HASH]["body"]
    assert b'name="category"\r\n\r\ngames\r\n' in body
    assert b'name="savepath"\r\n\r\n/downloads/romdex/\r\n' in body


def test_tags_left_by_old_fetches_are_cleared_once(fakes):
    qb, settings, _ = fakes
    info_hash, files = qbit.read(SET_TORRENT)
    # Left by fetches a restart cut short, and one only in qBittorrent's list; a torrent added by hand keeps its own tags.
    qb.added[info_hash] = {"files": files, "started": True, "body": b"", "tags": {"romdex", "romdex-old-1", "romdex-old-2"}, "metadata": True}
    qb.added["handmade"] = {"files": [], "started": True, "body": b"", "tags": {"games"}, "metadata": True}
    qb.added["running"] = {"files": [], "started": True, "body": b"", "tags": {"romdex", "romdex-now"}, "metadata": True}
    qb.tag_list = {"romdex", "romdex-old-1", "romdex-old-2", "romdex-gone", "romdex-now", "games"}

    qbit.tidy(settings, {"now"})

    assert qb.added[info_hash]["tags"] == {"romdex"} and qb.added["handmade"]["tags"] == {"games"}
    assert qb.added["running"]["tags"] == {"romdex", "romdex-now"}
    assert qb.tag_list == {"romdex", "romdex-now", "games"}
    qb.tag_list.add("romdex-later")
    qbit.tidy(settings, set())
    assert "romdex-later" in qb.tag_list  # only once


def test_tidying_a_qbittorrent_that_cannot_be_reached_is_tried_again(monkeypatch):
    monkeypatch.setattr(fetching, "_tidied", set())
    monkeypatch.setattr(qbittorrent, "http", lambda base_url, headers: httpx.Client(
        base_url=base_url, transport=httpx.MockTransport(lambda request: httpx.Response(503))))
    qbit.tidy({"qbittorrentUrl": "http://qbittorrent:8080"}, set())
    assert fetching._tidied == set()


def test_a_torrent_can_be_removed_afterwards(fakes):
    qb, settings, staging = fakes
    run(staging, "job-2", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), {**settings, "afterwards": "remove"})
    assert qb.deleted == [(SET_HASH, "true")]


def test_a_torrent_that_was_already_there_is_kept_when_the_fetch_fails(fakes, tmp_path):
    qb, settings, staging = fakes
    info_hash, files = qbit.read(SET_TORRENT)
    qb.added[info_hash] = {"files": files, "started": True, "body": b"", "tags": set(), "metadata": True}
    settings = {**settings, "downloadsFolder": str(tmp_path / "elsewhere")}  # where the files aren't
    with pytest.raises(RuntimeError, match="downloads folder"):
        run(staging, "job-3", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), settings)
    assert qb.deleted == []


def test_a_magnet_link_fetches_its_file_list_then_downloads_just_the_game(fakes):
    qb, settings, staging = fakes
    magnet = f"magnet:?xt=urn:btih:{SET_HASH}&dn=Complete+Set"
    qb.magnets[magnet] = SET_TORRENT
    files = run(staging, "job-4", SET_HASH.upper(), magnet, named("Pixel Pond (USA).gb"), settings)

    assert [f["path"] for f in files] == ["Pixel Pond (USA).gb"]
    assert qb.forms[0]["stopCondition"] == ["MetadataReceived"]
    assert qb.priorities[SET_HASH] == {0: 0, 1: 0, 3: 0}


def test_a_magnet_link_without_the_game_fails_and_goes_again(fakes):
    qb, settings, staging = fakes
    magnet = f"magnet:?xt=urn:btih:{DISC_HASH}&dn=Pixel+Pond"
    qb.magnets[magnet] = DISC_TORRENT
    with pytest.raises(RuntimeError, match="doesn't have the dump"):
        run(staging, "job-5", DISC_HASH, magnet, named("Pixel Pond (USA).gb"), settings)
    assert qb.deleted == [(DISC_HASH, "true")]  # added for this fetch, so it goes again


def test_a_pick_of_a_file_the_torrent_has_not_fails(fakes):
    qb, settings, staging = fakes
    with pytest.raises(RuntimeError, match="no file numbered 99"):
        run(staging, "job-x", SET_HASH, SET_TORRENT, lambda files: (None, [99]), settings)
    with pytest.raises(RuntimeError, match="Nothing was chosen"):
        run(staging, "job-y", SET_HASH, SET_TORRENT, lambda files: (None, []), settings)


def test_games_sharing_a_torrent_keep_each_others_files_and_the_last_removes_it(fakes):
    qb, settings, staging = fakes
    settings = {**settings, "afterwards": "remove"}
    info_hash, files = qbit.read(SET_TORRENT)
    # Another game's fetch added the set, turned off every file but its own, and is still downloading.
    qb.added[info_hash] = {"files": files, "started": False, "body": b"", "tags": {"romdex", "romdex-job-0"}, "metadata": True}
    qb.priorities[info_hash] = {0: 1, 1: 0, 2: 0, 3: 0}
    run(staging, "job-6", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), settings)
    assert qb.priorities[info_hash][2] == 1
    assert qb.deleted == []  # the other fetch is still using it
    assert qb.added[info_hash]["tags"] == {"romdex", "romdex-job-0"}

    qb.added[info_hash]["tags"].discard("romdex-job-0")  # it finishes too
    run(staging, "job-7", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), settings)
    assert qb.deleted == [(info_hash, "true")]


def test_a_torrent_qbittorrent_stops_says_why_and_is_kept_while_another_game_uses_it(fakes):
    qb, settings, staging = fakes
    info_hash, files = qbit.read(SET_TORRENT)
    qb.added[info_hash] = {"files": files, "started": False, "body": b"", "tags": {"romdex", "romdex-job-0"}, "metadata": True,
                           "state": "error"}
    with pytest.raises(RuntimeError) as e:
        run(staging, "job-8", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), settings)
    assert "Permission denied" in str(e.value)
    assert "Save folder is a folder qBittorrent has, as qBittorrent sees it (its default is /downloads)" in str(e.value)
    assert qb.deleted == [] and qb.added[info_hash]["tags"] == {"romdex", "romdex-job-0"}


def test_a_torrent_qbittorrent_is_still_adding_is_waited_for(fakes):
    qb, settings, staging = fakes
    qb.unlisted = 3
    run(staging, "job-9", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), settings)
    assert "romdex-job-9" not in qb.added[SET_HASH]["tags"]  # tagged once listed, and let go when done


def test_a_torrent_qbittorrent_never_lists_fails_the_fetch(fakes, monkeypatch):
    qb, settings, staging = fakes
    monkeypatch.setattr(fetching, "ADD_WAIT_SECONDS", 0.05)
    qb.unlisted = 10**9
    with pytest.raises(RuntimeError, match="didn't add the torrent"):
        run(staging, "job-10", SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), settings)


def test_a_cancelled_fetch_removes_the_torrent_it_added(fakes):
    qb, settings, staging = fakes
    job = Job("job-11")
    job.cancelled.set()
    (staging / "job-11").mkdir()
    with pytest.raises(Cancelled):
        qbit.fetch_torrent(job, SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), staging / "job-11", settings)
    assert qb.deleted == [(SET_HASH, "true")]


def test_fetched_files_are_copied_as_reflinks_unless_turned_off(fakes, monkeypatch):
    qb, settings, staging = fakes
    cloned = []
    real = reflinks.clone
    monkeypatch.setattr(reflinks, "clone", lambda source, target: cloned.append(source.name) or real(source, target))
    for job, on in [("job-r1", True), ("job-r2", False)]:
        run(staging, job, SET_HASH, SET_TORRENT, named("Pixel Pond (USA).gb"), {**settings, "reflinks": on})
        assert len(cloned) == 1  # the second fetch copied as usual


def test_settings_merge_into_a_plugins_own():
    schema = {"type": "object", "properties": {**qbit.SETTINGS, "minScore": {"type": "number"}}}
    assert [k for k, v in schema["properties"].items() if v.get("writeOnly")] == ["qbittorrentPassword"]
    assert schema["properties"]["afterwards"]["enum"] == ["keep", "remove"]


@pytest.mark.parametrize("settings, problem", [
    ({}, "qBittorrent address is needed."),
    ({"qbittorrentUrl": "http://qbittorrent:8080", "afterwards": "burn"}, "afterwards must be one of keep, remove."),
])
def test_settings_that_will_not_do(settings, problem):
    with pytest.raises(Exception) as e:
        qbit.validate(settings)
    assert e.value.status_code == 400
    assert e.value.detail == {"error": problem, "code": "invalid-settings"}
    qbit.validate({"qbittorrentUrl": "http://qbittorrent:8080"})


def test_status_reports_the_version_and_the_save_folder(fakes, tmp_path):
    qb, settings, _ = fakes
    (tmp_path / "downloads").mkdir()
    settings = {**settings, "downloadsFolder": str(tmp_path / "downloads" / "romdex")}
    found = qbit.status({**settings, "savePath": "/downloads/romdex"})
    assert (found.version, found.problems) == ("v5.1.4", [])

    qb.default_save = "/data/torrents"
    found = qbit.status({**settings, "savePath": "/downloads/romdex"})
    assert found.problems == ["qBittorrent saves under /data/torrents, but the save folder is /downloads/romdex, which "
                              "qBittorrent may not have; try /data/torrents/romdex"]
    assert qbit.status({**settings, "savePath": "/data/torrents/romdex"}).problems == []

    found = qbit.status({**settings, "savePath": "/data/torrents/romdex", "downloadsFolder": "/nowhere/romdex"})
    assert found.problems == ["this plugin can't see /nowhere; mount qBittorrent's downloads folder there"]


def test_where_the_plugin_sees_a_torrents_folder():
    settings = {"savePath": "/data/romdex", "downloadsFolder": "/downloads/romdex"}
    assert qbit.local_folder(settings, {"save_path": "/data/romdex/Some Set"}) == Path("/downloads/romdex/Some Set")
    assert qbit.local_folder(settings, {"save_path": "/elsewhere"}) == Path("/elsewhere")
    assert qbit.local_folder({}, {}) == Path("/downloads/romdex")


def test_the_reflink_check_on_a_retriever(fakes, monkeypatch, tmp_path):
    _, settings, staging = fakes
    retriever = Retriever({"id": "t", "name": "T", "version": "0.1.0", "description": "Test."}, staging_root=staging)
    qbit.add_reflink_check(retriever)
    client = TestClient(retriever.app)
    assert client.get("/v1/manifest").json()["checks"] == [qbit.REFLINK_CHECK]
    check = lambda: client.post("/v1/checks/reflinks", json={"settings": settings}).json()

    assert check()["message"].startswith("This plugin can't see qBittorrent's downloads folder")
    (tmp_path / "downloads").mkdir()
    assert check() == {"passed": False, "message": "There's nothing in qBittorrent's downloads folder to try it with "
                                                   "yet; check again once something has downloaded."}
    (tmp_path / "downloads" / "romdex").mkdir()
    (tmp_path / "downloads" / "romdex" / "Pixel Pond (USA).gb").write_bytes(b"\0" * 400)

    def different_disks(fd, request, source):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(reflinks.fcntl, "ioctl", different_disks)
    assert check()["message"] == ("From qBittorrent's downloads to staging, files can't share their disk space: "
                                  "they're on different filesystems.")
    monkeypatch.setattr(reflinks.fcntl, "ioctl", lambda fd, request, source: None)
    assert check()["passed"] is True
    assert not list(staging.iterdir())

