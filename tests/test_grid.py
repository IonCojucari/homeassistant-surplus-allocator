"""Reading the meter, and deciding what "surplus" means on it.

These tests exist because the same physical situation -- the sun covering the
whole house -- produces three completely different numbers depending on which
meter is installed, and because on one of those three meters it produces no
number at all. Getting this layer wrong does not cause a crash; it causes a
solar installation to be quietly ignored all summer.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from custom_components.surplus_allocator.const import (
    CONF_BATTERY_MIN_SOC,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_EXPORT_ENTITY,
    CONF_GRID_CONVENTION,
    CONF_PV_ENTITIES,
    CONF_SMOOTHING,
    GRID_IMPORT_ONLY,
    GRID_SIGNED,
    GRID_SIGNED_INVERTED,
)

from .conftest import make_entry, make_load


def watts(hass: HomeAssistant, entity_id: str, value) -> None:
    hass.states.async_set(entity_id, value, {"unit_of_measurement": "W"})


async def run_cycle(coordinator) -> None:
    """One control cycle, with the result left in `coordinator.data`."""
    await coordinator.async_refresh()


class TestMeterConventions:
    """Positive is import, negative is export -- everywhere but here."""

    async def test_signed_meter_is_taken_as_is(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        coordinator = coordinator_factory(
            make_entry(**{CONF_GRID_CONVENTION: GRID_SIGNED, CONF_SMOOTHING: 1})
        )
        watts(hass, "sensor.grid", "-900")
        await run_cycle(coordinator)
        assert coordinator.data.grid_power == -900.0
        assert coordinator.data.surplus == 900.0

    async def test_inverted_meter_is_flipped(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        """Some inverters call export positive. Same site, opposite sign."""
        coordinator = coordinator_factory(
            make_entry(
                **{CONF_GRID_CONVENTION: GRID_SIGNED_INVERTED, CONF_SMOOTHING: 1}
            )
        )
        watts(hass, "sensor.grid", "900")
        await run_cycle(coordinator)
        assert coordinator.data.grid_power == -900.0
        assert coordinator.data.surplus == 900.0

    async def test_import_only_meter_clamps_a_stray_negative(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        """A Linky cannot export. A -3 W blip is noise, not a surplus."""
        coordinator = coordinator_factory(
            make_entry(**{CONF_GRID_CONVENTION: GRID_IMPORT_ONLY, CONF_SMOOTHING: 1})
        )
        watts(hass, "sensor.grid", "-3")
        await run_cycle(coordinator)
        assert coordinator.data.grid_power == 0.0

    async def test_import_only_cannot_know_the_surplus(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        """The heart of the Linky problem.

        Zero import and a roof full of sun read exactly the same as zero import
        at midnight. The surplus must be reported as unknown, because reporting
        it as zero is what would make the escalation strategy pointless.
        """
        coordinator = coordinator_factory(
            make_entry(**{CONF_GRID_CONVENTION: GRID_IMPORT_ONLY, CONF_SMOOTHING: 1})
        )
        watts(hass, "sensor.grid", "0")
        await run_cycle(coordinator)
        assert coordinator.data.surplus is None
        assert coordinator.data.surplus_known is False

    async def test_an_export_sensor_rescues_the_clamped_meter(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        """Two positive sensors are as good as one signed one."""
        coordinator = coordinator_factory(
            make_entry(
                **{
                    CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
                    CONF_EXPORT_ENTITY: "sensor.export",
                    CONF_SMOOTHING: 1,
                }
            )
        )
        watts(hass, "sensor.grid", "0")
        watts(hass, "sensor.export", "750")
        await run_cycle(coordinator)
        assert coordinator.surplus_is_measurable is True
        assert coordinator.data.grid_power == -750.0
        assert coordinator.data.surplus == 750.0

    async def test_unreadable_meter_yields_no_signal(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        """Degrade, do not disappear: the integration still reports why."""
        coordinator = coordinator_factory(make_entry(**{CONF_SMOOTHING: 1}))
        hass.states.async_set("sensor.grid", "unavailable")
        await run_cycle(coordinator)
        assert coordinator.data.grid_power is None
        assert coordinator.last_update_success is True


class TestSmoothing:
    """A control loop reacting to one sample of a noisy meter is an oscillator."""

    async def test_grid_power_is_a_moving_average(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        coordinator = coordinator_factory(make_entry(**{CONF_SMOOTHING: 4}))
        for value in (100, 200, 300, 400):
            watts(hass, "sensor.grid", str(value))
            await run_cycle(coordinator)
        assert coordinator.data.grid_power == pytest.approx(250.0)

    async def test_the_window_slides(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        coordinator = coordinator_factory(make_entry(**{CONF_SMOOTHING: 2}))
        for value in (100, 200, 300):
            watts(hass, "sensor.grid", str(value))
            await run_cycle(coordinator)
        assert coordinator.data.grid_power == pytest.approx(250.0)


class TestBattery:
    """The trap that catches everybody with a battery exactly once."""

    async def test_charging_power_is_added_back_above_the_minimum_soc(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        """A battery charging at 2 kW hides 2 kW of surplus behind a flat meter.

        Those watts exist and are being spent on the battery; above the
        configured state of charge the loads are allowed to outbid it.
        """
        coordinator = coordinator_factory(
            make_entry(
                **{
                    CONF_SMOOTHING: 1,
                    CONF_BATTERY_SOC_ENTITY: "sensor.soc",
                    CONF_BATTERY_POWER_ENTITY: "sensor.batt",
                    CONF_BATTERY_MIN_SOC: 80.0,
                }
            )
        )
        watts(hass, "sensor.grid", "0")
        hass.states.async_set("sensor.soc", "95")
        watts(hass, "sensor.batt", "2000")
        await run_cycle(coordinator)
        assert coordinator.data.surplus == pytest.approx(2000.0)

    async def test_a_discharging_battery_is_not_a_surplus(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        """Allocating a discharge would spend the battery's own energy on a miner."""
        coordinator = coordinator_factory(
            make_entry(
                **{
                    CONF_SMOOTHING: 1,
                    CONF_BATTERY_SOC_ENTITY: "sensor.soc",
                    CONF_BATTERY_POWER_ENTITY: "sensor.batt",
                    CONF_BATTERY_MIN_SOC: 80.0,
                }
            )
        )
        watts(hass, "sensor.grid", "-500")
        hass.states.async_set("sensor.soc", "95")
        watts(hass, "sensor.batt", "-1200")
        await run_cycle(coordinator)
        assert coordinator.data.surplus == pytest.approx(500.0)

    async def test_below_the_minimum_soc_the_battery_keeps_the_surplus(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        coordinator = coordinator_factory(
            make_entry(
                **{
                    CONF_SMOOTHING: 1,
                    CONF_BATTERY_SOC_ENTITY: "sensor.soc",
                    CONF_BATTERY_POWER_ENTITY: "sensor.batt",
                    CONF_BATTERY_MIN_SOC: 80.0,
                }
            )
        )
        watts(hass, "sensor.grid", "-1500")
        hass.states.async_set("sensor.soc", "42")
        watts(hass, "sensor.batt", "1500")
        await run_cycle(coordinator)
        assert coordinator.data.surplus == 0.0


class TestHeadroom:
    """What may still be spent when the meter refuses to say."""

    async def test_a_measurable_surplus_is_the_headroom(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        coordinator = coordinator_factory(make_entry(**{CONF_SMOOTHING: 1}))
        watts(hass, "sensor.grid", "-600")
        await run_cycle(coordinator)
        assert coordinator.data.headroom == pytest.approx(600.0)

    async def test_without_a_surplus_production_is_the_optimistic_bound(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        """Knowingly over-estimated.

        It ignores the house's own base load, so it is too high -- but the
        escalation loop spends it one load at a time and sheds after two bad
        cycles. An optimistic bound costs a short spike; a pessimistic one
        costs the whole afternoon's harvest.
        """
        coordinator = coordinator_factory(
            make_entry(
                **{
                    CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
                    CONF_PV_ENTITIES: ["sensor.pv"],
                    CONF_SMOOTHING: 1,
                },
                loads=[make_load(name="Miner", run_switch="switch.miner")],
            )
        )
        watts(hass, "sensor.grid", "0")
        watts(hass, "sensor.pv", "1445")
        hass.states.async_set("switch.miner", "off")
        await run_cycle(coordinator)
        assert coordinator.data.surplus is None
        assert coordinator.data.headroom == pytest.approx(1445.0)

    async def test_headroom_is_net_of_what_is_already_running(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        coordinator = coordinator_factory(
            make_entry(
                **{
                    CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
                    CONF_PV_ENTITIES: ["sensor.pv"],
                    CONF_SMOOTHING: 1,
                },
                loads=[
                    make_load(
                        name="Miner", run_switch="switch.miner", nominal_power=200.0
                    )
                ],
            )
        )
        watts(hass, "sensor.grid", "0")
        watts(hass, "sensor.pv", "1000")
        hass.states.async_set("switch.miner", "on")
        await run_cycle(coordinator)
        assert coordinator.data.allocated_power == pytest.approx(200.0)
        assert coordinator.data.headroom == pytest.approx(800.0)

    async def test_no_meter_and_no_production_means_no_headroom(
        self, hass: HomeAssistant, coordinator_factory
    ) -> None:
        coordinator = coordinator_factory(
            make_entry(**{CONF_GRID_CONVENTION: GRID_IMPORT_ONLY, CONF_SMOOTHING: 1})
        )
        watts(hass, "sensor.grid", "0")
        await run_cycle(coordinator)
        assert coordinator.data.headroom is None
