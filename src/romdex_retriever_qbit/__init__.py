"""What Romdex retriever plugins that download with qBittorrent share, on top of romdex-retriever-kit: reading torrents,
the qBittorrent client, its part of a plugin's settings, and fetching just a dump's files into staging. See README.md."""

from .fetch import Pick, Source, fetch_torrent, tidy
from .qbittorrent import QBittorrent
from .settings import (AFTER, REFLINK_CHECK, SETTINGS, Status, add_reflink_check, check_reflinks, local_folder,
                       save_folder_hint, save_path, status, validate)
from .torrent import BencodeError, TorrentFile, magnet_hash, read

__version__ = "0.1.0"

__all__ = [
    "AFTER", "BencodeError", "Pick", "QBittorrent", "REFLINK_CHECK", "SETTINGS", "Source", "Status", "TorrentFile",
    "add_reflink_check", "check_reflinks", "fetch_torrent", "local_folder", "magnet_hash", "read", "save_folder_hint",
    "save_path", "status", "tidy", "validate",
]
