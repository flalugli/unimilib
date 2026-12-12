# unimilib

An asynchronous Python library for interacting with the University of Milan (UniMi) library ecosystem—covering both the **public SBA library directory** ([sba.unimi.it](https://sba.unimi.it)) and the **EasyStaff seat booking portal** ([prenotabiblio.sba.unimi.it](https://prenotabiblio.sba.unimi.it)).

> **Disclaimer:** This is an unofficial library and is not affiliated with or endorsed by the University of Milan (Università degli Studi di Milano) or EasyStaff.

---

## Features

- **Two focused async clients** built on `httpx2`, both supporting `async with` context management and optional HTTP proxies:
  - **`PublicSBA` (`unimilib.public`)** — No authentication required. Fetches all 21 UniMi SBA libraries (including turnstile/badge/QR-code libraries) with structured addresses, GPS coordinates, live open/closed status, weekly opening hours, reading rooms, and access modes as validated **Pydantic** models.
  - **`LibraryUserInterface` (`unimilib.booking`)** — Authenticated CAS client for the EasyStaff booking portal to check web-bookable libraries, free seat schedules, create seat bookings or turnstile QR-code passes (with an optional Playwright browser handoff), and manage reservations.
- **Typed Pydantic models** (`Library`, `LibraryDistance`, `LibraryRoom`, `Address`, `Coordinates`, `TimeSlot`, `Booking`, `BookingPage`, `BookingArea`, `BookingAttendee`, `LibraryBookingInput`, `ManualBookingInput`, `ManualQRBookingInput`, `UnimiUser`) with `pydantic.SecretStr` secret masking.
- **Performance built in** — TTL caching (`async-lru`) on portal metadata calls, single-request JSON:API sideloading (`?include=`) on `PublicSBA`, and concurrent page fetching (`asyncio.gather`) in `all_booking_info()`.

---

## Architecture: Public vs. Booking APIs

UniMi exposes library information across two separate backends, which `unimilib` mirrors with two separate classes:

| Client | Module | Backend | Login Required? | What It Covers |
| --- | --- | --- | --- | --- |
| `PublicSBA` | `unimilib.public` | `sba.unimi.it/{language}/jsonapi` (Drupal JSON:API) | **No** | All 21 SBA libraries, 27 reading rooms, addresses, GPS coordinates, distance sorting, fuzzy name lookup, live `is_open` status, weekly opening hours, disciplinary areas, and access mode (`booking` vs. `turnstile`). |
| `LibraryUserInterface` | `unimilib.booking` | `prenotabiblio.sba.unimi.it/portalePlanningAPI/api` (EasyStaff) | **Yes** (UniMi CAS) | Web-bookable libraries/rooms only, bookable services, real-time seat slot schedules, booking creation, booking history, and booking management (free up seat, update attendee info, delete). |

> **Why two classes?** Libraries that use turnstiles (Carta LaStatale badge / daily QR code) do not appear as individual entries in the booking portal's `/aree/2` endpoint. Separating `PublicSBA` lets you query the full library network without needing user credentials or mixing sessions across domains.

---

## Requirements

- Python `>=3.12,<4.0`
- [Poetry](https://python-poetry.org/) (recommended for development)

---

## Installation

### With pip (from GitHub)

```bash
pip install git+https://github.com/flalugli/unimilib.git
```

To include Playwright for interactive browser flows (`ManualAuth` and `manual_booking()`):

```bash
pip install "unimilib[browser] @ git+https://github.com/flalugli/unimilib.git"
playwright install chromium
```

### For local development (with Poetry)

```bash
git clone https://github.com/flalugli/unimilib.git
cd unimilib
poetry install
```

With the optional browser extra:

```bash
poetry install -E browser
poetry run playwright install chromium
```

---

## Quick Start

### 1. Public Library Directory (No Login Required)

```python
import asyncio

from unimilib.public import PublicSBA


async def main() -> None:
    async with PublicSBA() as sba:
        libraries = await sba.retrieve_libraries()

    for lib in libraries:
        status = "OPEN" if lib.is_open else "CLOSED"
        print(f"{lib.name} [{status}] ({lib.access_mode})")
        print(f"  Address:     {lib.address.full}")
        if lib.coordinates:
            print(
                f"  Coordinates: {lib.coordinates.latitude}, {lib.coordinates.longitude}"
            )
        if lib.opening_hours:
            hours = {
                day: [f"{s.open:%H:%M}-{s.close:%H:%M}" for s in slots]
                for day, slots in lib.opening_hours.items()
            }
            print(f"  Hours:       {hours}")


if __name__ == "__main__":
    asyncio.run(main())
```

### 2. Booking Portal (Authenticated)

Store your UniMi credentials in environment variables rather than hardcoding them in source files:

```bash
export UNIMI_EMAIL="name.surname@studenti.unimi.it"
export UNIMI_PASSWORD="your-password"
```

```python
import asyncio
import os

from unimilib.booking import LibraryUserInterface
from unimilib.models import UnimiUser


async def main() -> None:
    user = UnimiUser(
        email=os.environ["UNIMI_EMAIL"],
        password=os.environ["UNIMI_PASSWORD"],
    )

    async with LibraryUserInterface(unimi_user=user) as client:
        await client.login()
        print(f"Logged in as: {user.fullname}")

        # List libraries bookable via the web portal
        bookable = await client.retrieve_bookable_libraries()
        print("Bookable libraries:", bookable)

        # Fetch all pages of your booking history concurrently
        all_bookings = await client.all_booking_info()
        print(f"Total bookings: {len(all_bookings)}")

        # Fetch your latest booking as a typed Booking model
        last = await client.last_booking()
        print(f"Last booking: {last.code} at {last.area.name} ({last.date})")


if __name__ == "__main__":
    asyncio.run(main())
```

---

## API Overview

### Models (`unimilib.models`)

#### `Library` (Pydantic `BaseModel`)

Returned by `PublicSBA.retrieve_libraries()` and `get_library()` (and wrapped inside `LibraryDistance` by `libraries_by_distance()` and `get_closest_open_libraries()`).

| Field | Type | Description |
| --- | --- | --- |
| `name` | `str` | Full official library title |
| `short_name` | `str \| None` | Short display name |
| `code` | `str \| None` | Official SBA library code (e.g. `"10879"`, `"823"`) |
| `address` | `Address` | Structured postal address (`street`, `postal_code`, `city`, `province`, `country`; plus `address.full` property) |
| `coordinates` | `Coordinates \| None` | Geographic coordinates (`latitude`, `longitude`) |
| `is_open` | `bool` | Live open status (`True` if any room in the library is currently open) |
| `opening_hours` | `dict[str, list[TimeSlot]]` | Weekly opening intervals keyed `"monday"`–`"sunday"` (supports split-day schedules and merges intervals across rooms for multi-room libraries) |
| `extended_hours` | `list[str]` | Evening/weekend tags (e.g. `"Apre dopo le 18"`, `"Apre il sabato"`, `"Apre la domenica"`) |
| `rooms` | `list[LibraryRoom]` | Linked reading rooms (especially useful for multi-room libraries like BSGU) |
| `is_multi_room` | `bool` | Whether the library is divided into multiple reading rooms |
| `disciplinary_areas` | `list[str]` | Subject areas (e.g. `"Scientifica"`, `"Umanistica"`, `"Biomedica"`) |
| `access_mode` | `Literal["booking", "turnstile", "external", "other"]` | Inferred access mode (`"booking"` for web seat reservations, `"turnstile"` for badge/QR-code entry) |
| `access_url` | `str \| None` | Portal or external CTA URL associated with the library |
| `page_url` | `str` | Public page URL on `sba.unimi.it` |

Supporting Pydantic models in `unimilib.models`:
- **`Address`**: `street`, `postal_code`, `city`, `province`, `country`, and `@property full -> str`.
- **`Coordinates`**: `latitude: float`, `longitude: float`.
- **`TimeSlot`**: `open: datetime.time`, `close: datetime.time`.
- **`LibraryRoom`**: `name`, `short_name`, `is_open`, `opening_hours`, `hours_note`, `closure_notice`.
- **`LibraryDistance`**: `library: Library`, `distance_meters: float | None`, `reference_point: Coordinates` (supports `<` / `sorted()` ordering by `distance_meters`, placing `None` last).

#### `Booking` (Pydantic `BaseModel`)

Represents a seat or turnstile QR-code reservation from the EasyStaff portal. Returned directly by `LibraryUserInterface.last_booking()`, `manage_single_booking()`, `all_booking_info()`, `manual_booking()`, `generate_booking()`, `generate_qrcode()`, and inside `BookingPage.bookings` from `booking_info()` (with timestamps converted to `Europe/Rome` timezone-aware `datetime` values). Raw EasyStaff dictionaries can also be parsed manually via `Booking.from_api(payload)`.

| Field | Type | Description |
| --- | --- | --- |
| `code` | `str` | Alphanumerical booking code (e.g. `"A3F027"`) |
| `status` | `str` | Booking status returned by EasyStaff (e.g. `"CONFERMATA"`) |
| `date` | `datetime.date` | Reservation date |
| `start_time` | `datetime.datetime` | Timezone-aware (`Europe/Rome`) booking start timestamp |
| `end_time` | `datetime.datetime` | Timezone-aware (`Europe/Rome`) booking end timestamp |
| `service_name` | `str` | Human-readable service name |
| `service_id` | `int \| None` | EasyStaff service ID (`None` on `manage_single_booking()` payloads) |
| `resource_name` | `str` | Assigned seat or resource label |
| `resource_code` | `str \| None` | Internal EasyStaff resource code (`None` on `manage_single_booking()` payloads) |
| `area` | `BookingArea` | Library/area metadata (`id`, `code`, `name`, `address`, `image_url`) |
| `attendee` | `BookingAttendee` | Attendee details (`fullname`, `email`, `tax_id`) |
| `repeat_id` | `int \| None` | EasyStaff repeat/reservation group ID (`booking_info()` / `last_booking()`) |
| `entry_id` | `int \| None` | EasyStaff entry ID (`manage_single_booking()`) |
| `is_short_service` | `bool \| None` | Whether the service is marked `servizio_breve` (`manage_single_booking()`) |
| `can_free_seat` | `bool \| None` | Whether the seat can be released via `free_up_seat()` (`manage_single_booking()`) |
| `qr_code` | `str \| None` | Base64 PNG data URI for turnstile QR-code passes, when available (`manage_single_booking()`, `generate_qrcode()`) |

Computed properties and classmethods on `Booking`:
- **`duration -> datetime.timedelta`**: Total duration (`end_time - start_time`).
- **`time_slot -> TimeSlot`**: Start and end wall times as a `TimeSlot`.
- **`is_qr_access -> bool`**: `True` if this reservation is a turnstile QR-code access pass.
- **`Booking.from_api(payload: dict[str, Any]) -> Booking`**: Parses raw EasyStaff JSON dictionaries from `booking_info()`, `all_booking_info()`, `last_booking()`, or `manage_single_booking()`.

Supporting booking models in `unimilib.models`:
- **`BookingPage`**: `bookings: list[Booking]`, `current_page: int`, `total_pages: int`, `per_page: int`, `total_bookings: int`, and `@classmethod BookingPage.from_api(payload: dict[str, Any]) -> BookingPage` (returned by `LibraryUserInterface.booking_info()`).
- **`BookingArea`**: `id`, `code`, `name`, `address`, `image_url`.
- **`BookingAttendee`**: `fullname`, `email`, `tax_id`.
- **`LibraryBookingInput`** / **`ManualBookingInput`** / **`ManualQRBookingInput`**: Typed Pydantic input models for `generate_booking()` and `generate_qrcode()`. `ManualBookingInput` accepts optional paired `library_id` and `service_id`, `timeout: int = 180`, and `short_service: bool = False`; `ManualQRBookingInput` pre-fills `library_id=79`, `service_id=176`, and `short_service=True` for university-wide turnstile QR access.

#### `UnimiUser` (Pydantic `BaseModel`)

Represents a UniMi user for `LibraryUserInterface`. Defaults to student accounts (`user_type="S"`). Can be initialized with credentials for CAS login or created directly from a JWT via `UnimiUser.from_jwt(jwt_token)`.

| Field | Type | Populated |
| --- | --- | --- |
| `email` | `str \| None` | Optional init (or from JWT if present) |
| `password` | `SecretStr \| None` | Optional init (masked in `repr` / `print`) |
| `user_type` | `str` | Init (default: `"S"`) |
| `name` | `str \| None` | After `login()` (default `None`) |
| `surname` | `str \| None` | After `login()` (default `None`) |
| `fullname` | `str \| None` | After `login()` (default `None`) |
| `tax_id` | `str \| None` | After `login()` (default `None`) |
| `matriculation_number` | `str \| None` | After `login()` (default `None`) |
| `phone_number` | `str \| None` | After `login()` (default `None`) |

Exceptions:
- **`MissingUserError(Exception)`**: Raised by `LibraryUserInterface` methods that require user credentials (`login()`, `retrieve_free_seats()`, `retrieve_schedule_windows()`, `retrieve_all_free_seats()`, `manage_single_booking()`, `single_booking_info()`, `free_up_seat()`, `delete_booking()`, `update_booking_info()`, `manual_booking()`, `automatic_booking()`, `generate_booking()`, and `generate_qrcode()`) when no `UnimiUser` was provided.

---

### `PublicSBA` (`unimilib.public`)

Initialize with an optional `language` (`"en"` by default, or `"it"` — defined in `PublicSBA.LANGUAGES`; raises `ValueError` otherwise) and optional `proxy_url` (supports `async with` for automatic cleanup):

```python
from unimilib.models import Coordinates
from unimilib.public import PublicSBA

pos = Coordinates(latitude=45.4642, longitude=9.1900)
async with PublicSBA(language="en", proxy_url="http://127.0.0.1:8080") as sba:
    libraries = await sba.retrieve_libraries()
    nearest = await sba.libraries_by_distance(pos, libraries=libraries)
    closest_open = await sba.get_closest_open_libraries(
        pos, limit=5, libraries=libraries
    )
    for item in closest_open:
        dist = (
            f"{item.distance_meters:.0f} m"
            if item.distance_meters is not None
            else "N/A"
        )
        print(f"{item.library.name}: {dist}")
    lib = await sba.get_library("library of agriculture", libraries=libraries)

    # Switch language at runtime (updates base_url and invalidates cache)
    sba.language = "it"
    lib_it = await sba.get_library("biblioteca di agraria")
```

- `sba.language` (`str`, property) — Gets or sets the active SBA API language (`"en"` or `"it"`, validated against `PublicSBA.LANGUAGES`). Assigning a new language updates the client's `base_url` and invalidates the instance's `retrieve_libraries()` cache; raises `ValueError` for unsupported values.
- `await sba.retrieve_libraries() -> list[Library]` — Fetches all UniMi SBA libraries in a single request (using JSON:API `?include=` for rooms, disciplinary areas, and extended-hours tags; cached for 60s) and returns parsed `Library` models.
- `await sba.get_library(name: str, libraries: list[Library] | None = None, cutoff: float = 70.0) -> Library | None` — Finds the UniMi SBA library whose name best matches `name` (or searches a pre-fetched `libraries` list). Checks exact normalized name matches first, then falls back to a language-agnostic IDF-weighted per-token Damerau-Levenshtein fuzzy match (via `rapidfuzz`, tolerant to typos, accents, and reordered/skipped words); returns `None` if no match reaches `cutoff` (0–100).
- `await sba.libraries_by_distance(pos: Coordinates, libraries: list[Library] | None = None) -> list[LibraryDistance]` — Returns `LibraryDistance` models (with `library`, `distance_meters`, and `reference_point`) for all UniMi SBA libraries (or a pre-fetched `libraries` list), sorted from closest to farthest relative to `pos` using a WGS84 local-degree distance approximation in meters (libraries without coordinates have `distance_meters=None` and are placed last).
- `await sba.get_closest_open_libraries(pos: Coordinates, limit: int = 5, libraries: list[Library] | None = None) -> list[LibraryDistance]` — Filters to currently open libraries (`is_open=True`), sorts them by proximity to `pos` via `libraries_by_distance`, and returns up to `limit` `LibraryDistance` results (raises `ValueError` if `limit < 0`).
- `await sba.close_connection()` — Closes the underlying async HTTP client (called automatically when exiting an `async with` block).

---

### Authentication (`unimilib.auth`)

Authentication is pluggable via the `AuthProvider` protocol (`async def authenticate(self, client: httpx2.AsyncClient) -> SecretStr`), which authenticates the HTTP client's session cookies and returns the portal JWT wrapped in a Pydantic `SecretStr`:

- **`AuthProvider`** (`Protocol`) — Structural interface for custom authentication providers.
- **`UnimiCASAuth(user: UnimiUser)`** — Default provider performing UniMi CAS form login against `cas.unimi.it` and initializing the EasyStaff session cookie. Raises `MissingUserError` if no user is provided, `ValueError` if `email` or `password` is missing, or `Exception` if the CAS form/token script cannot be parsed.
- **`TokenAuth(token: str | SecretStr)`** — Authenticates using an existing EasyStaff JWT without requiring UniMi CAS credentials, initializes the session cookies via `/auth/me/{token}`, and verifies the token against `/auth/validateJWT`. Stores the token as a `SecretStr` and raises `ValueError` if empty, invalid, or expired.
- **`ManualAuth(timeout: int = 180)`** — Opens `cas.unimi.it` in a visible Chromium window so the user signs in directly without passing their password to Python; waits up to `timeout` seconds for the redirect to `/portalePlanning/`, extracts the `user` JWT cookie, and delegates to `TokenAuth` to initialize and validate the `httpx2` session. Requires the optional `browser` extra (`playwright` + Chromium); raises `ImportError` if Playwright is missing, `TimeoutError` if login times out, or `ValueError` if the browser is closed early or the token cookie cannot be extracted or validated.

---

### `LibraryUserInterface` (`unimilib.booking`)

Initialize with an optional `UnimiUser`, optional `proxy_url`, and optional custom `auth: AuthProvider` (defaults to `UnimiCASAuth(unimi_user)` when `unimi_user` is provided; supports `async with` for automatic cleanup):

```python
async with LibraryUserInterface(
    unimi_user=user, proxy_url="http://127.0.0.1:8080"
) as client:
    ...
```

#### Authentication & Session
- `await client.login() -> None` — Authenticates using the configured `AuthProvider` (defaulting to `UnimiCASAuth`), stores session cookies and JWT, and populates `self.user` (mutating the provided `UnimiUser` via `get_data_from_jwt()`, or creating one via `UnimiUser.from_jwt()` when only `auth` was passed). Raises `MissingUserError` if neither a user nor an auth provider was provided.
- `await client.validate_token() -> bool` — Checks whether the current JWT session is still valid.
- `await client.close_connection()` — Closes the underlying async HTTP client (called automatically when exiting an `async with` block).

#### Libraries & Seat Availability
- `await client.retrieve_bookable_libraries() -> dict` — Returns a `{library_id: library_name}` mapping of libraries/areas bookable via the web portal (cached for 90s; excludes turnstile-only libraries).
- `await client.retrieve_services(library_id: int | None = None) -> dict` — Returns available services (optionally filtered by `library_id`, cached for 120s).
- `await client.retrieve_free_seats(library_id: int, service_id: int, time_amount: int = 3600, days_forward: int = 0) -> dict` — Returns available slots for a given library, service, duration (in seconds), and day offset (Europe/Rome timezone). Raises `MissingUserError` if no user was provided.
- `await client.retrieve_schedule_windows(library_id: int, service_id: int, time_amount: int = 3600, days_forward: int = 0) -> list[tuple[datetime.datetime, datetime.datetime]]` — Wraps `retrieve_free_seats()` and parses each `"HH:MM-HH:MM"` schedule slot into sorted timezone-aware `(start_dt, end_dt)` pairs in `Europe/Rome` (use `library_id=79, service_id=176, time_amount=0` for the university-wide QR access window). Raises `MissingUserError` if no user was provided.
- `await client.retrieve_all_free_seats(library_id: int, time_amount: int = 3600, days_forward: int = 0) -> dict` — Fetches available seats across all services in a library **concurrently** (`asyncio.gather`). Raises `MissingUserError` if no user was provided.

#### Bookings & Reservations
- `await client.retrieve_filters() -> dict` — Returns all reservation filter options (services and areas).
- `await client.booking_info(page_number: int = 1, sortby: str = "data", order: str = "desc", filters: dict | None = None) -> BookingPage` — Fetches a single paginated page of user bookings as a `BookingPage` (`bookings`, `current_page`, `total_pages`, `per_page`, `total_bookings`).
- `await client.all_booking_info(sortby: str = "data", order: str = "desc", filters: dict | None = None) -> list[Booking]` — Fetches page 1 and then all remaining pages **concurrently** (`asyncio.gather`), returning all `Booking` models combined in order.
- `await client.last_booking() -> Booking` — Returns the user's most recent booking as a `Booking` model.
- `await client.booking_exceptions(service_id: int) -> dict` — Returns booking exceptions for a service.
- `await client.manage_single_booking(booking_code: str) -> Booking` — Retrieves management details (including `entry_id`, `is_short_service`, `can_free_seat`, and `qr_code` when applicable) for a specific booking code as a `Booking` model. Raises `MissingUserError` if no user was provided.
- `await client.single_booking_info(booking_id: str) -> int` — Returns the service ID associated with a booking code. Raises `MissingUserError` if no user was provided.
- `await client.free_up_seat(booking_id: str) -> dict` — Releases a booked seat (`libera_posto`). Raises `MissingUserError` if no user was provided.
- `await client.delete_booking(booking_id: str) -> dict` — Cancels a booking. Raises `MissingUserError` if no user was provided.
- `await client.update_booking_info(booking_id: str, new_tax_id: str, new_fullname: str, new_email: str) -> dict` — Updates attendee details on an existing booking. Raises `MissingUserError` if no user was provided.
- `await client.manual_booking(library_id: int | None = None, service_id: int | str | None = None, timeout: int = 180, short_service: bool = False) -> Booking | None` — **(Strongly recommended)** Opens the UniMi booking portal in a visible Chromium window pre-authenticated with the client's session cookies (under `/servizi_brevi/` when `short_service=True` or `/prenota/` otherwise; targeting `/calendario/{service_id}/{library_id}` when both IDs are provided, or `/servizi` otherwise) so you can complete the reCAPTCHA and confirmation manually. Auto-closes once the portal reaches `/Confirmed` and returns the new `Booking` via `last_booking()`, or `None` if closed without confirming. Requires the optional `browser` extra (`playwright` + Chromium). Raises `MissingUserError` if no user was provided, `ValueError` if only one of `library_id`/`service_id` is passed, or `ImportError` if Playwright is not installed.
- `await client.generate_booking(booking_input: LibraryBookingInput) -> Booking | None` — Unified entry point that dispatches a typed `LibraryBookingInput` model (e.g. `ManualBookingInput`, `ManualQRBookingInput`) to the corresponding booking flow. Raises `ValueError` for unsupported input types.
- `await client.generate_qrcode(booking_input: ManualQRBookingInput | AutomaticQRcodeInput) -> Booking` — Creates a turnstile QR-code access pass via `generate_booking()` (`ManualQRBookingInput()` is strongly recommended) and fetches the `data:image/png;base64,...` image via `manage_single_booking()`, returning the `Booking` with `booking.qr_code` populated. Raises `ValueError` if booking creation fails or no QR code is returned.
- `await client.automatic_booking(start_time, end_time, library_id, service_id, api_key=None, max_time=False) -> Booking` — Programmatic booking method that integrates an alternative non-manual CAPTCHA solver.

> **CAPTCHA Notice:** Completing the portal's reCAPTCHA manually via `manual_booking()` (or `generate_booking(ManualBookingInput(...))` / `generate_qrcode(ManualQRBookingInput())`) is **strongly recommended**. Although an alternative non-manual solver is integrated in `automatic_booking()`, automated CAPTCHA solving may conflict with UniMi's ICT usage policies and the portal's anti-bot protections.

---

## Development

Linting and formatting are configured with [Ruff](https://docs.astral.sh/ruff/) in `pyproject.toml`:

```bash
poetry run ruff check src/
poetry run ruff format src/
```

---

## License

This project is licensed under the MIT License — see the [LICENSE](LICENSE) file for details.
