import datetime
import math
import unicodedata
from collections import Counter
from types import TracebackType
from typing import Literal, Self

import httpx2
from async_lru import alru_cache
from browserforge.headers import HeaderGenerator
from pydantic import HttpUrl
from rapidfuzz.distance import DamerauLevenshtein

from unimilib.models import (
    Address,
    Coordinates,
    Library,
    LibraryDistance,
    LibraryRoom,
    TimeSlot,
)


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

    def _return_library_distance(
        self, reference_point: Coordinates, library: Library
    ) -> LibraryDistance:

        def meters_per_degree(lat_deg):
            c = math.cos(math.radians(lat_deg))
            c2 = c * c
            m_lat = 111692.7 - 1119.6 * c2
            m_lon = (111693.3 - 374.0 * c2) * c
            return m_lat, m_lon

        m_lat, m_lon = meters_per_degree(reference_point.latitude)

        # check if cordinates are passed
        if library.coordinates is None:
            return LibraryDistance(
                library=library,
                distance_meters=None,
                reference_point=reference_point,
            )

        # squared distance in m²
        dy = (library.coordinates.latitude - reference_point.latitude) * m_lat
        dx = (library.coordinates.longitude - reference_point.longitude) * m_lon
        dist_sq_meters = dx * dx + dy * dy
        # calculate distance
        distance_meters = math.sqrt(dist_sq_meters)
        lib_distance = LibraryDistance(
            library=library,
            distance_meters=distance_meters,
            reference_point=reference_point,
        )
        return lib_distance

    async def libraries_by_distance(
        self, pos: Coordinates, libraries: list[Library] | None = None
    ) -> list[LibraryDistance]:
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
        list[LibraryDistance]
            Libraries wrapped with their approximate distance in meters from
            ``pos``, ordered from closest to farthest (libraries without
            coordinates have ``distance_meters=None`` and are placed last).
        """
        libs = await self.retrieve_libraries() if libraries is None else libraries
        libs_distance = [self._return_library_distance(pos, lib) for lib in libs]
        return sorted(libs_distance)

    async def get_closest_open_libraries(
        self, pos: Coordinates, limit: int = 5, libraries: list[Library] | None = None
    ) -> list[LibraryDistance]:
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
        list[LibraryDistance]
            Up to ``limit`` currently open libraries with their approximate
            distances, ordered from closest to farthest using
            :meth:`libraries_by_distance`.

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

    @staticmethod
    def _normalize_text(text: str) -> str:
        """Removes accents, punctuation, and extra whitespace for text matching."""
        decomposed = unicodedata.normalize("NFKD", text)
        without_accents = "".join(
            ch for ch in decomposed if not unicodedata.combining(ch)
        )
        alnum_only = "".join(
            ch if ch.isalnum() else " " for ch in without_accents.casefold()
        )  # we only want alphanumerical strings
        return " ".join(alnum_only.split())

    @classmethod
    def _tokenize(cls, text: str) -> list[str]:
        """Splits text into meaningful tokens, dropping 1-2 char non-numeric words."""
        return [
            token
            for token in cls._normalize_text(text).split()
            if len(token) > 2 or token.isdigit()
        ]

    @staticmethod
    def _weighted_name_score(
        query_tokens: list[str],
        token_weights: list[float],
        candidate_tokens: set[str],
    ) -> float:
        """Computes a 0-100 IDF-weighted Damerau-Levenshtein similarity score."""
        total_weight = sum(token_weights)
        if not candidate_tokens or total_weight == 0:
            return 0.0

        weighted_sum = 0.0
        for q_token, weight in zip(query_tokens, token_weights, strict=True):
            best_token_sim = max(
                DamerauLevenshtein.normalized_similarity(q_token, c_token)
                for c_token in candidate_tokens
            )
            weighted_sum += weight * best_token_sim

        return (weighted_sum / total_weight) * 100

    async def get_library(
        self,
        name: str,
        libraries: list[Library] | None = None,
        cutoff: float = 70.0,
    ) -> Library | None:
        """Finds the UniMi SBA library whose name best matches a fuzzy query.

        Uses exact normalized name matching first, then falls back to a
        language-agnostic IDF-weighted per-token Damerau-Levenshtein match on
        library names (handling typos, skipped/reordered words, and accents).

        Parameters
        ----------
        name : str
            Library name, acronym, or partial/misspelled query.
        libraries : list[Library] | None, optional
            Optional pre-fetched list of libraries to search instead of calling
            :meth:`retrieve_libraries`, by default None.
        cutoff : float, optional
            Minimum similarity score (0-100) required to accept a fuzzy match,
            by default 70.0.

        Returns
        -------
        Library | None
            The best matching ``Library``, or ``None`` if no library reaches
            ``cutoff``.
        """
        normalized_query = self._normalize_text(name)
        if not normalized_query:
            return None

        libs = await self.retrieve_libraries() if libraries is None else libraries
        if not libs:
            return None

        # match full name
        for lib in libs:
            if self._normalize_text(lib.name) == normalized_query:
                return lib

        # fuzzy match
        query_tokens = self._tokenize(name)
        if not query_tokens:
            return None

        lib_token_sets = [set(self._tokenize(lib.name)) for lib in libs]
        total_libs = len(libs)
        doc_freq = Counter(token for tokens in lib_token_sets for token in tokens)

        # no queries made only of generic words present in >60% of libraries
        if total_libs > 2 and all(
            doc_freq[token] / total_libs > 0.6 for token in query_tokens
        ):
            return None

        # specific words get higher scores compared to common ones
        token_weights = [
            math.log((total_libs + 1) / (doc_freq[token] + 1))
            if total_libs > 2
            else 1.0
            for token in query_tokens
        ]

        best_library: Library | None = None
        best_score = 0.0
        for lib, candidate_tokens in zip(libs, lib_token_sets, strict=True):
            score = self._weighted_name_score(
                query_tokens, token_weights, candidate_tokens
            )
            if score > best_score:
                best_score = score
                best_library = lib

        return best_library if best_score >= cutoff else None
