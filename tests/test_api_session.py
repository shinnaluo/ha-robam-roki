"""Session handling: the login lock, short tokens, and the SSE open callback.

These are the paths the stubbed-HA suite cannot see: they only run when Home
Assistant itself drives the client.  The regression that matters is the first
test -- a login that took the re-login lock and then made another request that
wanted the same lock, which hangs setup forever instead of raising.

Every coroutine here runs under a timeout, so a regression fails the run
instead of parking CI.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "robam_roki"
)

TIMEOUT = 5


def _load_api() -> Any:
    spec = importlib.util.spec_from_file_location(
        "roki_api_session_test", COMPONENT / "api.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_api()


def _run(factory: Callable[[], Awaitable[None]]) -> None:
    """Run one coroutine with a hard timeout."""

    async def run() -> None:
        await asyncio.wait_for(factory(), timeout=TIMEOUT)

    asyncio.run(run())


class _Response:
    def __init__(self, payload: dict[str, Any] | None = None, status: int = 200):
        self._payload = payload if payload is not None else {"rc": 0}
        self.status = status

    async def text(self) -> str:
        return api.encrypt_payload(self._payload)

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise api.ClientResponseError(None, (), status=self.status)

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class _Session:
    """Answers every cloud call with an encrypted ``rc: 0`` payload."""

    def __init__(self, *, expires_in: int = 3600) -> None:
        self.expires_in = expires_in
        self.calls: list[str] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        path = str(url).split("?")[0]
        self.calls.append(path)
        if path.endswith("/oauth/token"):
            return _Response(
                {
                    "rc": 0,
                    "access_token": "tok",
                    "token_type": "bearer",
                    "refresh_token": "ref",
                    "expires_in": self.expires_in,
                }
            )
        if path.endswith("/user/get/oauth"):
            return _Response({"rc": 0, "user": {"id": "u1"}})
        if path.endswith("/app/guid/get"):
            return _Response({"rc": 0, "appGuid": "RKDRD12345678901"})
        return _Response({"rc": 0})


def _client(session: _Session) -> Any:
    return api.RokiClient(session, "13800000000", "secret")


# -- the login lock ------------------------------------------------------


@pytest.mark.parametrize("expires_in", [120, 3600])
def test_login_finishes_whatever_the_server_calls_expires_in(
    expires_in: int,
) -> None:
    """A short ``expires_in`` used to make login re-enter its own lock.

    ``async_login`` runs while ``_relogin_lock`` is held (``async_ensure_token``
    logs in from inside it) and then fetched the user profile, which went back
    through ``async_ensure_token``.  When the fresh token looked expired -- a
    short ``expires_in``, or a local clock running ahead -- that second
    acquisition waited on a lock the same task already owned, and setup never
    returned.
    """

    async def scenario() -> None:
        client = _client(_Session(expires_in=expires_in))
        await client.async_ensure_token()

    _run(scenario)


def test_a_short_expires_in_still_leaves_a_usable_token() -> None:
    """Otherwise every request would log in again -- a login storm."""

    async def scenario() -> None:
        client = _client(_Session(expires_in=120))
        await client.async_ensure_token()
        assert client.token_valid is True

    _run(scenario)


def test_a_second_ensure_does_not_log_in_again() -> None:
    async def scenario() -> None:
        session = _Session()
        client = _client(session)
        await client.async_ensure_token()
        logins = [call for call in session.calls if call.endswith("/oauth/token")]
        await client.async_ensure_token()
        assert [
            call for call in session.calls if call.endswith("/oauth/token")
        ] == logins

    _run(scenario)


class _ProfileRefusesSession(_Session):
    """Answers the profile call with 401, the way a half-valid token does."""

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        if str(url).split("?")[0].endswith("/user/get/oauth"):
            self.calls.append("user/get/oauth")
            return _Response({"rc": 401, "msg": "token revoked"}, status=401)
        return super().request(method, url, **kwargs)


def test_a_refused_call_inside_login_does_not_wait_on_its_own_lock() -> None:
    """``_request`` retries a 401 by logging in under the lock.

    A call made *during* that login keeps the retry flag, so a 401 there asked
    for the lock its own task already held -- another permanent hang, on a path
    the ``_ensure=False`` fix never covered: the token is issued, but the cloud
    still refuses the profile call.
    """

    async def scenario() -> None:
        client = _client(_ProfileRefusesSession())
        with pytest.raises(api.RokiAuthError):
            await client.async_get_user()

    _run(scenario)


class _BindRefusesSession(_Session):
    """Answers the app-guid bind with 401, like a token without that scope."""

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        if str(url).split("?")[0].endswith("/api/app/user/bind"):
            self.calls.append("bind")
            return _Response({"rc": 401, "msg": "no scope"}, status=401)
        return super().request(method, url, **kwargs)


def test_a_refused_bind_does_not_wait_on_the_login_lock() -> None:
    """The bind is the other call login makes while holding the re-login lock.

    It already swallows its own failure -- pushes simply will not be routed --
    but only once the failure arrives.  With the retry flag left on, the 401
    asked for the lock it was running under and the login never returned.
    """

    async def scenario() -> None:
        client = _client(_BindRefusesSession())
        await client.async_ensure_token()
        assert client.access_token == "tok"

    _run(scenario)


def test_login_still_binds_the_app_instance() -> None:
    """The lock fix must not skip the bind call that routes the pushes."""

    async def scenario() -> None:
        session = _Session()
        client = _client(session)
        await client.async_ensure_token()
        assert any(call.endswith("/api/app/user/bind") for call in session.calls)
        assert client.app_guid == "RKDRD12345678901"

    _run(scenario)


# -- the SSE open callback ----------------------------------------------


class _Stream:
    def __init__(self, lines: list[str]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        if not self._lines:
            return b""
        return (self._lines.pop(0) + "\n").encode()


class _SSEResponse(_Response):
    def __init__(self, lines: list[str], status: int = 200) -> None:
        super().__init__({}, status=status)
        self.content = _Stream(lines)


class _SSESession:
    def __init__(self, response: _SSEResponse) -> None:
        self._response = response

    def get(self, url: str, **kwargs: Any) -> Any:
        response = self._response

        class _Ctx:
            async def __aenter__(self) -> _SSEResponse:
                return response

            async def __aexit__(self, *exc: Any) -> bool:
                return False

        return _Ctx()


def _drain(lines: list[str]) -> tuple[bool, list[dict[str, Any]]]:
    """Run a stream to its end, returning (opened, events)."""
    opened: list[bool] = []
    events: list[dict[str, Any]] = []

    async def scenario() -> None:
        session = _SSESession(_SSEResponse(lines))
        client = api.RokiClient(session, "13800000000", "secret")
        # The stream is opened with the token the login already produced.
        client.access_token = "tok"
        async for event in client.async_sse_events(
            ["R8229000000000000"],
            connect_id="c1",
            uid="u1",
            on_open=lambda: opened.append(True),
        ):
            events.append(event)

    _run(scenario)
    return bool(opened), events


def test_the_stream_reports_open_without_any_event() -> None:
    """A hood can stay silent for hours; "connected" cannot wait for a push."""

    opened, events = _drain([])
    assert opened is True
    assert events == []


def test_the_open_callback_runs_before_the_first_payload() -> None:
    opened, events = _drain(['data: {"deviceId": "R8229000000000000"}', ""])
    assert opened is True
    assert events == [{"deviceId": "R8229000000000000"}]


# -- the app guid --------------------------------------------------------


class _NoGuidSession(_Session):
    """Answers ``/app/guid/get`` without an ``appGuid``, like the cloud sometimes does."""

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        if str(url).split("?")[0].endswith("/app/guid/get"):
            self.calls.append("app/guid/get")
            return _Response({"rc": 0})
        return super().request(method, url, **kwargs)


def test_a_missing_app_guid_is_flagged_and_retried() -> None:
    """A local placeholder is a working fallback, but it must not stick.

    The cloud returns a real ``appGuid`` for the account later; caching the
    local one forever would keep every push routed to an instance that does
    not exist.
    """

    async def scenario() -> None:
        session = _NoGuidSession()
        client = _client(session)
        first = await client.async_get_app_guid()
        assert client.app_guid_is_local is True
        assert first.startswith("RKDRD") and len(first) > 5
        await client.async_get_app_guid()
        assert session.calls.count("app/guid/get") == 2

    _run(scenario)


def test_a_local_guid_is_never_bound() -> None:
    """Binding a made-up guid only produces an error the user cannot act on."""

    async def scenario() -> None:
        session = _NoGuidSession()
        client = _client(session)
        await client.async_ensure_token()
        assert not any(call.endswith("/api/app/user/bind") for call in session.calls)

    _run(scenario)


def test_a_real_guid_is_not_flagged_local() -> None:
    async def scenario() -> None:
        client = _client(_Session())
        await client.async_get_app_guid()
        assert client.app_guid_is_local is False

    _run(scenario)


# -- what the token endpoint is asked for --------------------------------


class _FormSession(_Session):
    """Decrypts the login body so the grant and password can be read back."""

    def __init__(
        self,
        *,
        expires_in: int = 3600,
        refresh_ok: bool = True,
        refresh_failures: int = 0,
    ) -> None:
        super().__init__(expires_in=expires_in)
        self.refresh_ok = refresh_ok
        # How many refresh attempts die before they reach the cloud at all.
        self.refresh_failures = refresh_failures
        self.forms: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        path = str(url).split("?")[0]
        if path.endswith("/oauth/token"):
            form = _decode_form(kwargs.get("data"))
            self.forms.append(form)
            if (
                form.get("grant_type") == api.GRANT_TYPE_REFRESH
                and self.refresh_failures > 0
            ):
                self.refresh_failures -= 1
                # What a dead uplink does: the request never leaves, so the
                # cloud has no opinion about this grant.
                raise TimeoutError("the network is gone")
            if form.get("grant_type") == api.GRANT_TYPE_REFRESH and not self.refresh_ok:
                # The cloud answers a bad refresh token with a non-zero rc, not
                # a 4xx, so the fallback lives in the body.
                return _Response({"rc": 107, "msg": "refresh token invalid"})
            self.calls.append(path)
            return _Response(
                {
                    "rc": 0,
                    "access_token": "tok",
                    "token_type": "bearer",
                    "refresh_token": "ref",
                    "expires_in": self.expires_in,
                }
            )
        return super().request(method, url, **kwargs)


def _decode_form(body: Any) -> dict[str, Any]:
    """Undo ``data=<b64>`` as ``_request`` builds it (base64 applied twice)."""
    raw = body.decode() if isinstance(body, bytes) else str(body)
    cipher = base64.b64decode(base64.b64decode(raw.split("data=", 1)[1]))
    return json.loads(api._aes_decrypt(cipher))


def test_both_grants_turn_expires_in_into_the_same_deadline() -> None:
    """The password grant and the refresh grant read the same field.

    The cloud normally answers ``expires_in`` in seconds, but the Android app
    has millisecond fields next to it, so the guard belongs to one rule that
    both grants use.  A copy that loses it would hand back a token that is dead
    for the next three years, or -- worse -- one that is dead on arrival.
    """

    async def scenario() -> None:
        session = _FormSession(expires_in=120_000_000)
        client = _client(session)
        await client.async_ensure_token()
        assert 100_000 < client.expires_at - time.time() < 200_000

        client.expires_at = 0.0
        client.refresh_token = "ref"
        await client.async_ensure_token()
        assert [form["grant_type"] for form in session.forms] == [
            api.GRANT_TYPE,
            api.GRANT_TYPE_REFRESH,
        ]
        assert 100_000 < client.expires_at - time.time() < 200_000

    _run(scenario)


def test_both_grants_keep_the_ten_minute_floor() -> None:
    """A server that answers ``expires_in=0`` must still leave a usable token.

    Otherwise the client logs in, the token looks expired before the login
    sequence has finished, and every request spends another grant -- or, from
    inside the re-login lock, waits on itself.
    """

    async def scenario() -> None:
        session = _FormSession(expires_in=0)
        client = _client(session)
        await client.async_ensure_token()
        assert client.token_valid is True
        assert 595 < client.expires_at - time.time() <= 600

        client.expires_at = 0.0
        client.refresh_token = "ref"
        await client.async_ensure_token()
        assert client.token_valid is True
        assert 595 < client.expires_at - time.time() <= 600

    _run(scenario)


def test_the_refresh_token_is_tried_before_the_password() -> None:
    async def scenario() -> None:
        session = _FormSession()
        client = _client(session)
        await client.async_ensure_token()
        client.expires_at = 0.0
        client.refresh_token = "ref"
        await client.async_ensure_token()
        assert [form["grant_type"] for form in session.forms] == [
            api.GRANT_TYPE,
            api.GRANT_TYPE_REFRESH,
        ]

    _run(scenario)


def test_an_unsupported_refresh_falls_back_and_is_not_retried() -> None:
    """A cloud that rejects refresh must cost one extra call, once."""

    async def scenario() -> None:
        session = _FormSession(refresh_ok=False)
        client = _client(session)
        await client.async_ensure_token()
        for _ in range(2):
            client.expires_at = 0.0
            client.refresh_token = "ref"
            await client.async_ensure_token()
            assert client.token_valid is True
        grants = [form["grant_type"] for form in session.forms]
        assert grants == [
            api.GRANT_TYPE,
            api.GRANT_TYPE_REFRESH,
            api.GRANT_TYPE,
            api.GRANT_TYPE,
        ]

    _run(scenario)


def test_a_network_blip_does_not_retire_the_refresh_grant() -> None:
    """A grant the cloud never saw is not a grant the cloud refused.

    Latching on a transport failure would retire a still-valid refresh token
    for the rest of the session: every later expiry would need the password, and
    a changed password would then send the user through re-auth even though the
    refresh token was fine the whole time.
    """

    async def scenario() -> None:
        session = _FormSession(refresh_failures=1)
        client = _client(session)
        await client.async_ensure_token()

        client.expires_at = 0.0
        client.refresh_token = "ref"
        await client.async_ensure_token()

        client.expires_at = 0.0
        client.refresh_token = "ref"
        await client.async_ensure_token()

        assert [form["grant_type"] for form in session.forms] == [
            api.GRANT_TYPE,
            api.GRANT_TYPE_REFRESH,
            api.GRANT_TYPE,
            api.GRANT_TYPE_REFRESH,
        ]
        assert client.token_valid is True

    _run(scenario)


def test_a_stored_digest_is_not_hashed_twice() -> None:
    """The entry keeps the md5 digest; only plaintext may be hashed."""

    async def scenario() -> None:
        digest = "5ebe2294ecd0e0f08eab7690d2a6ee69"
        session = _FormSession()
        client = api.RokiClient(
            session, "13800000000", digest, password_is_hashed=True
        )
        await client.async_ensure_token()
        assert session.forms[0]["password"] == digest

        session = _FormSession()
        client = _client(session)
        await client.async_ensure_token()
        assert session.forms[0]["password"] == digest

    _run(scenario)

# -- batched property answers -------------------------------------------


def test_a_batch_answer_keyed_by_device_is_split():
    data = {"AAA": {"level": "3", "power": 1}, "BBB": {"power": 0}}
    result = api.split_batch_properties(data, ["AAA", "BBB"])
    assert result == {"AAA": {"level": 3, "power": 1}, "BBB": {"power": 0}}


def test_a_single_envelope_answer_is_recognised():
    """A backend that ignores the list answers for one device, single-style."""
    data = {"deviceId": "BBB", "data": {"power": "1"}}
    result = api.split_batch_properties(data, ["AAA", "BBB"])
    assert result == {"BBB": {"power": 1}}


def test_a_list_answer_is_recognised():
    data = [
        {"deviceId": "AAA", "data": {"level": 2}},
        {"deviceId": "BBB", "properties": {"power": 0}},
        {"deviceId": "CCC", "data": {"power": 1}},
    ]
    result = api.split_batch_properties(data, ["AAA", "BBB"])
    assert result == {"AAA": {"level": 2}, "BBB": {"power": 0}}


def test_an_empty_batch_answer_yields_nothing():
    # None of the accepted shapes: the caller has to fall back, not blank.
    assert api.split_batch_properties(None, ["AAA"]) == {}
    assert api.split_batch_properties({"data": None}, ["AAA"]) == {}
    assert api.split_batch_properties({}, ["AAA"]) == {}
