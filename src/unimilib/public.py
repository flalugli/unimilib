from types import TracebackType
from typing import Self

import httpx2
from browserforge.headers import HeaderGenerator
from pydantic import HttpUrl


class PublicSBA:
    """Async interface to retrieve data from the public SBA json api"""

    def __init__(self, proxy_url: HttpUrl | None = None):
        # generate headers
        hgen = HeaderGenerator()
        headers = hgen.generate()
        # setup client
        self.client = httpx2.AsyncClient(
            follow_redirects=True,
            headers=headers,
            base_url="https://sba.unimi.it/it/jsonapi",
            proxy=str(proxy_url) if proxy_url is not None else None,
        )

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

    async def retrieve_libraries(self) -> list:
        endpoint = "/node/biblioteca"
        result = await self.client.get(endpoint)
        return result.json()["data"]
