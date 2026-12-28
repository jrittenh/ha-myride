import base64
import hashlib
import html
import logging
import re
import secrets
import jwt
import aiohttp
from typing import List, Dict, Any, Optional
from urllib.parse import parse_qs, urljoin, urlparse

_LOGGER = logging.getLogger(__name__)

LOGIN_BASE_URL = "https://login.myridek12.tylerapp.com"
AUTHORIZE_URL = f"{LOGIN_BASE_URL}/oauth2/authorize"
TOKEN_URL = f"{LOGIN_BASE_URL}/oauth2/token"
REDIRECT_URI = "https://myridek12.tylerapp.com/authentication/login-callback"
SCOPES = "openid email phone profile aws.cognito.signin.user.admin"
WRONG_PASSWORD_TEXT = "Incorrect username or password"
LOGIN_TIMEOUT = aiohttp.ClientTimeout(total=30)
API_BASE_URL = "https://myridek12.tylerapi.com"
CLIENT_ID = "3c5382gsq7g13djnejo98p2d98"

class MyRideAuthError(Exception):
    """Exception raised when authentication fails."""
    pass

class MyRideAPIError(Exception):
    """Exception raised when API calls fail."""
    pass

class MyRideAPI:
    """API client wrapper for My Ride K-12."""

    def __init__(
        self,
        session: Optional[aiohttp.ClientSession] = None,
        access_token: Optional[str] = None,
        id_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        district_id: Optional[str] = None
    ) -> None:
        self._session = session
        self.access_token = access_token
        self.id_token = id_token
        self.refresh_token = refresh_token
        self.district_id = district_id
        self._is_password_rejected = False

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create ClientSession."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def async_login(self, username: str, password: str) -> List[str]:
        """Renew the tokens, or sign in when that isn't possible, and return the list of district IDs.

        Until the integration is reloaded, a rejected password isn't sent again, so that retries can't lock the account.
        """
        try:
            # Its own cookies, which the login page needs
            async with aiohttp.ClientSession(timeout=LOGIN_TIMEOUT) as session:
                if self.refresh_token:
                    try:
                        return await self._async_request_tokens(
                            session, {"grant_type": "refresh_token", "refresh_token": self.refresh_token}
                        )
                    except MyRideAuthError:
                        _LOGGER.info("My Ride K-12 session ended, signing in again")
                        self.refresh_token = None

                if self._is_password_rejected:
                    raise MyRideAuthError("The email or password was rejected; remove the integration and add it again to change it.")
                verifier = secrets.token_urlsafe(64)
                code = await self._async_sign_in(session, username, password, verifier)
                return await self._async_request_tokens(
                    session,
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": REDIRECT_URI,
                        "code_verifier": verifier,
                    },
                )
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.error("Network error during login request: %s", type(err).__name__)
            raise MyRideAPIError(f"Network error during authentication: {type(err).__name__}") from err
        except (MyRideAuthError, MyRideAPIError) as err:
            _LOGGER.warning("Authentication failed: %s", err)
            raise

    async def _async_sign_in(
        self, session: aiohttp.ClientSession, username: str, password: str, verifier: str
    ) -> str:
        """Sign in on the My Ride K-12 login page and return the authorization code."""
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_hex(16)
        params = {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPES,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        async with session.get(AUTHORIZE_URL, params=params) as resp:
            if resp.status != 200:
                raise MyRideAPIError(f"My Ride K-12 sign-in is unavailable (status {resp.status})")
            page = await resp.text()
            page_url = str(resp.url)

        form = re.search(r'<form\b[^>]*\baction="([^"]+)"', page)
        csrf = re.search(r'name="(_?csrf)"\s+value="([^"]+)"', page)
        if not form or not csrf:
            raise MyRideAPIError("The My Ride K-12 login page has changed")
        login_url = urljoin(page_url, html.unescape(form.group(1)))
        if not login_url.startswith(f"{LOGIN_BASE_URL}/"):
            raise MyRideAPIError("The My Ride K-12 login page points somewhere unexpected")

        data = {
            csrf.group(1): html.unescape(csrf.group(2)),
            "username": username,
            "password": password,
            "cognitoAsfData": "",
        }
        async with session.post(login_url, data=data, allow_redirects=False) as resp:
            status = resp.status
            location = resp.headers.get("Location", "")
            reply = await resp.text()

        if location.startswith(REDIRECT_URI):
            query = parse_qs(urlparse(location).query)
            if query.get("state") == [state] and query.get("code"):
                return query["code"][0]
        # Every login page has the text for this error in its scripts; it's only shown when the password is wrong.
        if status == 200 and WRONG_PASSWORD_TEXT in re.sub(r"<script\b.*?</script>", "", reply, flags=re.DOTALL):
            self._is_password_rejected = True
            raise MyRideAuthError("My Ride K-12 didn't accept the email or password")
        raise MyRideAPIError(f"My Ride K-12 sign-in didn't finish (status {status})")

    async def _async_request_tokens(self, session: aiohttp.ClientSession, data: Dict[str, str]) -> List[str]:
        """Get tokens, keep them, and return the list of district IDs."""
        async with session.post(TOKEN_URL, data={"client_id": CLIENT_ID, **data}) as resp:
            status = resp.status
            try:
                tokens = await resp.json(content_type=None) or {}
            except ValueError as err:
                raise MyRideAPIError(f"Token request failed (status {status})") from err
        if status != 200:
            error = tokens.get("error", "unknown_error")
            if error == "invalid_grant":
                raise MyRideAuthError("My Ride K-12 needs a new sign-in")
            raise MyRideAPIError(f"Token request failed: {error}")

        self.access_token = tokens.get("access_token")
        self.id_token = tokens.get("id_token")
        self.refresh_token = tokens.get("refresh_token") or self.refresh_token
        try:
            claims = jwt.decode(self.id_token, options={"verify_signature": False})
        except jwt.PyJWTError as err:
            raise MyRideAPIError("Failed to parse linked districts from token claims.") from err
        return claims.get("cognito:groups", [])

    def _get_headers(self) -> Dict[str, str]:
        """Build headers required by My Ride K-12 APIs."""
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "x-device-type": "browser",
            "x-client-version": "2026.3.35.0",
            "User-Agent": "myridek12"
        }
        if self.district_id:
            headers["x-tenant-id"] = self.district_id
        return headers

    async def async_get_students(self) -> List[Dict[str, Any]]:
        """Fetch linked students and their schedules."""
        if not self.access_token or not self.district_id:
            raise MyRideAPIError("Missing active session or selected district ID")
            
        session = await self._get_session()
        headers = self._get_headers()
        url = f"{API_BASE_URL}/api/student"
        
        _LOGGER.info("Fetching student details from My Ride K-12 API")
        
        try:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    msg = await resp.text()
                    _LOGGER.error("Failed to fetch students. Status: %s", resp.status)
                    raise MyRideAPIError(f"API Error fetching students: {msg}")
                
                data = await resp.json(content_type=None)
                
                # Post-process models to add convenience properties matching standard schema
                # e.g., mapping RolloutBusNumber ?? AssetUniqueId to ActiveVehicle
                from .const import get_field
                for student in data:
                    run_info = get_field(student, "runInfo", [])
                    for run in run_info:
                        rollout = get_field(run, "rolloutBusNumber")
                        asset = get_field(run, "assetUniqueId")
                        run["ActiveVehicle"] = rollout if rollout else asset
                        run["activeVehicle"] = rollout if rollout else asset
                
                return data
                
        except aiohttp.ClientError as err:
            _LOGGER.error("Network error fetching students: %s", err)
            raise MyRideAPIError(f"Network error: {err}")

    async def async_get_buses(self) -> List[Dict[str, Any]]:
        """Fetch bus coordinates and statuses for the selected district."""
        if not self.access_token or not self.district_id:
            raise MyRideAPIError("Missing active session or selected district ID")
            
        session = await self._get_session()
        headers = self._get_headers()
        url = f"{API_BASE_URL}/api/bus"
        
        _LOGGER.info("Fetching bus coordinates from My Ride K-12 API")
        
        try:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    msg = await resp.text()
                    _LOGGER.error("Failed to fetch buses. Status: %s", resp.status)
                    raise MyRideAPIError(f"API Error fetching buses: {msg}")
                
                return await resp.json(content_type=None)
                
        except aiohttp.ClientError as err:
            _LOGGER.error("Network error fetching buses: %s", err)
            raise MyRideAPIError(f"Network error: {err}")

    async def async_close(self) -> None:
        """Close the active ClientSession."""
        if self._session and not self._session.closed:
            await self._session.close()
