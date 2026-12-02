from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import httpx

from ..config import ProviderConfig, provider_api_key
from ..models import Balance, UsageSnapshot
from .cost_windows import number, report_start, spend_windows

CURRENCY = "USD"
# Ledger amounts are USD cents, carried as decimal strings in {"val": ...}.
CENTS_PER_DOLLAR = 100
# The analytics endpoint takes naive wall-clock bounds plus a zone name; UTC
# keeps its day buckets aligned with the calendar windows in cost_windows.
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


class XAIProvider:
    """Prepaid credit and spend from the xAI Management API.

    Unlike the OpenAI and Claude platforms, xAI exposes the team's prepaid
    balance, so this card carries a balance above the spend list. Every
    billing route is scoped to a team, and the team comes from the management
    key itself (its validation endpoint), so the key is the only setting.

    This is the xAI API (console.x.ai, pay-as-you-go); the Grok card reads
    the Grok Build subscription, a separate product.
    """

    name = "xai"

    def __init__(self, api_key: str | None = None, base_url: str = "https://management-api.x.ai",
                 transport: httpx.AsyncBaseTransport | None = None,
                 now: Callable[[], datetime] | None = None) -> None:
        self.base_url = base_url
        self._config = ProviderConfig(api_key=api_key)
        self._transport = transport
        self._now = now or (lambda: datetime.now(timezone.utc))
        # The team a key belongs to never changes, so it's looked up once
        # per key rather than costing a request on every poll.
        self._teams: dict[str, str] = {}

    async def fetch(self) -> UsageSnapshot:
        key = provider_api_key(self.name, self._config)
        if not key:
            return UsageSnapshot(self.name, ok=False,
                                 error="Set an xAI management key in Menu or XAI_MANAGEMENT_KEY")
        now = self._now()
        headers = {"Authorization": f"Bearer {key}"}
        try:
            async with httpx.AsyncClient(timeout=15, transport=self._transport,
                                         base_url=self.base_url, headers=headers) as client:
                team = self._teams.get(key)
                if team is None:
                    team = await self._team(client)
                    if team is None:
                        return UsageSnapshot(self.name, ok=False,
                                             error="xAI Platform needs a team-scoped management key")
                    self._teams[key] = team
                spend = await self._spend(client, team, now)
                balance = await self._balance(client, team)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            # Inference keys (xai-…) are refused here, and so is a management
            # key whose ACLs don't include billing reads.
            hint = "; check the management key" if status in (401, 403) else ""
            error = f"xAI Platform HTTP {status}{hint}"
        except httpx.RequestError:
            error = "Could not reach the xAI Management API"
        except (ValueError, TypeError, KeyError):
            error = "Invalid xAI Platform billing response"
        else:
            # `raw` stays empty: the ledger names invoices and payment
            # processors the card never shows.
            return UsageSnapshot(self.name, balance=balance, spend=spend, client_info="xAI Platform API")
        return UsageSnapshot(self.name, ok=False, error=error)

    async def _team(self, client: httpx.AsyncClient) -> str | None:
        response = await client.get("/auth/management-keys/validation")
        response.raise_for_status()
        return self._team_id(response.json())

    @staticmethod
    def _team_id(payload: object) -> str | None:
        """The team a management key is scoped to, or None for an org key.

        `scope`/`scopeId` replace the deprecated `teamId`; the old field is
        still read for keys (or API versions) that only report that one.
        """
        if not isinstance(payload, dict):
            raise ValueError("Invalid key info")
        scope = payload.get("scope")
        if scope == "SCOPE_TEAM" and isinstance(payload.get("scopeId"), str) and payload["scopeId"]:
            return payload["scopeId"]
        if scope == "SCOPE_ORGANIZATION":
            return None
        team = payload.get("teamId")
        return team if isinstance(team, str) and team else None

    async def _spend(self, client: httpx.AsyncClient, team: str, now: datetime):
        end = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        body = {"analyticsRequest": {
            "timeRange": {"startTime": report_start(now).strftime(TIME_FORMAT),
                          "endTime": end.strftime(TIME_FORMAT), "timezone": "Etc/UTC"},
            "timeUnit": "TIME_UNIT_DAY",
            "values": [{"name": "usd", "aggregation": "AGGREGATION_SUM"}],
            "groupBy": [],
            "filters": [],
        }}
        response = await client.post(f"/v1/billing/teams/{team}/usage", json=body)
        response.raise_for_status()
        return self._parse_spend(response.json(), now)

    @staticmethod
    def _parse_spend(payload: object, now: datetime):
        if not isinstance(payload, dict) or not isinstance(payload.get("timeSeries"), list):
            raise ValueError("Missing timeSeries")
        buckets: list[tuple[datetime, float]] = []
        # Ungrouped, there's normally one series; any extra ones are further
        # slices of the same spend, so every point adds up.
        for series in payload["timeSeries"]:
            if not isinstance(series, dict):
                continue
            for point in series.get("dataPoints") or []:
                if not isinstance(point, dict) or not isinstance(point.get("values"), list) or not point["values"]:
                    continue
                moment = _moment(point.get("timestamp"))
                amount = number(point["values"][0])
                if moment is not None and amount is not None:
                    buckets.append((moment, amount))
        return spend_windows(buckets, now, CURRENCY)

    async def _balance(self, client: httpx.AsyncClient, team: str) -> Balance | None:
        """The prepaid credit left, or None when there's none to show.

        A failure here only drops the balance: spend already came back, and
        a key allowed to read usage but not the ledger shouldn't blank the
        card.
        """
        try:
            response = await client.get(f"/v1/billing/teams/{team}/prepaid/balance")
            response.raise_for_status()
            return self._parse_balance(response.json())
        except (httpx.HTTPStatusError, ValueError, TypeError, KeyError):
            return None

    @staticmethod
    def _parse_balance(payload: object) -> Balance | None:
        if not isinstance(payload, dict) or not isinstance(payload.get("total"), dict):
            raise ValueError("Missing total")
        value = payload["total"].get("val")
        if isinstance(value, bool):
            raise ValueError("Invalid total")
        cents = float(value)
        if not math.isfinite(cents):
            raise ValueError("Invalid total")
        # A team that has never bought credit is billed postpaid: an empty
        # ledger is "no prepaid balance", not "0.00 and out of credit".
        if cents == 0 and not payload.get("changes"):
            return None
        # The ledger is signed from xAI's side: purchases are negative and
        # spend positive, so credit still available is the negated total.
        credit = -cents / CENTS_PER_DOLLAR
        return Balance(round(credit, 2), CURRENCY, available=credit > 0)


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
