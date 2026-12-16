from typing import Protocol

import httpx2
from bs4 import BeautifulSoup
from pydantic import SecretStr

from unimilib.models import MissingUserError, UnimiUser

CAS_LOGIN_URL = (
    "https://cas.unimi.it/login"
    "?service=https://prenotabiblio.sba.unimi.it/auth/auth_planning.php"
)


class AuthProvider(Protocol):
    """Protocol for pluggable EasyStaff authentication providers."""

    async def authenticate(self, client: httpx2.AsyncClient) -> SecretStr:
        """Authenticates ``client`` (setting session cookies) and returns the JWT."""
        ...


class UnimiCASAuth:
    """UniMi CAS form-based authentication for prenotabiblio.sba.unimi.it."""

    def __init__(self, user: UnimiUser) -> None:
        """
        Parameters
        ----------
        user : UnimiUser
            UniMi user containing the credentials for CAS login.
        """
        self.user = user

    def _build_login_payload(self, login_page: httpx2.Response) -> dict[str, str]:
        """Builds the CAS login form payload from the login page HTML.

        Parameters
        ----------
        login_page : httpx2.Response
            HTTP response containing the CAS login page HTML.

        Returns
        -------
        dict[str, str]
            Form payload including hidden inputs and user credentials.

        Raises
        ------
        MissingUserError
            If no user was provided.
        ValueError
            If ``email`` or ``password`` is missing on the user.
        Exception
            If no login form is found in the login page HTML.
        """
        if self.user is None:
            raise MissingUserError("No user passed")
        if self.user.password is None:
            raise ValueError("No password passed")
        if not self.user.email:
            raise ValueError("No email passed")

        soup = BeautifulSoup(login_page.text, "html.parser")
        # find the only form in the page
        form = soup.find("form")
        payload = {}
        # error handling
        if form is None:
            raise Exception("No login form found")

        for input_tag in form.find_all("input"):
            name = input_tag.get("name")
            value = input_tag.get("value", "")
            if name:
                payload[name] = value

        # add the necessary user data

        payload["username"] = self.user.email
        payload["selTipoUtente"] = self.user.user_type
        payload["password"] = self.user.password.get_secret_value()

        return payload

    def _extract_token_endpoint(
        self, login_landing: httpx2.Response
    ) -> tuple[str, SecretStr]:
        """Extracts the token endpoint URL and JWT from the login landing page.

        Parameters
        ----------
        login_landing : httpx2.Response
            HTTP response returned after submitting the CAS login form.

        Returns
        -------
        tuple[str, SecretStr]
            ``(token_endpoint, jwt_token)`` used to initialize the
            authenticated library session.

        Raises
        ------
        Exception
            If no ``<script type="text/javascript">`` tag is found in the
            login landing page.
        """
        soup = BeautifulSoup(login_landing.text, "html.parser")

        script = soup.find("script", type="text/javascript")
        # error handling
        if script is None:
            raise Exception("No script found")
        script = script.get_text()

        token_endpoint = script.split('"')[
            1
        ]  # the token is a string in double quotes (" ")

        token = SecretStr(token_endpoint.split("/auth/me/")[1])

        return (token_endpoint, token)

    async def authenticate(self, client: httpx2.AsyncClient) -> SecretStr:
        """Authenticates ``client`` via UniMi CAS and returns the session JWT.

        Parameters
        ----------
        client : httpx2.AsyncClient
            HTTP client whose cookie jar will receive the authenticated session
            cookies.

        Returns
        -------
        SecretStr
            JWT session token issued by the library portal.

        Raises
        ------
        MissingUserError
            If no user was provided.
        ValueError
            If ``email`` or ``password`` is missing on the user.
        Exception
            If the CAS login form or post-login token script cannot be found.
        """
        login_page = await client.get(CAS_LOGIN_URL)
        payload = self._build_login_payload(login_page)
        login_landing = await client.post(CAS_LOGIN_URL, data=payload)
        token_endpoint, token = self._extract_token_endpoint(login_landing)
        await client.get(token_endpoint)
        return token


class TokenAuth:
    """JWT-based authentication using an existing library portal session token."""

    def __init__(self, token: str | SecretStr) -> None:
        """
        Parameters
        ----------
        token : str | SecretStr
            Existing EasyStaff JWT session token.

        Raises
        ------
        ValueError
            If ``token`` is empty or whitespace-only.
        """
        raw = (
            token.get_secret_value() if isinstance(token, SecretStr) else token
        ).strip()
        if not raw:
            raise ValueError("Token cannot be empty")
        self.token = SecretStr(raw)

    async def authenticate(self, client: httpx2.AsyncClient) -> SecretStr:
        """Initializes ``client`` session cookies from the JWT and validates it.

        Parameters
        ----------
        client : httpx2.AsyncClient
            HTTP client whose cookie jar will receive the authenticated session
            cookies.

        Returns
        -------
        SecretStr
            Validated JWT session token.

        Raises
        ------
        httpx2.HTTPStatusError
            If ``/auth/me/{token}`` returns an error status.
        ValueError
            If the token fails validation via ``/auth/validateJWT``.
        """
        # sets the cookie
        resp = await client.get(f"/auth/me/{self.token.get_secret_value()}")
        resp.raise_for_status()
        check = await client.get("/auth/validateJWT")
        if not check.is_success or not check.json().get("valid"):
            raise ValueError("Invalid or expired token")
        return self.token


class ManualAuth:
    """Interactive Playwright-based CAS authentication.

    Opens ``cas.unimi.it`` in a visible Chromium window so the user can sign in
    directly without sharing their password with ``unimilib``, then initializes
    and validates the ``httpx2`` client session from the resulting JWT cookie.
    Requires the optional ``browser`` extra (``playwright`` + Chromium).
    """

    def __init__(self, timeout: int = 180) -> None:
        """
        Parameters
        ----------
        timeout : int, optional
            Maximum number of seconds to wait for the user to finish signing
            in before timing out, by default 180.
        """
        self.timeout = timeout * 1000  # ms for playwright

    async def authenticate(self, client: httpx2.AsyncClient) -> SecretStr:
        """Launches a visible browser for CAS login and authenticates ``client``.

        Parameters
        ----------
        client : httpx2.AsyncClient
            HTTP client whose cookie jar will receive the authenticated session
            cookies.

        Returns
        -------
        SecretStr
            Validated JWT session token obtained from the browser login.

        Raises
        ------
        ImportError
            If Playwright is not installed.
        TimeoutError
            If the user does not complete login within ``timeout`` seconds.
        ValueError
            If the browser is closed before login completes, or if the ``user``
            JWT cookie cannot be extracted or fails validation.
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
                "Playwright is required for manual browser authentication. "
                "Install it with: pip install 'unimilib[browser]' "
                "and run: playwright install chromium"
            ) from exc

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False)
            try:
                context = await browser.new_context(no_viewport=True)
                page = await context.new_page()
                await page.goto(CAS_LOGIN_URL)
                try:
                    await page.wait_for_url(
                        "**/portalePlanning/**", timeout=self.timeout
                    )
                except PlaywrightTimeoutError as exc:
                    raise TimeoutError(
                        f"Login timed out after {self.timeout // 1000}s"
                    ) from exc
                except PlaywrightError as exc:
                    raise ValueError("Browser closed before login completed") from exc
                cookies = await context.cookies("https://prenotabiblio.sba.unimi.it")

                jwt_token = next(
                    (
                        c["value"]  # pyright: ignore
                        for c in cookies
                        if c.get("name") == "user" and c.get("value")
                    ),
                    None,
                )
            finally:
                if browser.is_connected():
                    await browser.close()

        if jwt_token is None:
            raise ValueError("Could not extract token from cookies")

        token_auth = TokenAuth(jwt_token)
        return await token_auth.authenticate(client)
