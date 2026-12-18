"""The EL Retail portal's usage chart, drawn from readings a test controls.

`FakePortalClient` is the real `ElrClient` with only its HTTP GET replaced, so
the URLs it builds and the parsing of what comes back are both the real code.
The charts copy the shapes in a customer's capture, oddities included:

* a band lists only the times it applies, yet some bands also list
  midnight to 4am as zeros while another band holds the usage;
* a day or month with no readings is there, as zeros;
* feed-in is priced by time of day in the day view, but at one flat rate in
  the month view, so the two disagree on the credit.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from conftest import load

from custom_components.first_energy.api.el_retail import ElrClient
from custom_components.first_energy.api.exceptions import ApiError

SLOTS = range(0, 24 * 60, 5)
BANDS: dict[str, Callable[[int], bool]] = {
    "Peak": lambda hour: 16 <= hour < 21,
    "Shoulder": lambda hour: hour < 11 or hour >= 21,
    "Off Peak": lambda hour: 11 <= hour < 16,
}
# Listed from midnight to 4am as zeros, as well as when they apply.
PADDED = ("Peak", "Off Peak")
# Slots a day in each band, and those with solar. Every slot of a day is alike.
BAND_SLOTS = {name: sum(applies(m // 60) for m in SLOTS) for name, applies in BANDS.items()}
SOLAR_HOURS = range(8, 17)
RATES = {"Peak": 0.34, "Shoulder": 0.2, "Off Peak": 0.15}
FEED_IN = "Standard Feed-in Tariff"
FLAT_FEED_IN_RATE = 0.015


def feed_in_rate(hour: int) -> float:
    return 0.035 if hour < 10 else 0.015 if hour < 16 else 0.1


def label(minute: int) -> str:
    return f"{minute // 60}:{minute % 60:02d}"


class Portal:
    """Readings by day. Each is a kWh figure used in every 5-minute slot."""

    def __init__(self) -> None:
        self.usage: dict[date, float] = {}
        self.solar = True
        self.priced = True
        # Paths asked for, as ("day", date), ("month", date) or ("year", date).
        self.asked: list[tuple[str, date]] = []
        # Raised for a matching view and first date, instead of answering.
        self.errors: dict[tuple[str, date], Exception] = {}
        # Days with a total whose day view won't parse, shows only zeros, or
        # shows only zeros from noon on.
        self.unreadable_days: set[date] = set()
        self.empty_days: set[date] = set()
        self.half_days: set[date] = set()
        # Every rate is multiplied by this from the date given on.
        self.rate_changes: dict[date, float] = {}
        # Solar by day, as a share of the usage, where it isn't half.
        self.solar_share: dict[date, float] = {}
        # The first date a chart's subtitle can start at.
        self.opened: date | None = None
        # How many more usage charts are answered before every one is a 503.
        self.answers_left: int | None = None

    def fill(self, first: date, last: date, kwh: float = 0.1) -> None:
        for i in range((last - first).days + 1):
            self.usage[first + timedelta(days=i)] = kwh

    def asked_days(self) -> list[date]:
        """Days fetched in full, once each: usage and cost are one fetch."""
        return list(dict.fromkeys(d for view, d in self.asked if view == "day"))

    # ------------------------------------------------------------- figures

    def _slot(self, day: date, minute: int) -> float:
        return self.usage.get(day, 0.0)

    def _export(self, day: date, minute: int) -> float:
        """Solar from 8am to 5pm, at half the usage."""
        if not self.solar or minute // 60 not in SOLAR_HOURS:
            return 0.0
        return self.usage.get(day, 0.0) * self.solar_share.get(day, 0.5)

    def _rate(self, day: date, name: str) -> float:
        if not self.priced:
            return 0.0
        changes = [d for d in self.rate_changes if d <= day]
        return RATES[name] * (self.rate_changes[max(changes)] if changes else 1.0)

    def day_total(self, day: date, name: str, mode: str) -> float:
        if name == FEED_IN:
            kwh = self._export(day, SOLAR_HOURS[0] * 60) * len(SOLAR_HOURS) * 12
            return kwh if mode == "USAGE" else -kwh * FLAT_FEED_IN_RATE
        kwh = self.usage.get(day, 0.0) * BAND_SLOTS[name]
        if mode == "USAGE":
            return kwh
        return kwh * self._rate(day, name)

    def consumption(self, first: date, last: date) -> float:
        return sum(self.day_total(d, b, "USAGE")
                   for d in self.usage if first <= d <= last for b in BANDS)

    def cost(self, first: date, last: date) -> float:
        return sum(self.day_total(d, b, "COST")
                   for d in self.usage if first <= d <= last for b in BANDS)

    # -------------------------------------------------------------- charts

    @property
    def _names(self) -> list[str]:
        names = list(BANDS)
        if self.solar:
            names.insert(1, FEED_IN)
        return names

    def _chart(
        self, first: date, last: date, mode: str, data: Callable[[str], list[dict]]
    ) -> dict:
        if self.opened is not None and self.opened <= last:
            first = max(first, self.opened)
        return {
            "title": "Usage", "chartType": None,
            "subTitle": f"For {first:%d/%m/%Y}" if first == last
            else f"From {first:%d/%m/%Y} to {last:%d/%m/%Y}",
            "xAxis": {"name": None, "title": None, "units": None},
            "yAxis": [{
                "minimum": 0, "maximum": 100, "yAxisRight": False, "name": None,
                "title": "Consumption kWh" if mode == "USAGE" else "Usage Charge ($)",
                "units": " kWh" if mode == "USAGE" else "$",
            }],
            "series": [
                {"name": name, "seriesType": "StackingColumn", "stackId": "StackingColumn",
                 "color": "#3C6DF7", "yAxisId": None, "data": data(name)}
                for name in self._names
            ],
        }

    def year_chart(self, year: int, mode: str) -> dict:
        def data(name: str) -> list[dict]:
            totals: Counter[int] = Counter()
            for d in self.usage:
                if d.year == year:
                    totals[d.month] += self.day_total(d, name, mode)  # type: ignore[assignment]
            return [
                {"category": date(year, m, 1).strftime("%b %y"), "value": round(totals[m], 3)}
                for m in range(1, 13)
            ]
        return self._chart(date(year, 1, 1), date(year, 12, 31), mode, data)

    def month_chart(self, month: date, mode: str) -> dict:
        days = [month + timedelta(days=i) for i in range(31)]
        days = [d for d in days if d.month == month.month]

        def data(name: str) -> list[dict]:
            return [{"category": f"{d.strftime('%a')[:2]} {d.day}",
                     "value": round(self.day_total(d, name, mode), 4)} for d in days]
        return self._chart(month, days[-1], mode, data)

    def day_chart(self, day: date, mode: str) -> dict:
        def shown(minute: int) -> bool:
            return day not in self.empty_days and (
                day not in self.half_days or minute < 12 * 60)

        def data(name: str) -> list[dict]:
            if name == FEED_IN:
                return [
                    {"category": label(m), "value": round(
                        self._export(day, m) if mode == "USAGE"
                        else -self._export(day, m) * feed_in_rate(m // 60), 4)}
                    for m in SLOTS if shown(m)
                ] + [{"category": label(m), "value": 0.0} for m in SLOTS if not shown(m)]
            points = []
            for m in SLOTS:
                if BANDS[name](m // 60):
                    kwh = self._slot(day, m) if shown(m) else 0.0
                    cost = kwh * self._rate(day, name)
                    points.append({"category": label(m),
                                   "value": round(kwh if mode == "USAGE" else cost, 4)})
                elif name in PADDED and m < 4 * 60:
                    points.append({"category": label(m), "value": 0.0})
            return points
        chart = self._chart(day, day, mode, data)
        if day in self.unreadable_days:
            chart["series"][0]["data"][0]["category"] = "half past one"
        return chart

    def answer(self, path: str) -> Any:
        url = urlsplit(path)
        if url.path == "/api/users/accounts":
            return load("elr_accounts")
        if url.path.endswith("/financials"):
            return load("elr_financials")
        if url.path.endswith("/transactions"):
            return load("elr_transactions")
        assert url.path == "/api/utility/5500001/usage-chart", path
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        assert query["productType"] == "POWER"
        view, mode = query["viewInterval"], query["viewMode"]
        start = date(int(query["year"]), int(query.get("month", 1)), int(query.get("day", 1)))
        self.asked.append((view, start))
        if self.answers_left is not None:
            self.answers_left -= 1
            if self.answers_left < 0:
                raise ApiError(503, "down")
        if error := self.errors.get((view, start)):
            raise error
        if view == "year":
            return self.year_chart(start.year, mode)
        if view == "month":
            return self.month_chart(start, mode)
        return self.day_chart(start, mode)


def portal_client(portal: Portal) -> type[ElrClient]:
    """An `ElrClient` class that answers from `portal`."""

    class FakePortalClient(ElrClient):
        async def _async_get(self, path: str) -> Any:
            return portal.answer(path)

        async def async_validate_credentials(self) -> None:
            return None

    return FakePortalClient
