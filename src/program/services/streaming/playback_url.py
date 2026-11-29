"""
Playable-URL resolution for the HTTP streaming endpoints.

RivenVFS refreshes debrid links as it reads (`MediaStream._refresh_download_url`),
but the HTTP endpoints in `routers.secure.stream` historically used
`MediaEntry.url` verbatim. That value is stored, never refreshed, and for
providers whose links are minted per request it is either

  * an expired CDN link -- TorBox answers those with 400, not 404, so even
    `DebridCDNUrl.validate()` would not have refreshed it, or
  * an internal reference such as `torbox://{download_id}/{file_id}`, which no
    HTTP client and no ffmpeg build can open at all.

Both cases surfaced as a dead player: 502 on direct play, "Transcoding failed"
on the HLS path.

This module mints a fresh URL through the provider, exactly as the VFS does, but
*without* `VFSDatabase.refresh_unrestricted_url`'s failure behaviour -- that
helper resets and blacklists the media item when unrestricting fails, which
would silently un-complete a downloaded title just because a playback attempt
raced a provider hiccup. Playback is a read; it must never mutate the library.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from kink import di
from loguru import logger

from program.db.db import db_session
from program.media.media_entry import MediaEntry
from program.services.streaming.recache import recacher

# Anything the stored URL might be that an HTTP client cannot open. Providers
# use these to mean "ask me for a real link"; they are not transport schemes.
_INTERNAL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
_PLAYABLE_SCHEME = re.compile(r"^https?://", re.I)

# Keys are secrets even though they travel inside a URL, so log lines redact
# them rather than relying on nobody reading the logs.
_TOKEN_PARAM = re.compile(r"([?&](?:token|apikey|api_key|auth)=)[^&]*", re.I)


def redact(url: str | None) -> str:
    """Make a provider URL safe to log."""

    if not url:
        return "<none>"

    return _TOKEN_PARAM.sub(r"\1REDACTED", url)


@dataclass(frozen=True)
class PlayableMedia:
    """A resolved, HTTP-fetchable target for one media item."""

    url: str
    provider: str
    filename: str
    #: Bytes, as recorded when the file was downloaded. 0 when unknown --
    #: never guessed from the URL, which would be a claim the data cannot
    #: support.
    file_size: int = 0


def is_playable(url: str | None) -> bool:
    """True when `url` is something an HTTP client or ffmpeg can actually open."""

    return bool(url and _PLAYABLE_SCHEME.match(url))


def _provider_service(provider: str | None):
    """Find the downloader service that owns `provider`, if it is loaded."""

    if not provider:
        return None

    try:
        from program.services.filesystem.vfs.db import VFSDatabase

        downloader = di[VFSDatabase].downloader
    except Exception:
        # The VFS is not up (or DI is not wired, as in tests). Nothing to
        # resolve with -- the caller falls back to the stored URL.
        return None

    if not downloader:
        return None

    return next(
        (svc for svc in downloader.services.values() if svc.key == provider),
        None,
    )


def mint_url(original_filename: str) -> str | None:
    """
    Ask the provider for a fresh URL for `original_filename` and persist it.

    Returns None when the entry is unknown, the provider is not loaded, or the
    provider declines. Never raises for an ordinary provider failure, and never
    mutates the MediaItem -- see the module docstring.
    """

    with db_session() as session:
        entry = (
            session.query(MediaEntry)
            .filter(MediaEntry.original_filename == original_filename)
            .first()
        )

        if not entry or not entry.download_url:
            return None

        service = _provider_service(entry.provider)

        if not service:
            logger.debug(
                f"No loaded downloader for provider {entry.provider!r}; "
                f"cannot mint a URL for {original_filename}"
            )
            return None

        try:
            minted = service.unrestrict_link(entry.download_url)
        except Exception as e:
            # Provider errors can quote the request, key and all.
            logger.warning(
                f"Could not mint a playback URL for {original_filename}: {redact(str(e))}"
            )
            # An expired TorBox torrent looks exactly like this. The check acts
            # only if TorBox's listing confirms the files are gone.
            if entry.provider == "torbox":
                recacher.schedule(original_filename, getattr(service, "service", service))
            return None

        if not minted or not is_playable(minted.download):
            return None

        entry.unrestricted_url = minted.download
        session.commit()

        logger.debug(
            f"Minted playback URL for {original_filename}: {redact(minted.download)}"
        )

        return minted.download


#: How long a link check is believed, in seconds. The HLS routes verify on
#: every playlist and every segment request; without this, a viewer watching
#: an HLS stream sent the CDN a fresh one-byte request every few seconds for
#: the whole film -- the same per-file request budget a seek storm spends.
VERIFY_TTL = 60.0

#: url -> (checked at, status). Status 0 means the request itself failed.
_verified: dict[str, tuple[float, int]] = {}


def probe_status(url: str) -> int:
    """
    The CDN's answer to a one-byte range request, cached for ``VERIFY_TTL``.

    0 when the request could not be made at all. One byte is enough to learn
    whether the link is alive, and avoids pulling a gigabyte to find out.
    """

    import time

    import httpx

    now = time.monotonic()
    cached = _verified.get(url)

    if cached and now - cached[0] < VERIFY_TTL:
        return cached[1]

    try:
        with httpx.Client(follow_redirects=True, timeout=15) as client:
            status = client.get(url, headers={"Range": "bytes=0-0"}).status_code
    except Exception as e:
        logger.debug(f"Could not verify {redact(url)}: {redact(str(e))}")
        status = 0

    if len(_verified) > 512:
        _verified.clear()

    _verified[url] = (now, status)

    return status


def verify(url: str) -> bool:
    """
    Cheaply check that `url` still serves data.

    A stored CDN link can be well-formed and still be spent -- TorBox answers
    those with 400. Callers that hand the URL to ffmpeg need to know before they
    do, because ffmpeg cannot come back and ask for a fresh one.
    """

    return 0 < probe_status(url) < 400


class ProviderThrottled(Exception):
    """The CDN answered 429. The link is NOT spent, and minting will not help."""


def resolve(
    item_id: int, *, force: bool = False, check: bool = False, part: int = 0
) -> PlayableMedia:
    """
    Resolve a media item to a URL that can be fetched right now.

    Args:
        item_id: MediaItem id.
        force: Mint a new URL even when the stored one looks usable. Callers
            pass this after the stored URL has been rejected upstream.
        check: Verify the stored URL before returning it, minting a new one if
            it is dead. Callers that pass the URL to ffmpeg want this: ffmpeg
            gets one attempt and cannot retry through this module.
        part: Which file of a multi-file release to play, indexed into
            `MediaItem.media_parts`. 0 is the first part and the default, so
            every existing caller keeps the single-file behaviour it had.

    Raises:
        HTTPException: 404 when the item has no media or no such part, 502
            when no playable URL can be produced.
    """

    from fastapi import HTTPException

    from program.media.item import MediaItem

    with db_session() as session:
        item = session.get(MediaItem, item_id)

        if not item:
            raise HTTPException(status_code=404, detail="Item not found")

        parts = item.media_parts

        if not parts:
            raise HTTPException(status_code=404, detail="Item has no media file")

        if part < 0 or part >= len(parts):
            raise HTTPException(
                status_code=404,
                detail=f"Item has {len(parts)} part(s); no part {part}",
            )

        entry = parts[part]

        stored = entry.url
        provider = entry.provider or ""
        filename = entry.original_filename
        file_size = entry.file_size or 0

    # A stored URL is only worth trying when it is a real HTTP URL. An internal
    # reference has to be minted regardless of `force`.
    if not force and is_playable(stored):
        if not check:
            return PlayableMedia(url=stored, provider=provider, filename=filename, file_size=file_size)

        status = probe_status(stored)

        if 0 < status < 400:
            return PlayableMedia(url=stored, provider=provider, filename=filename, file_size=file_size)

        if status == 429:
            # A refusal, not an expiry. Minting asks the provider's API for a
            # new link to the same file, which the CDN refuses just the same --
            # measured -- and spends request budget on a file already over it.
            raise ProviderThrottled(filename)

    if minted := mint_url(filename):
        return PlayableMedia(url=minted, provider=provider, filename=filename, file_size=file_size)

    # Minting produced nothing usable. A stored URL that just failed `check` is
    # no better, so only fall back to one that was never tested.

    if is_playable(stored):
        # Minting failed but the stored URL is at least well-formed; let the
        # caller try it and surface the provider's own error.
        return PlayableMedia(url=stored, provider=provider, filename=filename, file_size=file_size)

    scheme_note = (
        f" (stored value {stored.split('://')[0]}:// is not fetchable)"
        if stored and _INTERNAL_SCHEME.match(stored)
        else ""
    )

    raise HTTPException(
        status_code=502,
        detail=f"Could not obtain a playable URL from {provider or 'the provider'}{scheme_note}",
    )


def availability(item_id: int, part: int = 0) -> dict:
    """Can this file be played right now, and if not, why -- for a person.

    A player calls this when playback fails (or before handing a title to
    another app), because a video element can only report "it did not work".
    When TorBox has thrown the files away, asking also starts the re-cache.
    """

    from fastapi import HTTPException

    def answer(playable: bool, state: str, message: str, progress: float | None = None) -> dict:
        return {"playable": playable, "state": state, "message": message, "progress": progress}

    reason = ""

    from program.media.item import MediaItem

    with db_session() as session:
        item = session.get(MediaItem, item_id)
        parts = item.media_parts if item else []
        entry = parts[part] if 0 <= part < len(parts) else None
        filename, provider, saved = (
            (entry.original_filename, entry.provider, entry.url) if entry else (None, None, None)
        )

    service = _provider_service(provider)
    torbox = getattr(service, "service", service) if provider == "torbox" else None

    if filename and torbox:
        if saved and is_playable(saved) and 0 < probe_status(saved) < 400:
            return answer(True, "ok", "Ready to play")

        # One listing request, BEFORE asking for a link: for a deleted release
        # that request fails slowly, with minutes of retries.
        found = recacher.check(filename, torbox)

        if found.state == "missing":
            return answer(False, "missing", found.message + ". It could not be sent again yet.")

        if found.state == "recaching":
            return answer(False, "recaching", "TorBox had deleted this release. " + found.message + ".", found.progress)

    try:
        media = resolve(item_id, check=True, part=part)
        status = probe_status(media.url)

        if 0 < status < 400:
            return answer(True, "ok", "Ready to play")

        reason = f"the saved link answers HTTP {status}" if status else "the saved link cannot be reached"
    except ProviderThrottled:
        return answer(False, "throttled", "The debrid service is rate limiting this file. Try again in a few minutes.")
    except HTTPException as refused:
        if refused.status_code == 404:
            return answer(False, "no_file", str(refused.detail))

        reason = str(refused.detail)

    return answer(False, "provider_error", f"Could not get a playable link: {reason}")
