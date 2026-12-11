"""Fetching a dump's files from a torrent with qBittorrent, into staging.

A torrent may hold one dump or a whole system's set, so only the dump's files are downloaded: the torrent is added
stopped, every other file is turned off, and it's started. Once the files are there they're copied into staging,
leaving qBittorrent to seed, as reflinks where the filesystem can make them.

Several fetches can share a torrent. Each marks it with a `romdex-<job>` tag while it runs, so none removes it from under
another; the plain `romdex` tag says Romdex added it, and only a torrent with it is ever removed.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from romdex_retriever import Job, dump_folder, fetched, safe_name, share

from . import reflinks
from .qbittorrent import QBittorrent
from .settings import local_folder, save_path
from .torrent import TorrentFile

POLL_SECONDS = 2.0
ADD_WAIT_SECONDS = 60.0

Source = bytes | str | Callable[[], bytes | str]
"""A .torrent file's bytes or a magnet link, or what gets one: it's only called when qBittorrent hasn't the torrent."""

Pick = Callable[[list[TorrentFile]], tuple[str | None, list[int]]]
"""Given the torrent's files as qBittorrent lists them, the dump's name and the indexes of its files to take. It
raises, with a message for people, when the torrent hasn't the dump."""


def fetch_torrent(job: Job, info_hash: str, source: Source, pick: Pick, directory: Path,
                  settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Downloads the files `pick` chooses from the torrent and copies them into `directory`; what was written, as the
    fetch status lists it. A dump of several files, such as a disc, goes in a folder named after the dump.

    A torrent added for this fetch is removed again if it fails, unless another fetch is using it; one that was already
    in qBittorrent keeps the files it had, and gets this dump's added. With `afterwards` set to remove, a torrent
    Romdex added is removed once no fetch is using it.
    """
    info_hash = info_hash.lower()
    with QBittorrent(settings) as qb:
        added = False
        mine = f"romdex-{job.id}"
        try:
            if qb.info(info_hash) is None:
                torrent = source() if callable(source) else source
                qb.add(torrent, save_path(settings), str(settings.get("category") or "romdex"), f"romdex,{mine}")
                added = True

            listed = _wait_for_files(job, qb, info_hash)
            # Each fetch using the torrent marks it, so the others know not to remove it from under it. It's marked
            # again after adding, as qBittorrent ignores adding a torrent it has, along with its tags, when two
            # fetches add it at once; and once it's listed, as it's added in the background.
            qb.add_tags(info_hash, mine)
            dump_name, indexes = pick([TorrentFile(f["index"], f["name"], f["size"]) for f in listed])
            names = {f["index"]: f["name"] for f in listed}
            if unknown := [i for i in indexes if i not in names]:
                raise RuntimeError(f"The torrent has no file numbered {unknown[0]}.")
            if not indexes:
                raise RuntimeError("Nothing was chosen from the torrent.")
            wanted = set(indexes)
            if added:
                qb.priority(info_hash, [f["index"] for f in listed if f["index"] not in wanted], 0)
            # A torrent that was already there keeps the files it had; the ones asked for are added to it.
            qb.priority(info_hash, [f["index"] for f in listed if f["index"] in wanted and f["priority"] == 0], 1)
            qb.start(info_hash)

            _wait_for_download(job, qb, info_hash, wanted)
            folder = local_folder(settings, qb.info(info_hash) or {})
            # A dump of several files, such as a disc's cue sheet and tracks, stays together in a folder of its own.
            into = directory
            if len(indexes) > 1:
                into = dump_folder(directory, dump_name or PurePosixPath(names[indexes[0]]).stem)
            shared = bool(settings.get("reflinks", True))
            written = [_copy(folder / names[i], into, directory, shared) for i in indexes]
            _let_go(qb, info_hash, mine, settings.get("afterwards", "keep") == "remove")
            return written
        except BaseException:
            # A torrent added for this fetch goes again with what it downloaded, unless another fetch is using it;
            # one that was already there stays.
            try:
                _let_go(qb, info_hash, mine, added)
            except Exception:
                pass
            raise


# The qBittorrents tidied since the plugin started, by address.
_tidied: set[str] = set()


def tidy(settings: dict[str, Any], running: set[str]) -> None:
    """Once after the plugin starts, for each qBittorrent: takes the marks of fetches that aren't running any more off
    their torrents (left by a fetch a restart cut short) and deletes every mark no torrent uses. The plain romdex tag
    stays: it says which torrents Romdex added.

    Call it from health and before each fetch, with the jobs running (`retriever.jobs.running()`) and the one
    starting. It never stands in the way: a failure is ignored, and it's tried again next time.
    """
    url = str(settings.get("qbittorrentUrl") or "")
    if url in _tidied:
        return
    try:
        with QBittorrent(settings) as qb:
            wanted = {f"romdex-{job}" for job in running}
            used: set[str] = set()
            for found in qb.torrents():
                tags = _job_tags(found.get("tags"))
                stale = tags - wanted
                if stale:
                    qb.remove_tags(found["hash"], ",".join(sorted(stale)))
                used |= tags & wanted
            qb.delete_tags(sorted(tag for tag in qb.tags() if tag.startswith("romdex-") and tag not in used))
    except Exception:
        return
    _tidied.add(url)


def _let_go(qb: QBittorrent, info_hash: str, mine: str, remove: bool) -> None:
    """Takes this fetch's mark off the torrent, and removes it if asked and no other fetch is using it. The mark is
    deleted from qBittorrent's list of tags too, which otherwise keeps it after no torrent has it."""
    qb.remove_tags(info_hash, mine)
    qb.delete_tags([mine])
    if remove and (info := qb.info(info_hash)) is not None:
        tags = {tag.strip() for tag in str(info.get("tags") or "").split(",")}
        # Only a torrent Romdex added goes; one someone added by hand that a fetch used stays.
        if "romdex" in tags and not any(tag.startswith("romdex-") for tag in tags):
            qb.delete(info_hash, files=True)


def _job_tags(text: Any) -> set[str]:
    return {tag.strip() for tag in str(text or "").split(",") if tag.strip().startswith("romdex-")}


def _wait_for_files(job: Job, qb: QBittorrent, info_hash: str) -> list[dict[str, Any]]:
    """The torrent's files, once qBittorrent has them; a magnet link has to fetch them from peers first."""
    # qBittorrent adds a torrent in the background after saying it has, so for a moment it may not list it.
    seen, give_up = False, time.monotonic() + ADD_WAIT_SECONDS
    while True:
        job.check()
        if listed := qb.files(info_hash):
            return listed
        info = qb.info(info_hash)
        if info is None and not seen:
            if time.monotonic() > give_up:
                raise RuntimeError("qBittorrent didn't add the torrent.")
        else:
            seen = True
            _check(qb, info)
        time.sleep(POLL_SECONDS)


def _wait_for_download(job: Job, qb: QBittorrent, info_hash: str, wanted: set[int]) -> None:
    while True:
        job.check()
        info = qb.info(info_hash)
        _check(qb, info)
        files = [f for f in qb.files(info_hash) if f["index"] in wanted]
        # Another fetch sharing the torrent may have turned this one's files off as it added the torrent.
        if skipped := [f["index"] for f in files if f["priority"] == 0]:
            qb.priority(info_hash, skipped, 1)
            qb.start(info_hash)
            files = [f | {"priority": 1} for f in files]
        size = sum(f["size"] for f in files)
        done = sum(f["size"] * f["progress"] for f in files)
        if files and all(f["progress"] >= 1 for f in files):
            return
        job.progress = min(0.99, done / size) if size else None
        time.sleep(POLL_SECONDS)


def _check(qb: QBittorrent, info: dict[str, Any] | None) -> None:
    if info is None:
        raise RuntimeError("The torrent was removed from qBittorrent.")
    if info.get("state") in ("error", "missingFiles"):
        why = qb.problem(str(info.get("name") or ""))
        if why and ("Permission denied" in why or "No such file or directory" in why):
            # Most often the save folder is somewhere qBittorrent's container doesn't have.
            default = qb.default_save_path()
            why += (". Check that the plugin's Save folder is a folder qBittorrent has, as qBittorrent sees it"
                    + (f" (its default is {default})" if default else "") + ".")
        raise RuntimeError(f"qBittorrent stopped the torrent ({info['state']}): {why}" if why else
                           f"qBittorrent stopped the torrent ({info['state']}); its log says why, often that it can't "
                           f"write to the save folder.")


def _copy(source: Path, into: Path, directory: Path, shared: bool) -> dict[str, Any]:
    # Copied rather than moved, so qBittorrent can keep seeding it; as a reflink where it can be, so the copy takes
    # next to no space.
    if ".." in source.parts or not source.is_file():
        raise RuntimeError(f"Can't see {source}; check that this plugin can read qBittorrent's downloads folder.")
    target = into / safe_name(source.name)
    if shared:
        reflinks.clone(source, target)
    else:
        shutil.copyfile(source, target)
    share(target)
    return fetched(target, directory)
