"""qBittorrent's Web API, as far as Romdex's retrievers use it. Works with qBittorrent 4.1 and later."""

from __future__ import annotations

from typing import Any

import httpx

USER_AGENT = "Romdex-retriever/1 (+https://github.com/Dextrd/romdex-retriever-qbit-kit)"


def http(base_url: str, headers: dict[str, str]) -> httpx.Client:
    """The HTTP client every call goes through; tests swap in a fake one."""
    return httpx.Client(base_url=base_url, headers={"User-Agent": USER_AGENT, **headers}, timeout=30)


class QBittorrent:
    """A signed-in session with the qBittorrent the settings name. Use it in a `with` block, so it's closed."""

    def __init__(self, settings: dict[str, Any]):
        self.url = str(settings.get("qbittorrentUrl") or "").rstrip("/")
        # qBittorrent turns away requests whose Referer isn't its own address.
        self.client = http(self.url + "/api/v2", {"Referer": self.url})
        username = str(settings.get("qbittorrentUsername") or "")
        if username:
            response = self.client.post("/auth/login", data={"username": username,
                                                             "password": str(settings.get("qbittorrentPassword") or "")})
            if response.status_code == 403:
                raise PermissionError("qBittorrent has turned this address away after too many failed sign-ins. Restart "
                                      "qBittorrent, or wait (an hour, unless it's set otherwise), then try again.")
            # Up to 5.1 it answers "Ok." or "Fails."; from 5.2, 204 with nothing, or 401.
            if response.status_code == 401 or response.text.strip() == "Fails.":
                raise PermissionError("qBittorrent refused the username and password.")
            response.raise_for_status()

    def __enter__(self) -> QBittorrent:
        return self

    def __exit__(self, *_: Any) -> None:
        self.client.close()

    def version(self) -> str:
        response = self.client.get("/app/version")
        if response.status_code == 403:
            raise PermissionError("qBittorrent wants a username and password.")
        response.raise_for_status()
        return response.text.strip()

    def default_save_path(self) -> str | None:
        """Where qBittorrent saves torrents unless told otherwise, as it sees it."""
        try:
            response = self.client.get("/app/defaultSavePath")
            response.raise_for_status()
            return response.text.strip() or None
        except Exception:
            return None

    def add(self, torrent: bytes | str, save_path: str, category: str, tags: str) -> None:
        """Adds a .torrent file's bytes, or a magnet link, stopped: a magnet link stops once it has its file list."""
        # qBittorrent 5 calls it stopped, 4 paused; each ignores the other.
        data = {"savepath": save_path, "category": category, "tags": tags, "stopped": "true", "paused": "true"}
        if isinstance(torrent, str):
            # A stopped magnet link never asks peers for its file list, so it runs until it has that, then stops.
            data |= {"stopped": "false", "paused": "false", "stopCondition": "MetadataReceived"}
            response = self.client.post("/torrents/add", data={**data, "urls": torrent})
        else:
            response = self.client.post("/torrents/add", data=data,
                                        files={"torrents": ("romdex.torrent", torrent, "application/x-bittorrent")})
        response.raise_for_status()
        if response.text.strip() == "Fails.":
            raise RuntimeError("qBittorrent wouldn't add the torrent.")

    def info(self, info_hash: str) -> dict[str, Any] | None:
        response = self.client.get("/torrents/info", params={"hashes": info_hash})
        response.raise_for_status()
        found = response.json()
        return found[0] if found else None

    def files(self, info_hash: str) -> list[dict[str, Any]]:
        """The torrent's files, each with its `index`, `name` (as on disk), `size`, `priority` and `progress`."""
        response = self.client.get("/torrents/files", params={"hash": info_hash})
        if response.status_code == 404:
            return []
        response.raise_for_status()
        return response.json()

    def priority(self, info_hash: str, indexes: list[int], priority: int) -> None:
        """Sets the files' priority: 0 doesn't download them, 1 does."""
        if indexes:
            self.client.post("/torrents/filePrio", data={"hash": info_hash, "id": "|".join(map(str, indexes)),
                                                         "priority": priority}).raise_for_status()

    def start(self, info_hash: str) -> None:
        response = self.client.post("/torrents/start", data={"hashes": info_hash})
        if response.status_code == 404:  # qBittorrent 4
            response = self.client.post("/torrents/resume", data={"hashes": info_hash})
        response.raise_for_status()

    def add_tags(self, info_hash: str, tags: str) -> None:
        self.client.post("/torrents/addTags", data={"hashes": info_hash, "tags": tags}).raise_for_status()

    def remove_tags(self, info_hash: str, tags: str) -> None:
        self.client.post("/torrents/removeTags", data={"hashes": info_hash, "tags": tags}).raise_for_status()

    def delete_tags(self, tags: list[str]) -> None:
        """Deletes tags from qBittorrent's list of them, and from any torrent that has them."""
        if tags:
            self.client.post("/torrents/deleteTags", data={"tags": ",".join(tags)}).raise_for_status()

    def tags(self) -> list[str]:
        response = self.client.get("/torrents/tags")
        response.raise_for_status()
        return response.json()

    def torrents(self) -> list[dict[str, Any]]:
        response = self.client.get("/torrents/info")
        response.raise_for_status()
        return response.json()

    def problem(self, name: str) -> str | None:
        """The latest warning in qBittorrent's log about the named torrent, which says why it stopped."""
        try:
            response = self.client.get("/log/main", params={"normal": "false", "info": "false", "warning": "true",
                                                            "critical": "true"})
            response.raise_for_status()
            return next((entry["message"] for entry in reversed(response.json()) if name and name in entry["message"]), None)
        except Exception:
            return None

    def delete(self, info_hash: str, files: bool) -> None:
        self.client.post("/torrents/delete", data={"hashes": info_hash, "deleteFiles": str(files).lower()}).raise_for_status()
