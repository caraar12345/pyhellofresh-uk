"""Tests for access-token renewal when the API refuses a token."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from aioresponses import CallbackResult, aioresponses
from yarl import URL

from pyhellofresh import AuthenticationError, AuthToken, HelloFreshClient

BASE = r"https://www\.hellofresh\.co\.uk"
INFO = re.compile(BASE + r"/gw/api/customers/me/info\?.*")
AUTH0_TOKEN = "https://hellofresh-live.eu.auth0.com/oauth/token"
INFO_PAYLOAD = {
    "id": "c1",
    "uuid": "u1",
    "firstName": "Ada",
    "lastName": "Lovelace",
    "email": "user@example.com",
    "activeSubscriptionId": 42,
    "subscriptionIds": [42],
    "customerPlanIds": ["plan-1"],
}


def _token(access: str = "old-tok") -> AuthToken:
    now = datetime.now(tz=UTC)
    # Valid for another hour locally, so only the API's 401 says otherwise.
    return AuthToken(access, "ref", "Bearer", now + timedelta(hours=1), now + timedelta(days=60), "c")


def _info_callback(seen: list[str], statuses: list[int]):
    """Answer with the next status in ``statuses`` and record each Authorization header."""

    def callback(url, **kwargs):
        seen.append(kwargs["headers"]["Authorization"])
        status = statuses.pop(0)
        return CallbackResult(status=status, payload=INFO_PAYLOAD if status == 200 else {})

    return callback


async def test_401_renews_the_token_and_retries_once() -> None:
    stored = _token()
    seen: list[str] = []
    async with HelloFreshClient("user@example.com", "pw") as client:
        client.set_token(stored)
        with aioresponses() as m:
            m.get(INFO, callback=_info_callback(seen, [401, 200]), repeat=True)
            m.post(AUTH0_TOKEN, payload={"access_token": "new-tok", "expires_in": 1800})
            info = await client.get_customer_info()
            assert len(m.requests[("POST", URL(AUTH0_TOKEN))]) == 1

        assert info.active_subscription_id == 42
        assert seen == ["Bearer old-tok", "Bearer new-tok"]
        assert client._token is not None and client._token.access_token == "new-tok"
    # The object passed to set_token is left alone.
    assert stored.access_token == "old-tok" and stored.expires_at > datetime.now(tz=UTC)


async def test_second_401_raises_authentication_error() -> None:
    seen: list[str] = []
    async with HelloFreshClient("user@example.com", "pw") as client:
        client.set_token(_token())
        with aioresponses() as m:
            m.get(INFO, callback=_info_callback(seen, [401, 401]), repeat=True)
            m.post(AUTH0_TOKEN, payload={"access_token": "new-tok", "expires_in": 1800})
            with pytest.raises(AuthenticationError, match="rejected"):
                await client.get_customer_info()
    assert seen == ["Bearer old-tok", "Bearer new-tok"]


async def test_401_falls_back_to_login_when_refresh_fails() -> None:
    seen: list[str] = []
    async with HelloFreshClient("user@example.com", "pw") as client:
        client.set_token(_token())
        with aioresponses() as m:
            m.get(INFO, callback=_info_callback(seen, [401, 200]), repeat=True)
            m.post(AUTH0_TOKEN, status=403, payload={"error": "invalid_grant"})
            m.get(re.compile(BASE + r"/login$"), status=200)
            m.post(
                re.compile(BASE + r"/gw/login\?.*"),
                payload={
                    "access_token": "login-tok",
                    "refresh_token": "new-ref",
                    "token_type": "Bearer",
                    "issued_at": int(datetime.now(tz=UTC).timestamp()),
                    "expires_in": 1800,
                    "refresh_expires_in": 60 * 86400,
                    "user_data": {"id": "c"},
                },
            )
            await client.get_customer_info()
    assert seen == ["Bearer old-tok", "Bearer login-tok"]


async def test_token_property_follows_renewals() -> None:
    async with HelloFreshClient("user@example.com", "pw") as client:
        assert client.token is None
        stored = _token()
        client.set_token(stored)
        assert client.token is stored
        with aioresponses() as m:
            m.get(INFO, callback=_info_callback([], [401, 200]), repeat=True)
            m.post(AUTH0_TOKEN, payload={"access_token": "new-tok", "expires_in": 1800})
            await client.get_customer_info()
        assert client.token is not None and client.token.access_token == "new-tok"
        with pytest.raises(AttributeError):
            client.token = stored  # type: ignore[misc]
