import asyncio
import datetime
import re
from enum import StrEnum

import httpx2
from pydantic import BaseModel
from twocaptcha import AsyncTwoCaptcha


class Token(BaseModel):
    """A reCAPTCHA token."""

    token: str
    expires_at: datetime.datetime


class SolveMethod(StrEnum):
    MANUAL = "manual"
    TWOCAPTCHA = "2captcha"


class LibraryCaptcha:
    """Handles solving Google reCAPTCHA for the UniMi library website."""

    _SITE_KEY_UNIMI = "6Lc4WLgqAAAAAKsw4ZGfogOK4R5DLJV2aGBgEZ9v"
    TOKEN_EXPIRATION_TIME = datetime.timedelta(minutes=2)

    def __init__(
        self,
        solve_method: str | SolveMethod = SolveMethod.MANUAL,
        api_key: str | None = None,
        cookies: httpx2.Cookies | None = None,
        page_url="https://prenotabiblio.sba.unimi.it/portalePlanning/biblio/prenota/Riepilogo",
    ) -> None:

        self.solve_method = solve_method
        self.api_key = api_key
        self.cookies = cookies
        self.page_url = page_url

    async def manual_solve(self) -> bool:
        """Opens the booking portal in a browser for manual confirmation."""
        if self.cookies is None:
            raise ValueError("Cookies are required for manual solve method")
        browser = ManualBookingBrowser(self.cookies, self.page_url)
        return await browser.open()

    async def twocaptcha_solve(self) -> Token:
        """Solves captcha using 2captcha."""
        if self.api_key is None:
            raise ValueError("API key is required for 2captcha")

        solver = AsyncTwoCaptcha(self.api_key)

        try:
            print(f"Solving captcha for {self.page_url}")
            recaptcha_result = await solver.recaptcha(
                self._SITE_KEY_UNIMI, self.page_url
            )
            if recaptcha_result is not None:
                print("Captcha solved")
                return Token(
                    token=recaptcha_result["code"],
                    expires_at=datetime.datetime.now(datetime.UTC)
                    + datetime.timedelta(minutes=2),
                )
            else:
                raise ValueError("Failed to solve captcha")
        except Exception as e:
            raise ValueError(f"Failed to solve captcha: {e}")

    async def solve(self) -> Token | bool | None:
        "Solves captcha and returns the token."
        if self.solve_method == SolveMethod.MANUAL:
            return await self.manual_solve()
        elif self.solve_method == SolveMethod.TWOCAPTCHA:
            return await self.twocaptcha_solve()
        else:
            raise ValueError("Invalid solve method")

    async def start_solving_captcha(self):
        if self.solve_method == SolveMethod.MANUAL:
            raise ValueError("Manual solve method is not available for this feature")
        elif self.solve_method == SolveMethod.TWOCAPTCHA:
            task = asyncio.create_task(self.twocaptcha_solve())
        else:
            raise ValueError("Invalid solve method")

        return task


class ManualBookingBrowser:
    """Alternative to solving reCAPTCHA via API: opens the UniMi booking
    portal in a visible Playwright browser with the provided session cookies
    and closes automatically once the reservation reaches ``/Confirmed``.
    """

    CONFIRMED_URL_PATTERN = re.compile(r"/confirmed$", re.IGNORECASE)

    def __init__(
        self,
        cookies: httpx2.Cookies,
        page_url: str,
        timeout: int = 180,
    ) -> None:
        """
        Parameters
        ----------
        cookies : httpx2.Cookies
            Active session cookies from ``LibraryUserInterface.client``.
        page_url : str
            Portal URL to open in Chromium.
        timeout : int, optional
            Maximum seconds to wait for booking confirmation before timing out
            (``0`` disables the timeout), by default 180.
        """
        self.cookies = cookies
        self.page_url = page_url
        self.timeout = timeout * 1000  # ms for playwright

    @staticmethod
    def _to_playwright_cookies(cookies: httpx2.Cookies) -> list[dict]:
        result: list[dict] = []
        for cookie in cookies.jar:
            if not cookie.domain:
                continue
            item: dict = {
                "name": cookie.name,
                "value": cookie.value or "",
                "domain": cookie.domain,
                "path": cookie.path or "/",
                "secure": bool(cookie.secure),
                "httpOnly": (
                    cookie.has_nonstandard_attr("HttpOnly")
                    or cookie.has_nonstandard_attr("httponly")
                ),
            }
            if cookie.expires is not None:
                item["expires"] = int(cookie.expires)
            result.append(item)
        return result

    async def open(self) -> bool:
        """Opens the booking page and waits until confirmation or browser close.

        Returns
        -------
        bool
            ``True`` if the booking reached the portal's confirmation screen
            (``/Confirmed``), ``False`` if the user closed the browser first.

        Raises
        ------
        ImportError
            If Playwright is not installed.
        playwright.async_api.TimeoutError
            If confirmation does not complete within ``timeout`` seconds.
        """
        try:
            from playwright.async_api import (
                Error as PlaywrightError,
            )
            from playwright.async_api import (
                TimeoutError as PlaywrightTimeoutError,
            )
            from playwright.async_api import (
                async_playwright,
            )
        except ImportError as exc:
            raise ImportError(
                "Playwright is required for manual browser confirmation. "
                "Install it with: pip install 'unimilib[browser]' "
                "and run: playwright install chromium"
            ) from exc

        pw_cookies = self._to_playwright_cookies(self.cookies)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False)
            try:
                context = await browser.new_context(no_viewport=True)
                if pw_cookies:
                    await context.add_cookies(pw_cookies)  # pyright: ignore
                page = await context.new_page()
                await page.goto(self.page_url)
                try:
                    await page.wait_for_url(
                        self.CONFIRMED_URL_PATTERN, timeout=self.timeout
                    )
                    return True
                except PlaywrightTimeoutError:
                    raise
                except PlaywrightError:
                    return False
            finally:
                if browser.is_connected():
                    await browser.close()
