#!/usr/bin/env python3
"""Write synthetic API fixtures into dev/fixtures/ for the test suite.

Every value here is invented. Nothing comes from a real account: the
payloads copy the *shape* the parsers in custom_components/first_energy/api/
expect, with a made-up but plausible usage profile. The IDs match the
pseudonyms the tests already use (account 638594, service point 663701).

Sanitised captures from a live account (dev/capture_fixtures.py) test the
parsers against the API's real behaviour, which these cannot. If you have
them, prefer them; these exist so the suite runs without them.

    python dev/make_synthetic_fixtures.py

Deterministic: running it again produces identical files. Standard library
only.
"""

from __future__ import annotations

import json
import random
from datetime import date, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parent / "fixtures"

ACCOUNT_ID = "638594"
ACCOUNT_NUMBER = "516645"
SERVICE_POINT_ID = "663701"
NMI = "9999990001"

SLOT_MINUTES = 5
SLOTS = 24 * 60 // SLOT_MINUTES

# A residential time-of-use tariff in local time. Peak 16:00-20:00 matches
# what tests/test_statistics.py expects of an Endeavour residential plan.
RATES = {"Peak": 0.55, "Shoulder": 0.30, "Off Peak": 0.22}


def band(hour: int) -> str:
    if 16 <= hour < 20:
        return "Peak"
    if 7 <= hour < 16 or 20 <= hour < 22:
        return "Shoulder"
    return "Off Peak"


# Daily supply charge, in the same GST-exclusive terms as RATES.
SUPPLY_CHARGE = "1.10000"
ALL_DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN", "PUBLIC_HOLIDAYS"]


def tariff_period(name: str, kind: str, windows: list[tuple[str, str]],
                  supply: str | None = None) -> dict:
    """One rate in a period of its own, the way 1st Energy lays them out."""
    period = {
        "type": "RETAIL_SERVICE",
        "displayName": f"{name} Usage",
        "startDate": "06-26",
        "endDate": "06-25",
        "timeZone": "LOCAL",
        "rateBlockUType": "timeOfUseRates",
        "timeOfUseRates": [{
            "displayName": f"{name} Usage",
            "type": kind,
            "rates": [{"unitPrice": f"{RATES[name]:.7f}", "measureUnit": "KWH", "volume": 0.0}],
            "timeOfUse": [{"startTime": start, "endTime": end, "days": ALL_DAYS}
                          for start, end in windows],
        }],
    }
    if supply is not None:
        period["dailySupplyCharge"] = supply
    return period


def usage_day(day: date) -> dict:
    """One register's 5-minute reads for one day, with matching aggregates."""
    rng = random.Random(day.toordinal())
    reads, costs, tou = [], [], []
    for slot in range(SLOTS):
        hour = slot * SLOT_MINUTES // 60
        # Overnight base load, a morning bump and a larger evening one.
        base = 0.012
        if 6 <= hour < 9:
            base += 0.02
        elif 16 <= hour < 22:
            base += 0.035
        kwh = round(base * rng.uniform(0.6, 1.4), 4)
        name = band(hour)
        reads.append(kwh)
        costs.append(round(kwh * RATES[name], 6))
        tou.append(name)
    return {
        "servicePointId": SERVICE_POINT_ID,
        "registerId": "E1",
        "registerSuffix": "E1",
        "meterId": "M1",
        "controlledLoad": False,
        "readStartDate": day.isoformat(),
        "readEndDate": day.isoformat(),
        "unitOfMeasure": "KWH",
        "readUType": "intervalRead",
        "intervalRead": {
            "readIntervalLength": SLOT_MINUTES,
            "aggregateValue": round(sum(reads), 6),
            "aggregateCosting": round(sum(costs), 6),
            "intervalReads": reads,
            "intervalCostings": costs,
            "intervalTOU": tou,
        },
    }


def usage_day_without_intervals(day: date) -> dict:
    """What `interval-reads=NONE` returns: 288 zero slots and a length of 0."""
    real = usage_day(day)
    return {
        **real,
        "intervalRead": {
            "readIntervalLength": 0,
            "aggregateValue": real["intervalRead"]["aggregateValue"],
            "aggregateCosting": real["intervalRead"]["aggregateCosting"],
            "intervalReads": [0.0] * SLOTS,
        },
    }


def usage_payload(reads: list[dict]) -> dict:
    return {
        "data": {"reads": reads},
        "links": {"self": "/v1/electricity/servicepoints/663701/usage"},
        "meta": {"totalRecords": len(reads), "totalPages": 1},
    }


def days(oldest: date, newest: date) -> list[date]:
    return [oldest + timedelta(days=i) for i in range((newest - oldest).days + 1)]


def fixtures() -> dict[str, dict]:
    end = date(2026, 8, 13)
    return {
        "accounts_electricity": {
            "data": {
                "accounts": [{
                    "accountId": ACCOUNT_ID,
                    "accountNumber": ACCOUNT_NUMBER,
                    "displayName": "<redacted:displayname>",
                    "creationDate": "2026-06-26",
                    "openStatus": "OPEN",
                    "plans": [{
                        "nickname": "Residential Time of Use",
                        "planOverview": {"displayName": "Residential Time of Use"},
                    }],
                    "servicePoints": [{"servicePointId": SERVICE_POINT_ID}],
                }],
            },
        },
        # The gas query returns the same account with no connection on it.
        "accounts_gas": {
            "data": {
                "accounts": [{
                    "accountId": ACCOUNT_ID,
                    "accountNumber": ACCOUNT_NUMBER,
                    "creationDate": "2026-06-26",
                    "openStatus": "OPEN",
                    "plans": [],
                    "servicePoints": [],
                }],
            },
        },
        # The account detail, carrying the plan and its tariff. Matches band():
        # the supply charge sits on one period only, as on the live account.
        "account_detail": {
            "data": {
                "accountId": ACCOUNT_ID,
                "accountNumber": ACCOUNT_NUMBER,
                "displayName": "<redacted:displayname>",
                "openStatus": "OPEN",
                "creationDate": "2026-06-26",
                "plans": [{
                    "planOverview": {
                        "displayName": "Residential Time of Use",
                        "startDate": "2026-06-26",
                        "endDate": "2027-06-25",
                    },
                    "planDetail": {
                        "fuelType": "ELECTRICITY",
                        "isContingentPlan": False,
                        "electricityContract": {
                            "pricingModel": "TIME_OF_USE",
                            "timeZone": "LOCAL",
                            "isFixed": False,
                            "paymentOption": ["PAPER_BILL"],
                            "tariffPeriod": [
                                tariff_period("Off Peak", "OFF_PEAK",
                                              [("00:00:00", "06:59:59"),
                                               ("22:00:00", "23:59:59")]),
                                tariff_period("Shoulder", "SHOULDER",
                                              [("07:00:00", "15:59:59"),
                                               ("20:00:00", "21:59:59")]),
                                tariff_period("Peak", "PEAK", [("16:00:00", "19:59:59")],
                                              supply=SUPPLY_CHARGE),
                            ],
                        },
                    },
                }],
                "servicePoints": [{"servicePointId": SERVICE_POINT_ID}],
            },
        },
        "account_balance": {"data": {"accountId": ACCOUNT_ID, "balance": "151.87"}},
        "account_invoices": {
            "data": {
                "invoices": [{
                    "invoiceNumber": "INV000007",
                    "accountId": ACCOUNT_ID,
                    "issueDate": "2026-08-03",
                    "dueDate": "2026-08-17",
                    "period": {"startDate": "2026-06-29", "endDate": "2026-07-28"},
                    "invoiceAmount": "138.06",
                    "gstAmount": "13.81",
                    "payOnTimeDiscount": {"discountAmount": "5.52236"},
                    "paymentStatus": "NOT_PAID",
                }],
            },
        },
        # A live register beside a removed one, as a meter exchange leaves it.
        "servicepoint": {
            "data": {
                "servicePointId": SERVICE_POINT_ID,
                "nationalMeteringId": NMI,
                "servicePointStatus": "ACTIVE",
                "jurisdictionCode": "NSW",
                "isGenerator": False,
                "distributionLossFactor": {
                    "code": "XX0A",
                    "description": "Low Voltage Urban",
                    "lossValue": "1.0580",
                },
                "relatedParticipants": [
                    {"party": "Example Networks", "role": "LNSP"},
                    {"party": "1st Energy", "role": "FRMP"},
                ],
                "meters": [
                    {
                        "meterId": "M1",
                        "specifications": {
                            "status": "CURRENT",
                            "installationType": "COMMS4D",
                            "readType": "RWDA",
                        },
                        "registers": [{
                            "registerId": "E1",
                            "status": "CURRENT",
                            "unitOfMeasure": "KWH",
                            "controlledLoad": False,
                            "networkTariffCode": "N70",
                            "timeOfDay": "ALLDAY",
                        }],
                    },
                    {
                        "meterId": "M0",
                        "specifications": {"status": "REMOVED"},
                        "registers": [{
                            "registerId": "E0",
                            "status": "REMOVED",
                            "unitOfMeasure": "KWH",
                            "controlledLoad": False,
                            "networkTariffCode": "N70",
                            "timeOfDay": "ALLDAY",
                        }],
                    },
                ],
            },
        },
        "usage_recent_7d": usage_payload(
            [usage_day(d) for d in days(end - timedelta(days=7), end)]),
        "usage_30d": usage_payload(
            [usage_day(d) for d in days(end - timedelta(days=30), end)]),
        "usage_no_intervals": usage_payload(
            [usage_day_without_intervals(d) for d in days(end - timedelta(days=3), end)]),
    }


# ----------------------------------------------------------- EL Retail
#
# The EL Retail platform's API, in the shapes one customer's sanitised browser
# capture showed. Every value is invented: none of that customer's figures
# are used.

ELR_ACCOUNT_NUMBER = "9100001"
ELR_UTILITY_ACCOUNT_ID = "5500001"
ELR_NMI = "4000000001"
ELR_BANDS = ("Peak", "Shoulder", "Off Peak")


def elr_month_value(year: int, month: int, series: str) -> float:
    rng = random.Random(f"{year}-{month}-{series}")
    return round(rng.uniform(150, 600), 3)


def elr_usage_chart(year: int, billed_through: int) -> dict:
    """The year view of the usage chart: a series per band, plus feed-in.

    Months after `billed_through` are zero, as the portal shows a month
    until it is billed.
    """
    short = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
             "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    def data(series: str) -> list[dict]:
        return [
            {"category": f"{name} {year % 100:02d}",
             "value": elr_month_value(year, m, series) if m <= billed_through else 0.0}
            for m, name in enumerate(short, start=1)
        ]

    series = [
        {"name": band, "seriesType": "StackingColumn", "stackId": "StackingColumn",
         "color": "#0062ff", "yAxisId": None, "data": data(band)}
        for band in ELR_BANDS
    ]
    series.insert(1, {"name": "Standard Feed-in Tariff", "seriesType": "Column",
                      "stackId": None, "color": "#3dd598", "yAxisId": None,
                      "data": data("feed-in")})
    return {
        "title": "Monthly Usage",
        "subTitle": f"From 01/01/{year} to 16/12/{year}",
        "chartType": None,
        "xAxis": {"name": None, "title": None, "units": None},
        "yAxis": [{"minimum": 0, "maximum": 2000, "yAxisRight": False, "name": None,
                   "title": "Consumption kWh", "units": " kWh"}],
        "series": series,
    }


def el_retail_fixtures() -> dict[str, object]:
    return {
        "elr_login": {
            "result": {"userName": "user@example.com", "displayName": "Example Customer",
                       "token": "elr-token-1"},
            "isSuccess": True,
            "messages": [{"messageType": "Success", "code": None,
                          "message": "User authorized", "propertyName": None}],
        },
        "elr_accounts": [{
            "accountNo": ELR_ACCOUNT_NUMBER,
            "accountName": "Example Customer",
            "brandCode": "1STNRG_DIRECT",
            "status": "Open",
            "isOpen": True,
            "customerType": "Residential",
            "properties": [{
                "propertyNo": "800001",
                "formattedAddress": "1 Example Street, Exampleton NSW 2000",
                "address": "1 Example Street",
                "utilityServices": [
                    {"utilityAccountId": ELR_UTILITY_ACCOUNT_ID, "siteIdentifier": ELR_NMI,
                     "productTypeCode": "POWER",
                     "productType": {"code": "POWER", "name": "Electricity"},
                     "canSubmitMeterRead": False,
                     "status": {"code": "OPEN", "name": "Open"}, "isOpen": True},
                    {"utilityAccountId": "5500002", "siteIdentifier": "5300000001",
                     "productTypeCode": "GAS",
                     "productType": {"code": "GAS", "name": "Gas"},
                     "canSubmitMeterRead": True,
                     "status": {"code": "OPEN", "name": "Open"}, "isOpen": True},
                ],
            }],
            "userAccountAuthority": True,
            "userDefaultAccount": False,
        }],
        "elr_financials": {
            "totalBalance": 212.34,
            "overdueAmount": 0.0,
            "minPaymentAmount": 10.0,
            "maxPaymentAmount": 500.0,
            "accountClosed": False,
            "noOfOverdueInvoices": 0,
            "noOfUpcomingInvoices": 1,
            "nextInvoiceTimeline": {"isInvoicePaid": False,
                                    "startDate": "2026-12-10T00:00:00",
                                    "endDate": "2026-12-24T00:00:00"},
        },
        "elr_transactions": [
            {"reference": "T1003", "description": "Invoice - 202612/1000003",
             "date": "2026-12-10T14:12:16.143", "debitAmount": 212.34, "creditAmount": None,
             "hasDownload": True, "dueDate": "2026-12-24T00:00:00", "amountDue": 212.34,
             "overdueByDays": None, "status": None},
            {"reference": "T1002", "description": "Payment - Direct Debit",
             "date": "2026-11-23T00:00:00", "debitAmount": None, "creditAmount": -198.76,
             "hasDownload": False, "dueDate": None, "amountDue": None,
             "overdueByDays": None, "status": None},
            {"reference": "T1001", "description": "Invoice - 202611/1000002",
             "date": "2026-11-09T11:57:11.203", "debitAmount": 198.76, "creditAmount": None,
             "hasDownload": True, "dueDate": "2026-11-23T00:00:00", "amountDue": 0.0,
             "overdueByDays": None, "status": "Paid"},
        ],
        "elr_usage_chart": elr_usage_chart(2026, billed_through=11),
        "elr_usage_chart_unbilled": elr_usage_chart(2027, billed_through=0),
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, payload in {**fixtures(), **el_retail_fixtures()}.items():
        # The usage files are thousands of generated numbers; one per line
        # would triple their size for no benefit to a reader.
        if name.startswith("usage_"):
            text = json.dumps(payload, separators=(",", ":"))
        else:
            text = json.dumps(payload, indent=2)
        (OUT / f"{name}.json").write_text(text + "\n")
        print(f"wrote {name}.json")


if __name__ == "__main__":
    main()
