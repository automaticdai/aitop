import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from aitop.config import Config, load_config, provider_api_key
from aitop.providers import build_providers
from aitop.providers.xai import XAIProvider

TEAM = "65c1e471-205f-4566-9c5a-07198badf4ce"
KEY_INFO = {"apiKeyId": "k1", "teamId": TEAM, "scope": "SCOPE_TEAM", "scopeId": TEAM, "name": "aitop"}
# Thursday 5 March 2026, midday UTC: the 1st is in the month but not the week
# (which starts Monday the 2nd), so each window lands on a different subtotal.
NOW = datetime(2026, 3, 5, 12, 0, tzinfo=timezone.utc)
USAGE = {"timeSeries": [{"group": [], "groupLabels": [], "dataPoints": [
    {"timestamp": "2026-02-28T00:00:00Z", "values": [50.0]},  # before the month: ignored
    {"timestamp": "2026-03-01T00:00:00Z", "values": [1.5]},
    {"timestamp": "2026-03-03T00:00:00Z", "values": [2.25]},
    {"timestamp": "2026-03-05T00:00:00Z", "values": [0.75973725]},
]}], "limitReached": False}
# Purchases are negative on xAI's ledger and spend positive.
BALANCE = {"changes": [
    {"changeOrigin": "PURCHASE", "amount": {"val": "-2500"}},
    {"changeOrigin": "SPEND", "amount": {"val": "460"}},
], "total": {"val": "-2040"}}


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for name in ("XAI_MANAGEMENT_KEY", "XAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def _routes(key_info=KEY_INFO, usage=USAGE, balance=BALANCE, calls=None):
    def handler(request):
        if calls is not None:
            calls.append((request.method, request.url.path))
        assert request.headers["Authorization"] == "Bearer test-key"
        path = request.url.path
        if path == "/auth/management-keys/validation":
            return key_info if isinstance(key_info, httpx.Response) else httpx.Response(200, json=key_info)
        if path == f"/v1/billing/teams/{TEAM}/usage":
            assert request.method == "POST"
            return usage if isinstance(usage, httpx.Response) else httpx.Response(200, json=usage)
        if path == f"/v1/billing/teams/{TEAM}/prepaid/balance":
            return balance if isinstance(balance, httpx.Response) else httpx.Response(200, json=balance)
        return httpx.Response(404)
    return handler


def _provider(handler, **kwargs):
    kwargs.setdefault("now", lambda: NOW)
    kwargs.setdefault("api_key", "test-key")
    return XAIProvider(transport=httpx.MockTransport(handler), **kwargs)


def test_balance_and_spend_windows():
    result = asyncio.run(_provider(_routes()).fetch())
    assert result.ok, result.error
    assert [(s.label, s.amount) for s in result.spend] == [
        ("today", 0.76), ("this week", 3.01), ("this month", 4.51)
    ]
    assert result.balance.amount == 20.40 and result.balance.currency == "USD"
    assert result.balance.available
    assert result.client_info == "xAI Platform API"
    assert not result.raw


def test_usage_request_covers_every_window_in_utc_days():
    bodies = []

    def handler(request):
        if request.url.path.endswith("/usage"):
            bodies.append(json.loads(request.content))
        return _routes()(request)

    asyncio.run(_provider(handler).fetch())
    request = bodies[0]["analyticsRequest"]
    assert request["timeRange"] == {"startTime": "2026-03-01 00:00:00", "endTime": "2026-03-06 00:00:00",
                                    "timezone": "Etc/UTC"}
    assert request["timeUnit"] == "TIME_UNIT_DAY"
    assert request["values"] == [{"name": "usd", "aggregation": "AGGREGATION_SUM"}]


def test_team_is_looked_up_once_per_key():
    calls = []
    provider = _provider(_routes(calls=calls))
    asyncio.run(provider.fetch())
    asyncio.run(provider.fetch())
    assert [c for c in calls if c[1] == "/auth/management-keys/validation"] == [
        ("GET", "/auth/management-keys/validation")
    ]


def test_deprecated_team_id_is_still_read():
    result = asyncio.run(_provider(_routes(key_info={"teamId": TEAM})).fetch())
    assert result.ok


def test_an_organization_key_is_explained():
    info = {"scope": "SCOPE_ORGANIZATION", "scopeId": "org-1", "teamId": ""}
    result = asyncio.run(_provider(_routes(key_info=info)).fetch())
    assert not result.ok and "team-scoped" in result.error


def test_spent_credit_is_insufficient():
    balance = {"changes": [{"amount": {"val": "-1000"}}, {"amount": {"val": "1200"}}], "total": {"val": "200"}}
    result = asyncio.run(_provider(_routes(balance=balance)).fetch())
    assert result.balance.amount == -2.0 and not result.balance.available


def test_a_team_that_never_prepaid_shows_no_balance():
    result = asyncio.run(_provider(_routes(balance={"changes": [], "total": {"val": "0"}})).fetch())
    assert result.ok and result.balance is None


@pytest.mark.parametrize("balance", [httpx.Response(403), httpx.Response(200, json={}),
                                     httpx.Response(200, json={"total": {"val": "nope"}})])
def test_an_unreadable_balance_keeps_the_spend(balance):
    result = asyncio.run(_provider(_routes(balance=balance)).fetch())
    assert result.ok and result.balance is None and result.spend


def test_malformed_points_are_skipped():
    usage = {"timeSeries": [{"dataPoints": [
        {"timestamp": "2026-03-05T00:00:00Z", "values": [2.0]},
        {"timestamp": "2026-03-05T00:00:00Z", "values": ["nope"]},
        {"timestamp": "2026-03-05T00:00:00Z", "values": []},
        {"timestamp": "not a date", "values": [9.0]},
        {"values": [9.0]},
        "not a point",
    ]}, "not a series"]}
    result = asyncio.run(_provider(_routes(usage=usage)).fetch())
    assert result.ok and [s.amount for s in result.spend] == [2.0, 2.0, 2.0]


@pytest.mark.parametrize("usage", [None, [], {}, {"timeSeries": None}])
def test_invalid_usage_reports_an_error(usage):
    result = asyncio.run(_provider(_routes(usage=usage)).fetch())
    assert not result.ok and "xAI" in result.error


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_http_errors_do_not_leak_credentials(status):
    provider = _provider(lambda _: httpx.Response(status, text="secret"), api_key="secret")
    result = asyncio.run(provider.fetch())
    assert not result.ok and str(status) in result.error and "secret" not in result.error


def test_a_rejected_key_points_at_the_management_key():
    result = asyncio.run(_provider(lambda _: httpx.Response(401)).fetch())
    assert "management key" in result.error


def test_network_errors_and_missing_credentials():
    def handler(request):
        raise httpx.ConnectError("secret", request=request)

    assert "XAI_MANAGEMENT_KEY" in asyncio.run(_provider(handler, api_key=None).fetch()).error
    result = asyncio.run(_provider(handler).fetch())
    assert not result.ok and "secret" not in result.error


def test_environment_reads_the_management_key_only(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "inference-key")
    assert provider_api_key("xai", None) is None
    monkeypatch.setenv("XAI_MANAGEMENT_KEY", "management-key")
    assert provider_api_key("xai", None) == "management-key"


def test_build_providers_passes_key_and_timeout(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[layout]\nadaptive = true\n[providers.xai]\napi_key = "test-key"\ntimeout_s = 11\n')
    provider = next(p for p in build_providers(load_config(path)) if p.name == "xai")
    assert isinstance(provider, XAIProvider) and provider.timeout_s == 11


def test_xai_is_opt_in():
    assert not Config.defaults().providers["xai"].enabled
