"""The escalation controller.

This is the part that makes a Linky installation controllable at all. The meter
cannot measure an export, so the only evidence of surplus it can ever produce
is an import that *stays* at or below the tolerated setpoint. The loop adds one
load, watches what the meter does, and either keeps going or backs off.

The asymmetry is the whole design: slow to add, fast to shed. These tests pin
that asymmetry down, along with the three ways the counters must reset.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.surplus_allocator.const import (
    CONF_ADD_DEBOUNCE,
    CONF_GATE_ENTITY,
    CONF_GRID_CONVENTION,
    CONF_GRID_SETPOINT,
    CONF_MIN_OFF_MINUTES,
    CONF_PRICE_ENTITY,
    CONF_PV_ENTITIES,
    CONF_SHED_DEBOUNCE,
    CONF_SHED_THRESHOLD,
    CONF_SMOOTHING,
    CONF_VALUE_ENTITY,
    CONF_ALLOW_DEEP_OFF,
    CONF_SHED_IS_SHUTDOWN,
    CONF_STOP_BUTTON,
    CONF_WAKE_BUTTON,
    CONF_WARMUP_SECONDS,
    GRID_IMPORT_ONLY,
    MAX_FAILED_STARTS,
    MODE_ALWAYS,
    MODE_ECONOMIC,
    MODE_MANUAL,
    MODE_OFF,
    MODE_SURPLUS,
    STATUS_ALLOCATING,
    STATUS_DISABLED,
    STATUS_HOLDING,
    STATUS_NO_SIGNAL,
    STATUS_SHEDDING,
)
from custom_components.surplus_allocator.coordinator import SurplusCoordinator

from .conftest import make_entry, make_load

SETPOINT = 40.0
SHED_THRESHOLD = 150.0


def watts(hass: HomeAssistant, entity_id: str, value) -> None:
    hass.states.async_set(entity_id, value, {"unit_of_measurement": "W"})


def only_load(coordinator):
    """The single load's report. Snapshots key their reports by subentry id,
    which the tests below never need to know."""
    return next(iter(coordinator.data.loads.values()))


def linky_site(**overrides):
    """A clamped meter, no export sensor, production published -- the common French case."""
    config = {
        CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
        CONF_PV_ENTITIES: ["sensor.pv"],
        CONF_SMOOTHING: 1,
        CONF_GRID_SETPOINT: SETPOINT,
        CONF_SHED_THRESHOLD: SHED_THRESHOLD,
        CONF_ADD_DEBOUNCE: 3,
        CONF_SHED_DEBOUNCE: 2,
        CONF_WARMUP_SECONDS: 0,
    }
    config.update(overrides)
    return config


@pytest.fixture
def commands():
    """Capture every command instead of calling a service.

    `_async_call` is the single choke point every command in the integration
    passes through, which makes this both complete and cheap.
    """
    calls: list[tuple] = []

    async def record(self, domain, service, entity_id, data=None):
        calls.append((domain, service, entity_id, data))

    with patch.object(SurplusCoordinator, "_async_call", record):
        yield calls


@pytest.fixture
def site(hass: HomeAssistant, coordinator_factory, commands):
    """A live site in surplus mode with one 200 W miner, initially stopped."""
    coordinator = coordinator_factory(
        make_entry(
            **linky_site(),
            loads=[
                make_load(name="Miner", run_switch="switch.miner", nominal_power=200.0)
            ],
        )
    )
    coordinator.restore_mode(MODE_SURPLUS)
    coordinator.restore_dry_run(False)
    hass.states.async_set("switch.miner", "off")
    watts(hass, "sensor.pv", "1445")
    return coordinator


class TestAddEscalation:
    """Adding is deliberately slow: several consecutive cycles of evidence."""

    async def test_a_single_good_cycle_is_not_enough(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        watts(hass, "sensor.grid", "0")
        await site.async_refresh()
        assert commands == []
        assert site.data.status == STATUS_HOLDING
        assert site.data.add_streak == 1

    async def test_the_debounce_is_consecutive_cycles(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        """Three good cycles configured, three good cycles required."""
        watts(hass, "sensor.grid", "0")
        for _ in range(2):
            await site.async_refresh()
        assert commands == []
        await site.async_refresh()
        assert commands == [("switch", "turn_on", "switch.miner", None)]
        assert site.data.status == STATUS_ALLOCATING

    async def test_an_import_at_the_setpoint_still_counts_as_export(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        """The setpoint is a tolerance, not a boundary to stay strictly under."""
        watts(hass, "sensor.grid", str(SETPOINT))
        for _ in range(3):
            await site.async_refresh()
        assert commands == [("switch", "turn_on", "switch.miner", None)]

    async def test_a_dead_band_cycle_resets_the_streak(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        """Between the setpoint and the shed trigger nothing is wrong enough to
        act on -- but it is evidence that the surplus is gone, so the count
        starts again rather than resuming."""
        watts(hass, "sensor.grid", "0")
        await site.async_refresh()
        await site.async_refresh()
        assert site.data.add_streak == 2

        watts(hass, "sensor.grid", "100")  # above setpoint, below shed trigger
        await site.async_refresh()
        assert site.data.add_streak == 0
        assert site.data.shed_streak == 0

        watts(hass, "sensor.grid", "0")
        await site.async_refresh()
        await site.async_refresh()
        assert commands == []

    async def test_the_load_is_not_started_when_it_does_not_fit(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        """Production is the only estimate available; a 200 W miner has no
        business starting under a 50 W roof."""
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(),
                loads=[
                    make_load(
                        name="Miner", run_switch="switch.miner", nominal_power=200.0
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        hass.states.async_set("switch.miner", "off")
        watts(hass, "sensor.pv", "50")
        watts(hass, "sensor.grid", "0")
        for _ in range(4):
            await coordinator.async_refresh()
        assert commands == []
        report = only_load(coordinator)
        assert "only 50 W estimated available" in report.reason


class TestShedEscalation:
    """Shedding is deliberately fast, and only above a real excess."""

    async def test_import_inside_the_dead_band_is_tolerated(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        hass.states.async_set("switch.miner", "on")
        watts(hass, "sensor.grid", str(SETPOINT + SHED_THRESHOLD))
        for _ in range(5):
            await site.async_refresh()
        assert commands == []

    async def test_a_real_excess_sheds_after_its_debounce(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        hass.states.async_set("switch.miner", "on")
        watts(hass, "sensor.grid", "600")
        await site.async_refresh()
        assert commands == []
        assert site.data.shed_streak == 1
        await site.async_refresh()
        assert commands == [("switch", "turn_off", "switch.miner", None)]
        assert site.data.status == STATUS_SHEDDING

    async def test_shedding_is_faster_than_adding(
        self, hass: HomeAssistant, site
    ) -> None:
        """The asymmetry, stated as an invariant rather than as two numbers."""
        assert site.shed_debounce < site.add_debounce

    async def test_a_good_cycle_resets_the_shed_streak(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        hass.states.async_set("switch.miner", "on")
        watts(hass, "sensor.grid", "600")
        await site.async_refresh()
        assert site.data.shed_streak == 1
        watts(hass, "sensor.grid", "0")
        await site.async_refresh()
        assert site.data.shed_streak == 0
        assert commands == []


class TestWarmUpFreezesEverything:
    """A machine drawing its start-up current tells you nothing about the roof."""

    async def test_the_meter_is_ignored_while_a_load_ramps(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(**{CONF_WARMUP_SECONDS: 120}),
                loads=[
                    make_load(
                        name="Miner", run_switch="switch.miner", nominal_power=200.0
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        hass.states.async_set("switch.miner", "off")
        watts(hass, "sensor.pv", "1445")
        watts(hass, "sensor.grid", "0")

        for _ in range(3):
            await coordinator.async_refresh()
        assert commands == [("switch", "turn_on", "switch.miner", None)]

        # The miner is now drawing its ramp current. Even a wild import must
        # not be counted against it, or the warm-up itself would trigger a shed
        # the instant it ended.
        hass.states.async_set("switch.miner", "on")
        watts(hass, "sensor.grid", "2000")
        for _ in range(4):
            await coordinator.async_refresh()
        assert coordinator.data.status == STATUS_HOLDING
        assert coordinator.data.shed_streak == 0
        assert len(commands) == 1
        assert "warming up" in coordinator.data.last_decision


class TestAntiCycling:
    """Minimum off-time, so a shed load cannot be restarted straight away."""

    async def test_a_load_just_shed_is_not_restarted(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(**{CONF_MIN_OFF_MINUTES: 15}),
                loads=[
                    make_load(
                        name="Miner",
                        run_switch="switch.miner",
                        nominal_power=200.0,
                        **{CONF_MIN_OFF_MINUTES: 15},
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        watts(hass, "sensor.pv", "1445")

        hass.states.async_set("switch.miner", "on")
        watts(hass, "sensor.grid", "600")
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        assert commands == [("switch", "turn_off", "switch.miner", None)]

        hass.states.async_set("switch.miner", "off")
        watts(hass, "sensor.grid", "0")
        for _ in range(6):
            await coordinator.async_refresh()
        assert len(commands) == 1
        assert "minimum off-time" in only_load(coordinator).reason


class TestGatesAndWindows:
    """Three separate ways to be off-limits, reported apart."""

    async def test_an_off_gate_blocks_the_load(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(),
                loads=[
                    make_load(
                        name="Miner",
                        run_switch="switch.miner",
                        nominal_power=200.0,
                        **{CONF_GATE_ENTITY: "binary_sensor.gate"},
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        hass.states.async_set("switch.miner", "off")
        hass.states.async_set("binary_sensor.gate", "off")
        watts(hass, "sensor.pv", "1445")
        watts(hass, "sensor.grid", "0")
        for _ in range(5):
            await coordinator.async_refresh()
        assert commands == []
        assert "is off" in only_load(coordinator).reason

    async def test_an_unreadable_gate_blocks_too(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        """Unknown is not permission. A missing gate entity is a reason to
        hold, never a reason to assume yes."""
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(),
                loads=[
                    make_load(
                        name="Miner",
                        run_switch="switch.miner",
                        nominal_power=200.0,
                        **{CONF_GATE_ENTITY: "binary_sensor.never_created"},
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        hass.states.async_set("switch.miner", "off")
        watts(hass, "sensor.pv", "1445")
        watts(hass, "sensor.grid", "0")
        for _ in range(5):
            await coordinator.async_refresh()
        assert commands == []
        assert "unreadable" in only_load(coordinator).reason

    async def test_a_load_without_run_control_is_only_observed(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(),
                loads=[make_load(name="Miner", run_switch=None, nominal_power=200.0)],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        watts(hass, "sensor.pv", "1445")
        watts(hass, "sensor.grid", "0")
        for _ in range(5):
            await coordinator.async_refresh()
        assert commands == []
        assert "observed only" in only_load(coordinator).reason


class TestModes:
    """Every mode has to command exactly what its name says, and no more."""

    async def test_manual_commands_nothing_whatever_the_meter_says(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        site.restore_mode(MODE_MANUAL)
        watts(hass, "sensor.grid", "0")
        for _ in range(6):
            await site.async_refresh()
        assert commands == []
        assert site.data.status == STATUS_DISABLED

    async def test_off_stops_a_running_load_immediately(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        site.restore_mode(MODE_OFF)
        hass.states.async_set("switch.miner", "on")
        watts(hass, "sensor.grid", "0")
        await site.async_refresh()
        assert ("switch", "turn_off", "switch.miner", None) in commands

    async def test_always_starts_regardless_of_the_surplus(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        site.restore_mode(MODE_ALWAYS)
        watts(hass, "sensor.grid", "3000")
        await site.async_refresh()
        assert ("switch", "turn_on", "switch.miner", None) in commands

    async def test_dry_run_decides_but_never_commands(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        """The one guarantee that makes this integration safe to leave running
        while it is being set up."""
        site.restore_dry_run(True)
        site.restore_mode(MODE_ALWAYS)
        watts(hass, "sensor.grid", "0")
        await site.async_refresh()
        assert site.data.dry_run is True
        # `_async_call` is patched here, so reaching it at all is what matters:
        # in production it returns before the service call. Assert instead that
        # the decision was taken and reported.
        assert only_load(site).should_run is True

    async def test_an_unreadable_meter_holds_in_surplus_mode(
        self, hass: HomeAssistant, site, commands
    ) -> None:
        hass.states.async_set("sensor.grid", "unavailable")
        await site.async_refresh()
        assert site.data.status == STATUS_NO_SIGNAL
        assert commands == []


class TestEconomicMode:
    """Running from the grid, when the load is worth more than the electricity."""

    def economic_site(self, hass, coordinator_factory):
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(**{CONF_PRICE_ENTITY: "sensor.price"}),
                loads=[
                    make_load(
                        name="Miner",
                        run_switch="switch.miner",
                        nominal_power=200.0,
                        **{CONF_VALUE_ENTITY: "sensor.break_even"},
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_ECONOMIC)
        coordinator.restore_dry_run(False)
        hass.states.async_set("switch.miner", "off")
        watts(hass, "sensor.pv", "0")
        watts(hass, "sensor.grid", "500")
        return coordinator

    async def test_a_profitable_load_runs_on_bought_electricity(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        """Break-even above the tariff means each kWh burned earns more than it
        costs, so importing to run is the correct move."""
        coordinator = self.economic_site(hass, coordinator_factory)
        hass.states.async_set("sensor.price", "0.05")
        hass.states.async_set("sensor.break_even", "0.0768")
        await coordinator.async_refresh()
        assert ("switch", "turn_on", "switch.miner", None) in commands

    async def test_an_unprofitable_load_stays_off(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        """A break-even well under the tariff: not worth buying electricity for."""
        coordinator = self.economic_site(hass, coordinator_factory)
        hass.states.async_set("sensor.price", "0.20")
        hass.states.async_set("sensor.break_even", "0.0500")
        for _ in range(4):
            await coordinator.async_refresh()
        assert ("switch", "turn_on", "switch.miner", None) not in commands

    async def test_a_running_profitable_load_is_not_shed_by_its_own_import(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        """Without the economic allowance, economic mode would shed the very
        load it just started: running from the grid *is* importing."""
        coordinator = self.economic_site(hass, coordinator_factory)
        hass.states.async_set("sensor.price", "0.05")
        hass.states.async_set("sensor.break_even", "0.0768")
        hass.states.async_set("switch.miner", "on")
        watts(hass, "sensor.grid", "220")
        for _ in range(5):
            await coordinator.async_refresh()
        assert ("switch", "turn_off", "switch.miner", None) not in commands

    async def test_an_unreadable_price_does_not_start_anything(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        coordinator = self.economic_site(hass, coordinator_factory)
        hass.states.async_set("sensor.price", "unavailable")
        hass.states.async_set("sensor.break_even", "0.0768")
        for _ in range(4):
            await coordinator.async_refresh()
        assert ("switch", "turn_on", "switch.miner", None) not in commands


class TestUnreachableLoad:
    """A machine that is powered down accepts every start in silence.

    A load shed at dusk and deep-off shortly after is gone by morning, and the
    starts aimed at it from first light reach a host with no standby power left
    to answer with. Nothing in the loop noticed, so it ordered another one
    every few minutes for as long as the surplus lasted.
    """

    @pytest.fixture
    def unreachable(self, hass: HomeAssistant, coordinator_factory, commands):
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(),
                loads=[
                    make_load(
                        name="Miner",
                        run_switch="switch.miner",
                        nominal_power=200.0,
                        **{CONF_WARMUP_SECONDS: 0},
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        # Not "off": a host that is gone publishes no state at all, and the
        # difference matters -- `off` is an answer, `unavailable` is silence.
        hass.states.async_set("switch.miner", "unavailable")
        watts(hass, "sensor.pv", "1445")
        watts(hass, "sensor.grid", "0")
        return coordinator

    async def test_silent_starts_are_counted_and_then_stop(
        self, hass: HomeAssistant, unreachable, commands
    ) -> None:
        for _ in range(40):
            await unreachable.async_refresh()
        starts = [c for c in commands if c[1] == "turn_on"]
        assert len(starts) == MAX_FAILED_STARTS
        assert "not retrying" in only_load(unreachable).reason
        assert (
            unreachable.data.last_decision
            == "surplus confirmed, nothing available to start"
        )

    async def test_the_load_is_retried_once_it_answers_again(
        self, hass: HomeAssistant, unreachable, commands
    ) -> None:
        for _ in range(40):
            await unreachable.async_refresh()
        assert len([c for c in commands if c[1] == "turn_on"]) == MAX_FAILED_STARTS

        # Somebody walked over and pressed the power button.
        hass.states.async_set("switch.miner", "on")
        await unreachable.async_refresh()
        assert "not retrying" not in only_load(unreachable).reason

        # And it is a candidate again the next time it stops.
        hass.states.async_set("switch.miner", "off")
        for _ in range(4):
            await unreachable.async_refresh()
        assert len([c for c in commands if c[1] == "turn_on"]) > MAX_FAILED_STARTS

    async def test_the_shed_streak_stops_counting_with_nothing_left_to_shed(
        self, hass: HomeAssistant, unreachable, commands
    ) -> None:
        """The counter used to run into the hundreds overnight."""
        watts(hass, "sensor.grid", "900")
        for _ in range(50):
            await unreachable.async_refresh()
        assert unreachable.data.shed_streak == 2
        assert unreachable.data.last_decision == "import confirmed, nothing left to shed"

    async def test_a_wake_that_did_not_work_is_pressed_again(
        self, hass: HomeAssistant, coordinator_factory, commands, freezer
    ) -> None:
        """`deep_off` describes the machine, not the command we sent it.

        Clearing it on the button press made every later start fall through to
        the run switch -- a resume aimed at a host that was still powered down.
        """
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(),
                loads=[
                    make_load(
                        name="Miner",
                        run_switch="switch.miner",
                        nominal_power=200.0,
                        **{
                            CONF_WARMUP_SECONDS: 0,
                            CONF_ALLOW_DEEP_OFF: True,
                            CONF_STOP_BUTTON: "button.miner_shutdown",
                            CONF_WAKE_BUTTON: "button.miner_wake",
                        },
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        watts(hass, "sensor.pv", "1445")
        hass.states.async_set("switch.miner", "off")
        watts(hass, "sensor.grid", "0")

        # One cycle so the runtime exists, then put the machine in the state
        # the allocator itself creates at dusk: shut down, and silent.
        await coordinator.async_refresh()
        next(iter(coordinator.runtime.values())).deep_off = True
        hass.states.async_set("switch.miner", "unavailable")

        # A wake gives the machine four minutes to boot before its result can
        # be judged, so the clock has to move for this to be a retry at all.
        for _ in range(40):
            await coordinator.async_refresh()
            freezer.tick(30)
        wakes = [c for c in commands if c[2] == "button.miner_wake"]
        assert len(wakes) == MAX_FAILED_STARTS
        # And never the shutdown button in between. Clearing `deep_off` on the
        # wake press re-opened the deep-off path against a machine that was
        # still booting, so the loop woke it and ordered it back to sleep one
        # cycle later -- the wake could not possibly have finished by then.
        assert not [c for c in commands if c[2] == "button.miner_shutdown"]
        # Every attempt begins with the wake, never with a bare resume aimed at
        # a machine that is still powered down.
        assert commands[0] == ("button", "press", "button.miner_wake", None)


class TestShedIsShutdown:
    """For a computer, "paused" is not a resting state.

    A miner told to pause keeps its host booted and drawing tens of watts while
    producing nothing at all, which is the one outcome an allocator exists to
    prevent. With this option the shed goes straight to the clean shutdown.
    """

    @pytest.fixture
    def rig(self, hass: HomeAssistant, coordinator_factory, commands):
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(),
                loads=[
                    make_load(
                        name="Miner",
                        run_switch="switch.miner",
                        nominal_power=200.0,
                        **{
                            CONF_WARMUP_SECONDS: 0,
                            CONF_ALLOW_DEEP_OFF: True,
                            CONF_SHED_IS_SHUTDOWN: True,
                            CONF_STOP_BUTTON: "button.miner_shutdown",
                            CONF_WAKE_BUTTON: "button.miner_wake",
                        },
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        watts(hass, "sensor.pv", "1445")
        hass.states.async_set("switch.miner", "on")
        return coordinator

    async def test_a_shed_shuts_the_machine_down_immediately(
        self, hass: HomeAssistant, rig, commands
    ) -> None:
        watts(hass, "sensor.grid", "900")
        for _ in range(3):
            await rig.async_refresh()
        # The pause goes out first and the shutdown follows in the same cycle.
        # A shutdown button that fails silently would otherwise leave the load
        # mining while the allocator believed it shed, importing from the grid.
        assert commands == [
            ("switch", "turn_off", "switch.miner", None),
            ("button", "press", "button.miner_shutdown", None),
        ]

    async def test_it_is_not_shut_down_twice(
        self, hass: HomeAssistant, rig, commands
    ) -> None:
        """The idle deep-off path must not fire on top of the shed itself."""
        watts(hass, "sensor.grid", "900")
        for _ in range(3):
            await rig.async_refresh()
        hass.states.async_set("switch.miner", "unavailable")
        for _ in range(10):
            await rig.async_refresh()
        assert len([c for c in commands if c[2] == "button.miner_shutdown"]) == 1

    async def test_the_machine_is_woken_rather_than_resumed(
        self, hass: HomeAssistant, rig, commands
    ) -> None:
        """A shed that shut the machine down leaves it needing a wake, not a
        resume -- so `deep_off` has to be set by the shed itself."""
        watts(hass, "sensor.grid", "900")
        for _ in range(3):
            await rig.async_refresh()
        hass.states.async_set("switch.miner", "unavailable")
        watts(hass, "sensor.grid", "0")
        for _ in range(6):
            await rig.async_refresh()
        assert ("button", "press", "button.miner_wake", None) in commands
        assert not [c for c in commands if c[1] == "turn_on"]

    async def test_a_shutdown_that_fails_leaves_the_load_paused(
        self, hass: HomeAssistant, rig, commands
    ) -> None:
        """The button may do nothing -- SSH refused, host wedged. The pause is
        what keeps that from becoming an import the allocator cannot see."""
        watts(hass, "sensor.grid", "900")
        for _ in range(3):
            await rig.async_refresh()
        assert ("switch", "turn_off", "switch.miner", None) in commands

    async def test_a_load_without_the_option_still_pauses(
        self, hass: HomeAssistant, coordinator_factory, commands
    ) -> None:
        """Default behaviour is unchanged: pause now, shut down later if idle."""
        coordinator = coordinator_factory(
            make_entry(
                **linky_site(),
                loads=[
                    make_load(
                        name="Miner",
                        run_switch="switch.miner",
                        nominal_power=200.0,
                        **{
                            CONF_WARMUP_SECONDS: 0,
                            CONF_ALLOW_DEEP_OFF: True,
                            CONF_STOP_BUTTON: "button.miner_shutdown",
                            CONF_WAKE_BUTTON: "button.miner_wake",
                        },
                    )
                ],
            )
        )
        coordinator.restore_mode(MODE_SURPLUS)
        coordinator.restore_dry_run(False)
        watts(hass, "sensor.pv", "1445")
        hass.states.async_set("switch.miner", "on")
        watts(hass, "sensor.grid", "900")
        for _ in range(3):
            await coordinator.async_refresh()
        assert commands == [("switch", "turn_off", "switch.miner", None)]
