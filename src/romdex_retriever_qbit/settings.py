"""The qBittorrent part of a retriever's settings, and checking it: its health and the reflink check."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from romdex_retriever import Retriever, error

from . import reflinks
from .qbittorrent import QBittorrent

AFTER = ["keep", "remove"]
DEFAULT_SAVE_PATH = "/downloads/romdex"

# Merge these into the plugin's own settingsSchema properties: {**qbit.SETTINGS, "myOwn": {...}}.
SETTINGS: dict[str, dict[str, Any]] = {
    "qbittorrentUrl": {"type": "string", "default": "http://qbittorrent:8080", "title": "qBittorrent address",
                       "description": "The address of qBittorrent's Web UI."},
    "qbittorrentUsername": {"type": "string", "default": "", "title": "qBittorrent username",
                            "description": "Leave empty when qBittorrent lets this plugin in without logging in."},
    "qbittorrentPassword": {"type": "string", "default": "", "title": "qBittorrent password", "writeOnly": True},
    "category": {"type": "string", "default": "romdex", "title": "Category",
                 "description": "The qBittorrent category torrents are added with."},
    "savePath": {"type": "string", "default": DEFAULT_SAVE_PATH, "title": "Save folder",
                 "description": "Where qBittorrent saves torrents added for Romdex, as qBittorrent sees it: a "
                                "folder in qBittorrent's container. If qBittorrent has your downloads disk at "
                                "/data, say, this is /data/torrents/romdex, even though this plugin sees it "
                                "at /downloads/romdex."},
    "downloadsFolder": {"type": "string", "default": "", "title": "Save folder for this plugin",
                        "description": "The same folder as this plugin's container sees it, when it's mounted "
                                       "somewhere else, such as /downloads/romdex with DOWNLOADS_PATH mounted at "
                                       "/downloads. Leave empty when it's the same path."},
    "afterwards": {"type": "string", "enum": AFTER, "default": "keep", "title": "Once copied",
                   "description": "keep leaves the torrent in qBittorrent to seed. remove takes it out, with "
                                  "its files, once Romdex has a copy."},
    "reflinks": {"type": "boolean", "default": True, "title": "Share disk space with the seeding files",
                 "description": "Copies files as reflinks, which share their data on disk with the files "
                                "qBittorrent seeds, so games you keep seeding aren't stored twice. Where the "
                                "filesystem can't make them, files are copied as usual; Check reflinks says "
                                "which."},
}

REFLINK_CHECK = {"id": "reflinks", "title": "Check reflinks",
                 "description": "Whether files can share their disk space from qBittorrent's downloads to staging."}


def validate(settings: dict[str, Any]) -> None:
    """Refuses qBittorrent settings that won't do. Call it from the plugin's own `validate_settings`."""
    if not settings.get("qbittorrentUrl"):
        raise error(400, f"{SETTINGS['qbittorrentUrl']['title']} is needed.", "invalid-settings")
    if settings.get("afterwards", "keep") not in AFTER:
        raise error(400, f"afterwards must be one of {', '.join(AFTER)}.", "invalid-settings")


def save_path(settings: dict[str, Any]) -> str:
    """Where qBittorrent saves torrents added for Romdex, as qBittorrent sees it."""
    return str(settings.get("savePath") or DEFAULT_SAVE_PATH)


def local_folder(settings: dict[str, Any], info: dict[str, Any]) -> Path:
    """Where this plugin sees a torrent's folder: qBittorrent's save path, with the start swapped for the plugin's."""
    saved = save_path(settings).rstrip("/")
    local = str(settings.get("downloadsFolder") or saved).rstrip("/")
    actual = str(info.get("save_path") or saved).rstrip("/")
    if actual == saved or actual.startswith(saved + "/"):
        actual = local + actual[len(saved):]
    return Path(actual)


def save_folder_hint(saved: str, default: str | None) -> str | None:
    """Says so when the save folder isn't under qBittorrent's own default, so may be somewhere qBittorrent doesn't have
    (a different mount in its container). Only a warning: qBittorrent may have that folder mounted too."""
    if not default:
        return None
    save, base = PurePosixPath(saved.rstrip("/") or "/"), PurePosixPath(default.rstrip("/") or "/")
    if save == base or base in save.parents:
        return None
    return (f"qBittorrent saves under {base}, but the save folder is {save}, which qBittorrent may not have; "
            f"try {base / 'romdex'}")


@dataclass
class Status:
    """What a plugin's health says of qBittorrent: its version, and what may stop fetches working."""

    version: str
    problems: list[str] = field(default_factory=list)


def status(settings: dict[str, Any]) -> Status:
    """qBittorrent's version, and problems with the save folder on either side. Raises if qBittorrent can't be reached
    or won't let the plugin in: say "Couldn't reach qBittorrent: …" with it."""
    with QBittorrent(settings) as qb:
        found = Status(qb.version())
        default = qb.default_save_path()
    # Both sides of the save folder: qBittorrent's, then this plugin's.
    if hint := save_folder_hint(save_path(settings), default):
        found.problems.append(hint)
    folder = Path(str(settings.get("downloadsFolder") or save_path(settings)))
    if not folder.parent.is_dir():
        found.problems.append(f"this plugin can't see {folder.parent}; mount qBittorrent's downloads folder there")
    return found


def check_reflinks(settings: dict[str, Any], staging: Path) -> tuple[bool, str]:
    """Whether a file qBittorrent downloaded can be reflinked into staging, tried with one already there."""
    folder = local_folder(settings, {})
    if not folder.is_dir():
        return False, f"This plugin can't see qBittorrent's downloads folder at {folder}; mount it into its container."
    sample = next((f for f in _files_under(folder) if f.stat().st_size > 0), None)
    if sample is None:
        return False, ("There's nothing in qBittorrent's downloads folder to try it with yet; check again once "
                       "something has downloaded.")
    target = staging / f".romdex-reflink-check-{os.getpid()}"
    try:
        works, why = reflinks.try_clone(sample, target)
    finally:
        target.unlink(missing_ok=True)
    if works:
        return True, "From qBittorrent's downloads to staging, files can share their disk space."
    return False, f"From qBittorrent's downloads to staging, files can't share their disk space: {why}."


def add_reflink_check(retriever: Retriever) -> None:
    """Offers Check reflinks in the retriever's manifest, trying the staging volume it writes to."""
    retriever.check(REFLINK_CHECK["id"], REFLINK_CHECK["title"], REFLINK_CHECK["description"])(
        lambda settings: check_reflinks(settings, retriever.staging_root))


def _files_under(folder: Path, limit: int = 2000) -> Iterator[Path]:
    """Files under the folder, a bounded number of them."""
    seen = 0
    for root, _, files in os.walk(folder):
        for name in files:
            yield Path(root) / name
            seen += 1
            if seen >= limit:
                return
