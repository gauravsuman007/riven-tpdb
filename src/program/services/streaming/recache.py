"""Put a release back on TorBox after TorBox has thrown its files away.

TorBox expires torrents. The entry stays on the account, marked "reported
missing" with nothing downloaded, and asking it for a link answers HTTP 500
``DATABASE_ERROR``. Nothing noticed: the VFS repair only runs on
``DebridServiceLinkUnavailable``, which the TorBox client never raises, so a
title stayed in the library, "downloaded", and unplayable for good.

This re-adds the SAME release from what was saved when it was first sent --
the infohash, the indexer's link and, for trackers like PornoLab, the
``.torrent`` file itself -- and points the library's entries at the new copy.
It never picks a different release, blacklists a stream or resets an item.

THE ONE RULE: act only on POSITIVE EVIDENCE that the files are gone. A 500, a
429 or an open circuit breaker is also what a TorBox outage looks like, and an
outage must change nothing. The evidence is TorBox's own torrent listing
saying the data is not there. The old entry is deleted only when TorBox will
not take the torrent while it exists, and only with the means to add it again
already in hand.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from loguru import logger

#: A release is not re-added again within this long of the last attempt.
COOLDOWN = 15 * 60


@dataclass
class Availability:
    #: "present" | "missing" | "recaching" | "unknown"
    state: str
    message: str
    progress: float | None = None


def is_gone(torrent: dict[str, Any]) -> bool:
    """TorBox's listing says it no longer holds this torrent's files."""

    state = str(torrent.get("download_state") or "").lower()

    if torrent.get("download_present"):
        return False

    if "missing" in state or "expired" in state:
        return True

    # Finished once, nothing there now, and not working on it again.
    return bool(torrent.get("download_finished")) and not torrent.get("active")


def describe(torrent: dict[str, Any]) -> Availability:
    if torrent.get("download_present"):
        return Availability("present", "TorBox has the files")

    if is_gone(torrent):
        return Availability("missing", "TorBox no longer has this release's files")

    progress = float(torrent.get("progress") or 0)
    state = str(torrent.get("download_state") or "queued")

    return Availability(
        "recaching",
        f"TorBox is downloading this release again: {progress * 100:.0f}% ({state})",
        progress,
    )


def match_files(wanted: list[tuple[str, int]], files: list[dict[str, Any]]) -> list[int] | None:
    """The new file id for each (filename, size), or None unless ALL match.

    Name and size first; a unique exact size is accepted when the name differs
    (stored names are sometimes normalised). A partial mapping is refused:
    half a release pointed at a new torrent is worse than none.
    """

    ids: list[int] = []

    for name, size in wanted:
        base = PurePosixPath(name).name
        same_name = [f for f in files if PurePosixPath(str(f.get("path") or "")).name == base]
        exact = [f for f in same_name if not size or int(f.get("bytes") or 0) == size]

        if len(exact) != 1:
            exact = [f for f in files if size and int(f.get("bytes") or 0) == size]

        if len(exact) != 1:
            return None

        ids.append(int(exact[0]["id"]))

    return ids if len(set(ids)) == len(ids) else None


class Recacher:
    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._added: dict[str, float] = {}
        self._scheduled: set[str] = set()

    # -- what is stored -----------------------------------------------------

    def _load(self, original_filename: str) -> dict[str, Any] | None:
        from program.db.db import db_session
        from program.media.media_entry import MediaEntry

        with db_session() as session:
            entry = session.query(MediaEntry).filter(MediaEntry.original_filename == original_filename).first()

            if not entry or entry.provider != "torbox" or not entry.download_url:
                return None

            item = entry.media_item
            infohash = entry.stream_infohash or (item.active_stream.infohash if item and item.active_stream else None)

            if not infohash:
                return None

            source = next(
                (s for s in (item.streams if item else []) if s.infohash.lower() == infohash.lower()),
                None,
            )
            siblings = (
                session.query(MediaEntry)
                .filter(MediaEntry.media_item_id == entry.media_item_id, MediaEntry.provider == "torbox")
                .all()
            )
            link = entry.download_url
            prefix = link.rsplit("/", 1)[0]

            return {
                "infohash": infohash.lower(),
                "download_url": source.download_url if source else None,
                "link": link,
                # Only the files that came from THIS torrent.
                "entries": [
                    (e.id, e.original_filename, int(e.file_size or 0))
                    for e in siblings
                    if (e.download_url or "").rsplit("/", 1)[0] == prefix
                ],
            }

    def _remap(self, stored: dict[str, Any], torbox: Any, torrent_id: str) -> bool:
        from program.db.db import db_session
        from program.media.media_entry import MediaEntry

        info = torbox.get_torrent_info(torrent_id)
        files = [{"id": f.id, "path": f.path, "bytes": f.bytes} for f in info.files.values()]
        ids = match_files([(name, size) for _, name, size in stored["entries"]], files)

        if ids is None:
            logger.warning(f"Re-cached torrent {torrent_id} does not hold the same files; library left unchanged")
            return False

        with db_session() as session:
            for (entry_id, _, _), file_id in zip(stored["entries"], ids):
                entry = session.get(MediaEntry, entry_id)

                if entry is None:
                    continue

                link = torbox.build_link(torrent_id, file_id)

                if entry.download_url != link:
                    entry.download_url = link
                    entry.provider_download_id = str(torrent_id)

                entry.unrestricted_url = None

            session.commit()

        return True

    # -- the repair ---------------------------------------------------------

    def check(self, original_filename: str, torbox: Any, *, repair: bool = True) -> Availability:
        """Where this file's release stands on TorBox, re-adding it if gone."""

        stored = self._load(original_filename)

        if stored is None:
            return Availability("unknown", "No saved TorBox release for this file")

        with self._guard:
            lock = self._locks.setdefault(stored["infohash"], threading.Lock())

        with lock:
            # Re-read under the lock: another caller may just have repointed it.
            stored = self._load(original_filename) or stored

            try:
                return self._check_locked(stored, torbox, repair)
            except Exception as e:
                from program.services.streaming.playback_url import redact

                logger.warning(f"Could not check or re-cache {stored['infohash']}: {redact(str(e))}")
                return Availability("unknown", "TorBox is not answering; try again in a minute")

    def _check_locked(self, stored: dict[str, Any], torbox: Any, repair: bool) -> Availability:
        infohash = stored["infohash"]
        parsed = torbox.parse_link(stored["link"])
        current_id = str(parsed[0]) if parsed else None
        listing = torbox.torrent_listing(current_id) if current_id else None

        if listing is None:
            # The stored id is not on the account: perhaps re-added under another
            # (a queued add finishing later), perhaps removed altogether.
            other = torbox._find_torrent_id(infohash)

            if other is not None:
                listing = torbox.torrent_listing(other)

                if listing is not None and not is_gone(listing):
                    self._remap(stored, torbox, str(other))
                    return describe(listing)

        if listing is not None and not is_gone(listing):
            return describe(listing)

        # From here on: TorBox has said the files are gone (or has no such torrent).
        if not repair:
            return Availability("missing", "TorBox no longer has this release's files")

        if time.monotonic() - self._added.get(infohash, -COOLDOWN) < COOLDOWN:
            return Availability("recaching", "This release was just sent to TorBox again; give it a few minutes")

        url = stored["download_url"]

        if url and torbox._torrent_file(url) is None and not url.startswith("magnet:"):
            # A bare magnet has no trackers; deleting for one could lose a
            # private release for good. Add alongside, never delete.
            can_delete = False
        else:
            can_delete = True

        from program.services.downloaders.torbox import TorBoxQueued

        self._added[infohash] = time.monotonic()
        logger.info(f"TorBox no longer has {infohash}; sending the saved release again")

        try:
            new_id = str(torbox.add_torrent(infohash, url))
            fresh = torbox.torrent_listing(new_id)

            if listing is not None and new_id == current_id and (fresh is None or is_gone(fresh)):
                # TorBox handed back the empty entry instead of starting again.
                if not can_delete:
                    return Availability("missing", "TorBox no longer has the files and the .torrent file is not available")

                torbox.delete_torrent(current_id)
                new_id = str(torbox.add_torrent(infohash, url))
                fresh = torbox.torrent_listing(new_id)
        except TorBoxQueued:
            return Availability("recaching", "Sent to TorBox again; it is waiting in TorBox's queue")

        self._remap(stored, torbox, new_id)

        if fresh is None:
            return Availability("recaching", "Sent to TorBox again; waiting for it to start")

        return describe(fresh)

    def schedule(self, original_filename: str, torbox: Any) -> None:
        """Check in the background after a link failed. One per file at a time."""

        with self._guard:
            if original_filename in self._scheduled:
                return

            self._scheduled.add(original_filename)

        def run() -> None:
            try:
                for _ in range(3):
                    # The failure that brought us here has usually just opened
                    # TorBox's circuit breaker; wait it out.
                    time.sleep(35)

                    if self.check(original_filename, torbox).state != "unknown":
                        break
            finally:
                with self._guard:
                    self._scheduled.discard(original_filename)

        threading.Thread(target=run, name="torbox-recache", daemon=True).start()


recacher = Recacher()
