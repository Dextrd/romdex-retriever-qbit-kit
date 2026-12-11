# Changelog

What changed in each release of the kit. Versions follow [semantic versioning](https://semver.org); while the major
version is 0, a minor version can change what a plugin has to write, and the notes say how.

## [Unreleased]

## [0.1.0]

- The first release, taken from the Prowlarr retriever: reading .torrent files and magnet links, the qBittorrent
  client, reflinks, and fetching a dump's files from a torrent into staging.
- `fetch_torrent` takes where the torrent comes from and a `pick` that chooses the dump's files from its file list,
  which were the Prowlarr retriever's own.
- The qBittorrent settings, their check, `status` for a plugin's health, and Check reflinks, ready for a plugin to add.
- `tidy` never stands in the way: if qBittorrent can't be reached it's tried again next time.
