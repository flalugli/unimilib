import datetime
import math
from types import TracebackType
from typing import Literal, Self

import httpx2
from async_lru import alru_cache
from browserforge.headers import HeaderGenerator
from pydantic import HttpUrl

from unimilib.models import Address, Coordinates, Library, LibraryRoom, TimeSlot


class PublicSBA:
    """Async interface to retrieve data from the public SBA json api"""

    _WEEKDAYS: dict[int, str] = {
        1: "monday",
        2: "tuesday",
        3: "wednesday",
        4: "thursday",
        5: "friday",
        6: "saturday",
        0: "sunday",
    }
    _WEEKDAY_ORDER: tuple[str, ...] = (
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    )

    LANGUAGES: tuple[str, ...] = ("en", "it")

    def __init__(self, language: str = "en", proxy_url: HttpUrl | None = None):
        """Initializes the public SBA client.

        Parameters
        ----------
        language : str, optional
            Language code for the SBA API (e.g. ``"en"`` or ``"it"``), by
            default ``"en"``.
        proxy_url : HttpUrl | None, optional
            Optional HTTP proxy URL for outgoing requests, by default None.
        """
        if language in self.LANGUAGES:
            self._language = language
        else:
            raise ValueError("Language not supported")

        self.site_url = "https://sba.unimi.it/"

        # generate headers
        hgen = HeaderGenerator()
        headers = hgen.generate()
        # setup client
        self.client = httpx2.AsyncClient(
            follow_redirects=True,
            headers=headers,
            base_url=f"{self.site_url}{self._language}/jsonapi",
            proxy=str(proxy_url) if proxy_url is not None else None,
        )

    @property
    def language(self) -> str:
        return self._language

    @language.setter
    def language(self, language: str) -> None:
        if language == self._language:
            return
        if language in self.LANGUAGES:
            self._language = language
            self.client.base_url = f"{self.site_url}{self._language}/jsonapi"
            self.retrieve_libraries.cache_invalidate()
        else:
            raise ValueError("Language not supported")

    async def __aenter__(self) -> Self:
        """Enters the async context manager."""
        await self.client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exits the async context manager and closes the HTTP client."""
        await self.client.__aexit__(exc_type, exc_val, exc_tb)

    async def close_connection(self):
        """Closes the underlying async HTTP client session."""
        await self.client.aclose()

    def _parse_hhmm(self, value: int) -> datetime.time:
        """Converts an integer HHMM timestamp to a ``datetime.time``."""
        return datetime.time(hour=value // 100, minute=value % 100)

    def _parse_weekly_hours(
        self, raw_hours: list[dict] | None
    ) -> dict[str, list[TimeSlot]]:
        """Extracts weekly opening slots (Monday-Sunday) from Drupal office_hours."""
        grouped: dict[str, list[TimeSlot]] = {}
        for entry in raw_hours or []:
            day = entry.get("day")
            start = entry.get("starthours")
            end = entry.get("endhours")
            if day in self._WEEKDAYS and start is not None and end is not None:
                weekday = self._WEEKDAYS[day]
                grouped.setdefault(weekday, []).append(
                    TimeSlot(open=self._parse_hhmm(start), close=self._parse_hhmm(end))
                )

        return {
            day: sorted(grouped[day], key=lambda slot: slot.open)
            for day in self._WEEKDAY_ORDER
            if day in grouped
        }

    def _merge_weekly_hours(
        self, rooms: list[LibraryRoom]
    ) -> dict[str, list[TimeSlot]]:
        """Merges weekly opening intervals across all rooms of a library."""
        if not rooms:
            return {}
        if len(rooms) == 1:
            return dict(rooms[0].opening_hours)

        merged: dict[str, list[TimeSlot]] = {}
        for day in self._WEEKDAY_ORDER:
            slots = sorted(
                (slot for room in rooms for slot in room.opening_hours.get(day, [])),
                key=lambda s: (s.open, s.close),
            )
            if not slots:
                continue
            combined = [slots[0].model_copy()]
            for slot in slots[1:]:
                if slot.open <= combined[-1].close:
                    if slot.close > combined[-1].close:
                        combined[-1].close = slot.close
                else:
                    combined.append(slot.model_copy())
            merged[day] = combined
        return merged

    def _infer_access_mode(
        self, access_url: str | None
    ) -> Literal["booking", "turnstile", "external", "other"]:
        """Infers the library access mode from its SBA call-to-action URL."""
        if not access_url:
            return "other"
        if "servizi_brevi" in access_url:
            return "turnstile"
        if "prenotabiblio.sba.unimi.it" in access_url:
            return "booking"
        return "external"

    def _parse_room(self, room_item: dict) -> LibraryRoom:
        """Parses a Drupal JSON:API ``node--sala`` resource into a ``LibraryRoom``."""
        attrs = room_item["attributes"]
        hours_info = attrs.get("field_c_orari_info") or {}
        return LibraryRoom(
            name=attrs["title"].strip(),
            short_name=attrs.get("field_c_titolo_breve"),
            is_open=bool(attrs.get("field_c_is_open")),
            opening_hours=self._parse_weekly_hours(attrs.get("field_c_orari")),
            hours_note=hours_info.get("title"),
            closure_notice=attrs.get("field_c_orari_testuali"),
        )

    def _parse_library(
        self, item: dict, included: dict[tuple[str, str], dict]
    ) -> Library:
        """Parses a Drupal json api ``node--biblioteca`` resource into a ``Library``."""
        attrs = item["attributes"]
        rels = item.get("relationships", {})

        raw_addr = attrs.get("field_c_indirizzo_biblioteca") or {}
        address = Address(
            street=raw_addr.get("address_line1"),
            postal_code=raw_addr.get("postal_code"),
            city=raw_addr.get("locality"),
            province=raw_addr.get("administrative_area"),
            country=raw_addr.get("country_code"),
        )

        raw_coords = attrs.get("field_c_coordinate_biblioteca")
        coordinates = (
            Coordinates(latitude=raw_coords["lat"], longitude=raw_coords["lon"])
            if raw_coords
            and raw_coords.get("lat") is not None
            and raw_coords.get("lon") is not None
            else None
        )

        rooms = [
            self._parse_room(included[(ref["type"], ref["id"])])
            for ref in rels.get("field_c_n_sale_biblioteca", {}).get("data", [])
            if (ref["type"], ref["id"]) in included
        ]
        disciplinary_areas = [
            included[(ref["type"], ref["id"])]["attributes"]["name"]
            for ref in rels.get("field_c_n_area_disciplinare", {}).get("data", [])
            if (ref["type"], ref["id"]) in included
        ]
        extended_hours = [
            included[(ref["type"], ref["id"])]["attributes"]["name"]
            for ref in rels.get("field_c_stato_di_apertura", {}).get("data", [])
            if (ref["type"], ref["id"]) in included
        ]

        cta = attrs.get("field_c_intro_link") or {}
        access_url = cta.get("uri")
        alias = (attrs.get("path") or {}).get("alias", "")

        return Library(
            name=attrs["title"].strip(),
            short_name=attrs.get("field_c_titolo_breve"),
            code=attrs.get("field_c_codice_biblioteca"),
            address=address,
            coordinates=coordinates,
            is_open=any(room.is_open for room in rooms),
            opening_hours=self._merge_weekly_hours(rooms),
            extended_hours=extended_hours,
            rooms=rooms,
            is_multi_room=bool(attrs.get("field_c_biblioteca_multisala")),
            disciplinary_areas=disciplinary_areas,
            access_mode=self._infer_access_mode(access_url),
            access_url=access_url,
            page_url=f"{self.site_url}{self._language}{alias}",
        )

    @alru_cache(ttl=60)
    async def retrieve_libraries(self) -> list[Library]:
        """Retrieves all UniMi SBA libraries with location, rooms, and opening hours.

        Returns
        -------
        list[Library]
            Parsed Pydantic ``Library`` models for every library in the SBA
            network.
        """
        endpoint = "/node/biblioteca"
        params = {
            "include": (
                "field_c_n_sale_biblioteca,"
                "field_c_n_area_disciplinare,"
                "field_c_stato_di_apertura"
            )
        }
        result = await self.client.get(endpoint, params=params)
        payload = result.json()
        included = {
            (obj["type"], obj["id"]): obj for obj in payload.get("included", [])
        }
        return [self._parse_library(item, included) for item in payload["data"]]

    async def libraries_by_distance(
        self, pos: Coordinates, libraries: list[Library] | None = None
    ) -> list[Library]:
        """Retrieves all UniMi SBA libraries sorted by proximity to a position.

        Parameters
        ----------
        pos : Coordinates
            Reference geographic coordinates (latitude and longitude).
        libraries : list[Library] | None, optional
            Optional pre-fetched list of libraries to sort instead of calling
            :meth:`retrieve_libraries`, by default None.

        Returns
        -------
        list[Library]
            Libraries ordered from closest to farthest using a squared
            equirectangular distance approximation.
        """
        libs = await self.retrieve_libraries() if libraries is None else libraries
        cos_lat = math.cos(math.radians(pos.latitude))
        return sorted(
            libs,
            key=lambda p: (
                float("inf")
                if p.coordinates is None
                else (p.coordinates.latitude - pos.latitude) ** 2
                + ((p.coordinates.longitude - pos.longitude) * cos_lat) ** 2
            ),
        )

    async def get_closest_open_libraries(
        self, pos: Coordinates, limit: int = 5, libraries: list[Library] | None = None
    ) -> list[Library]:
        """Retrieves the closest currently open UniMi SBA libraries to a position.

        Parameters
        ----------
        pos : Coordinates
            Reference geographic coordinates (latitude and longitude).
        limit : int, optional
            Maximum number of open libraries to return, by default 5.
        libraries : list[Library] | None, optional
            Optional pre-fetched list of libraries to filter and sort instead of
            calling :meth:`retrieve_libraries`, by default None.

        Returns
        -------
        list[Library]
            Up to ``limit`` currently open libraries ordered from closest to
            farthest using :meth:`libraries_by_distance`.

        Raises
        ------
        ValueError
            If ``limit`` is negative.
        """
        if limit < 0:
            raise ValueError("limit must be non-negative")
        libs = await self.retrieve_libraries() if libraries is None else libraries
        open_libs = [oplib for oplib in libs if oplib.is_open]
        closest_libs = await self.libraries_by_distance(pos=pos, libraries=open_libs)

        return closest_libs[:limit] if len(closest_libs) >= limit else closest_libs
