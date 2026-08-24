"""Sensors: what the site is doing, and what each load is doing.

Every number here is read from the coordinator's last snapshot. The one thing
worth insisting on is `surplus`: it returns `None` -- and therefore shows as
`unknown` -- when the meter cannot measure an export. That is not a gap to be
filled with a zero. Zero and "unmeasurable" are the two states a clamped meter
produces, they mean opposite things, and a dashboard that shows 0 W of surplus
while the sun is out is how somebody spends an afternoon debugging a working
installation.
"""

from __future__ import annotations

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfPower, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import SurplusConfigEntry
from .const import LOAD_STATES, STATUSES
from .coordinator import SurplusCoordinator
from .entity import HubEntity, LoadEntity
from .models import LoadConfig


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SurplusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [
            SurplusSensor(coordinator),
            AllocatedPowerSensor(coordinator),
            GridPowerSensor(coordinator),
            StatusSensor(coordinator),
            LastDecisionSensor(coordinator),
        ]
    )
    for load in coordinator.loads.values():
        # config_subentry_id is what attaches these entities to the load's own
        # device instead of the site's. Without it Home Assistant refuses to
        # link the device to the subentry, and every load's sensors pile up on
        # a single device.
        async_add_entities(
            [
                LoadStateSensor(coordinator, load),
                LearnedPowerSensor(coordinator, load),
                OnTimeTodaySensor(coordinator, load),
            ],
            config_subentry_id=load.subentry_id,
        )


class _PowerSensor(HubEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0


class SurplusSensor(_PowerSensor):
    """Watts available to be spent, or `unknown` when that cannot be known."""

    def __init__(self, coordinator: SurplusCoordinator) -> None:
        super().__init__(coordinator, "surplus")

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.surplus if self.coordinator.data else None

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        if data is None:
            return {}
        return {
            "measurable": self.coordinator.surplus_is_measurable,
            "headroom": data.headroom,
            "pv_power": data.pv_power,
            "battery_soc": data.battery_soc,
            "battery_power": data.battery_power,
        }


class AllocatedPowerSensor(_PowerSensor):
    """Watts committed to the loads this integration considers running."""

    def __init__(self, coordinator: SurplusCoordinator) -> None:
        super().__init__(coordinator, "allocated_power")

    @property
    def native_value(self) -> float | None:
        return (
            round(self.coordinator.data.allocated_power, 1)
            if self.coordinator.data
            else None
        )


class GridPowerSensor(_PowerSensor):
    """The grid meter, smoothed and normalised: positive imports, negative exports.

    Worth its own sensor even when the source meter already has one: this is
    the number the engine actually reasons about, after the convention has been
    applied and the smoothing window averaged. Comparing it with the raw
    reading -- kept in an attribute -- is the fastest way to find out that the
    convention was set the wrong way round.
    """

    def __init__(self, coordinator: SurplusCoordinator) -> None:
        super().__init__(coordinator, "grid_power")

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        return round(data.grid_power, 1) if data and data.grid_power is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        if data is None:
            return {}
        return {
            "raw": data.grid_raw,
            "convention": self.coordinator.grid_convention,
            "setpoint": self.coordinator.grid_setpoint,
            "shed_trigger": self.coordinator.grid_setpoint
            + self.coordinator.shed_threshold,
        }


class StatusSensor(HubEntity, SensorEntity):
    """What the loop is doing right now, in one word."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATUSES

    def __init__(self, coordinator: SurplusCoordinator) -> None:
        super().__init__(coordinator, "status")

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.status if self.coordinator.data else None

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        if data is None:
            return {}
        return {
            "mode": data.mode,
            "dry_run": data.dry_run,
            "add_streak": data.add_streak,
            "add_debounce": self.coordinator.add_debounce,
            "shed_streak": data.shed_streak,
            "shed_debounce": self.coordinator.shed_debounce,
            "price": data.price,
        }


class LastDecisionSensor(HubEntity, SensorEntity):
    """One sentence saying what the last cycle decided and why.

    A diagnostic entity, and the single most useful one while setting the
    integration up: in dry-run it is the only visible output of the engine, and
    it is what tells you the loop wanted to start a miner four minutes before
    you wondered why it did not.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: SurplusCoordinator) -> None:
        super().__init__(coordinator, "last_decision")

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data
        if data is None:
            return None
        # A state is capped at 255 characters by Home Assistant; a decision
        # naming a long-titled load could reach it.
        return data.last_decision[:255]


class LoadStateSensor(LoadEntity, SensorEntity):
    """Where this load stands: running, held back, or out of scope."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = LOAD_STATES

    def __init__(self, coordinator: SurplusCoordinator, load: LoadConfig) -> None:
        super().__init__(coordinator, load, "state")

    @property
    def native_value(self) -> str | None:
        report = self.report
        return report.state if report else None

    @property
    def extra_state_attributes(self) -> dict:
        report = self.report
        if report is None:
            return {}
        return {
            "is_on": report.is_on,
            "priority": report.priority,
            "estimated_power": report.estimated_power,
            "measured_power": report.measured_power,
            "power_limit": report.power_limit,
            "break_even_price": report.value,
            "deep_off": report.deep_off,
            "warming_up": report.warming_up,
            "reason": report.reason,
        }


class LearnedPowerSensor(LoadEntity, SensorEntity):
    """What this load was last measured to draw.

    Distinct from the wattmeter on purpose: a wattmeter says what the machine
    draws *now*, which is zero while it is stopped. This says what it will draw
    once started, which is the number the allocator needs when deciding whether
    to start it.
    """

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: SurplusCoordinator, load: LoadConfig) -> None:
        super().__init__(coordinator, load, "learned_power")

    @property
    def native_value(self) -> float | None:
        report = self.report
        return report.learned_power if report else None

    @property
    def extra_state_attributes(self) -> dict:
        report = self.report
        if report is None:
            return {}
        # When nothing has been learned yet, this is what the engine is using
        # instead -- and saying so avoids the "why is learned_power empty and
        # yet it started the miner" question.
        return {"in_use": report.estimated_power}


class OnTimeTodaySensor(LoadEntity, RestoreSensor):
    """Minutes this load has run since local midnight.

    `TOTAL_INCREASING` rather than `TOTAL`, so that the midnight reset is read
    by the statistics engine as a reset and not as a machine that ran for
    minus four hundred minutes.

    The value is restored across restarts, but only if the restored state is
    from today: Home Assistant restarting at 00:30 would otherwise carry
    yesterday's total into the new day, and the reset that already happened
    inside the coordinator would be undone by the sensor.
    """

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: SurplusCoordinator, load: LoadConfig) -> None:
        super().__init__(coordinator, load, "on_time_today")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is None:
            return
        if dt_util.as_local(last_state.last_updated).date() != dt_util.now().date():
            return
        try:
            minutes = float(last_state.state)
        except (TypeError, ValueError):
            return
        self.coordinator.restore_runtime_today(self.subentry_id, minutes * 60.0)
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        report = self.report
        return round(report.runtime_today / 60.0, 1) if report else None
