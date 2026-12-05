"""Unexpected API shapes, concurrent Cloudflare blocks and token bookkeeping."""

import asyncio
import re
from datetime import UTC, datetime, timedelta

import pytest
from aioresponses import CallbackResult, aioresponses
from yarl import URL

from pyhellofresh import ApiError, AuthenticationError, AuthToken, HelloFreshClient

BASE = r"https://www\.hellofresh\.co\.uk"
INFO = re.compile(BASE + r"/gw/api/customers/me/info\?.*")
DELIVERIES = re.compile(BASE + r"/gw/api/customers/me/deliveries\?.*")
MENU = re.compile(BASE + r"/gw/my-deliveries/menu\?.*")
LOGIN_PAGE = re.compile(BASE + r"/login$")
LOGIN_POST = re.compile(BASE + r"/gw/login\?.*")
AUTH0_TOKEN = "https://hellofresh-live.eu.auth0.com/oauth/token"
FLARESOLVERR = "http://flaresolverr:8191/v1"
CHALLENGE = "<html><head><title>Just a moment...</title></head></html>"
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


def _token(refresh: str = "ref") -> AuthToken:
    now = datetime.now(tz=UTC)
    return AuthToken("tok", refresh, "Bearer", now + timedelta(hours=1), now + timedelta(days=5), "c")


@pytest.fixture
async def client():
    c = HelloFreshClient("user@example.com", "pw")
    c.set_token(_token())
    yield c
    await c.close()


# -- Cloudflare -----------------------------------------------------------


async def test_concurrent_cloudflare_blocks_share_one_flaresolverr_solve() -> None:
    solved = False
    solves = 0

    def info(url, **kwargs):
        if solved:
            return CallbackResult(payload=INFO_PAYLOAD)
        return CallbackResult(status=403, body=CHALLENGE, content_type="text/html")

    async def flaresolverr(url, **kwargs):
        nonlocal solved, solves
        solves += 1
        await asyncio.sleep(0.01)  # let the other request hit the block meanwhile
        solved = True
        return CallbackResult(
            payload={"status": "ok", "solution": {"status": 200, "cookies": [], "userAgent": "UA"}}
        )

    async with HelloFreshClient(
        "user@example.com", "pw", flaresolverr_url="http://flaresolverr:8191"
    ) as c:
        c.set_token(_token())
        with aioresponses() as m:
            m.get(INFO, callback=info, repeat=True)
            m.post(FLARESOLVERR, callback=flaresolverr, repeat=True)
            results = await asyncio.gather(c.get_customer_info(), c.get_customer_info())
    assert [r.id for r in results] == ["c1", "c1"]
    assert solves == 1


async def test_flaresolverr_non_json_answer_is_an_api_error() -> None:
    async with HelloFreshClient(
        "user@example.com", "pw", flaresolverr_url="http://flaresolverr:8191"
    ) as c:
        with aioresponses() as m:
            m.post(FLARESOLVERR, status=502, body="<html>Bad gateway</html>", content_type="text/html")
            with pytest.raises(ApiError, match="FlareSolverr did not answer with JSON"):
                await c.authenticate()


# -- unexpected shapes ----------------------------------------------------


async def test_non_json_200_is_an_api_error(client) -> None:
    with aioresponses() as m:
        m.get(INFO, status=200, body="<html>Down for maintenance</html>", content_type="text/html")
        with pytest.raises(ApiError, match="Expected a JSON response.*maintenance"):
            await client.get_customer_info()


async def test_login_response_missing_a_key_is_an_api_error_without_values() -> None:
    async with HelloFreshClient("user@example.com", "pw") as c:
        with aioresponses() as m:
            m.get(LOGIN_PAGE, status=200)
            m.post(LOGIN_POST, payload={"access_token": "secret-access-value", "issued_at": 0})
            with pytest.raises(ApiError, match="Unexpected login response") as err:
                await c.authenticate()
    assert "secret-access-value" not in str(err.value)


async def test_customer_info_without_active_subscription(client) -> None:
    payload = {**INFO_PAYLOAD, "activeSubscriptionId": None, "customerPlanIds": None}
    with aioresponses() as m:
        m.get(INFO, payload=payload, repeat=True)
        info = await client.get_customer_info()
        assert info.active_subscription_id is None and info.customer_plan_ids == []
        with pytest.raises(ValueError, match="no active subscription"):
            await client.get_recipes_for_week("2026-W46")


def _delivery(**overrides) -> dict:
    return {
        "id": "2099-W46",
        "status": "RUNNING",
        "cutoffDate": "2099-11-07T23:59:00+00:00",
        "deliveryDate": "2099-11-12T08:00:00+00:00",
        **overrides,
    }


async def test_null_delivery_fields_are_tolerated(client) -> None:
    item = _delivery(product=None, deliveryOption=None, status=None)
    menu = {
        "meals": [
            {"recipe": {"id": "x", "name": "X"}, "selection": {"quantity": None}},
            {"recipe": {"id": "y", "name": "Y"}, "selection": None},
            {"recipe": {"id": "z", "name": "Z"}, "selection": {"quantity": 1}},
        ]
    }
    with aioresponses() as m:
        m.get(DELIVERIES, payload={"items": [item]})
        m.get(MENU, payload=menu)
        upcoming = await client.get_upcoming_delivery(1, "plan")
        (url, _), = [(u, c) for (meth, u), c in m.requests.items() if MENU.match(str(u))]
    assert upcoming is not None and [x.id for x in upcoming.meals] == ["z"]
    assert upcoming.status == ""
    assert url.query["servings"] == "2"


async def test_delivery_without_dates_is_an_api_error(client) -> None:
    item = _delivery()
    del item["deliveryDate"]
    with aioresponses() as m:
        m.get(DELIVERIES, payload={"items": [item]})
        with pytest.raises(ApiError, match="Unexpected delivery response.*deliveryDate"):
            await client.get_upcoming_delivery(1, "plan")


async def test_bad_cutoff_date_is_an_api_error(client) -> None:
    with aioresponses() as m:
        m.get(DELIVERIES, payload={"items": [_delivery(cutoffDate="next tuesday")]})
        with pytest.raises(ApiError, match="Unexpected deliveries response"):
            await client.get_next_changeable_delivery(1, "plan")


async def test_recipe_without_id_is_an_api_error(client) -> None:
    with aioresponses() as m:
        m.get(re.compile(BASE + r"/gw/recipes/recipes/abc\?.*"), payload={"name": "No id"})
        with pytest.raises(ApiError, match="Unexpected recipe abc response"):
            await client.get_recipe("abc")


# -- Auth0 refresh --------------------------------------------------------


async def test_refresh_keeps_expiry_when_refresh_token_unchanged(client) -> None:
    old = client.token
    with aioresponses() as m:
        m.post(AUTH0_TOKEN, payload={"access_token": "new", "expires_in": 1800})
        token = await client._refresh_token("ref")
    assert token.refresh_token == "ref"
    assert token.refresh_expires_at == old.refresh_expires_at


async def test_rotated_refresh_token_gets_a_new_expiry(client) -> None:
    old = client.token
    with aioresponses() as m:
        m.post(
            AUTH0_TOKEN,
            payload={"access_token": "new", "refresh_token": "ref-2", "expires_in": 1800},
        )
        token = await client._refresh_token("ref")
    assert token.refresh_token == "ref-2"
    assert token.refresh_expires_at > old.refresh_expires_at + timedelta(days=50)


async def test_unexpected_auth0_answer_counts_as_refresh_failure(client) -> None:
    with aioresponses() as m:
        m.post(AUTH0_TOKEN, status=200, body="<html>oops</html>", content_type="text/html")
        with pytest.raises(AuthenticationError, match="unexpected response"):
            await client._refresh_token("ref")
        m.post(AUTH0_TOKEN, payload={"token_type": "Bearer"})
        with pytest.raises(AuthenticationError, match="unexpected response"):
            await client._refresh_token("ref")
    assert len(m.requests[("POST", URL(AUTH0_TOKEN))]) == 2
