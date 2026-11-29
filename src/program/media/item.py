"""MediaItem class"""

from datetime import datetime
from typing import Any, Literal, TYPE_CHECKING, Self, TypeVar

from kink import di
import sqlalchemy
from loguru import logger
from sqlalchemy import Dialect, Index, TypeDecorator
from sqlalchemy.orm import (
    Mapped,
    mapped_column,
    object_session,
    relationship,
    validates,
    MappedAsDataclass,
)
from sqlalchemy.orm.exc import DetachedInstanceError

from program.media.state import States
from program.media.subtitle_entry import SubtitleEntry
from program.db.db import db_session
from program.db.base_model import Base
from program.media.media_entry import MediaEntry
from program.media.part_ordering import order_parts
from program.apis.tvdb_api import SeriesRelease
from program.media.models import ActiveStream
from program.utils.time import utcnow

from .stream import Stream

if TYPE_CHECKING:
    from program.media.filesystem_entry import FilesystemEntry
    from program.media.local_copy import LocalCopy


TMediaItem = TypeVar("TMediaItem", bound="MediaItem")


class MediaItem(MappedAsDataclass, Base, kw_only=True):
    """MediaItem class"""

    class ActiveStreamDecorator(TypeDecorator[ActiveStream]):
        """Custom SQLAlchemy type decorator for ActiveStream JSON serialization"""

        impl = sqlalchemy.JSON
        cache_ok = True

        def process_bind_param(self, value: ActiveStream | None, dialect: Dialect):
            if value is None:
                return None

            return value.model_dump()

        def process_result_value(self, value: dict[str, Any] | None, dialect: Dialect):
            if value is None:
                return None

            return ActiveStream.model_validate(value)

    __tablename__ = "MediaItem"

    id: Mapped[int] = mapped_column(sqlalchemy.Integer, primary_key=True)
    imdb_id: Mapped[str | None]
    tvdb_id: Mapped[str | None]
    tmdb_id: Mapped[str | None]
    tpdb_id: Mapped[str | None]
    # Adult Empire product id. A second, independent identifier: titles found
    # in the brochure carry enough metadata to be downloaded without a TPDB
    # record, and TPDB details are filled in afterwards if a match turns up.
    adultempire_id: Mapped[str | None]
    #: StashDB scene UUID. A third independent identifier, for titles resolved
    #: from StashDB when TPDB has no record or is unavailable.
    #:
    #: Its own column rather than reusing `tpdb_id`, because a StashDB UUID is
    #: not a TPDB id: sharing the column would make every tpdb_id lookup,
    #: dedupe and "already in the library" check quietly wrong, and there
    #: would be no way to tell afterwards which provider a value came from.
    stashdb_id: Mapped[str | None]
    #: A person set or cleared this item's TPDB association by hand, so the
    #: automatic matcher must leave it alone.
    #:
    #: Without this, clearing a wrong match does not stick: the enrichment
    #: pass selects on `tpdb_id IS NULL`, so detaching only re-queues the item
    #: and the next run re-attaches whatever it picked before. Confirmed
    #: exactly that way -- a detached title was back on the same wrong record
    #: within the hour.
    tpdb_locked: Mapped[bool] = mapped_column(default=False, nullable=False)
    site_id: Mapped[str | None]
    site_name: Mapped[str | None]
    title: Mapped[str]
    poster_path: Mapped[str | None]
    type: Mapped[Literal["episode", "season", "show", "movie", "mediaitem"]] = (
        mapped_column(nullable=False)
    )
    requested_at: Mapped[datetime | None] = mapped_column(
        sqlalchemy.DateTime(timezone=True),
        default_factory=utcnow,
    )
    requested_by: Mapped[str | None]
    requested_id: Mapped[int | None]
    indexed_at: Mapped[datetime | None]
    scraped_at: Mapped[datetime | None]
    scraped_times: Mapped[int] = mapped_column(sqlalchemy.Integer, default=0)
    active_stream: Mapped[ActiveStream | None] = mapped_column(
        ActiveStreamDecorator,
        default=None,
    )
    # A release the user pinned from the detail page. The downloader tries it
    # ahead of its own quality ordering; None means "use the ordering".
    preferred_stream_hash: Mapped[str | None] = mapped_column(
        sqlalchemy.String, default=None
    )
    # Set while a candidate release is being fetched in the background as a
    # replacement for an already-downloaded active_stream. None the rest of
    # the time; cleared once the fetch succeeds or is abandoned.
    downloading_stream_hash: Mapped[str | None] = mapped_column(
        sqlalchemy.String, default=None
    )
    streams: Mapped[list[Stream]] = relationship(
        secondary="StreamRelation",
        back_populates="parents",
        lazy="selectin",
        cascade="all",
    )
    blacklisted_streams: Mapped[list[Stream]] = relationship(
        secondary="StreamBlacklistRelation",
        back_populates="blacklisted_parents",
        lazy="selectin",
        cascade="all",
    )

    aliases: Mapped[dict[str, list[str]] | None] = mapped_column(
        sqlalchemy.JSON,
        default=None,
    )
    is_anime: Mapped[bool | None] = mapped_column(sqlalchemy.Boolean, default=False)
    network: Mapped[str | None]
    country: Mapped[str | None]
    language: Mapped[str | None]
    aired_at: Mapped[datetime | None]
    year: Mapped[int | None]
    genres: Mapped[list[str] | None] = mapped_column(sqlalchemy.JSON, nullable=True)

    # ThePornDB (TPDB) adult metadata
    performers: Mapped[list[str] | None] = mapped_column(sqlalchemy.JSON, nullable=True)

    # Rating metadata (normalized for filtering)

    ## 0.0-10.0 scale (TMDB vote_average)
    rating: Mapped[float | None]

    ## US content rating (G, PG, PG-13, R, NC-17, TV-Y, TV-PG, TV-14, TV-MA, etc.)
    content_rating: Mapped[str | None]

    updated: Mapped[bool | None] = mapped_column(sqlalchemy.Boolean, default=False)
    guid: Mapped[str | None]
    overseerr_id: Mapped[int | None]
    last_state: Mapped[States | None] = mapped_column(
        sqlalchemy.Enum(States), default=States.Unknown
    )
    filesystem_entries: Mapped[list["FilesystemEntry"]] = relationship(
        "FilesystemEntry",
        back_populates="media_item",
        lazy="selectin",
        cascade="all, delete-orphan",
    )
    subtitles: Mapped[list[SubtitleEntry]] = relationship(
        SubtitleEntry,
        back_populates="media_item",
        lazy="selectin",
        cascade="all, delete-orphan",
        overlaps="filesystem_entries",
    )
    # The local-disk copy of this title, if one has been asked for. One per
    # item: "keep" is a property of the title, not of a particular release.
    local_copy: Mapped["LocalCopy | None"] = relationship(
        "LocalCopy",
        back_populates="media_item",
        lazy="selectin",
        uselist=False,
        cascade="all, delete-orphan",
    )
    failed_attempts: Mapped[int] = mapped_column(sqlalchemy.Integer, default=0)

    __mapper_args__ = {
        "polymorphic_identity": "mediaitem",
        "polymorphic_on": "type",
    }

    __table_args__ = (
        Index("ix_mediaitem_type", "type"),
        Index("ix_mediaitem_requested_by", "requested_by"),
        Index("ix_mediaitem_title", "title"),
        Index("ix_mediaitem_poster_path", "poster_path"),
        Index("ix_mediaitem_imdb_id", "imdb_id"),
        Index("ix_mediaitem_tvdb_id", "tvdb_id"),
        Index("ix_mediaitem_tmdb_id", "tmdb_id"),
        Index("ix_mediaitem_tpdb_id", "tpdb_id"),
        Index("ix_mediaitem_stashdb_id", "stashdb_id"),
        Index("ix_mediaitem_site_id", "site_id"),
        Index("ix_mediaitem_network", "network"),
        Index("ix_mediaitem_country", "country"),
        Index("ix_mediaitem_language", "language"),
        Index("ix_mediaitem_aired_at", "aired_at"),
        Index("ix_mediaitem_year", "year"),
        Index("ix_mediaitem_rating", "rating"),
        Index("ix_mediaitem_content_rating", "content_rating"),
        Index("ix_mediaitem_overseerr_id", "overseerr_id"),
        Index("ix_mediaitem_type_aired_at", "type", "aired_at"),  # Composite index
    )

    def __init__(self, item: dict[str, Any] | None) -> None:
        if item is None:
            return

        self.requested_at = item.get("requested_at", utcnow())
        self.requested_by = item.get("requested_by")
        self.requested_id = item.get("requested_id")

        self.indexed_at = None

        self.scraped_at = None
        self.scraped_times = 0
        self.streams = []
        self.blacklisted_streams = []

        # Media related
        self.title = item.get("title", "")
        self.poster_path = item.get("poster_path")
        self.imdb_id = item.get("imdb_id")
        self.tvdb_id = item.get("tvdb_id")
        self.tmdb_id = item.get("tmdb_id")
        self.tpdb_id = item.get("tpdb_id")
        # Easy to forget, and it fails silently in the worst possible way: the
        # column and `is_adult` both exist, so a Movie built from a brochure
        # entry looks fine while carrying no Adult Empire id at all. That makes
        # `is_adult` False, which sends the title to the mainstream indexer
        # categories and skips the adult relevance filter entirely -- a manual
        # scrape for "Pirates" came back with five Pirates of the Caribbean
        # films and nothing else.
        self.adultempire_id = item.get("adultempire_id")
        self.stashdb_id = item.get("stashdb_id")
        self.site_id = item.get("site_id")
        self.site_name = item.get("site_name")
        self.network = item.get("network")
        self.country = item.get("country")
        self.language = item.get("language")
        self.aired_at = item.get("aired_at")
        self.year = item.get("year")
        self.genres = item.get("genres", None)
        self.performers = item.get("performers", None)
        self.aliases = item.get("aliases", {})
        self.is_anime = item.get("is_anime", False)
        self.rating = item.get("rating")
        self.content_rating = item.get("content_rating")

        # Media server related
        self.updated = item.get("updated", False)
        self.guid = item.get("guid")

        # Overseerr related
        self.overseerr_id = item.get("overseerr_id")

        # Post-processing
        self.subtitles = item.get("subtitles", [])

    def store_state(
        self,
        given_state: States | None = None,
    ) -> tuple[States | None, States]:
        """Store the state of the item and notify about state changes."""

        previous_state = self.last_state

        if given_state is None:
            # Temporarily clear last_state to break feedback loops (like Paused -> Paused)
            # when dynamically recalculating the item's true current state
            self.last_state = States.Unknown
            new_state = self.state
            self.last_state = previous_state
        else:
            new_state = given_state

        self.last_state = new_state

        # Notify about state change via NotificationService
        if previous_state and previous_state != new_state:
            try:
                from program.program import Program

                services = di[Program].services

                assert services

                services.notifications.run(
                    item=self,
                    previous_state=previous_state,
                    new_state=new_state,
                )
            except Exception as e:
                # Fallback: log error but don't break state storage
                logger.debug(f"Failed to send state change notification: {e}")

        return (previous_state, new_state)

    def blacklist_active_stream(self) -> bool:
        """Blacklist the currently active stream for this item."""

        if not self.active_stream:
            logger.debug(f"No active stream for {self.log_string}, will not blacklist")
            return False

        def find_and_blacklist_stream(streams: list[Stream]) -> bool:
            stream = next(
                (
                    s
                    for s in streams
                    if self.active_stream and s.infohash == self.active_stream.infohash
                ),
                None,
            )

            if stream:
                self.blacklist_stream(stream)

                logger.debug(
                    f"Blacklisted stream {stream.infohash} for {self.log_string}"
                )

                return True

            return False

        if find_and_blacklist_stream(self.streams):
            return True

        if isinstance(self, Episode):
            if self.parent and find_and_blacklist_stream(self.parent.streams):
                return True

            if (
                self.parent
                and self.parent.parent
                and find_and_blacklist_stream(self.parent.parent.streams)
            ):
                return True

        logger.debug(
            f"Unable to find stream from item hierarchy for {self.log_string}, will not blacklist"
        )

        return False

    def blacklist_stream(self, stream: Stream) -> bool:
        """Blacklist a stream by moving it from streams to blacklisted_streams."""

        if stream in self.streams:
            self.streams.remove(stream)

            if stream not in self.blacklisted_streams:
                self.blacklisted_streams.append(stream)

            logger.debug(f"Blacklisted stream {stream.infohash} for {self.log_string}")

            return True

        return False

    def unblacklist_stream(self, stream: Stream) -> None:
        """Unblacklist a stream by moving it from blacklisted_streams to streams."""

        if stream in self.blacklisted_streams:
            self.blacklisted_streams.remove(stream)

            if stream not in self.streams:
                self.streams.append(stream)

            logger.debug(
                f"Unblacklisted stream {stream.infohash} for {self.log_string}"
            )

    def schedule(
        self,
        run_at: datetime,
        task_type: str = "episode_release",
        *,
        offset_seconds: int | None = None,
        reason: str | None = None,
    ) -> bool:
        """
        Schedule a task for this item at a specific time.

        Creates a ScheduledTask row (idempotent via unique index).
        Opens its own session (session-per-request).
        """

        from sqlalchemy.exc import IntegrityError
        from program.scheduling.models import ScheduledTask, ScheduledStatus

        if not self.id:
            logger.error("Cannot schedule task for unsaved item (missing id)")
            return False

        try:
            # Defensive: avoid scheduling in the past
            if run_at <= utcnow():
                logger.debug(
                    f"Refusing to schedule past/now task for {self.log_string} at {run_at.isoformat()} [{task_type}]"
                )
                return False
        except Exception:
            pass

        payload = {
            "item_id": int(self.id),
            "task_type": task_type,
            "scheduled_for": run_at,
            "status": ScheduledStatus.Pending,
            "offset_seconds": offset_seconds,
            "reason": reason,
        }

        try:
            with db_session() as session:
                st = ScheduledTask(**payload)
                session.add(st)
                session.commit()
                logger.info(
                    f"Scheduled {task_type} for {self.log_string} at {run_at.isoformat()} (offset={offset_seconds})"
                )
                return True
        except IntegrityError:
            logger.debug(
                f"Schedule already exists for item {self.id} at {run_at.isoformat()} [{task_type}]"
            )
            return False
        except Exception as e:
            logger.error(f"Failed to schedule task for {self.log_string}: {e}")
            return False

    @property
    def is_released(self) -> bool:
        """Check if an item has been released."""

        if not self.aired_at:
            return False

        now = utcnow()
        if not isinstance(self.aired_at, datetime):  # pyright: ignore[reportUnnecessaryIsInstance]
            now = now.date()
        elif self.aired_at.tzinfo is None:
            now = now.replace(tzinfo=None)
        return self.aired_at <= now

    @property
    def state(self) -> States:
        return self._determine_state()

    def _determine_state(self) -> States:
        if self.updated:
            return States.Completed
        elif self.available_in_vfs:
            return States.Symlinked

        if self.last_state == States.Paused:
            return States.Paused

        if self.last_state == States.Failed:
            return States.Failed
        elif self.filesystem_entry:
            return States.Downloaded
        elif self.is_scraped():
            return States.Scraped
        
        if self.title and self.is_released:
            return States.Indexed
        elif self.title:
            return States.Unreleased
        elif (
            self.imdb_id or self.tmdb_id or self.tvdb_id or self.tpdb_id
        ) and self.requested_by:
            return States.Requested

        return States.Unknown

    def is_scraped(self) -> bool:
        """Check if the item has been scraped."""

        try:
            has_streams = len(self.streams) > 0
            if not has_streams:
                return False

            return any(
                stream not in self.blacklisted_streams for stream in self.streams
            )
        except DetachedInstanceError:
            # If detached, we can only return true if the relationship was already loaded
            return False
        except Exception as e:
            logger.error(f"Error in is_scraped for {self.log_string}: {e}")
            return False

    def to_dict(self) -> dict[str, Any]:
        """Convert item to dictionary (API response)"""

        from program.services.streaming.library_health import shown_state

        parent_title = self.title
        season_number = None
        episode_number = None
        parent_ids = {
            "imdb_id": self.imdb_id,
            "tvdb_id": self.tvdb_id,
            "tmdb_id": self.tmdb_id,
            "tpdb_id": self.tpdb_id,
        }

        if isinstance(self, Season):
            parent_title = self.parent.title
            season_number = self.number
            parent_ids["imdb_id"] = self.parent.imdb_id
            parent_ids["tvdb_id"] = self.parent.tvdb_id
            parent_ids["tmdb_id"] = self.parent.tmdb_id
            parent_ids["tpdb_id"] = self.parent.tpdb_id
        elif isinstance(self, Episode):
            parent_title = self.parent.parent.title
            season_number = self.parent.number
            episode_number = self.number
            parent_ids["imdb_id"] = self.parent.parent.imdb_id
            parent_ids["tvdb_id"] = self.parent.parent.tvdb_id
            parent_ids["tmdb_id"] = self.parent.parent.tmdb_id
            parent_ids["tpdb_id"] = self.parent.parent.tpdb_id

        data = {
            "id": str(self.id),
            "title": self.title,
            "poster_path": self.poster_path,
            "type": self.type,
            "parent_title": parent_title,
            "season_number": season_number,
            "episode_number": episode_number,
            "imdb_id": self.imdb_id,
            "tvdb_id": self.tvdb_id,
            "tmdb_id": self.tmdb_id,
            "tpdb_id": self.tpdb_id,
            "site_name": self.site_name,
            "performers": self.performers,
            "parent_ids": parent_ids,
            # A release TorBox deleted is not "Completed" to anyone looking.
            "state": shown_state(self.id, self.last_state.name if self.last_state else self.state.name),
            "aired_at": str(self.aired_at),
            "genres": self.genres,
            "is_anime": bool(self.is_anime),
            "guid": self.guid,
            "rating": self.rating,
            "content_rating": self.content_rating,
            "requested_at": str(self.requested_at),
            "requested_by": self.requested_by,
            "scraped_at": str(self.scraped_at),
            "scraped_times": self.scraped_times,
        }

        if isinstance(self, (Show, Season)):
            data["parent_ids"] = parent_ids

        return data

    def to_extended_dict(
        self,
        with_streams: bool = False,
    ) -> dict[str, Any]:
        """Convert item to extended dictionary (API response)"""

        extended_dict = self.to_dict()

        if isinstance(self, Show):
            extended_dict["seasons"] = [
                season.to_extended_dict(with_streams=with_streams)
                for season in self.seasons
            ]
        elif isinstance(self, Season):
            extended_dict["episodes"] = [
                episode.to_extended_dict(with_streams=with_streams)
                for episode in self.episodes
            ]

        extended_dict["language"] = self.language
        extended_dict["country"] = self.country
        extended_dict["network"] = self.network

        if with_streams:
            extended_dict["streams"] = [stream.to_dict() for stream in self.streams]
            extended_dict["blacklisted_streams"] = [
                stream.to_dict() for stream in self.blacklisted_streams
            ]
            extended_dict["active_stream"] = self.active_stream
        extended_dict["number"] = (
            self.number if isinstance(self, Episode | Season) else None
        )
        extended_dict["is_anime"] = bool(self.is_anime)

        extended_dict["filesystem_entry"] = (
            self.filesystem_entry.to_dict() if self.filesystem_entry else None
        )
        extended_dict["media_metadata"] = (
            self.filesystem_entry.media_metadata
            if isinstance(self.filesystem_entry, MediaEntry)
            else None
        )
        extended_dict["subtitles"] = [subtitle.to_dict() for subtitle in self.subtitles]

        # Include embedded subtitles from media_metadata
        if self.media_entry and self.media_entry.media_metadata:
            embedded_subs = self.media_entry.media_metadata.subtitle_tracks

            if embedded_subs:
                extended_dict["subtitles"].extend(
                    [sub.model_dump() for sub in embedded_subs]
                )

        return extended_dict

    def __iter__(self):
        for attr, _ in vars(self).items():
            yield attr

    def __eq__(self, other: object):
        if type(other) == type(self):
            return self.id == other.id

        return False

    def _copy_common_attributes(self, other: "MediaItem") -> None:
        """Copy common attributes from another MediaItem."""

        self.id = other.id

    def get(self, key: str, default: Any = None):
        """Get item attribute"""

        return getattr(self, key, default)

    def set(self, key: str, value: Any):
        """Set item attribute"""

        _set_nested_attr(self, key, value)

    @property
    def top_title(self) -> str:
        """
        Return the top-level title for this media item.

        Returns:
            str: The show's title for seasons and episodes (parent for season, grandparent for episode); otherwise the item's own title.
        """

        if isinstance(self, Season):
            return self.parent.title
        elif isinstance(self, Episode):
            return self.parent.parent.title
        else:
            return self.title

    @property
    def is_adult(self) -> bool:
        """Whether this item is adult content.

        Either identifier qualifies. This gates the XXX indexer category, so
        missing the Adult Empire case would send brochure titles to the
        scrapers as though they were mainstream films -- searched in the wrong
        categories, on indexers that do not carry them.
        """

        return bool(self.tpdb_id or self.adultempire_id or self.stashdb_id)

    # Filesystem entry properties
    @property
    def filesystem_entry(self) -> "FilesystemEntry | None":
        """
        Return the filesystem entry RivenVFS should serve for this media item.

        An item can hold more than one entry when a candidate-release
        re-download kept the previous file as an available alternate; the
        active one (`is_active=True`) wins. Falls back to the first entry if
        none are flagged active (rows written before this flag existed).

        Returns:
            The active `FilesystemEntry` instance if any exist, otherwise `None`.
        """

        if not self.filesystem_entries:
            return None

        active = [entry for entry in self.filesystem_entries if entry.is_active]

        return active[0] if active else self.filesystem_entries[0]

    @property
    def media_entry(self) -> "MediaEntry | None":
        """
        Return the active MediaEntry for this media item, if any.

        Returns:
            The active `MediaEntry` instance if any exist, otherwise `None`.
        """

        parts = self.media_parts

        return parts[0] if parts else None

    @property
    def media_parts(self) -> list["MediaEntry"]:
        """Every playable file of the CURRENT release, in playing order.

        A scene compilation arrives as one torrent holding five or six files,
        and each of them is a MediaEntry against this item. Playback used to
        take `media_entries[0]` and call that the title, so five of the six
        scenes were downloaded, mounted, and unreachable -- the player had no
        way to name them and the UI never said they existed.

        Two things are being separated here:

        * Files of ONE release, which are parts of the same title and belong
          in a playlist together.
        * Files left over from a DIFFERENT release -- a candidate that was
          swapped out -- which are not parts of anything and must not appear.
          They are told apart by `stream_infohash`, which records the release
          each file came from.

        `active_stream` names the release in play, so it decides. When it says
        nothing (an older item, or a file with no recorded infohash) the
        `is_active` flag is the fallback, and failing that everything is
        returned in order -- degrading to today's behaviour rather than to an
        empty player.
        """

        media_entries = [
            entry for entry in self.filesystem_entries if isinstance(entry, MediaEntry)
        ]

        if not media_entries:
            return []

        # Feature first, bonus material last, and numbered scenes in their
        # own order rather than the filesystem's. There is no index column to
        # order by, so the rule reads the filenames -- see `part_ordering`,
        # which is measured and lives apart so it can be tested without a
        # database.
        media_entries = order_parts(media_entries)

        # An ActiveStream model, not a dict: the column is JSON but it comes
        # back through a TypeDecorator, so `.get` is not available on it
        # however much the stored value looks like one.
        infohash = self.active_stream.infohash if self.active_stream else None

        if infohash:
            current = [
                entry for entry in media_entries if entry.stream_infohash == infohash
            ]

            if current:
                return current

        active = [entry for entry in media_entries if entry.is_active]

        if active:
            # Everything sharing the active file's release travels with it;
            # an active entry with no infohash is alone by definition.
            active_hash = active[0].stream_infohash

            if active_hash:
                return [
                    entry
                    for entry in media_entries
                    if entry.stream_infohash == active_hash
                ]

            return active

        return media_entries

    @property
    def available_in_vfs(self) -> bool:
        """
        Indicates whether any filesystem entry for this media item is available in the mounted VFS.

        Returns:
            `true` if at least one associated filesystem entry is available in the mounted VFS, `false` otherwise.
        """

        return (
            any(fe.available_in_vfs for fe in self.filesystem_entries)
            if self.filesystem_entries
            else False
        )

    def get_top_imdb_id(self) -> str | None:
        """
        Return the IMDb identifier for the top-level item in the hierarchy.

        Returns:
            imdb_id (str | None): IMDb identifier string from the show (top-level) when this item is a season or episode; otherwise the item's own `imdb_id`. May be `None` if no identifier is set.
        """

        if isinstance(self, Season):
            return self.parent.imdb_id
        elif isinstance(self, Episode):
            return self.parent.parent.imdb_id

        return self.imdb_id

    def get_aliases(self) -> dict[str, list[str]] | None:
        """Get the aliases of the item."""

        if isinstance(self, Season):
            return self.parent.aliases
        elif isinstance(self, Episode):
            return self.parent.parent.aliases
        else:
            return self.aliases

    def __hash__(self):
        return hash(self.id)

    def reset(self):
        """
        Reset this item's internal state and recursively reset child items when applicable.

        For a show, resets all seasons and their episodes; for a season, resets its episodes. After child resets, resets this item and updates its stored state.
        """

        if isinstance(self, Show):
            for season in self.seasons:
                for episode in season.episodes:
                    episode._reset()

                season._reset()
        elif isinstance(self, Season):
            for episode in self.episodes:
                episode._reset()

        self._reset()
        self.store_state()

    def _reset(self):
        """
        Reset the media item and its related associations to prepare for rescraping.

        Clears filesystem entries, subtitles, active and related streams, and resets
        scraping-related metadata (updated, scraped_at, scraped_times, failed_attempts).

        ORM cascade handles deletion of associated records. VFS sync is called to remove
        this item's nodes from the VFS tree (targeted removal, not full rebuild).

        Note: VFS sync is called BEFORE clearing entries so it can still access them
        to generate the paths to remove. The entries aren't committed yet, so they're
        still accessible in the session.
        """

        # Remove VFS nodes BEFORE clearing entries (so we can still access them)
        from program.program import riven

        assert riven.services

        filesystem_service = riven.services.filesystem

        if filesystem_service.riven_vfs:
            filesystem_service.riven_vfs.remove(self)

        # Clear filesystem entries - ORM automatically deletes orphaned entries
        self.filesystem_entries.clear()

        # Clear subtitles (event listener deletes files from disk on commit)
        self.subtitles.clear()

        # Clear streams using ORM relationship operations (database CASCADE handles orphans)
        self.streams.clear()
        self.active_stream = None

        # Reset scraping metadata
        self.updated = False
        self.scraped_at = None
        self.scraped_times = 0
        self.failed_attempts = 0

        logger.debug(f"Item {self.log_string} has been reset")

    @property
    def log_string(self) -> str:
        if self.title:
            return self.title
        elif self.id:
            return f"Item ID {self.id}"
        elif self.tmdb_id and not self.imdb_id:
            return f"TMDB ID {self.tmdb_id}"
        elif self.tvdb_id and not self.tmdb_id:
            return f"TVDB ID {self.tvdb_id}"
        elif self.imdb_id and (not self.tmdb_id and not self.tvdb_id):
            return f"IMDB ID {self.imdb_id}"

        return "Unknown"

    def is_parent_blocked(self) -> bool:
        """Return True if self or any parent is paused using targeted lookups (no relationship refresh)."""

        if self.last_state == States.Paused:
            return True

        session = object_session(self)

        if session and session.is_active and isinstance(self, (Season, Episode)):
            session.refresh(self, ["parent"])

            if self.parent:
                return self.parent.is_parent_blocked()

        return False


class Movie(MediaItem):
    """Movie class"""

    __tablename__ = "Movie"

    id: Mapped[int] = mapped_column(
        sqlalchemy.ForeignKey("MediaItem.id", ondelete="CASCADE"), primary_key=True
    )

    __mapper_args__ = {
        "polymorphic_identity": "movie",
        "polymorphic_load": "selectin",
    }

    def copy(self, other: "Self") -> Self:
        super()._copy_common_attributes(other)

        return self

    def __init__(self, item: dict[str, Any] | None = None):
        self.type = "movie"

        super().__init__(item)

    def __repr__(self):
        return f"Movie:{self.log_string}:{self.state.name}"

    def __hash__(self):
        return super().__hash__()


class Show(MediaItem):
    """Show class"""

    class SeriesReleaseDecorator(TypeDecorator[SeriesRelease]):
        """Custom SQLAlchemy type decorator for SeriesRelease JSON serialization"""

        impl = sqlalchemy.JSON
        cache_ok = True

        def process_bind_param(self, value: SeriesRelease | None, dialect: Dialect):
            if value is None:
                return None

            return value.model_dump()

        def process_result_value(self, value: dict[str, Any] | None, dialect: Dialect):
            if value is None:
                return None

            return SeriesRelease.model_validate(value)

    __tablename__ = "Show"

    id: Mapped[int] = mapped_column(
        sqlalchemy.ForeignKey("MediaItem.id", ondelete="CASCADE"), primary_key=True
    )
    seasons: Mapped[list["Season"]] = relationship(
        back_populates="parent",
        foreign_keys="Season.parent_id",
        lazy="selectin",
        cascade="all, delete-orphan",
        order_by="Season.number",
    )
    tvdb_status: Mapped[str | None]
    release_data: Mapped[SeriesRelease] = mapped_column(SeriesReleaseDecorator)

    __mapper_args__ = {
        "polymorphic_identity": "show",
        "polymorphic_load": "selectin",
    }

    @property
    def top_parent(self) -> "Show":
        """Return the top-level parent"""

        return self

    def __init__(self, item: dict[str, Any] | None = None):
        self.type = "show"

        if item:
            self.locations = item.get("locations", [])
            self.seasons = item.get("seasons", [])

            release_data = item.get("release_data")

            if release_data:
                self.release_data = SeriesRelease.model_validate(release_data)

            self.tvdb_status = item.get("tvdb_status")

        super().__init__(item)

    def _determine_state(self):
        if len(self.seasons) > 0:
            if all(season.state == States.Paused for season in self.seasons):
                return States.Paused

            if all(season.state == States.Failed for season in self.seasons):
                return States.Failed

            if all(season.state == States.Completed for season in self.seasons):
                # Check TVDB status - only mark as Completed if the show has ended
                # If status is "Continuing" or "Upcoming", the show is still ongoing
                if self.tvdb_status and self.tvdb_status.lower() in [
                    "continuing",
                    "upcoming",
                ]:
                    return States.Ongoing

                return States.Completed

            if any(
                season.state in [States.Ongoing, States.Unreleased]
                for season in self.seasons
            ):
                return States.Ongoing

            if any(
                season.state in (States.Completed, States.PartiallyCompleted)
                for season in self.seasons
            ):
                return States.PartiallyCompleted

            if any(season.state == States.Symlinked for season in self.seasons):
                return States.Symlinked

            if any(season.state == States.Downloaded for season in self.seasons):
                return States.Downloaded

            if self.is_scraped():
                return States.Scraped

            if any(season.state == States.Indexed for season in self.seasons):
                return States.Indexed

            if all(not season.is_released for season in self.seasons):
                return States.Unreleased

            if any(season.state == States.Requested for season in self.seasons):
                return States.Requested

            return States.Unknown
        else:
            return States.Unreleased

    def store_state(
        self,
        given_state: States | None = None,
    ) -> tuple[States | None, States]:
        if given_state is not None:
            for season in self.seasons:
                season.store_state(given_state)

        return super().store_state(given_state)

    def __repr__(self):
        return f"Show:{self.log_string}:{self.state.name}"

    def __hash__(self):
        return super().__hash__()

    def copy(self, other: "Self") -> Self:
        super()._copy_common_attributes(other)

        self.seasons = []

        for season in other.seasons:
            new_season = Season().copy(season, False)
            new_season.parent = self
            self.seasons.append(new_season)

        return self

    def add_season(self, season: "Season"):
        """Add season to show"""

        if season.number not in [s.number for s in self.seasons]:
            self.seasons.append(season)
            season.parent = self
            self.seasons = sorted(self.seasons, key=lambda s: s.number)

    def get_absolute_episode(
        self,
        episode_number: int,
        season_number: int | None = None,
    ) -> "Episode | None":
        """Get the absolute episode number based on season and episode."""

        if not episode_number or episode_number == 0:
            return None

        if season_number is not None:
            season = next((s for s in self.seasons if s.number == season_number), None)

            if season:
                episode = next(
                    (e for e in season.episodes if e.number == episode_number), None
                )

                if episode:
                    return episode

        episode_count = 0

        for season in self.seasons:
            for episode in season.episodes:
                episode_count += 1

                if episode_count == episode_number:
                    return episode

        return None


class Season(MediaItem):
    """Season class"""

    __tablename__ = "Season"

    id: Mapped[int] = mapped_column(
        sqlalchemy.ForeignKey("MediaItem.id", ondelete="CASCADE"), primary_key=True
    )
    number: Mapped[int] = mapped_column(
        sqlalchemy.Integer,
    )
    parent_id: Mapped[int] = mapped_column(
        sqlalchemy.ForeignKey("Show.id", ondelete="CASCADE"), use_existing_column=True
    )
    parent: Mapped["Show"] = relationship(
        lazy="selectin",
        back_populates="seasons",
        foreign_keys="Season.parent_id",
    )
    episodes: Mapped[list["Episode"]] = relationship(
        back_populates="parent",
        foreign_keys="Episode.parent_id",
        lazy="selectin",
        cascade="all, delete-orphan",
        order_by="Episode.number",
    )
    __mapper_args__ = {
        "polymorphic_identity": "season",
        "polymorphic_load": "selectin",
    }

    @property
    def top_parent(self) -> "Show":
        """Return the top-level parent"""

        return self.parent

    def store_state(
        self,
        given_state: States | None = None,
    ) -> tuple[States | None, States]:
        if given_state is not None:
            for episode in self.episodes:
                episode.store_state(given_state)

        return super().store_state(given_state)

    def __init__(self, item: dict[str, Any] | None = None):
        self.type = "season"

        if item:
            if number := item.get("number", None):
                self.number = number

            self.episodes = item.get("episodes", [])

        super().__init__(item)

    def _determine_state(self):
        if len(self.episodes) > 0:
            if all(episode.state == States.Paused for episode in self.episodes):
                return States.Paused

            if all(episode.state == States.Failed for episode in self.episodes):
                return States.Failed

            if all(episode.state == States.Completed for episode in self.episodes):
                return States.Completed

            if any(episode.state == States.Unreleased for episode in self.episodes):
                if any(episode.state != States.Unreleased for episode in self.episodes):
                    return States.Ongoing

            if any(episode.state == States.Completed for episode in self.episodes):
                return States.PartiallyCompleted

            if any(episode.state == States.Symlinked for episode in self.episodes):
                return States.Symlinked

            if any(episode.state == States.Downloaded for episode in self.episodes):
                return States.Downloaded

            if self.is_scraped():
                return States.Scraped

            if any(episode.state == States.Indexed for episode in self.episodes):
                return States.Indexed

            if any(episode.state == States.Unreleased for episode in self.episodes):
                return States.Unreleased

            if any(episode.state == States.Requested for episode in self.episodes):
                return States.Requested

            return States.Unknown
        else:
            return States.Unreleased

    @property
    def is_released(self) -> bool:
        return any(episode.is_released for episode in self.episodes)

    def __getattribute__(self, name: str):
        """Override attribute access to inherit from parent show if not set"""

        # List of attributes that should be inherited from parent
        inherited_attrs = {
            "genres",
            "country",
            "network",
            "language",
            "is_anime",
            "rating",
            "content_rating",
            "poster_path",
        }

        # Get the value normally first
        value = object.__getattribute__(self, name)

        # If it's an inherited attribute and the value is empty/None, try to get from parent
        if name in inherited_attrs and not value:
            try:
                return getattr(self.parent, name, value)
            except AttributeError:
                pass

        return value

    def __repr__(self):
        return f"Season:{self.number}:{self.state.name}"

    def __hash__(self):
        return super().__hash__()

    @validates("number")
    def validate_number(self, _: str, value: int) -> int:
        if value <= 0:
            raise ValueError("Season number must be a positive integer")

        return value

    def copy(self, other: "Self", copy_parent: bool = True) -> Self:
        super()._copy_common_attributes(other)

        for episode in other.episodes:
            new_episode = Episode().copy(episode, False)
            new_episode.parent = self
            self.episodes.append(new_episode)

        self.number = other.number

        if copy_parent and other.parent:
            self.parent = Show().copy(other.parent)

        return self

    def add_episode(self, episode: "Episode"):
        """Add episode to season"""

        if episode.number in [e.number for e in self.episodes]:
            return

        self.episodes.append(episode)
        episode.parent = self
        self.episodes = sorted(self.episodes, key=lambda e: e.number)

    @property
    def log_string(self):
        try:
            return self.parent.log_string + " S" + str(self.number).zfill(2)
        except DetachedInstanceError:
            return f"Season {self.number}"

    @property
    def top_title(self) -> str:
        """Get the top title of the season."""

        return self.parent.title


class Episode(MediaItem):
    """Episode class"""

    __tablename__ = "Episode"
    id: Mapped[int] = mapped_column(
        sqlalchemy.ForeignKey("MediaItem.id", ondelete="CASCADE"), primary_key=True
    )
    number: Mapped[int]
    parent_id: Mapped[int] = mapped_column(
        sqlalchemy.ForeignKey("Season.id", ondelete="CASCADE"), use_existing_column=True
    )
    parent: Mapped["Season"] = relationship(
        back_populates="episodes",
        foreign_keys="Episode.parent_id",
        lazy="selectin",
    )
    absolute_number: Mapped[int | None]

    __mapper_args__ = {
        "polymorphic_identity": "episode",
        "polymorphic_load": "selectin",
    }

    @validates("number")
    def validate_number(self, _: str, value: int) -> int:
        if value <= 0:
            raise ValueError("Episode number must be a positive integer")

        return value

    @property
    def top_parent(self) -> "Show":
        """Return the top-level parent"""

        return self.parent.parent

    def __init__(self, item: dict[str, Any] | None = None):
        self.type = "episode"

        if item:
            if number := item.get("number", None):
                self.number = number

        super().__init__(item)

    def __repr__(self):
        return f"Episode:{self.number}:{self.state.name}"

    def __hash__(self):
        return super().__hash__()

    def copy(self, other: "Self", copy_parent: bool = True) -> Self:
        super()._copy_common_attributes(other)

        self.number = other.number

        if copy_parent and other.parent:
            self.parent = Season().copy(other.parent)

        return self

    def __getattribute__(self, name: str):
        """Override attribute access to inherit from parent show (through season) if not set"""

        # List of attributes that should be inherited from parent show
        inherited_attrs = {
            "genres",
            "country",
            "network",
            "language",
            "is_anime",
            "rating",
            "content_rating",
            "poster_path",
        }

        # Get the value normally first
        value = object.__getattribute__(self, name)

        # If it's an inherited attribute and the value is empty/None, try to get from parent show
        if name in inherited_attrs and not value:
            try:
                return getattr(self.parent.parent, name, value)
            except AttributeError:
                pass

        return value

    @property
    def log_string(self):
        try:
            return f"{self.parent.log_string}E{self.number:02}"
        except DetachedInstanceError:
            return f"Episode {self.number}"

    @property
    def top_title(self) -> str:
        return self.top_parent.title


def _set_nested_attr(obj: object, key: str, value: Any):
    if "." in key:
        (current_key, rest_of_keys) = key.split(".", 1)

        if not hasattr(obj, current_key):
            raise AttributeError(f"Object does not have the attribute '{current_key}'.")

        current_obj = getattr(obj, current_key)

        _set_nested_attr(current_obj, rest_of_keys, value)
    elif isinstance(obj, dict):
        obj[key] = value
    else:
        setattr(obj, key, value)


ProcessedItemType = Literal["movie", "show", "season", "episode"]
