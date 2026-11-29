"""Which library titles TorBox no longer holds, and which are coming back.

A title whose release TorBox deleted stays "Completed" in the database -- it
WAS downloaded, and the state machine must not act on it -- but showing it as
"Available" is untrue. This keeps that fact beside the database, by TorBox
torrent id, and the API overlays it on what it reports:

* ``RedownloadPending``  deleted by TorBox, not sent again yet
* ``Redownloading``      sent again; TorBox does not have all of it yet

Display only. ``MediaItem.last_state`` is never changed from here.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from loguru import logger

PENDING = "RedownloadPending"
REDOWNLOADING = "Redownloading"
#: How long the item -> status map is reused: list pages ask once per card.
CACHE_SECONDS = 10


def torrent_id_of(link: str | None) -> str | None:
    found = re.match(r"torbox://(\d+)[/:]", link or "")
    return found[1] if found else None


def _item_links() -> Iterable[tuple[int, str]]:
    from program.db.db import db_session
    from program.media.media_entry import MediaEntry

    with db_session() as session:
        return [
            (item_id, link)
            for item_id, link in session.query(MediaEntry.media_item_id, MediaEntry.download_url)
            .filter(MediaEntry.provider == "torbox")
            .all()
        ]


class LibraryHealth:
    def __init__(self, path: Path | None = None, links: Callable[[], Iterable[tuple[int, str]]] = _item_links) -> None:
        self.path = path
        self.links = links
        self._lock = threading.RLock()
        self._data: dict[str, str] | None = None
        self._items: tuple[float, dict[int, str]] | None = None

    def torrents(self) -> dict[str, str]:
        with self._lock:
            if self._data is None:
                try:
                    self._data = json.loads(self.path.read_text()) if self.path else {}
                except (OSError, ValueError):
                    self._data = {}

            return dict(self._data)

    def update(self, changes: dict[str, str | None]) -> None:
        """``{torrent_id: status}``; None means the torrent is fine."""

        with self._lock:
            data = self.torrents()

            for torrent_id, status in changes.items():
                if status is None:
                    data.pop(torrent_id, None)
                else:
                    data[torrent_id] = status

            if data == self._data:
                return

            self._data = data
            self._items = None

            if self.path is None:
                return

            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data))
                os.replace(tmp, self.path)
            except OSError as e:
                logger.warning(f"Could not save the library health file: {e}")

    def mark(self, torrent_id: str | None, status: str | None) -> None:
        if torrent_id:
            self.update({torrent_id: status})

    def by_item(self) -> dict[int, str]:
        with self._lock:
            if self._items and time.monotonic() - self._items[0] < CACHE_SECONDS:
                return self._items[1]

            flagged = self.torrents()
            found: dict[int, str] = {}

            if flagged:
                try:
                    for item_id, link in self.links():
                        status = flagged.get(torrent_id_of(link) or "")

                        # One part still waiting keeps the whole title waiting.
                        if status and found.get(item_id) != PENDING:
                            found[item_id] = status
                except Exception as e:
                    logger.debug(f"Could not map library health to titles: {e}")

            self._items = (time.monotonic(), found)

            return found

    def status_of(self, item_id: int | None) -> str | None:
        return self.by_item().get(item_id) if item_id is not None else None


def _path() -> Path | None:
    try:
        from program.utils import data_dir_path

        return Path(data_dir_path) / "torbox_health.json"
    except Exception:
        return None


library_health = LibraryHealth(_path())


def shown_state(item_id: int | None, state: str) -> str:
    """The state to REPORT for an item whose database state is `state`."""

    return library_health.status_of(item_id) or state if state in ("Completed", "Symlinked", "PartiallyCompleted") else state


#: Database states that mean "being fetched or about to be".
QUEUED_STATES = {"Requested", "Indexed", "Scraped", "Downloaded"}


def overview(rows: Iterable[dict], flagged: dict[int, str]) -> dict[str, list[dict]]:
    """Sort library titles into the dashboard's groups. `rows` carry id and state."""

    groups: dict[str, list[dict]] = {
        "library": [], "available": [], "not_downloaded": [], "needs_redownload": [], "queued": []
    }

    for row in rows:
        health = flagged.get(row["id"]) if row["state"] in ("Completed", "Symlinked", "PartiallyCompleted") else None
        entry = {**row, "state": health or row["state"]}
        groups["library"].append(entry)

        if health == PENDING:
            groups["needs_redownload"].append(entry)
        elif health == REDOWNLOADING:
            groups["queued"].append(entry)
        elif row["state"] in ("Completed", "Symlinked", "PartiallyCompleted"):
            groups["available"].append(entry)
        else:
            groups["not_downloaded"].append(entry)

            if row["state"] in QUEUED_STATES:
                groups["queued"].append(entry)

    for rows_ in groups.values():
        rows_.sort(key=lambda r: str(r.get("title") or "").lower())

    return groups
