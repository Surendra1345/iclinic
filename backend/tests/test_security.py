"""Protection of the public endpoints: client address, rate limits, input limits, CORS, login lockout, config checks."""
import pytest
from fastapi import Depends, FastAPI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src.api.middleware.correlation import CorrelationMiddleware, safe_request_id
from src.api.middleware.limits import BodySizeLimitMiddleware
from src.api.rest import app as app_module
from src.api.rest.routes import voice as voice_routes
from src.config.settings import Settings, settings
from src.config.startup_checks import configuration_warnings
from src.core.services import auth_service
from src.observability.metrics import http_requests_total
from src.utils.security import SlidingWindowLimiter, client_ip, rate_limited


def make_request(peer="203.0.113.9", forwarded=None):
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded is not None else []
    return Request({"type": "http", "headers": headers, "client": (peer, 5000), "method": "GET", "path": "/"})


# ── Client address ────────────────────────────────────────────────────────────

def test_a_direct_visitor_cannot_choose_their_own_address():
    assert client_ip(make_request(peer="203.0.113.9", forwarded="8.8.8.8")) == "203.0.113.9"


def test_the_address_comes_from_our_own_proxy_when_there_is_one():
    # Caddy puts the visitor's address in the header; nginx may append the Caddy address after it.
    assert client_ip(make_request(peer="172.18.0.4", forwarded="198.51.100.7")) == "198.51.100.7"
    assert client_ip(make_request(peer="172.18.0.4", forwarded="198.51.100.7, 172.18.0.3")) == "198.51.100.7"


def test_entries_a_visitor_added_to_the_left_are_ignored():
    forged = "1.2.3.4, 198.51.100.7, 172.18.0.3"
    assert client_ip(make_request(peer="172.18.0.4", forwarded=forged)) == "198.51.100.7"


def test_local_development_and_odd_headers_still_give_an_address():
    assert client_ip(make_request(peer="127.0.0.1", forwarded="192.168.1.20")) == "192.168.1.20"
    assert client_ip(make_request(peer="172.18.0.4", forwarded="not-an-ip")) == "172.18.0.4"
    assert client_ip(make_request(peer="172.18.0.4")) == "172.18.0.4"
    assert client_ip(make_request(peer="testclient", forwarded="8.8.8.8")) == "testclient"


# ── Rate limiter ──────────────────────────────────────────────────────────────

def test_the_limiter_allows_a_burst_then_refuses_until_the_window_passes():
    now = [1000.0]
    limiter = SlidingWindowLimiter(limit=3, window_seconds=60, clock=lambda: now[0])
    assert [limiter.hit("a")[0] for _ in range(3)] == [True, True, True]
    allowed, retry_after = limiter.hit("a")
    assert not allowed and 1 <= retry_after <= 61
    assert limiter.hit("b")[0]                      # another visitor is unaffected
    now[0] += 61
    assert limiter.hit("a")[0]


def test_the_limiter_forgets_visitors_it_has_not_seen_for_a_while():
    now = [0.0]
    limiter = SlidingWindowLimiter(limit=1, window_seconds=10, clock=lambda: now[0])
    for n in range(10_050):
        limiter.hit(f"visitor-{n}")
    now[0] += 100
    limiter.hit("fresh")
    assert len(limiter._hits) < 100


def test_a_rate_limited_route_answers_429_with_retry_after(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    app = FastAPI()

    @app.get("/ping", dependencies=[Depends(rate_limited("test-ping", 2, 60))])
    def ping():
        return {"ok": True}

    client = TestClient(app)
    assert client.get("/ping").status_code == 200
    assert client.get("/ping").status_code == 200
    refused = client.get("/ping")
    assert refused.status_code == 429 and int(refused.headers["Retry-After"]) >= 1


def test_rate_limits_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    app = FastAPI()

    @app.get("/ping", dependencies=[Depends(rate_limited("test-off", 1, 60))])
    def ping():
        return {"ok": True}

    client = TestClient(app)
    assert all(client.get("/ping").status_code == 200 for _ in range(5))


# ── Login lockout ─────────────────────────────────────────────────────────────

@pytest.fixture
def login_app(monkeypatch):
    monkeypatch.setattr(settings, "FRONTDESK_EMAIL", "desk@example.com")
    monkeypatch.setattr(settings, "FRONTDESK_PASSWORD", "a-long-enough-password")
    monkeypatch.setattr(settings, "AUTH_SECRET", "test-secret")
    auth_service.login_limiter._failures.clear()
    auth_service.account_limiter._failures.clear()
    return TestClient(app_module.create_app())


def _login(client, ip, password="wrong"):
    # The test client has no real network address, so the address is read from a header the test controls.
    return client.post("/api/auth/login", json={"email": "desk@example.com", "password": password},
                       headers={"X-Test-Address": ip})


def test_one_attacker_cannot_lock_the_real_front_desk_out(login_app, monkeypatch):
    from src.api.rest.routes import auth as auth_routes
    monkeypatch.setattr(auth_routes, "client_ip", lambda request: request.headers.get("x-test-address", "?"))
    assert [_login(login_app, "203.0.113.1").status_code for _ in range(5)] == [401] * 5
    assert _login(login_app, "203.0.113.1").status_code == 429                         # the attacker is stopped
    assert _login(login_app, "198.51.100.2", password="a-long-enough-password").status_code == 200   # staff are not


def test_many_addresses_guessing_one_account_are_stopped_too(login_app, monkeypatch):
    from src.api.rest.routes import auth as auth_routes
    monkeypatch.setattr(auth_routes, "client_ip", lambda request: request.headers.get("x-test-address", "?"))
    for n in range(20):
        assert _login(login_app, f"203.0.113.{n + 10}").status_code == 401
    assert _login(login_app, "198.51.100.77", password="a-long-enough-password").status_code == 429


def test_oversized_login_fields_are_refused(login_app):
    huge = "x" * 5000
    assert login_app.post("/api/auth/login", json={"email": "a@b.co", "password": huge}).status_code == 422


# ── Input limits ──────────────────────────────────────────────────────────────

@pytest.fixture
def api():
    return TestClient(app_module.create_app())


def test_chat_input_is_limited(api, monkeypatch):
    too_long = "x" * (settings.CHAT_MAX_MESSAGE_CHARS + 1)
    assert api.post("/api/chat", json={"message": too_long}).status_code == 422
    assert api.post("/api/chat", json={"message": "hi", "session_id": "../../etc/passwd"}).status_code == 422
    assert api.post("/api/chat", json={"message": "hi", "session_id": "a" * 65}).status_code == 422
    assert api.post("/api/chat", json={"message": "hi", "patient_email": "e" * 300}).status_code == 422


def test_speech_request_input_is_limited(api):
    too_long = "x" * (settings.TTS_MAX_CHARS + 1)
    assert api.post("/api/voice-assistant/tts", json={"text": too_long}).status_code == 422
    assert api.post("/api/voice-assistant/tts", json={"text": "hello", "language": "english"}).status_code == 422


def test_a_voice_turn_needs_a_sensible_session_id(api):
    files = {"audio": ("voice.webm", b"abc", "audio/webm")}
    assert api.post("/api/voice-assistant/turn", files=files, data={"session_id": "bad id!"}).status_code == 422


def test_requests_declaring_a_huge_body_are_refused_before_they_are_read():
    async def ok(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/", ok, methods=["POST"])])
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=100)
    client = TestClient(app)
    assert client.post("/", content=b"x" * 50).status_code == 200
    assert client.post("/", content=b"x" * 500).status_code == 413


# ── Outbound calls ────────────────────────────────────────────────────────────

def test_without_an_allowlist_production_dials_nobody_but_development_dials_anyone(monkeypatch):
    monkeypatch.setattr(settings, "OUTBOUND_CALL_ALLOWED_NUMBERS", "")
    monkeypatch.setattr(settings, "OUTBOUND_CALL_REQUIRE_ALLOWLIST", True)
    assert voice_routes._call_allowed("+919876543210") is False
    monkeypatch.setattr(settings, "OUTBOUND_CALL_REQUIRE_ALLOWLIST", False)
    assert voice_routes._call_allowed("+919876543210") is True


def test_with_an_allowlist_only_listed_numbers_are_dialled(monkeypatch):
    monkeypatch.setattr(settings, "OUTBOUND_CALL_ALLOWED_NUMBERS", "+919876543210, 9123456789")
    for require in (True, False):
        monkeypatch.setattr(settings, "OUTBOUND_CALL_REQUIRE_ALLOWLIST", require)
        assert voice_routes._call_allowed("+919876543210") is True
        assert voice_routes._call_allowed("+919123456789") is True
        assert voice_routes._call_allowed("+919000000000") is False


# ── CORS ──────────────────────────────────────────────────────────────────────

def test_cors_defaults_are_open_in_development_and_closed_in_production(monkeypatch):
    monkeypatch.setattr(settings, "CORS_ALLOWED_ORIGINS", "")
    monkeypatch.setattr(settings, "APP_ENV", "development")
    assert app_module.allowed_cors_origins() == ["*"]
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert app_module.allowed_cors_origins() == []


def test_listed_origins_are_used_and_cookies_are_never_allowed(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "CORS_ALLOWED_ORIGINS", "https://clinic.example.com, https://www.clinic.example.com")
    assert app_module.allowed_cors_origins() == ["https://clinic.example.com", "https://www.clinic.example.com"]
    cors = [m for m in app_module.create_app().user_middleware if m.cls.__name__ == "CORSMiddleware"]
    assert len(cors) == 1 and cors[0].kwargs["allow_credentials"] is False


def test_production_without_cors_settings_adds_no_cors_middleware(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "CORS_ALLOWED_ORIGINS", "")
    assert not [m for m in app_module.create_app().user_middleware if m.cls.__name__ == "CORSMiddleware"]


# ── Metrics and request ids ───────────────────────────────────────────────────

def test_metric_labels_use_the_route_not_the_raw_path():
    async def item(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/items/{item_id}", item)])
    app.add_middleware(CorrelationMiddleware)
    client = TestClient(app)
    client.get("/items/secret-audio-id-123")
    client.get("/wp-admin/setup-config.php")
    paths = {sample.labels["path"] for metric in http_requests_total.collect() for sample in metric.samples}
    assert "/items/{item_id}" in paths and "unmatched" in paths
    assert not any("secret-audio-id-123" in p or "wp-admin" in p for p in paths)


def test_a_caller_cannot_put_text_into_the_logs_through_the_request_id():
    assert safe_request_id("abc-123_DEF.9") == "abc-123_DEF.9"
    for bad in ("two words", "<script>", "a" * 65, ""):
        replaced = safe_request_id(bad)
        assert replaced != bad and len(replaced) == 32


# ── Start-up configuration checks ─────────────────────────────────────────────

def test_a_weak_production_setup_is_called_out():
    cfg = Settings(APP_ENV="production", AUTH_SECRET="short", TWILIO_AUTH_TOKEN="", OUTBOUND_CALL_ALLOWED_NUMBERS="",
                   OUTBOUND_CALL_REQUIRE_ALLOWLIST=True, CORS_ALLOWED_ORIGINS="*", FRONTDESK_EMAIL="a@b.co",
                   FRONTDESK_PASSWORD="short", GEMINI_API_KEY="", GROQ_API_KEY="", SMTP_USERNAME="")
    text = " ".join(configuration_warnings(cfg))
    for expected in ("AUTH_SECRET", "TWILIO_AUTH_TOKEN", "OUTBOUND_CALL_ALLOWED_NUMBERS", "CORS_ALLOWED_ORIGINS",
                     "FRONTDESK_PASSWORD", "GEMINI_API_KEY", "SMTP"):
        assert expected in text


def test_a_sound_production_setup_has_no_warnings():
    cfg = Settings(APP_ENV="production", AUTH_SECRET="s" * 40, TWILIO_AUTH_TOKEN="t", OUTBOUND_CALL_ALLOWED_NUMBERS="+919876543210",
                   OUTBOUND_CALL_REQUIRE_ALLOWLIST=True, CORS_ALLOWED_ORIGINS="", FRONTDESK_EMAIL="a@b.co",
                   FRONTDESK_PASSWORD="a-strong-password", GEMINI_API_KEY="g", GROQ_API_KEY="", DATABASE_URL="postgresql://x",
                   SMTP_HOST="h", SMTP_USERNAME="u", SMTP_PASSWORD="p", SMTP_FROM_EMAIL="f@x.co")
    assert configuration_warnings(cfg) == []


# ── Python 3.13 ───────────────────────────────────────────────────────────────

def test_the_speech_client_imports_where_audioop_no_longer_exists(monkeypatch):
    """Python 3.13 removed audioop. The app must still start; only the unused mu-law converters need it."""
    import importlib
    import sys

    from src.handlers.http_clients import sarvam_service

    monkeypatch.setitem(sys.modules, "audioop", None)          # makes `import audioop` raise ModuleNotFoundError
    try:
        reloaded = importlib.reload(sarvam_service)
        assert reloaded.audioop is None
        with pytest.raises(RuntimeError, match="audioop"):
            reloaded.SarvamService.mulaw_to_wav(b"\x00\x01")
    finally:
        monkeypatch.undo()
        importlib.reload(sarvam_service)


def test_speech_that_is_unavailable_is_a_503_and_never_a_server_error(api, monkeypatch):
    from src.api.rest.routes import voice_assistant

    async def nothing(*args, **kwargs):
        return None

    async def boom(*args, **kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    for failing in (nothing, boom):
        monkeypatch.setattr(voice_assistant.sarvam_service, "text_to_speech", failing)
        response = api.post("/api/voice-assistant/tts", json={"text": "hello"})
        assert response.status_code == 503 and "unavailable" in response.json()["detail"]
