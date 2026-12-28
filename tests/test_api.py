import base64
import hashlib

import pytest
import jwt
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from unittest.mock import MagicMock
from custom_components.myride import api as api_module
from custom_components.myride.api import MyRideAPI, MyRideAuthError, MyRideAPIError

# Helper to generate mock token
def make_mock_token(groups):
    payload = {
        "cognito:groups": groups,
        "exp": 1999999999, # Far future
        "username": "test_user"
    }
    return jwt.encode(payload, "secret-long-enough-for-jwt-recommendations-32bytes", algorithm="HS256")

class MockResponse:
    def __init__(self, status, json_data=None, text_data=""):
        self.status = status
        self._json_data = json_data or {}
        self._text_data = text_data

    async def json(self, *args, **kwargs):
        return self._json_data

    async def text(self):
        return self._text_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass

class LoginServer:
    """Stands in for the My Ride K-12 login service."""

    # Every page of the real one has this
    PAGE_SCRIPT = '<script>{"invalidUserNameOrPassword":"Incorrect username or password."}</script>'

    def __init__(self):
        self.password = "right"
        self.refresh_token = "refresh-1"
        self.page_status = 200
        self.post_status = 200
        self.token_status = 200
        self.needs_mfa = False
        self.callback_state = None
        self.requests = []
        self.challenge = None
        self.state = None

    async def authorize(self, request):
        self.requests.append("authorize")
        self.challenge = request.query["code_challenge"]
        self.state = request.query["state"]
        response = web.HTTPFound("/login?client_id=a&x=1")
        response.set_cookie("XSRF-TOKEN", "cookie-1")
        raise response

    async def login_page(self, request):
        if self.page_status != 200:
            return web.Response(status=self.page_status, text="Unavailable")
        return web.Response(
            content_type="text/html",
            text=self.PAGE_SCRIPT + '<form method="post" action="/login?client_id=a&amp;x=1"><input type="hidden" name="csrf" value="csrf-1"/>',
        )

    async def login(self, request):
        self.requests.append("login")
        form = await request.post()
        assert request.query["x"] == "1"
        assert request.cookies["XSRF-TOKEN"] == "cookie-1"
        assert form["csrf"] == "csrf-1"
        if self.post_status != 200:
            return web.Response(status=self.post_status, content_type="text/html", text=self.PAGE_SCRIPT)
        if form["password"] != self.password:
            return web.Response(
                content_type="text/html", text=self.PAGE_SCRIPT + "<div>Incorrect username or password.</div>"
            )
        if self.needs_mfa:
            return web.Response(content_type="text/html", text=self.PAGE_SCRIPT + "<div>Enter the code</div>")
        state = self.callback_state or self.state
        raise web.HTTPFound(f"{api_module.REDIRECT_URI}?code=code-1&state={state}")

    async def token(self, request):
        form = await request.post()
        self.requests.append(form["grant_type"])
        if self.token_status != 200:
            return web.Response(status=self.token_status, content_type="text/html", text="<html>Unavailable</html>")
        if form["grant_type"] == "refresh_token":
            if form["refresh_token"] != self.refresh_token:
                return web.json_response({"error": "invalid_grant"}, status=400)
            return web.json_response({"access_token": "access-2", "id_token": make_mock_token(["district-1"])})
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == self.challenge
        assert form["code"] == "code-1"
        return web.json_response({
            "access_token": "access-1",
            "id_token": make_mock_token(["district-1"]),
            "refresh_token": self.refresh_token,
        })


@pytest.fixture
async def login_server(monkeypatch):
    handler = LoginServer()
    app = web.Application()
    app.router.add_get("/oauth2/authorize", handler.authorize)
    app.router.add_get("/login", handler.login_page)
    app.router.add_post("/login", handler.login)
    app.router.add_post("/oauth2/token", handler.token)
    async with TestServer(app, host="localhost") as server:
        base = str(server.make_url("")).rstrip("/")
        monkeypatch.setattr(api_module, "LOGIN_BASE_URL", base)
        monkeypatch.setattr(api_module, "AUTHORIZE_URL", f"{base}/oauth2/authorize")
        monkeypatch.setattr(api_module, "TOKEN_URL", f"{base}/oauth2/token")
        yield handler


@pytest.mark.asyncio
async def test_login_success(login_server):
    api = MyRideAPI()

    districts = await api.async_login("test@example.com", "right")

    assert districts == ["district-1"]
    assert api.access_token == "access-1"
    assert api.refresh_token == "refresh-1"
    assert login_server.requests == ["authorize", "login", "authorization_code"]


@pytest.mark.asyncio
async def test_login_renews_without_password(login_server):
    api = MyRideAPI(refresh_token="refresh-1")

    districts = await api.async_login("test@example.com", "right")

    assert districts == ["district-1"]
    assert api.access_token == "access-2"
    assert api.refresh_token == "refresh-1"
    assert login_server.requests == ["refresh_token"]


@pytest.mark.asyncio
async def test_login_signs_in_again_when_refresh_token_expired(login_server):
    api = MyRideAPI(refresh_token="expired")

    await api.async_login("test@example.com", "right")

    assert api.access_token == "access-1"
    assert api.refresh_token == "refresh-1"


@pytest.mark.asyncio
async def test_login_rejected_password_is_sent_once(login_server):
    api = MyRideAPI()

    for _ in range(3):
        with pytest.raises(MyRideAuthError):
            await api.async_login("test@example.com", "wrong")

    assert login_server.requests.count("login") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [
    ("page_status", 503),
    ("post_status", 503),
    ("post_status", 429),
    ("post_status", 403),
    ("post_status", 400),
    ("needs_mfa", True),
    ("callback_state", "someone-else"),
    ("token_status", 502),
])
async def test_login_not_finished_can_be_retried(login_server, field, value):
    api = MyRideAPI()
    working = getattr(login_server, field)
    setattr(login_server, field, value)

    with pytest.raises(MyRideAPIError):
        await api.async_login("test@example.com", "right")
    setattr(login_server, field, working)

    assert await api.async_login("test@example.com", "right") == ["district-1"]


@pytest.mark.asyncio
async def test_login_network_error(monkeypatch):
    monkeypatch.setattr(api_module, "AUTHORIZE_URL", "http://localhost:1/oauth2/authorize")

    with pytest.raises(MyRideAPIError):
        await MyRideAPI().async_login("test@example.com", "right")

@pytest.mark.asyncio
async def test_get_students():
    mock_token = make_mock_token(["district-12345"])
    mock_session = MagicMock(spec=aiohttp.ClientSession)
    mock_session.closed = False
    
    mock_session.get.return_value = MockResponse(
        status=200,
        json_data=[
            {
                "StudentId": 111,
                "FirstName": "Jane",
                "LastName": "Doe",
                "UniqueId": "STU111",
                "RunInfo": [
                    {
                        "RunId": 999,
                        "RunName": "Route 10 AM",
                        "BusNumber": "Bus 42",
                        "AssetUniqueId": "VEHICLE42",
                        "StopsInfo": [
                            {
                                "StopId": 888,
                                "StopDescription": "Corner of 5th and Main",
                                "StopLat": 34.0522,
                                "StopLong": -118.2437,
                                "StopTime": "2026-08-24T07:30:00Z",
                                "StopLat": 34.0522,
                                "StopLong": -118.2437,
                                "StopTime": "2026-08-24T07:30:00Z",
                                "EtaMinutes": 5
                            }
                        ]
                    }
                ]
            }
        ]
    )
    
    api = MyRideAPI(session=mock_session, access_token="mock-token", id_token=mock_token, district_id="district-12345")
    students = await api.async_get_students()
    
    assert len(students) == 1
    student = students[0]
    assert student["StudentId"] == 111
    assert student["FirstName"] == "Jane"
    assert len(student["RunInfo"]) == 1
    
    run = student["RunInfo"][0]
    assert run["RunName"] == "Route 10 AM"
    assert run["ActiveVehicle"] == "VEHICLE42"
    assert len(run["StopsInfo"]) == 1
    mock_session.get.assert_called_once()

@pytest.mark.asyncio
async def test_get_buses():
    mock_token = make_mock_token(["district-12345"])
    mock_session = MagicMock(spec=aiohttp.ClientSession)
    mock_session.closed = False
    
    mock_session.get.return_value = MockResponse(
        status=200,
        json_data=[
            {
                "AssetId": 777,
                "AssetUniqueId": "VEHICLE42",
                "Latitude": 34.0530,
                "Longitude": -118.2440,
                "Heading": 180,
                "Speed": 25,
                "VisibleRunName": "Route 10 AM",
                "LogTime": "2026-08-24T07:32:00Z"
            }
        ]
    )
    
    api = MyRideAPI(session=mock_session, access_token="mock-token", id_token=mock_token, district_id="district-12345")
    buses = await api.async_get_buses()
    
    assert len(buses) == 1
    bus = buses[0]
    assert bus["AssetUniqueId"] == "VEHICLE42"
    assert bus["Latitude"] == 34.0530
    assert bus["Longitude"] == -118.2440
    assert bus["Heading"] == 180
    assert bus["Speed"] == 25
    mock_session.get.assert_called_once()
