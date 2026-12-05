"""Async client for the HelloFresh UK API."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from html import escape
from typing import Any, Literal
from urllib.parse import quote

import aiohttp
from yarl import URL

from .exceptions import ApiError, AuthenticationError, CloudflareBlockError
from .markdown import html_to_markdown
from .models import (
    Allergen,
    AuthToken,
    Cuisine,
    CustomerInfo,
    Ingredient,
    IngredientAmount,
    Meal,
    NutritionValue,
    Recipe,
    RecipeStep,
    Tag,
    UpcomingDelivery,
    Utensil,
    WeeklyDelivery,
)

_LOGGER = logging.getLogger(__name__)

_BASE_URL = "https://www.hellofresh.co.uk"
_AUTH0_URL = "https://hellofresh-live.eu.auth0.com"
_AUTH0_CLIENT_ID = "B1n0Q24hv7e4AHc7yG1WwQyuMvpCAIya"
_COUNTRY = "GB"
_LOCALE = "en-GB"
_TOKEN_EXPIRY_BUFFER = timedelta(seconds=60)
# Lifetime of a HelloFresh refresh token, used when Auth0 issues a new one without saying.
_REFRESH_TOKEN_LIFETIME = timedelta(days=60)
_WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$")
_MAX_CONCURRENT_RECIPES = 4
_BODY_SNIPPET_CHARS = 300
# FlareSolverr is asked to solve for at most 60 s (maxTimeout); allow it some margin.
_FLARESOLVERR_TIMEOUT = aiohttp.ClientTimeout(total=90)
_LAST_KEYWORDS = frozenset({"last", "latest"})
_NEXT_KEYWORDS = frozenset({"next", "upcoming"})
_PDF_URL_TEMPLATE = f"{_BASE_URL}/recipecards/card/{{recipe_id}}-en-GB.pdf"

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/146.0.0.0 Safari/537.36"
)

_FETCH_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept-Language": "en-GB,en;q=0.9",
    "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "Origin": _BASE_URL,
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}

_NAV_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
    "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Upgrade-Insecure-Requests": "1",
}


class HelloFreshClient:
    """Async client for the HelloFresh UK API.

    The client owns its aiohttp session with a persistent cookie jar.

    When ``flaresolverr_url`` is provided, it is used *only* for the initial
    cookie pre-visit. All subsequent requests go directly to HelloFresh.
    """

    def __init__(
        self,
        email: str,
        password: str,
        *,
        flaresolverr_url: str | None = None,
    ) -> None:
        self._email = email
        self._password = password
        self._flaresolverr_url = flaresolverr_url.rstrip("/") if flaresolverr_url else None
        self._session: aiohttp.ClientSession | None = None
        self._token: AuthToken | None = None
        self._token_lock = asyncio.Lock()
        self._recipe_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_RECIPES)
        # Serialises Cloudflare cookie refreshes; _cf_cookies_at (time.monotonic())
        # lets a request skip the refresh when another one already did it.
        self._cf_lock = asyncio.Lock()
        self._cf_cookies_at = 0.0

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar())
        return self._session

    async def close(self) -> None:
        """Close the underlying HTTP session."""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def __aenter__(self) -> HelloFreshClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    # ------------------------------------------------------------------
    # Cloudflare cookie acquisition
    # ------------------------------------------------------------------

    async def _acquire_cf_cookies(self) -> str:
        """Visit the login page to obtain CF cookies. Returns the User-Agent to use."""
        session = self._ensure_session()

        if self._flaresolverr_url:
            return await self._acquire_cf_cookies_via_flaresolverr(session)

        try:
            async with session.get(
                f"{_BASE_URL}/login",
                headers=_NAV_HEADERS,
                allow_redirects=True,
            ) as resp:
                _LOGGER.debug(
                    "CF pre-visit: HTTP %s, cookies now %s", resp.status, _cookie_names(session)
                )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("CF pre-visit failed (continuing): %s", err)

        self._cf_cookies_at = time.monotonic()
        return _USER_AGENT

    async def _acquire_cf_cookies_via_flaresolverr(
        self, session: aiohttp.ClientSession
    ) -> str:
        assert self._flaresolverr_url is not None
        _LOGGER.debug(
            "Acquiring CF cookies via FlareSolverr at %s", _url_origin(self._flaresolverr_url)
        )
        started = time.monotonic()

        async with session.post(
            f"{self._flaresolverr_url}/v1",
            json={"cmd": "request.get", "url": f"{_BASE_URL}/login", "maxTimeout": 60000},
            timeout=_FLARESOLVERR_TIMEOUT,
        ) as resp:
            try:
                fls = await resp.json(content_type=None)
            except ValueError as err:
                raise ApiError(
                    resp.status, f"FlareSolverr did not answer with JSON ({await _describe_failure(resp)})"
                ) from err
        if not isinstance(fls, dict):
            raise ApiError(0, "FlareSolverr answered with unexpected JSON")

        solution = fls.get("solution") or {}
        _LOGGER.debug(
            "FlareSolverr answered in %.0f ms: status=%s message=%r page HTTP %s",
            (time.monotonic() - started) * 1000,
            fls.get("status"),
            fls.get("message"),
            solution.get("status"),
        )
        if fls.get("status") != "ok":
            raise ApiError(0, f"FlareSolverr: {fls.get('message', 'unknown error')}")

        cookies = {
            c["name"]: c["value"]
            for c in solution.get("cookies") or []
            if isinstance(c, dict) and "name" in c and "value" in c
        }
        if cookies:
            session.cookie_jar.update_cookies(cookies, URL(f"{_BASE_URL}/"))
        # Names only: cookie values are credentials.
        _LOGGER.debug(
            "Imported %d cookies from FlareSolverr %s (cf_clearance present: %s)",
            len(cookies),
            sorted(cookies),
            "cf_clearance" in cookies,
        )

        user_agent = solution.get("userAgent") or _USER_AGENT
        _log_client_hint_consistency(user_agent)
        self._cf_cookies_at = time.monotonic()
        return user_agent

    async def _refresh_cf_cookies(self, since: float) -> None:
        """Re-acquire Cloudflare cookies once for requests blocked at the same time.

        ``since`` is when the blocked request started. If the cookies were renewed
        after that (by a concurrent request, or a login), they are used as they are,
        so a burst of blocked requests (e.g. ``get_recipes``) starts one FlareSolverr
        solve instead of one each.
        """
        async with self._cf_lock:
            if self._cf_cookies_at > since:
                _LOGGER.debug("Cloudflare cookies already refreshed by a concurrent request")
                return
            await self._acquire_cf_cookies()

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    async def authenticate(self) -> AuthToken:
        """Authenticate with email and password, returning a fresh token."""
        user_agent = await self._acquire_cf_cookies()
        session = self._ensure_session()
        _LOGGER.debug(
            "POST /gw/login with User-Agent %r and cookies %s", user_agent, _cookie_names(session)
        )
        started = time.monotonic()

        async with session.post(
            f"{_BASE_URL}/gw/login",
            params={"country": _COUNTRY, "locale": _LOCALE},
            json={"username": self._email, "password": self._password},
            headers={
                **_FETCH_HEADERS,
                "User-Agent": user_agent,
                "Accept": "application/json, text/plain, */*",
                "Referer": f"{_BASE_URL}/login",
            },
        ) as resp:
            _LOGGER.debug(
                "POST /gw/login -> HTTP %s in %.0f ms (%s)",
                resp.status,
                (time.monotonic() - started) * 1000,
                resp.headers.get("Content-Type", ""),
            )
            if resp.status == 401:
                raise AuthenticationError("Invalid email or password")
            if resp.status == 403:
                detail = await _describe_failure(resp)
                _LOGGER.warning("Login refused: %s", detail)
                hint = (
                    "FlareSolverr is configured, so this may be a rate limit or an "
                    "account/IP block rather than a Cloudflare challenge"
                    if self._flaresolverr_url
                    else "Provide a FlareSolverr URL to bypass this"
                )
                raise CloudflareBlockError(
                    f"Cloudflare blocked the login request ({detail}). {hint}."
                )
            if resp.status != 200:
                text = await resp.text()
                raise ApiError(resp.status, text)
            data = await _read_json(resp)

        with _parsing("login"):
            issued_at = datetime.fromtimestamp(data["issued_at"], tz=UTC)
            token = AuthToken(
                access_token=data["access_token"],
                refresh_token=data["refresh_token"],
                token_type=data["token_type"],
                expires_at=issued_at + timedelta(seconds=data["expires_in"]),
                refresh_expires_at=issued_at + timedelta(seconds=data["refresh_expires_in"]),
                customer_id=data["user_data"]["id"],
            )
        self._token = token
        return token

    async def _refresh_token(self, refresh_token: str) -> AuthToken:
        session = self._ensure_session()
        async with session.post(
            f"{_AUTH0_URL}/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": _AUTH0_CLIENT_ID,
            },
        ) as resp:
            if resp.status != 200:
                _LOGGER.debug("Auth0 refresh rejected: %s", await _describe_failure(resp))
                raise AuthenticationError("Refresh token is invalid or expired")
            try:
                data = await resp.json(content_type=None)
                token = self._token_from_refresh(data, refresh_token)
            except (ValueError, KeyError, TypeError, AttributeError) as err:
                # Type only: the body of a token response holds credentials.
                _LOGGER.debug("Auth0 refresh answered unexpectedly: %s", type(err).__name__)
                raise AuthenticationError("Auth0 refresh returned an unexpected response") from err

        self._token = token
        return token

    def _token_from_refresh(self, data: dict, old_refresh_token: str) -> AuthToken:
        now = datetime.now(tz=UTC)
        new_refresh_token = data.get("refresh_token") or old_refresh_token
        if new_refresh_token != old_refresh_token or self._token is None:
            # A rotated refresh token has its own lifetime; the old expiry no longer applies.
            lifetime = data.get("refresh_token_expires_in")
            refresh_expires_at = now + (
                timedelta(seconds=lifetime) if lifetime else _REFRESH_TOKEN_LIFETIME
            )
        else:
            refresh_expires_at = self._token.refresh_expires_at
        return AuthToken(
            access_token=data["access_token"],
            refresh_token=new_refresh_token,
            token_type=data.get("token_type") or "Bearer",
            expires_at=now + timedelta(seconds=data["expires_in"]),
            refresh_expires_at=refresh_expires_at,
            customer_id=self._token.customer_id if self._token else "",
        )

    async def _ensure_token(self) -> str:
        # Serialise so concurrent requests (e.g. get_recipes) share one
        # authenticate/refresh instead of each starting their own.
        async with self._token_lock:
            return await self._ensure_token_locked()

    async def _ensure_token_locked(self) -> str:
        if self._token is None:
            await self.authenticate()
            assert self._token is not None
            return self._token.access_token

        if datetime.now(tz=UTC) >= self._token.expires_at - _TOKEN_EXPIRY_BUFFER:
            _LOGGER.debug("Access token near expiry, refreshing")
            try:
                await self._refresh_token(self._token.refresh_token)
            except AuthenticationError:
                _LOGGER.debug("Refresh failed, re-authenticating with credentials")
                await self.authenticate()

        assert self._token is not None
        return self._token.access_token

    def set_token(self, token: AuthToken) -> None:
        """Inject a previously obtained token (e.g. from HA config entry)."""
        self._token = token

    @property
    def token(self) -> AuthToken | None:
        """The token currently in use, or None before the first login or ``set_token``.

        It changes after a refresh or re-login, so read it after API calls to
        persist a rotated token. Treat it as read-only; use ``set_token`` to replace it.
        """
        return self._token

    # ------------------------------------------------------------------
    # Core request helper
    # ------------------------------------------------------------------

    async def _request(self, path: str, params: dict) -> dict:
        """Authenticated GET returning the JSON body, with up to two retries.

        A response that isn't JSON raises ``ApiError``.

        * HTTP 401: the access token is renewed (refresh, else a full login) and
          the request retried once. A second 401 raises ``AuthenticationError``.
        * HTTP 403 with an HTML body, when FlareSolverr is configured: Cloudflare
          cookies are re-acquired and the request retried once.
        """
        session = self._ensure_session()
        access_token = await self._ensure_token()
        auth_retried = cf_retried = False

        # At most one auth retry and one Cloudflare retry, so three attempts.
        for _ in range(3):
            retry = None
            started = time.monotonic()
            async with session.get(
                f"{_BASE_URL}{path}",
                params=params,
                headers={
                    **_FETCH_HEADERS,
                    "Accept": "*/*",
                    "Authorization": f"Bearer {access_token}",
                },
            ) as resp:
                _LOGGER.debug(
                    "GET %s -> HTTP %s in %.0f ms (%s)",
                    path,
                    resp.status,
                    (time.monotonic() - started) * 1000,
                    resp.headers.get("Content-Type", ""),
                )
                if resp.status == 401:
                    if auth_retried:
                        raise AuthenticationError("Access token rejected by API")
                    retry = "auth"
                elif resp.status == 403:
                    content_type = resp.headers.get("Content-Type", "")
                    if "text/html" in content_type and self._flaresolverr_url and not cf_retried:
                        retry = "cloudflare"
                    elif "text/html" in content_type:
                        raise CloudflareBlockError(
                            f"Cloudflare blocked request to {path} ({await _describe_failure(resp)})"
                        )
                    else:
                        raise ApiError(resp.status, await resp.text())
                elif resp.status != 200:
                    raise ApiError(resp.status, await resp.text())
                else:
                    return await _read_json(resp)

            # Retry outside the ``async with`` so the rejected response is released first.
            if retry == "auth":
                auth_retried = True
                _LOGGER.debug("GET %s was refused with HTTP 401; renewing the access token", path)
                access_token = await self._renew_rejected_token(access_token)
            else:
                cf_retried = True
                _LOGGER.debug("Cloudflare block on API call, refreshing cookies via FlareSolverr")
                await self._refresh_cf_cookies(started)

        raise CloudflareBlockError(f"Cloudflare block persisted after cookie refresh for {path}")

    async def _renew_rejected_token(self, rejected_access_token: str) -> str:
        """Replace an access token the API refused, and return the new one.

        The token may still look valid locally (revoked server-side, or the
        clock is behind), so it is marked expired and renewed the usual way:
        Auth0 refresh, falling back to a full login. If a concurrent request has
        already replaced it, that token is used instead of renewing again.
        """
        async with self._token_lock:
            if self._token is not None and self._token.access_token != rejected_access_token:
                return self._token.access_token
            if self._token is not None:
                # A copy, so a token object the caller passed to set_token isn't changed.
                self._token = replace(self._token, expires_at=datetime.fromtimestamp(0, tz=UTC))
            return await self._ensure_token_locked()

    def _std_params(self, **extra: str | int) -> dict:
        """Standard params (country + locale) merged with extras."""
        return {"country": _COUNTRY, "locale": _LOCALE, **extra}

    # ------------------------------------------------------------------
    # API methods
    # ------------------------------------------------------------------

    async def get_customer_info(self) -> CustomerInfo:
        """Return customer account information."""
        data = await self._request("/gw/api/customers/me/info", self._std_params())
        with _parsing("customer info"):
            return CustomerInfo(
                id=data["id"],
                uuid=data["uuid"],
                first_name=data["firstName"],
                last_name=data["lastName"],
                email=data["email"],
                # None when the account has no active subscription.
                active_subscription_id=data.get("activeSubscriptionId"),
                subscription_ids=list(data.get("subscriptionIds") or []),
                customer_plan_ids=list(data.get("customerPlanIds") or []),
            )

    async def get_last_delivery(self, subscription_id: int) -> WeeklyDelivery | None:
        """Return the most recently delivered week with its meals.

        The API returns weeks in descending order (most recent first) and
        paginates via a ``nextWeek`` cursor. Follows up to 4 pages (~16 weeks
        back) to handle longer subscription pauses.
        """
        now = datetime.now()
        iso = now.isocalendar()
        from_week = f"{iso.year}-W{iso.week:02d}"

        for _ in range(4):
            data = await self._request(
                "/gw/my-deliveries/past-deliveries",
                self._std_params(**{
                    "from": from_week,
                    "rating-scale": "5",
                    "subscription": str(subscription_id),
                }),
            )
            with _parsing("past deliveries"):
                for entry in data.get("weeks") or []:
                    meals = _parse_meals(entry.get("meals") or [])
                    if meals:
                        return WeeklyDelivery(week=entry["week"], meals=meals)
                from_week = data.get("nextWeek")
            if not from_week:
                break

        return None

    async def get_upcoming_delivery(
        self,
        subscription_id: int,
        customer_plan_id: str,
    ) -> UpcomingDelivery | None:
        """Return the next scheduled delivery with currently selected meals.

        Returns the first non-delivered delivery regardless of whether its
        cutoff has passed. Returns None if no upcoming delivery is found.
        """
        items = await self._get_delivery_items()
        next_item = _find_next_delivery(items)
        if next_item is None:
            return None
        return await self._build_upcoming_delivery(next_item, subscription_id, customer_plan_id)

    async def get_next_changeable_delivery(
        self,
        subscription_id: int,
        customer_plan_id: str,
    ) -> UpcomingDelivery | None:
        """Return the next delivery that can still be changed (cutoff not yet passed).

        Returns None if all upcoming deliveries are past their cutoff.
        """
        items = await self._get_delivery_items()
        with _parsing("deliveries"):
            next_item = _find_next_changeable_delivery(items)
        if next_item is None:
            return None
        return await self._build_upcoming_delivery(next_item, subscription_id, customer_plan_id)

    async def get_recipe(self, recipe_id: str) -> Recipe:
        """Return full details for a recipe: ingredients, quantities per
        serving count, nutrition, method steps, allergens, utensils and tags.

        ``recipe_id`` is the ``Meal.id`` returned by the delivery methods.
        """
        async with self._recipe_semaphore:
            data = await self._request(
                f"/gw/recipes/recipes/{quote(recipe_id, safe='')}", self._std_params()
            )
        with _parsing(f"recipe {recipe_id}"):
            return _parse_recipe(data)

    async def get_recipes(self, recipe_ids: list[str]) -> list[Recipe]:
        """Fetch several recipes concurrently (at most 4 in flight), preserving input order.

        If any fetch fails, the others are cancelled before the error is raised.
        """
        tasks = [asyncio.ensure_future(self.get_recipe(r)) for r in recipe_ids]
        try:
            return list(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def get_recipes_for_week(
        self,
        when: date | datetime | Literal["last", "latest", "next", "upcoming"] | str,
        *,
        subscription_id: int | None = None,
        customer_plan_id: str | None = None,
    ) -> list[Recipe]:
        """Return full recipes for the meals in your box for a given week.

        ``when`` is any ``date``/``datetime`` (its ISO week is used), an ISO
        week string such as ``"2026-W45"``, or:

        * ``"last"`` / ``"latest"``: the most recently delivered box (as
          ``get_last_delivery``).
        * ``"next"`` / ``"upcoming"``: the next scheduled box, whether or not
          its cutoff has passed (as ``get_upcoming_delivery``).

        Week ids are HelloFresh's *cooking* weeks, not delivery weeks: the box
        delivered on Sunday 8 Nov 2026 is ``"2026-W46"``, although 8 Nov is in
        ISO week 45. A date selects the box whose week id equals the date's ISO
        week, so pass a date in the week you cook, not the delivery date.

        Delivered weeks are read from past deliveries; weeks not yet delivered
        use the meals currently selected on the menu. Returns an empty list
        when there is no box that week (skipped, paused, or out of range).

        ``subscription_id`` and ``customer_plan_id`` default to the account's
        active subscription and first customer plan, looked up with one extra
        call when not given.
        """
        # customer_plan_id is only needed for weeks not yet delivered (menu API).
        is_last = isinstance(when, str) and when in _LAST_KEYWORDS
        is_next = isinstance(when, str) and when in _NEXT_KEYWORDS
        if subscription_id is None or (customer_plan_id is None and not is_last):
            info = await self.get_customer_info()
            if subscription_id is None:
                subscription_id = info.active_subscription_id
            if customer_plan_id is None:
                customer_plan_id = info.customer_plan_ids[0] if info.customer_plan_ids else ""
        if subscription_id is None:
            raise ValueError(
                "The account has no active subscription; pass subscription_id explicitly"
            )

        if is_last:
            last = await self.get_last_delivery(subscription_id)
            meals = last.meals if last else []
        elif is_next:
            # Look for a delivery first: the plan id is only needed for the menu lookup,
            # so "nothing scheduled" returns [] even for an account without plan ids.
            item = _find_next_delivery(await self._get_delivery_items())
            if item is None:
                meals = []
            else:
                if not customer_plan_id:
                    raise ValueError(f"customer_plan_id is required for {when!r}")
                upcoming = await self._build_upcoming_delivery(
                    item, subscription_id, customer_plan_id
                )
                meals = upcoming.meals
        else:
            week = _to_iso_week(when)
            meals = await self._meals_for_week(week, subscription_id, customer_plan_id)

        recipe_ids = list(dict.fromkeys(m.id for m in meals))
        return await self.get_recipes(recipe_ids)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _meals_for_week(
        self, week: str, subscription_id: int, customer_plan_id: str
    ) -> list[Meal]:
        """Meals in the box for ``week``: menu selection if upcoming, else past deliveries."""
        data = await self._request(
            "/gw/api/customers/me/deliveries",
            # rangeStart is exclusive (verified live: W47..W47 is empty, W46..W47
            # returns W47), so start from the week before to include ``week``.
            self._std_params(rangeStart=_previous_iso_week(week), rangeEnd=week),
        )
        with _parsing("deliveries"):
            item = next((i for i in data.get("items") or [] if i.get("id") == week), None)
        if item is not None and item.get("status") != "DELIVERED":
            if not customer_plan_id:
                raise ValueError("customer_plan_id is required for weeks not yet delivered")
            upcoming = await self._build_upcoming_delivery(item, subscription_id, customer_plan_id)
            return upcoming.meals

        past = await self._request(
            "/gw/my-deliveries/past-deliveries",
            self._std_params(**{
                "from": week,
                "rating-scale": "5",
                "subscription": str(subscription_id),
            }),
        )
        with _parsing("past deliveries"):
            for entry in past.get("weeks") or []:
                if entry.get("week") == week:
                    return _parse_meals(entry.get("meals") or [])
        return []


    async def _get_delivery_items(self) -> list[dict]:
        """Fetch raw delivery items from current week through 8 weeks ahead."""
        now = datetime.now()
        iso = now.isocalendar()
        # rangeStart is exclusive, so start from the previous week to include this one.
        range_start = _previous_iso_week(f"{iso.year}-W{iso.week:02d}")
        range_end_dt = now + timedelta(weeks=8)
        range_end_iso = range_end_dt.isocalendar()
        range_end = f"{range_end_iso.year}-W{range_end_iso.week:02d}"

        data = await self._request(
            "/gw/api/customers/me/deliveries",
            self._std_params(rangeStart=range_start, rangeEnd=range_end),
        )
        with _parsing("deliveries"):
            items = data.get("items") or []
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise TypeError("items is not a list of objects")
        return items

    async def _build_upcoming_delivery(
        self,
        item: dict,
        subscription_id: int,
        customer_plan_id: str,
    ) -> UpcomingDelivery:
        """Fetch the menu for a delivery item and return an UpcomingDelivery."""
        with _parsing("delivery"):
            week = item["id"]
            cutoff_date = datetime.fromisoformat(item["cutoffDate"])
            delivery_date = datetime.fromisoformat(item["deliveryDate"])
            status = item.get("status") or ""
            # ``or {}``: the API may send null rather than leave a key out.
            product = item.get("product") or {}
            delivery_option = item.get("deliveryOption") or {}
            servings = (product.get("specs") or {}).get("size") or 2

        menu_data = await self._request(
            "/gw/my-deliveries/menu",
            {
                "customerPlanId": customer_plan_id,
                "delivery-option": delivery_option.get("handle") or "",
                "exclude": "",
                "exclude-feedback": "true",
                "include-filters": "true",
                "include-future-feedback": "false",
                "locale": _LOCALE,
                "preference": "chefschoice",
                "product-sku": product.get("handle") or "",
                "servings": str(servings),
                "subscription": str(subscription_id),
                "week": week,
            },
        )

        with _parsing("menu"):
            selected = [
                _parse_meal_from_menu(m)
                for m in menu_data.get("meals") or []
                if ((m.get("selection") or {}).get("quantity") or 0) > 0
            ]

        return UpcomingDelivery(
            week=week,
            cutoff_date=cutoff_date,
            delivery_date=delivery_date,
            status=status,
            meals=selected,
        )


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _url_origin(url: str) -> str:
    """Scheme, host and port only, for logs: drops user info, path and query."""
    try:
        return str(URL(url).origin())
    except ValueError:
        return "<unparseable URL>"


@contextmanager
def _parsing(what: str) -> Iterator[None]:
    """Turn a response that doesn't have the expected shape into ``ApiError``.

    Missing keys, nulls and wrong types would otherwise surface as ``KeyError``,
    ``TypeError`` and so on, which callers catching ``HelloFreshError`` miss.
    The message names the missing key but no other detail: an error message can
    quote values, and a login response holds tokens.
    """
    try:
        yield
    except (KeyError, TypeError, ValueError, AttributeError, IndexError) as err:
        detail = f"missing {err}" if isinstance(err, KeyError) else type(err).__name__
        raise ApiError(200, f"Unexpected {what} response ({detail})") from err


async def _read_json(resp: aiohttp.ClientResponse) -> Any:
    """The response's JSON body; ``ApiError`` (with details) when it isn't JSON."""
    try:
        return await resp.json()
    except (aiohttp.ContentTypeError, ValueError) as err:
        raise ApiError(
            resp.status, f"Expected a JSON response ({await _describe_failure(resp)})"
        ) from err


def _cookie_names(session: aiohttp.ClientSession) -> list[str]:
    """Names of the cookies in the session's jar. Never the values: they are credentials."""
    return sorted({cookie.key for cookie in session.cookie_jar})


async def _describe_failure(resp: aiohttp.ClientResponse) -> str:
    """One-line summary of an unexpected response, for errors and logs.

    Status, content type, the Cloudflare headers, an HTML title and a short body
    snippet. Request data, credentials and cookie values are never included.
    """
    try:
        body = await resp.text(errors="replace")
    except Exception:  # noqa: BLE001
        body = ""
    parts = [f"HTTP {resp.status}"]
    for header in ("Content-Type", "Server", "CF-Ray", "CF-Mitigated", "Retry-After"):
        if value := resp.headers.get(header):
            parts.append(f"{header.lower()}={value}")
    if title := re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S):
        title_text = re.sub(r"\s+", " ", title.group(1)).strip()
        parts.append(f"title={title_text!r}")
    if snippet := re.sub(r"\s+", " ", body).strip()[:_BODY_SNIPPET_CHARS]:
        parts.append(f"body={snippet!r}")
    return ", ".join(parts)


def _log_client_hint_consistency(user_agent: str) -> None:
    """Log whether the browser hints we send agree with the User-Agent we send them with.

    The ``sec-ch-ua*`` headers are fixed (Chrome on macOS), but the User-Agent comes
    from FlareSolverr. A mismatch is a common bot-detection signal.
    """
    hint_platform = _FETCH_HEADERS["sec-ch-ua-platform"].strip('"')
    hint_major = re.search(r'v="(\d+)"', _FETCH_HEADERS["sec-ch-ua"])
    ua_major = re.search(r"Chrome/(\d+)", user_agent)
    if "Macintosh" in user_agent:
        ua_platform = "macOS"
    elif "Windows" in user_agent:
        ua_platform = "Windows"
    elif "Android" in user_agent:
        ua_platform = "Android"
    elif "Linux" in user_agent or "X11" in user_agent:
        ua_platform = "Linux"
    else:
        ua_platform = "unknown"
    mismatch = ua_platform != hint_platform or (
        hint_major and ua_major and hint_major.group(1) != ua_major.group(1)
    )
    _LOGGER.debug(
        "Client hints say %s / Chrome %s; User-Agent says %s / Chrome %s%s",
        hint_platform,
        hint_major.group(1) if hint_major else "?",
        ua_platform,
        ua_major.group(1) if ua_major else "?",
        " -> MISMATCH" if mismatch else "",
    )


def _to_iso_week(when: date | datetime | str) -> str:
    """Normalise a date, datetime or ``"YYYY-Www"`` string to an ISO week string."""
    if isinstance(when, str):
        if _WEEK_RE.match(when):
            return when
        raise ValueError(
            f"Expected a date, datetime, ISO week like '2026-W45', 'last'/'latest' or 'next'/'upcoming'; got {when!r}"
        )
    if isinstance(when, date):  # datetime is a subclass of date
        iso = when.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    raise TypeError(f"Unsupported type for week: {type(when).__name__}")


def _plain_to_markdown(text: str | None) -> str:
    """Plain-text step instructions as safe Markdown, one paragraph per line.

    Used when a step has no usable HTML. The text is HTML-escaped first so that
    ``html_to_markdown`` treats it purely as text and escapes Markdown characters.
    """
    paragraphs = (f"<p>{escape(line)}</p>" for line in (text or "").splitlines() if line.strip())
    return html_to_markdown("".join(paragraphs))


def _previous_iso_week(week: str) -> str:
    """The ISO week before ``week``, e.g. ``"2026-W01"`` -> ``"2025-W52"``."""
    match = _WEEK_RE.match(week)
    if match is None:
        raise ValueError(f"Expected an ISO week like '2026-W45'; got {week!r}")
    monday = date.fromisocalendar(int(match[1]), int(match[2]), 1)
    return _to_iso_week(monday - timedelta(days=7))


def _find_next_delivery(items: list[dict]) -> dict | None:
    """Return the earliest non-delivered delivery, or None."""
    for item in items:
        if item.get("status") != "DELIVERED":
            return item
    return None


def _find_next_changeable_delivery(items: list[dict]) -> dict | None:
    """Return the earliest non-delivered delivery whose cutoff is still in the future."""
    now = datetime.now(tz=UTC)
    for item in items:
        if item.get("status") == "DELIVERED":
            continue
        cutoff_str = item.get("cutoffDate", "")
        if not cutoff_str:
            continue
        cutoff = datetime.fromisoformat(cutoff_str)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=UTC)
        if now < cutoff:
            return item
    return None


def _parse_meals(raw: list[dict]) -> list[Meal]:
    return [
        Meal(
            id=m["id"],
            name=m["name"],
            headline=m.get("headline", ""),
            image_url=m.get("image", ""),
            website_url=m.get("websiteURL", ""),
            pdf_url=_PDF_URL_TEMPLATE.format(recipe_id=m["id"]),
            prep_time=m.get("prepTime"),
            total_time=m.get("totalTime"),
            category=m.get("category"),
        )
        for m in raw
        if "id" in m and "name" in m
    ]


def _parse_meal_from_menu(item: dict) -> Meal:
    r = item.get("recipe") or {}
    return Meal(
        id=r["id"],
        name=r["name"],
        headline=r.get("headline", ""),
        image_url=r.get("image", ""),
        website_url=r.get("websiteURL", ""),
        pdf_url=_PDF_URL_TEMPLATE.format(recipe_id=r["id"]),
        prep_time=r.get("prepTime"),
        total_time=r.get("totalTime"),
        category=r.get("category"),
    )


def _parse_recipe(data: dict) -> Recipe:
    utensils = [
        Utensil(id=u["id"], name=u.get("name", ""), type=u.get("type", ""))
        for u in data.get("utensils") or []
        if "id" in u
    ]
    utensils_by_id = {u.id: u for u in utensils}

    ingredients = [
        Ingredient(
            id=i["id"],
            name=i.get("name", ""),
            slug=i.get("slug", ""),
            image_url=i.get("imageLink"),
            shipped=i.get("shipped", True),
            allergens=list(i.get("allergens") or []),
            family=(i.get("family") or {}).get("name"),
        )
        for i in data.get("ingredients") or []
        if "id" in i
    ]
    ingredients_by_id = {i.id: i for i in ingredients}

    yields: dict[int, list[IngredientAmount]] = {}
    for y in data.get("yields") or []:
        servings = y.get("yields")
        if servings is None:
            continue
        yields[int(servings)] = [
            IngredientAmount(
                ingredient=ingredients_by_id[a["id"]],
                amount=a.get("amount"),
                unit=a.get("unit"),
            )
            for a in y.get("ingredients") or []
            if a.get("id") in ingredients_by_id
        ]

    steps = []
    for st in data.get("steps") or []:
        images = st.get("images") or []
        steps.append(
            RecipeStep(
                index=st.get("index", len(steps) + 1),
                instructions=st.get("instructions") or "",
                instructions_html=st.get("instructionsHTML") or "",
                instructions_markdown=html_to_markdown(st.get("instructionsHTML"))
                or _plain_to_markdown(st.get("instructions")),
                image_urls=[img["link"] for img in images if img.get("link")],
                image_caption=next(
                    (img["caption"] for img in images if img.get("caption")), None
                ),
                utensils=[
                    utensils_by_id[u] for u in st.get("utensils") or [] if u in utensils_by_id
                ],
            )
        )

    return Recipe(
        id=data["id"],
        uuid=data.get("uuid", ""),
        name=data.get("name", ""),
        slug=data.get("slug", ""),
        headline=data.get("headline") or "",
        # Like step instructions: HelloFresh's "Markdown" fields can hold raw HTML,
        # so convert the HTML (else escape the plain text) instead of passing it on.
        description=html_to_markdown(data.get("descriptionHTML"))
        or _plain_to_markdown(data.get("description") or data.get("descriptionMarkdown")),
        description_html=data.get("descriptionHTML") or "",
        image_url=data.get("imageLink"),
        website_url=data.get("websiteUrl") or "",
        card_url=data.get("cardLink"),
        prep_time=data.get("prepTime"),
        total_time=data.get("totalTime"),
        difficulty=data.get("difficulty"),
        average_rating=data.get("averageRating"),
        ratings_count=data.get("ratingsCount") or 0,
        favorites_count=data.get("favoritesCount") or 0,
        serving_size_grams=data.get("servingSize"),
        unique_recipe_code=data.get("uniqueRecipeCode"),
        allergens=[
            Allergen(
                id=a["id"],
                name=a.get("name", ""),
                slug=a.get("slug", ""),
                icon_url=a.get("iconLink"),
                traces_of=a.get("tracesOf", False),
                triggers_traces_of=a.get("triggersTracesOf", False),
            )
            for a in data.get("allergens") or []
            if "id" in a
        ],
        ingredients=ingredients,
        yields=yields,
        nutrition=[
            NutritionValue(name=n["name"], amount=n["amount"], unit=n.get("unit", ""))
            for n in data.get("nutrition") or []
            if "name" in n and n.get("amount") is not None
        ],
        steps=steps,
        utensils=utensils,
        tags=[
            Tag(
                id=t["id"],
                name=t.get("name", ""),
                slug=t.get("slug", ""),
                type=t.get("type", ""),
                display_label=t.get("displayLabel", False),
            )
            for t in data.get("tags") or []
            if "id" in t
        ],
        cuisines=[
            Cuisine(
                id=c["id"],
                name=c.get("name", ""),
                slug=c.get("slug", ""),
                icon_url=c.get("iconLink"),
            )
            for c in data.get("cuisines") or []
            if "id" in c
        ],
    )
