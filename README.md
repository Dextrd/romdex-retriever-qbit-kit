# romdex-retriever-qbit-kit

What [Romdex](https://github.com/Dextrd/Romdex) retriever plugins that download with
[qBittorrent](https://www.qbittorrent.org) share: reading .torrent files and magnet links, the qBittorrent client,
its part of a plugin's settings, and fetching just a dump's files from a torrent into staging, even from a torrent of
a whole set. It's built on [romdex-retriever-kit](https://github.com/Dextrd/romdex-retriever-kit), which every
retriever uses.

## Using it

Add both kits to the plugin's `requirements.txt`, each by the tarball of a release's tag. This kit asks for the other
by name and version (`romdex-retriever-kit>=0.1,<0.2`), and the line naming it is what meets that:

```
romdex-retriever-kit @ https://github.com/Dextrd/romdex-retriever-kit/archive/refs/tags/v0.1.0.tar.gz
romdex-retriever-qbit-kit @ https://github.com/Dextrd/romdex-retriever-qbit-kit/archive/refs/tags/v0.1.0.tar.gz
```

Then, in a plugin built on a `Retriever`:

```python
import romdex_retriever_qbit as qbit
from romdex_retriever import Retriever, error

retriever = Retriever({
    ...,
    "settingsSchema": {"type": "object", "properties": {**qbit.SETTINGS, "myOwn": {...}}},
    "access": {"network": ["your qBittorrent"], "files": ["staging (write)", "qBittorrent's downloads (read)"]},
})
qbit.add_reflink_check(retriever)  # offers Check reflinks


@retriever.validate_settings
def validate(settings):
    qbit.validate(settings)
    ...  # the plugin's own


@retriever.on_health
def health(settings):
    qbit.tidy(settings, retriever.jobs.running())
    try:
        found = qbit.status(settings)
    except Exception as e:
        return {"status": "unhealthy", "message": f"Couldn't reach qBittorrent: {e}"}
    message = f"qBittorrent {found.version}"
    if found.problems:
        return {"status": "degraded", "message": f"{message}, but {'; and '.join(found.problems)}."}
    return {"status": "healthy", "message": message}


@retriever.on_fetch
def fetch(request, directory):
    qbit.tidy(request.settings, retriever.jobs.running() | {request.job_id})
    chosen = ...  # read back from request.candidate.candidate_id

    def pick(files: list[qbit.TorrentFile]) -> tuple[str | None, list[int]]:
        # The torrent's files as qBittorrent numbers them: the dump's name, and which of them are its files.
        return chosen["dump"], chosen["indexes"]

    return lambda job: qbit.fetch_torrent(job, chosen["hash"], chosen["torrent"], pick, directory, request.settings)
```

### Fetching

`fetch_torrent(job, info_hash, source, pick, directory, settings)`:

- `source` is the .torrent file's bytes, a magnet link, or a function that gets one, which is only called when
  qBittorrent hasn't the torrent already.
- `pick` gets the torrent's files once qBittorrent has them, which for a magnet link is after it's asked peers, and
  returns the dump's name and the indexes of its files. It raises, with a message for people, when the torrent hasn't
  the dump.
- The torrent is added stopped, with the `category` from the settings and the `romdex` tag, and every other file is
  turned off. A torrent already in qBittorrent keeps the files it had, and gets the dump's added.
- Once they're downloaded, the files are copied into `directory`, as reflinks unless the `reflinks` setting is off,
  leaving qBittorrent to seed. A dump of several files, such as a disc, goes in a folder named after the dump.
- While it runs, the torrent also has a `romdex-<job>` tag, so fetches sharing it know who's using it. A torrent added
  for the fetch is removed again if it fails, and with `afterwards` set to `remove` once no fetch uses it; one someone
  added by hand never is.
- It reports progress and stops when Romdex cancels the job.

`tidy(settings, running)` clears the `romdex-<job>` tags a restart left behind, once per qBittorrent after the plugin
starts. Call it from health and before each fetch, with the jobs running and the one starting.

### Settings

`SETTINGS` are the qBittorrent settings, to merge into the plugin's own: its address, username and password, the
category, the save folder as qBittorrent sees it and as the plugin does, what to do once copied, and reflinks.
`validate` refuses ones that won't do; `status` gives qBittorrent's version and problems with the save folder, for the
plugin's health.

### Reading torrents

`read(data)` gives a .torrent file's info hash and its files, numbered as qBittorrent numbers them, padding files
included. `magnet_hash(link)` gives a magnet link's info hash.

## Developing it

```bash
pip install -r requirements-dev.txt -e .
python -m pytest
```

`requirements-dev.txt` installs the release of romdex-retriever-kit the tests run against; to try this kit with a
checkout of that one, `pip install -e ../romdex-retriever-kit` after it.

## Releasing it

Set `__version__` in `src/romdex_retriever_qbit/__init__.py`, move the changelog's notes under a heading for that
version, and push a tag such as `v0.1.0`. The release workflow checks that they agree, runs the tests and publishes a
GitHub release. A release that needs a newer romdex-retriever-kit raises the range in `pyproject.toml`, and the
version in `requirements-dev.txt`.

## Licence

MIT.
