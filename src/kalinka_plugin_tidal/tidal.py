"""TIDAL's pages and music entities exposed through the Kalinka catalog API."""

import base64
import hashlib
import io
import json
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from dataclasses import dataclass
from functools import partial
from urllib.parse import unquote, urlsplit

import tidalapi
from tidalapi.mix import Mix, MixV2
from tidalapi.exceptions import ObjectNotFound
from tidalapi.page import PageItem, PageLink

from kalinka_plugin_sdk.datamodel import (
    Album,
    Artist,
    BrowseItem,
    BrowseItemList,
    Catalog,
    CatalogRole,
    CoverImage,
    EmptyList,
    EntityId,
    EntityType,
    FavoriteIds,
    Owner,
    Playlist,
    Preview,
    PreviewContentType,
    PreviewType,
    Track,
)
from kalinka_plugin_sdk.filters import UnsupportedFilter, or_unfiltered
from kalinka_plugin_sdk.inputmodule import (
    ContentInfo,
    DirectUrl,
    InputModule,
    ModuleAsset,
    ModuleCapability,
    SearchType,
    SourceUnavailableError,
    TrackInfo,
    TrackSource,
)

from .client import CatalogPage
from .favourites import Favourites, favourite_target
from .paging import (
    Listing,
    item_path,
    page_total,
    read_page,
    reported_count,
)
from .track_format import listed_format

PAGES = {
    "home": ("Home", "home"),
    "explore": ("Explore", "explore"),
    "genres": ("Genres", "genres"),
    "moods": ("Moods", "moods"),
    "mixes": ("My Mixes", "mixes"),
}
KINDS = {
    EntityType.TRACK: tidalapi.Track,
    EntityType.ALBUM: tidalapi.Album,
    EntityType.ARTIST: tidalapi.Artist,
    EntityType.PLAYLIST: tidalapi.Playlist,
}
MAX_LIMIT = 50
# SDK 3.22: the server keeps TIDAL's search order. Older servers rank by name.
RANKED_SEARCH = getattr(ModuleCapability, "RANKED_SEARCH", None)
# SDK 3.24: the server offers to mark items only of a source that reports it.
FAVORITES = getattr(ModuleCapability, "FAVORITES", None)
MP4_MIME_TYPES = frozenset({"audio/mp4", "audio/m4a"})


def entity_id(kind, value):
    return EntityId(source="tidal", type=kind, id=str(value))


def route(*parts):
    """Self-contained routes survive server restarts; ':' is reserved by EntityId."""
    data = json.dumps(parts, separators=(",", ":")).encode()
    return "r-" + base64.urlsafe_b64encode(data).decode().rstrip("=")


def parse_route(value):
    try:
        if not value.startswith("r-") or len(value) > 8192:
            raise ValueError
        data = value[2:]
        parts = json.loads(
            base64.b64decode(
                data + "=" * (-len(data) % 4), altchars=b"-_", validate=True
            )
        )
        if (
            not isinstance(parts, list)
            or not parts
            or not all(isinstance(p, str) for p in parts)
        ):
            raise ValueError
        return parts
    except (ValueError, UnicodeError):
        raise LookupError("Unknown TIDAL catalog.") from None


def page_path(value):
    """Only relative catalog paths may reach a client carrying account tokens."""
    if not isinstance(value, str):
        raise LookupError("Unsupported TIDAL page link.")
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise LookupError("Unsupported TIDAL page link.") from None
    path = unquote(parsed.path)
    if (
        parsed.scheme
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or not path.startswith("pages/")
        or "\\" in path
        or any(part in (".", "..", "") for part in path.split("/"))
    ):
        raise LookupError("Unsupported TIDAL page link.")
    return path


def page_route(link):
    """A page link or a shelf's 'View all' can point outside pages/."""
    if link:
        try:
            return route("page", page_path(link.api_path))
        except LookupError:
            pass
    return None


def promotion_kind(item):
    if not isinstance(item.type, str) or not item.artifact_id:
        return None
    kind = item.type.lower()
    return kind if kind in KINDS else None


def page_item_type(item):
    """What the client will see, without resolving or caching the whole page."""
    for kind, cls in KINDS.items():
        if isinstance(item, cls):
            return PreviewContentType(kind.value)
    if isinstance(item, (Mix, MixV2)):
        return PreviewContentType.CATALOG
    if isinstance(item, PageLink) and page_route(item):
        return PreviewContentType.CATALOG
    if isinstance(item, PageItem) and promotion_kind(item):
        return PreviewContentType.CATALOG
    return None


@dataclass
class Shelf:
    key: str
    title: str
    items: list
    kinds: set[PreviewContentType]
    more_page: str | None
    more_title: str
    carousel_size: int | None = None

    @property
    def content(self):
        return next(iter(self.kinds)) if len(self.kinds) == 1 else None

    @property
    def mixes(self):
        # A mix opens a track listing, but has its own cover and can be
        # played directly. Other catalog children may just be page links.
        return self.content == PreviewContentType.CATALOG and all(
            isinstance(item, (Mix, MixV2)) for item in self.items
        )

    @property
    def generic(self):
        return self.title.strip().casefold() in ("", "featured")

    def catalog(self, parent):
        title = self.title
        if self.generic and self.content and self.content != PreviewContentType.CATALOG:
            title = self.content.value.title() + "s"
        return catalog(
            route("category", parent, self.key),
            title,
            content=self.content,
            role=CatalogRole.DISCOVERY if self.carousel_size else None,
            carousel_size=self.carousel_size,
        )


def preview(content=None, *, carousel_size=None):
    """Mixed discovery pages preview their shelves in place. Tracks stay rows."""
    layout = PreviewType.IMAGE_TEXT
    if carousel_size:
        layout = PreviewType.CAROUSEL
    elif content == PreviewContentType.TRACK:
        layout = PreviewType.TILE
    return Preview(
        type=layout,
        content_type=content,
        items_count=carousel_size or 10,
        rows_count=1 if carousel_size else 2,
    )


def catalog(
    value, title, *, content=None, role=None, image=None, can_add=False, carousel_size=None
):
    eid = entity_id(EntityType.CATALOG, value)
    return BrowseItem(
        id=eid,
        name=title,
        can_browse=True,
        can_add=can_add,
        catalog=Catalog(
            id=eid,
            title=title,
            image=image,
            role=role,
            preview_config=preview(content, carousel_size=carousel_size),
        ),
    )


def cover(item):
    if item is None:
        return None
    # 320 works for every type. Artist pictures have no 640 size; the others
    # (albums, playlists and both mix types) have no 750.
    large = 750 if isinstance(item, tidalapi.Artist) else 640
    # A playlist without a square picture falls back to its 1080x720 wide one.
    wide = isinstance(item, tidalapi.Playlist) and not item.square_picture
    try:
        return CoverImage(
            small=item.image(320),
            thumbnail=item.image(320),
            large=item.image(large),
            aspect_ratio=1080 / 720 if wide else 1.0,
        )
    except (AttributeError, ValueError, TypeError):
        return None


def promotion_cover(value):
    if not value:
        return None
    path = str(value).replace("-", "/")
    # Promotion banners exist only in these landscape sizes; square ones 403.
    return CoverImage(
        **{
            key: f"https://resources.tidal.com/images/{path}/{size}.jpg"
            for key, size in (
                ("small", "550x400"),
                ("thumbnail", "550x400"),
                ("large", "1100x800"),
            )
        },
        aspect_ratio=1100 / 800,
    )


def artist_metadata(item):
    if item is None:
        return None
    return Artist(
        id=entity_id(EntityType.ARTIST, item.id),
        name=item.name or "",
        image=cover(item),
    )


def album_metadata(item, performer=None):
    if item is None:
        return Album(id=entity_id(EntityType.ALBUM, ""), title="", artist=performer)
    return Album(
        id=entity_id(EntityType.ALBUM, item.id),
        title=item.name or "",
        artist=artist_metadata(item.artist) or performer,
        image=cover(item),
        duration=max(0, item.duration or 0),
        track_count=max(0, item.num_tracks or 0),
    )


def is_empty_profile(artist_json):
    """An artist search hit with nothing released under it.

    TIDAL's search lists profiles that hold no albums, singles or tracks.
    Artists with releases carry a picture, an album cover to fall back on or
    an artist mix; these profiles carry none.
    """
    return not (
        artist_json.get("picture")
        or artist_json.get("selectedAlbumCoverFallback")
        or artist_json.get("mixes")
    )


def window(items, offset, limit):
    return BrowseItemList(
        offset=offset,
        limit=limit,
        total=len(items),
        items=items[offset : offset + limit],
    )


class TidalInputModule(InputModule):
    def __init__(self, client):
        self.client = client
        self.session = client.session
        self._favourites = Favourites(self.session)
        self._cache = OrderedDict()
        # Container expansion is followed by get_all(). Keep that metadata
        # briefly, including containers larger than the general entity cache.
        self._queue_metadata = OrderedDict()
        self._account_id = None

    def module_name(self):
        return "tidal"

    def display_name(self):
        return "TIDAL"

    def capabilities(self) -> frozenset[ModuleCapability]:
        return frozenset(
            capability
            for capability in (
                ModuleCapability.CATALOGS,
                RANKED_SEARCH,
                FAVORITES if self.client.ready else None,
            )
            if capability is not None
        )

    def root_preview(self):
        return preview(PreviewContentType.CATALOG)

    def _remember(self, key, value, *, ttl=300):
        self._check_account()
        self._cache[key] = (time.monotonic() + ttl, value)
        self._cache.move_to_end(key)
        while len(self._cache) > 512:
            self._cache.popitem(last=False)
        return value

    def _cached(self, key, load, *, ttl=300):
        self._check_account()
        stored = self._cache.get(key)
        if stored and stored[0] > time.monotonic():
            self._cache.move_to_end(key)
            return stored[1]
        return self._remember(key, load(), ttl=ttl)

    def _check_account(self):
        account_id = getattr(self.session.user, "id", None)
        if account_id != self._account_id:
            self._cache.clear()
            self._queue_metadata.clear()
            self._account_id = account_id

    @staticmethod
    def _pagination(offset, limit):
        if offset < 0 or limit < 1:
            raise ValueError("Offset must be nonnegative and limit must be positive.")
        return offset, min(limit, MAX_LIMIT)

    @staticmethod
    def _validate_id(eid):
        if eid.source != "tidal":
            raise LookupError("This item does not belong to TIDAL.")

    def _entity(self, kind, value):
        if kind not in KINDS:
            raise LookupError("Unsupported TIDAL entity.")
        return self._cached(
            (kind, value), lambda: getattr(self.session, kind.value)(value)
        )

    def _item(self, item):
        if isinstance(item, tidalapi.Track):
            performer = artist_metadata(item.artist)
            metadata = Track(
                id=entity_id(EntityType.TRACK, item.id),
                title=item.full_name or item.name,
                duration=max(0, item.duration or 0),
                track_number=item.track_num,
                disc_number=item.volume_num,
                performer=performer,
                album=album_metadata(item.album, performer),
                unavailable=not item.available,
                replaygain_gain=item.replay_gain,
                replaygain_peak=item.peak or None,
                # SDK 3.28: an older server drops what it has no field for.
                **listed_format(item, self.session.audio_quality),
            )
            result = BrowseItem(
                id=metadata.id,
                name=metadata.title,
                track=metadata,
                subname=performer.name if performer else None,
                can_browse=False,
                can_add=item.available,
            )
        elif isinstance(item, tidalapi.Album):
            metadata = album_metadata(item)
            result = BrowseItem(
                id=metadata.id,
                name=metadata.title,
                album=metadata,
                subname=metadata.artist.name if metadata.artist else None,
                can_browse=True,
                can_add=bool(item.available),
                sections=[
                    catalog(
                        route("tracks", "album", str(item.id)),
                        "Tracks",
                        content=PreviewContentType.TRACK,
                    )
                ],
            )
        elif isinstance(item, tidalapi.Artist):
            metadata = artist_metadata(item)
            result = BrowseItem(
                id=metadata.id,
                name=metadata.name,
                artist=metadata,
                can_browse=True,
                can_add=False,
                sections=[
                    catalog(route("artist", str(item.id), kind), title, content=content)
                    for kind, title, content in (
                        ("top", "Top Tracks", PreviewContentType.TRACK),
                        ("albums", "Albums", PreviewContentType.ALBUM),
                        ("singles", "EPs and Singles", PreviewContentType.ALBUM),
                        ("similar", "Similar Artists", PreviewContentType.ARTIST),
                    )
                ],
            )
        elif isinstance(item, tidalapi.Playlist):
            creator = item.creator
            metadata = Playlist(
                id=entity_id(EntityType.PLAYLIST, item.id),
                name=item.name or "",
                description=item.description,
                image=cover(item),
                track_count=max(0, item.num_tracks or 0),
                duration=max(0, item.duration or 0),
                owner=Owner(
                    id=entity_id(EntityType.USER, getattr(creator, "id", "")),
                    name=getattr(creator, "name", None) or "TIDAL",
                ),
            )
            result = BrowseItem(
                id=metadata.id,
                name=metadata.name,
                playlist=metadata,
                subname=metadata.owner.name,
                can_browse=True,
                can_add=True,
                sections=[
                    catalog(
                        route("tracks", "playlist", str(item.id)),
                        "Tracks",
                        content=PreviewContentType.TRACK,
                    )
                ],
            )
        elif isinstance(item, (Mix, MixV2)):
            return catalog(
                route("mix", str(item.id)),
                item.title,
                image=cover(item),
                content=PreviewContentType.TRACK,
                can_add=True,
            )
        elif isinstance(item, PageLink):
            value = page_route(item)
            if not value:
                return None
            # Link imageIds name icons bundled in TIDAL's own apps ("jazz",
            # "1950s"); TIDAL serves no image for them.
            return catalog(value, item.title, role=CatalogRole.INDEX)
        elif isinstance(item, PageItem):
            kind = promotion_kind(item)
            if not kind:
                return None
            # Promotions are sparse references. Resolve only when opened;
            # fetching each promotion here would make one page N requests.
            return catalog(
                route("promotion", kind, str(item.artifact_id)),
                item.short_header or item.header,
                image=promotion_cover(item.image_id),
                can_add=kind in ("album", "playlist", "track"),
            )
        else:
            return None  # Video, article and text-only modules aren't audio.
        self._remember((result.id.type, result.id.id), item)
        return result

    def _items(self, rows):
        return [mapped for row in rows if (mapped := self._item(row)) is not None]

    def _parser(self, kind):
        return {
            EntityType.TRACK: self.session.parse_track,
            EntityType.ALBUM: self.session.parse_album,
            EntityType.ARTIST: self.session.parse_artist,
            EntityType.PLAYLIST: self.session.parse_playlist,
        }[kind]

    def _marked(self, rows):
        """Favourites, each carrying when it was marked."""
        items = []
        for row in rows:
            item = self._item(row)
            if row.user_date_added is not None:
                item.timestamp = int(row.user_date_added.timestamp())
            items.append(item)
        return items

    def _remote_list(self, listing, offset, limit, convert=None):
        rows, total = read_page(self.session.request, listing, offset, limit)
        return BrowseItemList(
            offset=offset,
            limit=limit,
            total=total,
            items=(convert or self._items)(rows),
        )

    def _collection_listing(self, kind):
        if kind == "playlist":
            # Entries wrap each playlist with the date it was added.
            return Listing(
                item_path("users/%s", self.session.user.id)
                + "/playlistsAndFavoritePlaylists",
                lambda entry: self.session.parse_playlist(entry["playlist"]),
            )
        if kind not in ("track", "album", "artist"):
            raise LookupError("Unknown TIDAL collection.")
        kind = EntityType(kind)
        return self._favourites.listing(kind, self._parser(kind))

    def _artist_listing(self, artist_id, kind):
        artist = item_path("artists/%s", artist_id)
        if kind == "top":
            return Listing(artist + "/toptracks", self.session.parse_track)
        if kind == "albums":
            return Listing(artist + "/albums", self.session.parse_album)
        if kind == "singles":
            return Listing(
                artist + "/albums",
                self.session.parse_album,
                {"filter": "EPSANDSINGLES"},
            )
        raise LookupError("Unknown TIDAL catalog.")

    def _page(self, value):
        def load():
            if value in PAGES:
                return getattr(self.session, PAGES[value][1])()
            parts = parse_route(value)
            if len(parts) == 2 and parts[0] == "page":
                return CatalogPage(self.session, "").get(page_path(parts[1]))
            raise LookupError("Unknown TIDAL page.")

        return self._cached(("page", value), load)

    def _categories(self, value):
        # Derive old pin IDs from the original titles and rows before hiding
        # unsupported items, changing labels, or lifting a shelf into its page.
        counts = {}
        categories = []
        for category in self._page(value).categories or []:
            rows = getattr(category, "items", None)
            if not isinstance(rows, list):
                continue
            title = getattr(category, "title", None) or "Featured"
            more = getattr(category, "_more", None)
            identity = (
                getattr(category, "module_id", None)
                or f"{getattr(category, 'type', '')}/{title}/{getattr(more, 'api_path', '')}"
            )
            counts[identity] = counts.get(identity, 0) + 1
            categories.append((identity, title, category))
        result = []
        for identity, title, category in categories:
            discriminator = "0"
            if counts[identity] > 1:
                # No upstream id distinguishes these shelves. Content
                # fingerprints survive reordering; changed content makes
                # an old route expire instead of pointing somewhere else.
                discriminator = json.dumps(sorted(
                    (
                        type(item).__name__,
                        str(getattr(item, "type", "")),
                        str(getattr(item, "id", "")),
                        str(getattr(item, "artifact_id", "")),
                        str(getattr(item, "api_path", "")),
                    )
                    for item in category.items
                ))
            key = hashlib.sha256(
                f"{identity}/{discriminator}".encode()
            ).hexdigest()[:20]
            kinds = set()
            items = []
            for item in category.items:
                if kind := page_item_type(item):
                    kinds.add(kind)
                    items.append(item)
            more = getattr(category, "_more", None)
            more_page = page_route(more)
            module_type = getattr(category, "type", None)
            if not items and (not more_page or module_type == "VIDEO_LIST"):
                continue
            if module_type == "SHORTCUT_LIST" and title == "Featured":
                title = "Shortcuts"
            more_title = getattr(more, "title", None) or "More"
            result.append(Shelf(key, title, items, kinds, more_page, more_title))

        # Only this page knows the mix of its shelves. Mark the shelves
        # here, so listing genres never needs to open every genre first.
        media = {kind for shelf in result for kind in shelf.kinds}
        media.discard(PreviewContentType.CATALOG)
        if len(result) > 1 and (len(media) > 1 or any(s.mixes for s in result)):
            for shelf in result:
                if shelf.mixes or media.intersection(shelf.kinds):
                    # A short preview should not fetch TIDAL's View all page.
                    size = 5 if shelf.content == PreviewContentType.TRACK else 12
                    shelf.carousel_size = min(size, len(shelf.items))
        return result

    def _browse_page(self, value, offset, limit):
        shelves = self._categories(value)
        if len(shelves) == 1:
            return self._shelf(shelves[0], offset, limit)
        items = []
        for shelf in shelves:
            # Explore has two "Featured" groups: promotions and page links.
            # Both already contain destinations. Keep named groups and lists
            # with a continuation independently browsable.
            if (
                shelf.generic
                and shelf.content == PreviewContentType.CATALOG
                and not shelf.more_page
            ):
                items.extend(self._items(shelf.items))
            else:
                items.append(shelf.catalog(value))
        return window(items, offset, limit)

    def _category(self, parent, key):
        for shelf in self._categories(parent):
            if shelf.key == key:
                return shelf
        raise LookupError("This TIDAL section has changed. Open its parent catalog again.")

    def _shelf(self, shelf, offset, limit):
        """Only resolve a continuation once the client pages past the preview."""
        rows = shelf.items
        end = offset + limit
        total = len(rows)
        if shelf.more_page:
            if end <= total:
                # Advertise one more item so the client knows it can page on.
                total += 1
            else:
                more = self._categories(shelf.more_page)
                if len(more) == 1 and (not rows or more[0].kinds == shelf.kinds):
                    rows = more[0].items
                    total = len(rows)
                elif more:
                    # A different listing is a destination in its own right.
                    return window(
                        self._items(rows) + [catalog(shelf.more_page, shelf.more_title)],
                        offset, limit,
                    )
        # The rows have already been filtered. Only build and cache metadata
        # for the requested window, even on a page with hundreds of tracks.
        return BrowseItemList(
            offset=offset,
            limit=limit,
            total=total,
            items=self._items(rows[offset:end]),
        )

    @staticmethod
    def _root():
        return [
            catalog(key, title, role=CatalogRole.INDEX)
            for key, (title, _) in PAGES.items()
        ] + [catalog("collection", "My Collection", role=CatalogRole.INDEX)]

    @staticmethod
    def _collection():
        return [
            catalog(
                "collection-" + kind.value,
                title,
                content=PreviewContentType(kind.value),
                role=CatalogRole.LIBRARY,
                carousel_size=5 if kind == EntityType.TRACK else 12,
            )
            for kind, title in (
                (EntityType.TRACK, "Favourite Tracks"),
                (EntityType.ALBUM, "Favourite Albums"),
                (EntityType.ARTIST, "Favourite Artists"),
                (EntityType.PLAYLIST, "My Playlists"),
            )
        ]

    async def browse(self, entity_id, offset=0, limit=50, filter=None):
        self._validate_id(entity_id)
        offset, limit = self._pagination(offset, limit)
        or_unfiltered(filter).reject_undeclared(())
        if entity_id.type == EntityType.CATALOG and entity_id.id in (
            "root",
            "collection",
        ):
            return window(
                self._root() if entity_id.id == "root" else self._collection(),
                offset,
                limit,
            )
        return await self.client.run(lambda: self._browse(entity_id, offset, limit))

    async def tracks_to_add(self, entity_id, limit):
        self._validate_id(entity_id)
        if limit <= 0 or (
            entity_id.type == EntityType.CATALOG
            and entity_id.id in ("root", "collection")
        ):
            return []

        def expand():
            self._check_account()
            tracks = []
            offset = 0
            while len(tracks) < limit:
                size = min(MAX_LIMIT, limit - len(tracks))
                page = self._browse(entity_id, offset, size)
                if not page.items:
                    break
                for item in page.items:
                    if item.track is not None:
                        tracks.append(item.id)
                        self._queue_metadata[item.id.to_string] = (
                            time.monotonic() + 30, item
                        )
                        self._queue_metadata.move_to_end(item.id.to_string)
                        while len(self._queue_metadata) > 5000:
                            self._queue_metadata.popitem(last=False)
                        if len(tracks) == limit:
                            break
                offset += len(page.items)
                if offset >= page.total:
                    break
            return tracks

        # All pages share one deadline; a request failure aborts the add.
        return await self.client.run(expand)

    def _browse(self, eid, offset, limit):
        if eid.type == EntityType.ALBUM:
            album = self._entity(eid.type, eid.id)
            listing = Listing(
                item_path("albums/%s/tracks", album.id),
                partial(self.session.parse_track, album=album),
            )
            return self._remote_list(listing, offset, limit)
        if eid.type == EntityType.PLAYLIST:
            listing = Listing(
                item_path("playlists/%s/tracks", eid.id), self.session.parse_track
            )
            return self._remote_list(listing, offset, limit)
        if eid.type == EntityType.ARTIST:
            return self._remote_list(
                self._artist_listing(eid.id, "albums"), offset, limit
            )
        if eid.type == EntityType.TRACK:
            return window([self._item(self._entity(eid.type, eid.id))], offset, limit)
        if eid.type != EntityType.CATALOG:
            raise LookupError("Unsupported TIDAL entity.")
        value = eid.id
        if value in PAGES:
            return self._browse_page(value, offset, limit)
        if value.startswith("collection-"):
            listing = self._collection_listing(value.removeprefix("collection-"))
            return self._remote_list(listing, offset, limit)
        parts = parse_route(value)
        if parts[0] == "page" and len(parts) == 2:
            return self._browse_page(value, offset, limit)
        if parts[0] == "category" and len(parts) == 3:
            return self._shelf(self._category(parts[1], parts[2]), offset, limit)
        if parts[0] in ("tracks", "promotion") and len(parts) == 3:
            try:
                kind = EntityType(parts[1])
            except ValueError:
                raise LookupError("Unknown TIDAL catalog.") from None
            return self._browse(entity_id(kind, parts[2]), offset, limit)
        if parts[0] == "mix" and len(parts) == 2:
            rows = self._cached(
                ("mix-tracks", parts[1]), lambda: self.session.mix(parts[1]).items()
            )
            return window(self._items(rows), offset, limit)
        if parts[0] == "artist" and len(parts) == 3:
            if parts[2] == "similar":
                artist = self._entity(EntityType.ARTIST, parts[1])
                rows = self._cached(("similar", parts[1]), artist.get_similar)
                return window(self._items(rows), offset, limit)
            return self._remote_list(
                self._artist_listing(parts[1], parts[2]), offset, limit
            )
        raise LookupError("Unknown TIDAL catalog.")

    async def search(self, type: SearchType, query: str, offset=0, limit=50):
        offset, limit = self._pagination(offset, limit)
        if not query.strip() or offset >= 300:
            return EmptyList(offset, limit)
        kind = EntityType(type.value)

        def search():
            # Kalinka asks for all four kinds concurrently on one serialized client.
            results = self._cached(
                ("search", query, offset, limit),
                lambda: self.session.request.request(
                    "GET",
                    "search",
                    params={
                        "query": query,
                        "types": "tracks,albums,artists,playlists",
                        "offset": offset,
                        "limit": min(limit, 300 - offset),
                    },
                ).json(),
                ttl=5,
            )
            found = results.get(kind.value + "s") or {}
            listed = found.get("items") or []
            kept = [
                row
                for row in listed
                if kind != EntityType.ARTIST or not is_empty_profile(row)
            ]
            rows = self.session.request.map_json(
                {"items": kept}, parse=self._parser(kind)
            )
            # Paging stays in TIDAL's offsets, so a filtered page may run short.
            end = offset + len(listed)
            total = page_total(end, reported_count(found)) if listed else offset
            return BrowseItemList(
                offset=offset,
                limit=limit,
                total=min(total, 300),
                items=self._items(rows),
            )

        return await self.client.run(search)

    async def get(self, entity_id):
        self._validate_id(entity_id)
        if entity_id.type == EntityType.CATALOG:
            item = self._static_catalog(entity_id)
            if item is not None:
                return item
        return await self.client.run(lambda: self._get(entity_id))

    def _static_catalog(self, entity_id):
        for item in [
            catalog("root", "TIDAL", role=CatalogRole.INDEX),
            *self._root(),
            *self._collection(),
        ]:
            if item.id == entity_id:
                return item
        return None

    def _get(self, entity_id):
        self._check_account()
        cached = self._queue_metadata.get(entity_id.to_string)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        if entity_id.type != EntityType.CATALOG:
            return self._item(self._entity(entity_id.type, entity_id.id))
        static = self._static_catalog(entity_id)
        if static is not None:
            return static

        parts = parse_route(entity_id.id)
        if parts[0] == "category" and len(parts) == 3:
            return self._category(parts[1], parts[2]).catalog(parts[1])
        elif parts[0] == "page" and len(parts) == 2:
            page = self._page(entity_id.id)
            return catalog(
                entity_id.id, page.title or "TIDAL", role=CatalogRole.INDEX
            )
        elif parts[0] == "mix" and len(parts) == 2:
            return self._item(self.session.mix(parts[1]))
        elif parts[0] in ("tracks", "promotion") and len(parts) == 3:
            kind = EntityType(parts[1])
            item = self._item(self._entity(kind, parts[2]))
            return catalog(
                entity_id.id,
                item.name,
                can_add=item.can_add,
                content=(
                    PreviewContentType.TRACK if kind != EntityType.ARTIST else None
                ),
            )
        elif parts[0] == "artist" and len(parts) == 3:
            item = self._item(self._entity(EntityType.ARTIST, parts[1]))
            for section in item.sections:
                if section.id == entity_id:
                    return section
        raise LookupError("Unknown TIDAL catalog.")

    async def get_all(self, entity_ids):
        if not entity_ids:
            return []
        for eid in entity_ids:
            self._validate_id(eid)

        def resolve():
            items = []
            for eid in entity_ids:
                try:
                    items.append(self._get(eid))
                except ObjectNotFound:
                    # The SDK permits missing entities to be omitted. Network
                    # failures and timeouts must fail the whole lookup.
                    continue
                except LookupError as error:
                    if type(error) is not LookupError:
                        # KeyError/IndexError indicate malformed API data.
                        raise
            return items

        # The SDK default gathers per-id calls and discards their exceptions.
        # Submit one operation so executor waiting cannot lose individual ids.
        return await self.client.run(resolve)

    async def get_track_info(self, track_ids):
        if not track_ids:
            return []

        def resolve():
            return [
                TrackInfo(
                    id=entity_id(EntityType.TRACK, tid),
                    metadata=self._get(entity_id(EntityType.TRACK, tid)).track,
                    source_retriever=partial(self.get_track_source, tid),
                )
                for tid in track_ids
            ]

        return await self.client.run(resolve)

    async def get_track_source(self, track_id):
        def resolve():
            # Never cache signed stream URLs: resolve at the moment of play.
            stream = self._entity(EntityType.TRACK, track_id).get_stream()
            if stream.is_mpd:
                _, audio_codec = self._dash_manifest(stream)
                return TrackSource(
                    source=ModuleAsset(module="tidal", asset_id=f"dash-{track_id}"),
                    format="application/dash+xml",
                    audio_codec=audio_codec,
                )
            if not stream.is_bts:
                raise SourceUnavailableError(
                    "TIDAL returned an unsupported stream manifest."
                )
            try:
                manifest = stream.get_stream_manifest()
                # tidalapi's manifest.codecs drops everything after the first
                # dot. Keep the object type so an unknown mp4a codec is not
                # displayed as AAC merely because it shares the prefix.
                codec = json.loads(stream.get_manifest_data())["codecs"]
            except (KeyError, ValueError):
                raise SourceUnavailableError(
                    "TIDAL returned an invalid stream manifest."
                ) from None
            if manifest.encryption_type not in (None, "NONE"):
                raise SourceUnavailableError(
                    "TIDAL returned an encrypted stream that this player cannot play."
                )
            urls = manifest.get_urls()
            if not urls or urlsplit(urls[0]).scheme not in ("https", "http"):
                raise SourceUnavailableError("TIDAL did not provide a playable stream.")
            return TrackSource(
                source=DirectUrl(url=urls[0]), format=self._direct_format(manifest),
                audio_codec=self._audio_codec(codec),
            )

        return await self.client.run(resolve, timeout=7.5)

    @staticmethod
    def _direct_format(manifest):
        codec = str(manifest.codecs).upper().split(".")[0]
        container = str(manifest.mime_type or "").split(";")[0].strip().lower()
        if codec in ("AAC", "MP4A"):
            return "audio/mp4"
        if codec == "FLAC":
            return "audio/mp4" if container in MP4_MIME_TYPES else "flac"
        if codec == "MP3":
            return "mp3"
        raise SourceUnavailableError(
            f"TIDAL returned {codec} audio, which this player cannot play."
        )

    @staticmethod
    def _audio_codec(codec):
        return {
            "FLAC": "flac", "AAC": "aac", "MP3": "mp3", "MP4A": "aac",
            "MP4A.40.2": "aac", "MP4A.40.5": "aac", "MP4A.40.29": "aac",
        }.get(str(codec).upper())

    @staticmethod
    def _dash_audio_codec(root):
        # Match DashManifest::parse: the highest-bandwidth supported
        # representation in its single Period, first in document order on ties.
        ns = {"mpd": "urn:mpeg:dash:schema:mpd:2011"}
        periods = root.findall("mpd:Period", ns)
        if len(periods) != 1:
            return None
        selected, best = None, -1
        for adaptation in periods[0].findall("mpd:AdaptationSet", ns):
            for representation in adaptation.findall("mpd:Representation", ns):
                codec = representation.get("codecs") or adaptation.get("codecs", "")
                if codec not in ("flac", "fLaC", "mp4a.40.2", "mp4a.40.5", "mp4a.40.29"):
                    continue
                bandwidth = representation.get("bandwidth") or "0"
                if not bandwidth.isascii() or not bandwidth.isdigit():
                    return None
                # The renderer's number() caps manifest integers at 10**12.
                # Drop leading zeroes before the length check so a long value
                # cannot reach Python's integer conversion limit.
                digits = bandwidth.lstrip("0") or "0"
                if len(digits) > 13:
                    return None
                bitrate = int(digits)
                if bitrate > 10**12:
                    return None
                if bitrate > best:
                    selected, best = TidalInputModule._audio_codec(codec), bitrate
        return selected

    @staticmethod
    def _dash_manifest(stream):
        try:
            data = stream.get_manifest_data().encode("utf-8")
            if (len(data) > 1024 * 1024
                    or b"<!DOCTYPE" in data or b"<!ENTITY" in data):
                raise ValueError
            root = ET.fromstring(data)
            if root.tag != "{urn:mpeg:dash:schema:mpd:2011}MPD":
                raise ValueError
        except (ValueError, ET.ParseError, UnicodeError):
            raise SourceUnavailableError("TIDAL returned an invalid DASH manifest.") from None
        if any(e.tag.rsplit("}", 1)[-1] == "ContentProtection" for e in root.iter()):
            raise SourceUnavailableError("Encrypted TIDAL streams are not supported.")
        return data, TidalInputModule._dash_audio_codec(root)

    async def get_content_info(self, asset_id):
        if (not asset_id.startswith("dash-")
                or not asset_id[5:].isascii() or not asset_id[5:].isdigit()):
            return None

        def resolve():
            stream = self._entity(EntityType.TRACK, asset_id[5:]).get_stream()
            if not stream.is_mpd:
                raise SourceUnavailableError(
                    "TIDAL changed the stream format. Play the track again."
                )
            data, _ = self._dash_manifest(stream)
            return ContentInfo(
                mime_type="application/dash+xml",
                reader=lambda: io.BytesIO(data), size=len(data), cacheable=False,
            )

        return await self.client.run(resolve)

    # Signed out, the two reads answer empty rather than fail: a server
    # without SDK 3.24 asks every source at once and one failure fails them all.
    async def list_favorite(self, type, filter, offset=0, limit=50):
        offset, limit = self._pagination(offset, limit)
        if filter:
            raise UnsupportedFilter("filter", "TIDAL cannot search favourites")
        if not self.client.ready:
            return EmptyList(offset, limit)
        kind = EntityType(type.value)
        return await self.client.run(
            lambda: self._remote_list(
                self._favourites.listing(kind, self._parser(kind)),
                offset,
                limit,
                self._marked,
            )
        )

    async def get_favorite_ids(self):
        if not self.client.ready:
            return FavoriteIds()
        ids = await self.client.run(self._favourites.ids)
        return FavoriteIds(
            **{
                kind.value + "s": [entity_id(kind, value) for value in values]
                for kind, values in ids.items()
            }
        )

    async def add_to_favorite(self, id):
        kind, value = favourite_target(EntityId.from_string(id))
        await self.client.run(lambda: self._favourites.add(kind, value))

    async def remove_from_favorite(self, id):
        kind, value = favourite_target(EntityId.from_string(id))
        await self.client.run(lambda: self._favourites.remove(kind, value))

    # TIDAL playlists are exposed above as read-only catalogs. The playlist
    # mutation API isn't advertised or emulated.
    async def playlist_user_list(self, offset=0, limit=25):
        return EmptyList(offset, limit)

    async def playlist_create(self, name, description):
        raise NotImplementedError("Edit TIDAL playlists in the TIDAL app.")

    async def playlist_update(self, id, name, description):
        raise NotImplementedError("Edit TIDAL playlists in the TIDAL app.")

    async def playlist_delete(self, id):
        raise NotImplementedError("Edit TIDAL playlists in the TIDAL app.")

    async def playlist_add_tracks(self, id, track_ids, allow_duplicates):
        raise NotImplementedError("Edit TIDAL playlists in the TIDAL app.")

    async def playlist_remove_tracks(self, id, playlist_track_ids):
        raise NotImplementedError("Edit TIDAL playlists in the TIDAL app.")

    async def list_filter_values(self, catalog_id, field, offset=0, limit=50, q=""):
        raise UnsupportedFilter(field, "TIDAL catalogs do not declare filters")

    async def get_resource_path(self, id):
        return None
