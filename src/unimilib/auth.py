from typing import Protocol

import httpx2
from bs4 import BeautifulSoup
from pydantic import SecretStr

from unimilib.models import MissingUserError, UnimiUser


class AuthProvider(Protocol):
    """Protocol for pluggable EasyStaff authentication providers."""

    async def authenticate(self, client: httpx2.AsyncClient) -> SecretStr:
        """Authenticates ``client`` (setting session cookies) and returns the JWT."""
        ...


class UnimiCASAuth:
    """UniMi CAS form-based authentication for prenotabiblio.sba.unimi.it."""

    LOGIN_URL = (
        "https://cas.unimi.it/login"
        "?service=https://prenotabiblio.sba.unimi.it/auth/auth_planning.php"
    )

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
        login_page = await client.get(self.LOGIN_URL)
        payload = self._build_login_payload(login_page)
        login_landing = await client.post(self.LOGIN_URL, data=payload)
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
