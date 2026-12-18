<img src="brands/icon.png" width="72" align="right" alt="">

# 1st Energy for Home Assistant

Pulls your electricity usage and cost from 1st Energy into Home Assistant's
**Energy dashboard**, with hourly detail and full history back to the day
your account was opened.

Forked from [FoxClock/1stEnergy-Assistant](https://github.com/FoxClock/1stEnergy-Assistant),
where this integration started.

> **Unofficial and independent.** This project is not affiliated with,
> endorsed by, or sponsored by 1st Energy Pty Ltd, who provide no support
> for it. "1st Energy" and the 1st Energy logo are their trademarks, used
> here only to identify the service this integration connects to. See
> [TRADEMARKS.md](TRADEMARKS.md).
>
> **It uses a private API.** 1st Energy publish no public API. Everything
> here was worked out from their customer portal, and they may change or
> block it at any time, without notice.

![Australia only](https://img.shields.io/badge/region-Australia-blue)
![Electricity](https://img.shields.io/badge/fuel-electricity-yellow)
![marketplace](https://img.shields.io/badge/Marketplace-custom%20repository-orange)

## What you get

- **Hourly** consumption and cost as long-term statistics, ready to select
  in the Energy dashboard. Costs are 1st Energy's own figures, time-of-use
  bands included, not an estimate from a rate you type in.
- A **historical backfill** on first run, going back to the day your
  account was opened (or five years, whichever is shorter).
- **Revisions applied.** Each poll re-reads the last six days and corrects
  anything that changed, which also fills any gap left by a missed poll or
  a Home Assistant outage.
- **Account sensors:** balance, next invoice amount, next invoice due date,
  and how far the meter data currently reaches.

1st Energy's meter data runs about a day behind. This polls **every 6
hours**, so yesterday's usage turns up soon after it is published. A poll
that fails is tried again after 15 minutes, then 30, then an hour, doubling
back up to 6 hours while the outage lasts. It is not, and cannot be, a live
power meter: for that you want a pulse or optical reader on the meter itself.

## Requirements

- A 1st Energy **electricity** account you can sign in to at
  [myaccount.1stenergy.com.au](https://myaccount.1stenergy.com.au), with
  usage data showing there. Accounts that came from Energy Locals Retail
  sign in somewhere else; see [EL Retail accounts](#el-retail-accounts).
- Home Assistant **2026.3 or newer**.
- The recorder integration enabled, which it is by default.

## Install

### Marketplace

1. [![Open your Home Assistant instance and open a repository inside the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=JKook-Plus&repository=ha-1st-Energy&category=integration)
2. Press **Install**.
3. Restart Home Assistant.

That button adds this repository to the Marketplace for you. Adding a
repository needs a GitHub connection, and the Marketplace asks you to
connect one if you haven't. If the button doesn't work (the My Home
Assistant links need to be [set up once](https://my.home-assistant.io/)
per instance), do it by hand instead: **Settings → Marketplace → ⋮ →
Custom repositories**, add `https://github.com/JKook-Plus/ha-1st-Energy`
with the type **Integration**, then install **1st Energy** and restart.

### Manual

Copy `custom_components/first_energy` into your `config/custom_components/`
directory and restart Home Assistant.

## Set up

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=first_energy)

Or by hand: **Settings → Devices & services → Add integration → 1st
Energy.**

Choose the portal you sign in at, then enter the email address and
password you use there. Most accounts use `myaccount.1stenergy.com.au`.
If the login covers more than one electricity account you'll be asked
which to add; repeat the process for the others.

The history import then starts in the background. The last few days appear
straight away; older history fills in a month at a time, oldest first, and
each month is saved as it arrives. If a restart or an error interrupts it,
it picks up where it stopped.

If 1st Energy ever rejects the saved password, Home Assistant raises a
re-authentication prompt, and your history is kept.

## EL Retail accounts

Energy Locals Retail customers became 1st Energy customers but kept their
own portal, [myaccount.elr.1stenergy.com.au](https://myaccount.elr.1stenergy.com.au).
Their account numbers usually start with 9. That portal runs on a separate
system with a different API, so pick **EL Retail** as the portal when you
set up.

Hourly usage, cost, solar export and feed-in credit all go to the Energy
dashboard. Some things differ from the original portal:

- **Readings can arrive weeks late.** The portal has been seen to stop for
  more than two weeks and then catch up in a day. Each poll compares the
  portal's usage, export and cost totals with what's stored, back to the
  start of last year, and imports any day that is missing or has changed. A
  change to the feed-in credit alone isn't noticed. **Meter data up to**
  shows how far the portal's readings go.
- **The first import is slower.** The portal gives detailed readings one day
  at a time, so history takes about half an hour for each year.
- **A day the portal can't show in detail is skipped,** with a warning in the
  log, and tried again at the next poll, then less and less often. One from
  before last year is only tried again at the end of the first import.
- **The daily supply charge isn't included** in the cost. The portal's usage
  figures leave it out, so a day costs less here than on the bill.
- **There's no price sensor,** because the portal doesn't publish the plan's
  rates.
- **Hours follow Home Assistant's time zone.** The portal doesn't say which
  zone its times are in. If usage looks an hour out during daylight saving,
  please [open an issue](https://github.com/JKook-Plus/ha-1st-Energy/issues).
- **Built from one customer's captures** of the portal, not from long-term
  use. If something looks wrong, open an issue with a debug log, but check
  the log for your account number and NMI first.

## Options

**Settings → Devices & services → 1st Energy → Configure.**

| Option | What it does |
|---|---|
| **Include GST** | Adds 10% GST to every cost statistic and to the **Current price** sensor. Off by default. Feed-in credit never has GST, so it doesn't change. |

1st Energy's API prices everything excluding GST, as the Consumer Data
Right standard requires, while the bill includes it. Turn this on for costs
that match the bill, or to compare against another retailer's GST-inclusive
history on the Energy dashboard. The balance and invoice sensors are the
billed amounts, which already include GST, so they don't change.

Changing it runs the history import again from the start, so past days are
rewritten on the new basis rather than left mixed. That takes a few
minutes, or about half an hour for each year of an EL Retail account; the
Energy dashboard keeps working meanwhile.

## Add it to the Energy dashboard

Nothing appears automatically; you have to point the dashboard at the
statistics once. The recent days are written within a minute of setup, so
if the dropdowns are empty, give it a moment and reload.

Go to **Settings → Dashboards → Energy**. If the Energy dashboard isn't set
up yet, this opens its setup wizard, which starts with the grid. Otherwise,
choose **Edit dashboard** at the top right, either the pencil or in the ⋮
menu, to open its settings. Under **Electricity grid**, choose **Add grid
connection**, and in the *Configure grid connection* dialog:

| Field | Set it to |
|---|---|
| **Energy imported from grid** | `1st Energy <NMI> energy` |
| **Energy exported to grid** | `1st Energy <NMI> solar export` for an [EL Retail](#el-retail-accounts) account with solar; otherwise *leave empty* |
| **Cost tracking** | **Use an entity tracking the total costs** |
| **Entity with the total costs** | `1st Energy <NMI> cost` |
| **Type of power measurement** | **No power sensor** |

With solar export set, also set **Export compensation** to **Use an entity
tracking the total compensation**, and choose `1st Energy <NMI> feed-in
credit`.

Then **Save**.

Two of those are easy to get wrong. *Use an entity with current price*
looks plausible but is for a live tariff; 1st Energy gives costs already
calculated, so the total-cost option is the right one. And **No power
sensor** is correct rather than a limitation: power sensors measure
instantaneous watts, and this data is hourly totals arriving a day late.

Once saved, the dashboard shows your full history as the import fills it
in, rather than starting from today.

The statistic is the meter's total: a controlled-load register (such as
off-peak hot water) is added in, and registers the meter no longer uses are
left out. Statistics are named `first_energy:energy_<nmi>` and
`first_energy:cost_<nmi>`.

The cost is the usage charge for each hour plus the plan's **daily supply
charge**, spread evenly over the day's hours, so a day's cost matches what
it adds to the bill. (An EL Retail account's cost is the usage charge only.)
It is **exclusive of GST** unless you turn on
[Include GST](#options), and always before any pay-on-time discount.
Days outside every plan the account reports get no supply charge.

### Peak and off-peak

Every read is labelled with its time-of-use band, so each band also gets
statistics of its own: `first_energy:energy_peak_<nmi>`,
`first_energy:cost_peak_<nmi>`, `first_energy:energy_off_peak_<nmi>` and
so on, plus `first_energy:cost_supply_charge_<nmi>`. The band costs and the
supply charge add up to the total cost.

To see the split on the Energy dashboard, add one grid consumption entry
per band, each with its band's energy and cost, **instead of** the total.
Don't add both: the dashboard sums its grid entries, so the bands on top of
the total would count everything twice.

### Solar export

EL Retail accounts with solar also get `first_energy:return_<nmi>`, the
energy sent to the grid, and `first_energy:compensation_<nmi>`, what the
feed-in tariff pays for it. If the tariff changes through the day, each hour
is credited at its own rate.

### If it isn't in the dropdown

The list only offers statistics that already exist, so an empty dropdown
means nothing has been written yet. Check **Developer tools → Statistics**
and filter for `first_energy`; if nothing is there, see
[Troubleshooting](#troubleshooting).

## Sensors

Each account gets a device, **1st Energy \<account number\>**, with:

| Sensor | What it shows |
|---|---|
| **Account balance** | Current balance, in AUD |
| **Next invoice amount** | The unpaid invoice due soonest, in AUD |
| **Next invoice due** | Its due date |
| **Meter data up to** | The latest day with meter data, which shows the one-day lag at a glance |
| **Current price** | The usage rate in force right now, in AUD/kWh; excluding GST unless [Include GST](#options) is on. The `includes_gst` attribute says which |
| **Current period** | Peak, off-peak, shoulder or solar sponge, whichever the plan says applies now |
| **Plan ends** | The date your current plan ends, when the rates may change |

Under **Diagnostic** on the same device are the connection's details:
**NMI**, **Distributor** (the network operator, such as Essential Energy),
**Network tariff** (the distributor's tariff code), **Distribution loss
factor**, and **Meter** (its number, with the installation type, read type
and live registers as attributes). They're what a distributor or retailer
will ask for if something needs sorting out.

The price and period follow the plan's time-of-use windows in the meter's
local time, and change on the minute the window does. They are for
automations, such as running an appliance off-peak; the Energy dashboard's
cost comes from the statistics above, not from the current price.

The price, period and plan end are worked out from the plan last fetched
and the clock, so they keep going, and keep changing on time, while 1st
Energy can't be reached. So do the diagnostic sensors, which never change
after setup. The account sensors show unavailable until a poll works again.

Consumption and cost are deliberately **not** sensors; see
[How it works](#how-it-works).

### EL Retail sensors

An [EL Retail](#el-retail-accounts) account's device has:

| Sensor | What it shows |
|---|---|
| **Account balance** | Current balance, in AUD |
| **Overdue amount** | How much is overdue, in AUD; the `overdue_invoices` attribute counts the bills |
| **Next invoice amount** | The unpaid bill due soonest, in AUD |
| **Next invoice due** | Its due date |
| **Meter data up to** | The latest day with meter data, which can be weeks behind on this portal |
| **Last full month's usage** | Electricity used in the latest month with a reading on its last day, in kWh, with the `month` and the split by time-of-use band as attributes |
| **Last full month's feed-in** | Solar exported in that month, in kWh |
| **NMI** | Under **Diagnostic** |

## Limitations

- **Electricity only.** Gas accounts have no connection this can read.
- **A day behind.** Today's usage won't appear; yesterday's generally will.
  EL Retail accounts can be weeks behind.
- **One connection per account.** An account with more than one
  electricity connection imports only the first, and logs a warning.
- **Solar export is only imported for EL Retail accounts.** On the original
  portal it isn't, and meters with solar haven't been tested.
- **Private API.** It can break without warning if 1st Energy change their
  portal.
- **EL Retail costs leave out the daily supply charge.** See [EL Retail
  accounts](#el-retail-accounts).

## Troubleshooting

**"That email address and password were rejected."** Check them by
signing in at [myaccount.1stenergy.com.au](https://myaccount.1stenergy.com.au),
or [myaccount.elr.1stenergy.com.au](https://myaccount.elr.1stenergy.com.au)
for an EL Retail account. If the login works at the EL Retail portal, set the
integration up again with **EL Retail** chosen as the portal.

**"Could not reach 1st Energy."** Usually temporary; wait a few minutes and
retry. If it persists, 1st Energy may have changed their site.

**Energy dashboard shows nothing.** The import runs in the background after
setup; give it a minute, then check **Developer tools → Statistics** for
`first_energy:`. The dashboard only lists statistics that already exist.

**"1st Energy history import keeps failing."** This repair appears after
five failed attempts in a row. Recent days are still updated, and each
retry continues from where the last one stopped; the repair clears itself
once an attempt succeeds.

**"1st Energy usage import keeps failing."** The same for an EL Retail
account, where recent days may be missing too. The balance and bill sensors
aren't affected.

**History re-imports after an update.** Some updates fix how past data was
stored and re-run the history import once to correct it, and changing the
[Include GST](#options) option does the same. That's expected; the
dashboard keeps working while it runs.

**Numbers stop updating.** Check the **Meter data up to** sensor: if it's
yesterday, everything is current. On an EL Retail account an older date
usually means the portal itself is behind; its own usage page will stop at
the same day. If that account's Energy dashboard stops before the sensor's
date, the portal has a total for those days but the import couldn't read
them in detail; the log says why. Enable debug logging to see what the poll
is doing:

```yaml
logger:
  logs:
    custom_components.first_energy: debug
```

## Security

Your 1st Energy password is stored in the Home Assistant config entry,
which lives as plain JSON under `config/.storage/`. That is standard for
integrations that must log in with a password, but it is worth knowing:
anyone who can read that directory can read the password. The integration
only reads from your account; it never changes anything.

The password is sent to 1st Energy once each time Home Assistant starts.
After that, the session is kept alive with the refresh token the login
returns, which is held in memory only and never written to disk. The
password is sent again only if 1st Energy refuses a refresh. The EL Retail
portal has no refresh token, so there the password is sent again each time
its session runs out.

If you capture HAR files while investigating the API yourself, they
contain your password, live tokens, NMI and address in plain text. Keep
them out of version control; `.gitignore` here already excludes `*.har`.

## Development

```bash
uv sync --group dev
uv run pytest
uv run ruff check custom_components tests
uv run mypy custom_components
```

Tests run against synthetic payloads in the shape the API returns
(`dev/make_synthetic_fixtures.py` regenerates them). Sanitised captures from
a live account (`dev/capture_fixtures.py`) can replace them for a stronger
check. The Home Assistant layer is tested against a real recorder database
via `pytest-homeassistant-custom-component`.

The client under `custom_components/first_energy/api/` and the models under
`domain/` import nothing from Home Assistant, so they can be tested, and
reused, on their own.

`brands/make_assets.py` rebuilds the icon and logo; see
[brands/README.md](brands/README.md).

## How it works

Home Assistant's long-term statistics take hourly buckets carrying an
absolute running sum. 1st Energy's data is dated 5-minute reads arriving a
day late, not a ticking meter, so the integration adds them up into UTC
hours and writes **external statistics** directly, the same approach
core's `opower` integration uses for utility billing data. A sensor would
file yesterday's kilowatt-hours under today and skew every Energy dashboard
total.

**The energy data is not an entity.** `first_energy:energy_…` and
`first_energy:cost_…` are statistics, not sensors: they live in the
recorder's `statistics` table, appear under **Developer tools →
Statistics**, and won't show up in **Developer tools → States** or in
templates. The Energy dashboard reads statistics directly, which is why
this works without an entity in between.

Consequences worth knowing:

- Each write continues the running total from the last stored hour before
  it, however far back, and carries any later hours along. The total never
  resets after a gap.
- Re-importing is safe. Statistics are keyed by hour, so a re-run
  overwrites rather than duplicating.
- The backfill runs oldest first and saves its place after each month, so
  an interrupted one resumes instead of starting over.

## Licence

The **code** is MIT, copyright FoxClock, who wrote the original; see
[Licence](Licence).

That licence does not extend to 1st Energy's trademarks or logo, which
remain their property. If you fork or redistribute this, the marks are
yours to consider separately; [TRADEMARKS.md](TRADEMARKS.md) sets out the
position, including how to get them removed.
