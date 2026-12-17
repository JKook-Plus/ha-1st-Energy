"""Sensors for the parts of an account that genuinely are current state.

Consumption deliberately does not appear here. It is a day old and belongs in
long-term statistics with historical timestamps — publishing it as a sensor
state would file yesterday's kilowatt-hours under today. See `statistics.py`.

What remains is account-level information that really is current: the balance,
the next invoice, how far the meter data has actually reached, and the tariff
in force right now.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import FirstEnergyConfigEntry
from .api.el_retail import PORTAL_BASE as EL_RETAIL_PORTAL
from .const import CURRENCY, DOMAIN, GST_MULTIPLIER
from .coordinator import FirstEnergyCoordinator, FirstEnergyData
from .domain import MonthlyUsage, Plan, Rate, plan_on
from .el_retail_coordinator import ElrCoordinator, ElrData

# The CDR's time-of-use rate types, lower-cased.
TOU_BANDS = ["peak", "off_peak", "shoulder", "solar_sponge"]


@dataclass(frozen=True, kw_only=True)
class FirstEnergySensorDescription(SensorEntityDescription):
    value: Callable[[FirstEnergyData], Decimal | date | float | str | None]
    attributes: Callable[[FirstEnergyData], dict[str, Any]] | None = None
    # Reads only what setup fetched, which no later poll changes, so it stays
    # available when one fails.
    from_setup: bool = False


SENSORS: tuple[FirstEnergySensorDescription, ...] = (
    FirstEnergySensorDescription(
        key="balance",
        translation_key="balance",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        value=lambda data: data.balance,
    ),
    FirstEnergySensorDescription(
        key="next_invoice_amount",
        translation_key="next_invoice_amount",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=CURRENCY,
        value=lambda data: inv.amount if (inv := data.next_invoice) else None,
    ),
    FirstEnergySensorDescription(
        key="next_invoice_due",
        translation_key="next_invoice_due",
        device_class=SensorDeviceClass.DATE,
        value=lambda data: inv.due_date if (inv := data.next_invoice) else None,
    ),
    FirstEnergySensorDescription(
        key="last_read_date",
        translation_key="last_read_date",
        device_class=SensorDeviceClass.DATE,
        # Worth surfacing: it makes the roughly one-day lag visible, so an
        # empty-looking Energy dashboard can be recognised as normal rather
        # than as a broken integration.
        value=lambda data: data.last_read_date,
    ),
)


# Facts about the connection and meter. They rarely change, but they are
# what a distributor or retailer asks for, and the tariff code decides the
# network charges.
DIAGNOSTIC_SENSORS: tuple[FirstEnergySensorDescription, ...] = (
    FirstEnergySensorDescription(
        key="nmi",
        translation_key="nmi",
        entity_category=EntityCategory.DIAGNOSTIC,
        from_setup=True,
        value=lambda data: data.service_point.nmi,
    ),
    FirstEnergySensorDescription(
        key="distributor",
        translation_key="distributor",
        entity_category=EntityCategory.DIAGNOSTIC,
        from_setup=True,
        value=lambda data: data.service_point.distributor,
    ),
    FirstEnergySensorDescription(
        key="network_tariff",
        translation_key="network_tariff",
        entity_category=EntityCategory.DIAGNOSTIC,
        from_setup=True,
        value=lambda data: data.service_point.network_tariff_code,
    ),
    FirstEnergySensorDescription(
        key="loss_factor",
        translation_key="loss_factor",
        entity_category=EntityCategory.DIAGNOSTIC,
        from_setup=True,
        suggested_display_precision=4,
        value=lambda data: data.service_point.loss_factor,
        attributes=lambda data: {
            "code": data.service_point.loss_factor_code,
            "description": data.service_point.loss_factor_description,
        },
    ),
    FirstEnergySensorDescription(
        key="meter",
        translation_key="meter",
        entity_category=EntityCategory.DIAGNOSTIC,
        from_setup=True,
        value=lambda data: m.meter_id if (m := data.service_point.consumption_meter) else None,
        attributes=lambda data: {
            "installation_type": m.installation_type if (
                m := data.service_point.consumption_meter) else None,
            "read_type": m.read_type if m else None,
            "registers": [r.register_id for r in data.service_point.active_registers],
        },
    ),
)


@dataclass(frozen=True, slots=True)
class Tariff:
    """The plan and rate in force at a moment, as the sensors show them."""

    plan: Plan | None
    rate: Rate | None
    includes_gst: bool

    @property
    def price(self) -> Decimal | None:
        """The rate's unit price, with GST added if the option is on."""
        if self.rate is None:
            return None
        if self.includes_gst:
            return self.rate.unit_price * GST_MULTIPLIER
        return self.rate.unit_price


@dataclass(frozen=True, kw_only=True)
class FirstEnergyTariffSensorDescription(SensorEntityDescription):
    """A sensor read from the plan at the current local time."""

    value: Callable[[Tariff], Decimal | date | str | None]
    attributes: Callable[[Tariff], dict[str, Any]] = lambda tariff: {}


def _current_plan(plans: tuple[Plan, ...], today: date) -> Plan | None:
    """The plan in force today, or failing that the most recent one."""
    if plan := plan_on(plans, today):
        return plan
    dated = [p for p in plans if p.start_date is not None and p.start_date <= today]
    return max(dated, key=lambda p: p.start_date or date.min) if dated else None


TARIFF_SENSORS: tuple[FirstEnergyTariffSensorDescription, ...] = (
    FirstEnergyTariffSensorDescription(
        key="current_price",
        translation_key="current_price",
        # Not MONETARY: that device class takes a bare currency, and a
        # price per kWh is what the Energy dashboard's "use an entity with
        # the current price" option expects.
        native_unit_of_measurement=f"{CURRENCY}/{UnitOfEnergy.KILO_WATT_HOUR}",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
        value=lambda tariff: tariff.price,
        attributes=lambda tariff: {
            "rate": tariff.rate.name if tariff.rate else None,
            "includes_gst": tariff.includes_gst,
        },
    ),
    FirstEnergyTariffSensorDescription(
        key="current_period",
        translation_key="current_period",
        device_class=SensorDeviceClass.ENUM,
        options=TOU_BANDS,
        value=lambda tariff: (
            tariff.rate.band if tariff.rate and tariff.rate.band in TOU_BANDS else None),
    ),
    FirstEnergyTariffSensorDescription(
        key="plan_end",
        translation_key="plan_end",
        device_class=SensorDeviceClass.DATE,
        value=lambda tariff: tariff.plan.end_date if tariff.plan else None,
        attributes=lambda tariff: {
            "plan": tariff.plan.name if tariff.plan else None,
            "start_date": (tariff.plan.start_date.isoformat()
                           if tariff.plan and tariff.plan.start_date else None),
        },
    ),
)


def _month_attributes(month: MonthlyUsage | None) -> dict[str, Any]:
    """Which month a monthly figure is for, and its split by band."""
    if month is None:
        return {}
    return {
        "month": month.month.strftime("%Y-%m"),
        "bands": {name: round(kwh, 3) for name, kwh in month.bands},
    }


@dataclass(frozen=True, kw_only=True)
class ElrSensorDescription(SensorEntityDescription):
    """A sensor of an account on the EL Retail platform."""

    value: Callable[[ElrData], Decimal | date | float | str | None]
    attributes: Callable[[ElrData], dict[str, Any]] | None = None
    # As for FirstEnergySensorDescription.
    from_setup: bool = False


EL_RETAIL_SENSORS: tuple[ElrSensorDescription, ...] = (
    ElrSensorDescription(
        key="balance",
        translation_key="balance",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY,
        value=lambda data: data.financials.balance,
    ),
    ElrSensorDescription(
        key="overdue_amount",
        translation_key="overdue_amount",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=CURRENCY,
        value=lambda data: data.financials.overdue_amount,
        attributes=lambda data: {"overdue_invoices": data.financials.overdue_invoices},
    ),
    ElrSensorDescription(
        key="next_invoice_amount",
        translation_key="next_invoice_amount",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=CURRENCY,
        value=lambda data: inv.amount if (inv := data.next_invoice) else None,
    ),
    ElrSensorDescription(
        key="next_invoice_due",
        translation_key="next_invoice_due",
        device_class=SensorDeviceClass.DATE,
        value=lambda data: inv.due_date if (inv := data.next_invoice) else None,
    ),
    ElrSensorDescription(
        key="last_read_date",
        translation_key="last_read_date",
        device_class=SensorDeviceClass.DATE,
        # Readings on this portal can be weeks behind, so this matters more
        # here than for the original portal.
        value=lambda data: data.last_read_date,
    ),
    # No state class: a month's total is a report, not a reading, and
    # long-term statistics of it would chart nothing useful.
    ElrSensorDescription(
        key="latest_month_usage",
        translation_key="latest_month_usage",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
        value=lambda data: round(m.consumption_kwh, 3) if (m := data.last_full_month) else None,
        attributes=lambda data: _month_attributes(data.last_full_month),
    ),
    ElrSensorDescription(
        key="latest_month_feed_in",
        translation_key="latest_month_feed_in",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
        value=lambda data: (
            round(m.feed_in_kwh, 3)
            if (m := data.last_full_month) and m.feed_in_kwh is not None else None),
        attributes=lambda data: (
            {"month": m.month.strftime("%Y-%m")} if (m := data.last_full_month) else {}),
    ),
    ElrSensorDescription(
        key="nmi",
        translation_key="nmi",
        entity_category=EntityCategory.DIAGNOSTIC,
        from_setup=True,
        value=lambda data: data.service.nmi or None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FirstEnergyConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    if isinstance(coordinator, ElrCoordinator):
        async_add_entities(
            ElrSensor(coordinator, description) for description in EL_RETAIL_SENSORS)
        return
    async_add_entities(
        FirstEnergySensor(coordinator, description)
        for description in (*SENSORS, *DIAGNOSTIC_SENSORS)
    )
    async_add_entities(
        FirstEnergyTariffSensor(coordinator, description) for description in TARIFF_SENSORS
    )


def _device_info(coordinator: FirstEnergyCoordinator) -> DeviceInfo:
    account = coordinator.account
    return DeviceInfo(
        identifiers={(DOMAIN, account.account_id)},
        name=f"1st Energy {account.account_number}",
        manufacturer="1st Energy",
        model=account.plan_name or "Electricity",
        configuration_url="https://myaccount.1stenergy.com.au",
    )


class FirstEnergySensor(CoordinatorEntity[FirstEnergyCoordinator], SensorEntity):
    entity_description: FirstEnergySensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: FirstEnergyCoordinator,
        description: FirstEnergySensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.account.account_id}_{description.key}"
        self._attr_device_info = _device_info(coordinator)

    @property
    def available(self) -> bool:
        return self.entity_description.from_setup or super().available

    @property
    def native_value(self) -> Decimal | date | float | str | None:
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attributes is None:
            return None
        return self.entity_description.attributes(self.coordinator.data)


class FirstEnergyTariffSensor(CoordinatorEntity[FirstEnergyCoordinator], SensorEntity):
    """The tariff at this moment, updated as the clock crosses into a new rate.

    Rather than ticking every minute, each update schedules the next one
    for when the rate next changes, or local midnight, whichever is
    sooner; midnight is when a plan starts or ends. The plan's times are
    the meter's local time, which isn't necessarily Home Assistant's.

    Worked out here from the plans the coordinator keeps, not from the last
    poll, so it carries on through polls that fail.
    """

    entity_description: FirstEnergyTariffSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: FirstEnergyCoordinator,
        description: FirstEnergyTariffSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.account.account_id}_{description.key}"
        self._attr_device_info = _device_info(coordinator)
        self._unsub_change: CALLBACK_TYPE | None = None

    def _now(self) -> datetime:
        tz = ZoneInfo(self.coordinator.data.service_point.timezone_name)
        return dt_util.now(tz)

    def _current(self) -> Tariff:
        now = self._now()
        plan = _current_plan(self.coordinator.plans, now.date())
        return Tariff(plan, plan.rate_at(now) if plan else None, self.coordinator.include_gst)

    @property
    def available(self) -> bool:
        """Whether the last poll worked does not matter here.

        The plans it reads outlast a failed poll. Going unavailable instead
        froze anything costing energy by this price until a poll next
        worked, which then charged everything used in between at the rate
        in force by then.
        """
        return True

    @property
    def native_value(self) -> Decimal | date | str | None:
        return self.entity_description.value(self._current())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.entity_description.attributes(self._current())

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_change)
        self._schedule_change()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_change()
        super()._handle_coordinator_update()

    @callback
    def _cancel_change(self) -> None:
        if self._unsub_change is not None:
            self._unsub_change()
            self._unsub_change = None

    @callback
    def _schedule_change(self) -> None:
        self._cancel_change()
        now = self._now()
        midnight = datetime.combine(
            now.date() + timedelta(days=1), datetime.min.time(), tzinfo=now.tzinfo)
        plan = plan_on(self.coordinator.plans, now.date())
        change = plan.next_change(now) if plan else None
        self._unsub_change = async_track_point_in_time(
            self.hass, self._changed, min(change, midnight) if change else midnight)

    @callback
    def _changed(self, _now: datetime) -> None:
        self._unsub_change = None
        self._schedule_change()
        self.async_write_ha_state()


class ElrSensor(CoordinatorEntity[ElrCoordinator], SensorEntity):
    """A sensor of an account on the EL Retail platform."""

    entity_description: ElrSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ElrCoordinator,
        description: ElrSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.unique_id_prefix}_{description.key}"
        number = coordinator.account.account_number
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.unique_id_prefix)},
            name=f"1st Energy {number}",
            manufacturer="1st Energy",
            model="EL Retail",
            configuration_url=EL_RETAIL_PORTAL,
        )

    @property
    def available(self) -> bool:
        return self.entity_description.from_setup or super().available

    @property
    def native_value(self) -> Decimal | date | float | str | None:
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attributes is None:
            return None
        return self.entity_description.attributes(self.coordinator.data)
