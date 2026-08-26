"""The control loop: read the site, decide, command, remember.

The hard problem this integration exists for is stated once, here, because
every design choice below follows from it.

A Linky read over the TIC publishes `puissance apparente` in VA and **clamps at
zero**. While the site exports, the meter reads 0 and keeps reading 0 whether
the surplus is 50 W or 3 kW. On the installation this was written for, that is
one to five hours a day. So there is no surplus to measure -- there is only a
surplus to *discover*, by consuming a little more and watching whether the
meter lifts off zero.

That turns an allocation problem into a search problem, and a search that
touches real hardware has to be biased:

* asymmetric. Adding a load is slow (`add_debounce` cycles of confirmed export
  before one addition), shedding is fast (`shed_debounce` cycles). Being wrong
  in the "add" direction costs an import spike and a start/stop cycle on a
  machine; being wrong in the "shed" direction costs a few watt-hours of
  harvest. The two errors are not comparable and the loop must not treat them
  as if they were.
* one move at a time. Exactly one load is added or shed per cycle, then the
  meter is given time to answer. Adding two loads at once makes the answer
  uninterpretable.
* blind during warm-up. A machine that has just been told to start is not yet
  drawing what it will draw. Reading the meter during that ramp and reacting to
  it is how you shed a load two seconds after starting it.
* self-measuring. The delta the meter shows across a start is worth far more
  than a nominal figure typed into a form, so it is kept and persisted.

When the meter *is* signed -- or when a separate export sensor is configured --
none of that guessing is needed: the surplus is a number, and the same loop
runs with a real headroom instead of an inferred one. The escalation machinery
stays in place anyway, because debouncing a cloud edge is just as necessary
when you can see it.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import date, datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ADD_DEBOUNCE,
    CONF_BATTERY_MIN_SOC,
    CONF_BATTERY_POWER_ENTITY,
    CONF_BATTERY_SOC_ENTITY,
    CONF_CONTROL_INTERVAL,
    CONF_EXPORT_ENTITY,
    CONF_GRID_CONVENTION,
    CONF_GRID_ENTITY,
    CONF_GRID_SETPOINT,
    CONF_LEARNED_POWER,
    CONF_PRICE_ENTITY,
    CONF_PV_ENTITIES,
    CONF_SHED_DEBOUNCE,
    CONF_SHED_THRESHOLD,
    CONF_SMOOTHING,
    DEFAULT_ADD_DEBOUNCE,
    DEFAULT_BATTERY_MIN_SOC,
    DEFAULT_CONTROL_INTERVAL,
    DEFAULT_GRID_SETPOINT,
    DEFAULT_MODE,
    DEFAULT_POWER_LIMIT_STEP,
    DEFAULT_SHED_DEBOUNCE,
    DEFAULT_SHED_THRESHOLD,
    DEFAULT_SMOOTHING,
    DOMAIN,
    GRID_IMPORT_ONLY,
    GRID_SIGNED,
    GRID_SIGNED_INVERTED,
    LEARN_PERSIST_DELTA,
    LOAD_BLOCKED,
    LOAD_LOCKED,
    LOAD_RUNNING,
    LOAD_STOPPED,
    LOAD_UNKNOWN,
    LOAD_UNMANAGED,
    MANUFACTURER,
    MAX_FAILED_STARTS,
    MIN_CONTROL_INTERVAL,
    MODE_ALWAYS,
    MODE_ECONOMIC,
    MODE_EXTERNAL,
    MODE_MANUAL,
    MODE_OFF,
    POWER_NOISE_FLOOR,
    SHUTDOWN_GRACE_SECONDS,
    RUNNING_POWER_FRACTION,
    STATUS_ALLOCATING,
    STATUS_DISABLED,
    STATUS_HOLDING,
    STATUS_IDLE,
    STATUS_NO_SIGNAL,
    STATUS_SHEDDING,
    SUBENTRY_TYPE_LOAD,
    WAKE_WARMUP_SECONDS,
)
from .helpers import (
    in_time_window,
    read_float,
    read_number_bounds,
    read_power,
    read_sum_power,
    read_truthy,
    snap_to_step,
)
from .models import AllocatorSnapshot, LoadConfig, LoadReport, LoadRuntime

_LOGGER = logging.getLogger(__name__)


class SurplusCoordinator(DataUpdateCoordinator[AllocatorSnapshot]):
    """One site: one grid meter, one set of loads, one decision per cycle."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.loads: dict[str, LoadConfig] = {}
        self.runtime: dict[str, LoadRuntime] = {}

        # Mode and dry-run are owned by the `select` and `switch` entities and
        # restored by them after a restart. Until they have been added, the
        # loop runs with the safe defaults -- manual, dry-run on -- which
        # command nothing. That is exactly what should happen during the
        # handful of seconds between the first refresh and the platforms being
        # set up.
        self.mode: str = DEFAULT_MODE
        self.dry_run: bool = True

        self._samples: deque[float] = deque(maxlen=max(1, self.smoothing))
        self._add_streak = 0
        self._shed_streak = 0
        self._last_cycle: datetime | None = None
        self._runtime_day: date = dt_util.now().date()
        self._last_decision = "waiting for the first cycle"
        # Set by __init__.py after setup, and compared there on every entry
        # update to tell a real configuration change from the coordinator
        # writing back a learned power.
        self.config_fingerprint: str = ""

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"Surplus allocator {entry.title}",
            update_interval=timedelta(seconds=self.control_interval),
        )

    # ------------------------------------------------------------------
    # Configuration
    #
    # Read through properties on every access rather than snapshotted in
    # __init__: the options flow rewrites the entry, and a value cached at
    # construction time is a setting that appears to be saved and does nothing.
    # ------------------------------------------------------------------

    @property
    def config(self) -> dict:
        """Entry data with the options flow's answers layered on top."""
        return {**self.entry.data, **self.entry.options}

    @property
    def grid_entity(self) -> str | None:
        return self.config.get(CONF_GRID_ENTITY) or None

    @property
    def grid_convention(self) -> str:
        return self.config.get(CONF_GRID_CONVENTION, GRID_SIGNED)

    @property
    def export_entity(self) -> str | None:
        return self.config.get(CONF_EXPORT_ENTITY) or None

    @property
    def pv_entities(self) -> list[str]:
        return list(self.config.get(CONF_PV_ENTITIES) or [])

    @property
    def battery_soc_entity(self) -> str | None:
        return self.config.get(CONF_BATTERY_SOC_ENTITY) or None

    @property
    def battery_power_entity(self) -> str | None:
        return self.config.get(CONF_BATTERY_POWER_ENTITY) or None

    @property
    def battery_min_soc(self) -> float:
        return float(
            self.config.get(CONF_BATTERY_MIN_SOC, DEFAULT_BATTERY_MIN_SOC) or 0
        )

    @property
    def grid_setpoint(self) -> float:
        return float(self.config.get(CONF_GRID_SETPOINT, DEFAULT_GRID_SETPOINT))

    @property
    def shed_threshold(self) -> float:
        return float(self.config.get(CONF_SHED_THRESHOLD, DEFAULT_SHED_THRESHOLD))

    @property
    def add_debounce(self) -> int:
        return max(1, int(self.config.get(CONF_ADD_DEBOUNCE, DEFAULT_ADD_DEBOUNCE)))

    @property
    def shed_debounce(self) -> int:
        return max(1, int(self.config.get(CONF_SHED_DEBOUNCE, DEFAULT_SHED_DEBOUNCE)))

    @property
    def smoothing(self) -> int:
        return max(1, int(self.config.get(CONF_SMOOTHING, DEFAULT_SMOOTHING)))

    @property
    def control_interval(self) -> int:
        """Seconds between cycles, floored.

        Clamped rather than trusted: an entry written before the minimum
        existed, or hand-edited, could carry 0 -- and an update_interval of
        zero makes every refresh permanently overdue, i.e. a loop that re-reads
        the whole site as fast as the event loop allows.
        """
        value = self.config.get(CONF_CONTROL_INTERVAL, DEFAULT_CONTROL_INTERVAL)
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = DEFAULT_CONTROL_INTERVAL
        return max(MIN_CONTROL_INTERVAL, value)

    @property
    def price_entity(self) -> str | None:
        return self.config.get(CONF_PRICE_ENTITY) or None

    @property
    def surplus_is_measurable(self) -> bool:
        """Can the surplus be read, or only inferred?

        A separate export sensor rescues the clamped-meter case entirely: many
        installations (Shelly 3EM, SMA, Kostal) publish import and export as
        two positive sensors, and two positive numbers are as good as one
        signed one.
        """
        return bool(self.export_entity) or self.grid_convention != GRID_IMPORT_ONLY

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.entry_id)},
            name=self.entry.title,
            manufacturer=MANUFACTURER,
            model="Surplus allocator",
            entry_type=None,
        )

    def load_device_info(self, load: LoadConfig) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, load.subentry_id)},
            name=load.name,
            manufacturer=MANUFACTURER,
            model="Controllable load",
            via_device=(DOMAIN, self.entry.entry_id),
        )

    # ------------------------------------------------------------------
    # Commands from the entities
    # ------------------------------------------------------------------

    async def async_set_mode(self, mode: str) -> None:
        self.mode = mode
        await self.async_request_refresh()

    async def async_set_dry_run(self, dry_run: bool) -> None:
        self.dry_run = dry_run
        await self.async_request_refresh()

    async def async_set_managed(self, subentry_id: str, managed: bool) -> None:
        self._runtime_for(subentry_id).managed = managed
        await self.async_request_refresh()

    def restore_mode(self, mode: str) -> None:
        """Adopt a restored mode without triggering a refresh.

        Called from an entity's `async_added_to_hass`, where a refresh would
        run the engine before the sibling entities of the same platform exist.
        """
        self.mode = mode

    def restore_dry_run(self, dry_run: bool) -> None:
        self.dry_run = dry_run

    def restore_managed(self, subentry_id: str, managed: bool) -> None:
        self._runtime_for(subentry_id).managed = managed

    def restore_runtime_today(self, subentry_id: str, seconds: float) -> None:
        """Seed today's run time from the sensor's restored state.

        The counter lives in the coordinator because that is where the on/off
        transitions are seen, but it is the sensor that survives a restart --
        so the sensor hands the number back at start-up rather than the
        coordinator persisting it separately.
        """
        self._runtime_for(subentry_id).runtime_today = max(0.0, seconds)

    def _runtime_for(self, subentry_id: str) -> LoadRuntime:
        return self.runtime.setdefault(subentry_id, LoadRuntime())

    # ------------------------------------------------------------------
    # Cycle
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> AllocatorSnapshot:
        """Run one control cycle.

        Never raises `UpdateFailed`. A missing grid sensor is not a failure of
        this integration but a fact about the site, and expressing it by
        marking every entity unavailable would hide the one sensor that
        explains what is wrong (`status` = `no_signal`). The loop degrades, it
        does not disappear.
        """
        now = dt_util.utcnow()
        elapsed = (now - self._last_cycle).total_seconds() if self._last_cycle else 0.0
        self._last_cycle = now

        self._sync_loads()
        self._roll_midnight()

        if self._samples.maxlen != self.smoothing:
            self._samples = deque(self._samples, maxlen=self.smoothing)

        grid_raw, grid_signed = self._read_grid()
        if grid_signed is not None:
            self._samples.append(grid_signed)
        grid_avg = sum(self._samples) / len(self._samples) if self._samples else None

        pv_power = read_sum_power(self.hass, self.pv_entities)
        price = read_float(self.hass, self.price_entity)
        battery_soc = read_float(self.hass, self.battery_soc_entity)
        battery_power = read_power(self.hass, self.battery_power_entity)

        surplus, battery_holds = self._compute_surplus(
            grid_avg, battery_soc, battery_power
        )

        self._observe_loads(now, elapsed)
        await self._async_finish_learning(now, grid_avg)

        allocated = self._allocated_power()
        headroom = self._headroom(surplus, pv_power, allocated)

        reasons: dict[str, str] = {}
        wants: dict[str, bool] = {}
        status, decision = await self._async_decide(
            now=now,
            grid_avg=grid_avg,
            surplus=surplus,
            headroom=headroom,
            price=price,
            battery_holds=battery_holds,
            reasons=reasons,
            wants=wants,
        )

        self._last_decision = decision
        return self._build_snapshot(
            status=status,
            decision=decision,
            grid_raw=grid_raw,
            grid_avg=grid_avg,
            surplus=surplus,
            pv_power=pv_power,
            price=price,
            battery_soc=battery_soc,
            battery_power=battery_power,
            headroom=headroom,
            reasons=reasons,
            wants=wants,
            now=now,
        )

    def _sync_loads(self) -> None:
        """Rebuild the load table from the subentries.

        Done every cycle rather than once at setup so that editing a load's
        priority or its minimum on-time takes effect on the next cycle. The
        runtime memory is keyed by subentry id and survives that rebuild -- a
        load being edited must not lose its anti-cycling timers, or editing a
        name would become a way to bypass them.
        """
        loads: dict[str, LoadConfig] = {}
        for subentry in self.entry.subentries.values():
            if subentry.subentry_type != SUBENTRY_TYPE_LOAD:
                continue
            loads[subentry.subentry_id] = LoadConfig.from_subentry(
                subentry.subentry_id, subentry.title, dict(subentry.data)
            )
        self.loads = loads
        for subentry_id in list(self.runtime):
            if subentry_id not in loads:
                del self.runtime[subentry_id]
        for subentry_id in loads:
            self._runtime_for(subentry_id)

    def _roll_midnight(self) -> None:
        """Zero the daily run-time counters when the local date changes.

        Local, not UTC: "today" for a solar installation means the day the sun
        rose on, and a user in UTC+2 looking at their dashboard at 01:00 does
        not want yesterday's total.
        """
        today = dt_util.now().date()
        if today == self._runtime_day:
            return
        self._runtime_day = today
        for runtime in self.runtime.values():
            runtime.runtime_today = 0.0

    # ------------------------------------------------------------------
    # Reading the site
    # ------------------------------------------------------------------

    def _read_grid(self) -> tuple[float | None, float | None]:
        """Return (raw reading, normalised signed power).

        Normalised means: positive is import, negative is export, always. Every
        other part of the engine is written against that one convention, so the
        three supported meter styles are collapsed here and nowhere else.
        """
        raw = read_power(self.hass, self.grid_entity)
        if raw is None:
            return None, None

        convention = self.grid_convention
        if convention == GRID_SIGNED:
            signed = raw
        elif convention == GRID_SIGNED_INVERTED:
            signed = -raw
        else:
            # A clamped meter cannot go negative even if the integration
            # publishing it briefly does; clamp again so a stray -3 W is not
            # read as an export.
            signed = max(0.0, raw)
            export = read_power(self.hass, self.export_entity)
            if export is not None:
                # Two positive sensors reconstruct the signed reading exactly.
                # This is the path that turns a Linky installation with a
                # Shelly on the inverter into a fully measurable one.
                signed = max(0.0, raw) - max(0.0, export)
        return raw, signed

    def _compute_surplus(
        self,
        grid_avg: float | None,
        battery_soc: float | None,
        battery_power: float | None,
    ) -> tuple[float | None, bool]:
        """Return (surplus in watts or None, battery is holding the surplus).

        Two traps are handled here.

        The first is the clamped meter: with `import_only` and no export
        sensor, the surplus is genuinely unknown and must be reported as such
        rather than as zero. A zero would be indistinguishable from "the sun
        has set", and the whole escalation strategy exists precisely because
        the two look identical on the meter.

        The second is the battery, and it catches everybody once. A battery
        charging at 2 kW absorbs the entire surplus, so the grid shows nothing
        exported and the allocator concludes there is nothing to allocate --
        forever, or at least until the battery is full, which on a sunny day is
        the middle of the afternoon. Above the configured SoC the charge power
        is therefore added back to the surplus: those watts are available, they
        are simply being spent on the battery, and the point of the setting is
        to say from which state of charge the loads may outbid it. Below that
        SoC the opposite holds and allocation is suspended entirely.
        """
        if battery_soc is not None and battery_soc < self.battery_min_soc:
            return (0.0 if self.surplus_is_measurable else None), True

        export = read_power(self.hass, self.export_entity)
        if export is not None:
            surplus: float | None = max(0.0, export)
        elif self.grid_convention == GRID_IMPORT_ONLY or grid_avg is None:
            # Two different reasons for the same answer: the meter cannot
            # express an export at all, or it can but has not been read yet.
            # Both mean "unknown", and neither may be flattened to zero.
            surplus = None
        else:
            surplus = max(0.0, -grid_avg)

        # Positive battery power is taken to mean charging. A battery that is
        # discharging is covering house load, not hiding a surplus, so it is
        # left out: adding a discharge to the surplus would allocate the
        # battery's own energy to a miner, which is the opposite of useful.
        if (
            surplus is not None
            and battery_power is not None
            and battery_power > POWER_NOISE_FLOOR
        ):
            surplus += battery_power

        return surplus, False

    def _headroom(
        self, surplus: float | None, pv_power: float | None, allocated: float
    ) -> float | None:
        """Watts that could still be spent, or None when nothing says.

        With a measurable surplus this is simply the surplus. Without one, and
        only if PV production is published, a deliberately optimistic upper
        bound is used: production minus what is already allocated. It ignores
        the house's own base load, so it over-estimates -- knowingly. The
        escalation loop only ever spends it one load at a time and sheds after
        two cycles of over-import, so an optimistic bound costs a short spike;
        a pessimistic one would cost the whole afternoon's harvest.
        """
        if surplus is not None:
            return surplus
        if pv_power is None:
            return None
        return max(0.0, pv_power - allocated)

    def _allocated_power(self) -> float:
        """Watts currently committed to managed loads that are running."""
        total = 0.0
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            if not runtime.is_on:
                continue
            measured = read_power(self.hass, load.power_entity)
            total += measured if measured is not None else load.estimated_power
        return total

    # ------------------------------------------------------------------
    # Observation
    # ------------------------------------------------------------------

    def _observe_loads(self, now: datetime, elapsed: float) -> None:
        """Refresh what is known about each load, before deciding anything."""
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            runtime.is_on = self._read_is_on(load, runtime)
            shutting_down = (
                runtime.shutdown_until is not None and now < runtime.shutdown_until
            )
            if runtime.is_on and not shutting_down:
                # The machine answered, so it is neither powered down nor
                # failing to start, whoever or whatever got it running.
                runtime.deep_off = False
                runtime.failed_starts = 0
                runtime.start_check_due = None
            elif (
                not shutting_down
                and runtime.start_check_due is not None
                and now >= runtime.start_check_due
            ):
                runtime.start_check_due = None
                runtime.failed_starts += 1
                _LOGGER.warning(
                    "%s: started, but still not running once its warm-up had"
                    " elapsed (%d consecutive failed start(s))",
                    load.name,
                    runtime.failed_starts,
                )
            if runtime.is_on and elapsed > 0:
                # Counted from the observed state, not from our own commands:
                # a load somebody started by hand still ran, and the sensor is
                # there to answer "how long did this thing run today".
                runtime.runtime_today += elapsed
            if load.power_limit_entity:
                runtime.power_limit = read_float(self.hass, load.power_limit_entity)

            # A wattmeter is a better teacher than any single start-up delta,
            # and it keeps teaching. Only while the load is up and past its
            # ramp, otherwise it would learn the value of a machine spinning up.
            if (
                runtime.is_on
                and load.power_entity
                and not self._in_warmup(runtime, now)
                and (measured := read_power(self.hass, load.power_entity)) is not None
                and measured > POWER_NOISE_FLOOR
            ):
                self._remember_power(load, measured)

    def _read_is_on(self, load: LoadConfig, runtime: LoadRuntime) -> bool | None:
        """Is this load running? Three sources, in decreasing order of trust.

        1. The run switch, when there is one. It is a real state.
        2. The wattmeter, when there is one. A machine driven by a pair of
           pause/resume buttons -- Braiins OS through Braiins-OS-HA, for
           instance -- publishes no run state at all, and its power draw is the
           only honest answer available.
        3. What we last commanded. A guess, and flagged as such by returning it
           only when the first two say nothing.
        """
        if load.run_switch:
            return read_truthy(self.hass, load.run_switch)
        if load.power_entity:
            measured = read_power(self.hass, load.power_entity)
            if measured is not None:
                threshold = max(
                    POWER_NOISE_FLOOR, load.estimated_power * RUNNING_POWER_FRACTION
                )
                return measured >= threshold
        return runtime.assumed_on

    def _in_warmup(self, runtime: LoadRuntime, now: datetime) -> bool:
        return runtime.warmup_until is not None and now < runtime.warmup_until

    def _any_warmup(self, now: datetime) -> LoadConfig | None:
        for load in self.loads.values():
            if self._in_warmup(self._runtime_for(load.subentry_id), now):
                return load
        return None

    # ------------------------------------------------------------------
    # Learning
    # ------------------------------------------------------------------

    async def _async_finish_learning(
        self, now: datetime, grid_avg: float | None
    ) -> None:
        """Close the measurement opened when a load was started.

        Two very different situations, and conflating them would poison the
        learned values:

        * a continuous grid signal (signed meter, or an export sensor) crosses
          zero without a discontinuity, so the delta across the start *is* the
          load's draw, exactly, whatever the site was doing at the time.
        * a clamped meter gives a delta that equals `load - surplus`, i.e. a
          strict *lower bound* on the load and usually a large under-estimate.
          Storing it as the load's power would make the engine believe a 900 W
          miner draws 120 W and cheerfully add three more. So on that path the
          delta is only ever allowed to *raise* the estimate, never lower it:
          wrong in the safe direction, and it converges over several starts.
        """
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            if runtime.learn_due is None or now < runtime.learn_due:
                continue
            runtime.learn_due = None
            baseline = runtime.baseline_grid
            runtime.baseline_grid = None

            measured = read_power(self.hass, load.power_entity)
            if measured is not None and measured > POWER_NOISE_FLOOR:
                self._remember_power(load, measured)
                continue

            if baseline is None or grid_avg is None:
                continue
            delta = grid_avg - baseline
            if delta <= POWER_NOISE_FLOOR:
                continue
            # A continuous signal gives the load's draw outright; a clamped
            # one gives a lower bound, which is only worth keeping when it is
            # higher than what we already believed.
            if self.surplus_is_measurable or delta > (
                load.estimated_power + POWER_NOISE_FLOOR
            ):
                self._remember_power(load, delta)

    def _remember_power(self, load: LoadConfig, watts: float) -> None:
        """Persist a learned power into the subentry, if it moved enough.

        Written into `subentry.data` rather than kept in memory so that a
        restart does not throw away the measurement and fall back to whatever
        nominal figure was typed months ago. The threshold keeps `.storage`
        from being rewritten every thirty seconds because a miner's draw
        wobbles by 4 W, and `__init__.py` deliberately does not reload the
        entry when only this key changes -- a reload here would restart the
        very loop that just learned something.
        """
        watts = round(max(0.0, watts), 1)
        if watts <= POWER_NOISE_FLOOR:
            return
        previous = load.learned_power
        if previous is not None and abs(previous - watts) < LEARN_PERSIST_DELTA:
            return
        subentry = self.entry.subentries.get(load.subentry_id)
        if subentry is None:
            return
        _LOGGER.debug(
            "%s: learned power %.0f W (was %s)", load.name, watts, previous
        )
        self.hass.config_entries.async_update_subentry(
            self.entry,
            subentry,
            data={**subentry.data, CONF_LEARNED_POWER: watts},
        )

    # ------------------------------------------------------------------
    # Eligibility
    # ------------------------------------------------------------------

    def _eligibility(self, load: LoadConfig) -> tuple[str | None, str]:
        """Return (blocking state, reason) or (None, "") if the load may be driven.

        Three separate ways to be off-limits, and they are reported apart
        because they are fixed in three different places: a switch in Home
        Assistant, a condition at the site, and a time window in the load's
        own configuration.
        """
        runtime = self._runtime_for(load.subentry_id)
        if not runtime.managed:
            return LOAD_UNMANAGED, "excluded by its 'managed' switch"
        if not load.has_run_control:
            return LOAD_UNMANAGED, "no run control configured, observed only"
        if runtime.failed_starts >= MAX_FAILED_STARTS:
            return (
                LOAD_BLOCKED,
                f"{runtime.failed_starts} starts in a row produced nothing,"
                " not retrying until it is seen running",
            )
        if load.gate_entity:
            gate = read_truthy(self.hass, load.gate_entity)
            if gate is None:
                return LOAD_BLOCKED, f"gate {load.gate_entity} is unreadable"
            if not gate:
                return LOAD_BLOCKED, f"gate {load.gate_entity} is off"
        if not in_time_window(
            dt_util.now().time(), load.control_from, load.control_until
        ):
            return LOAD_BLOCKED, "outside its control window"
        return None, ""

    def _locked(self, load: LoadConfig, now: datetime) -> str | None:
        """Anti-cycling lock, or None.

        The timers start at our own last command and are *not* persisted. After
        a restart a load is free to be switched immediately, which is the
        deliberate choice: the alternative -- assuming a lock across a restart
        -- would forbid shedding for half an hour after every Home Assistant
        update, while the site imports. Anti-cycling protects against this
        loop's own oscillation, and this loop has no memory of what it did
        before it was restarted.
        """
        runtime = self._runtime_for(load.subentry_id)
        if self._in_warmup(runtime, now):
            return "warming up after its last start"
        if (
            runtime.is_on
            and runtime.last_on is not None
            and now - runtime.last_on < timedelta(minutes=load.min_on_minutes)
        ):
            return f"minimum on-time of {load.min_on_minutes} min not reached"
        if (
            runtime.is_on is False
            and runtime.last_off is not None
            and now - runtime.last_off < timedelta(minutes=load.min_off_minutes)
        ):
            return f"minimum off-time of {load.min_off_minutes} min not elapsed"
        return None

    def _economic_ok(self, load: LoadConfig, price: float | None) -> bool | None:
        """Is running this load worth more than the electricity it burns?

        The comparison and nothing else: `value_entity` is a break-even price
        in EUR/kWh published by somebody else -- the companion
        `mining_economics` integration, a template, a spreadsheet exported to a
        sensor -- and this integration never computes it. Keeping that boundary
        strict is what makes the allocator usable for a water heater, whose
        "value" is whatever the user decides a hot tank is worth.
        """
        if price is None or not load.value_entity:
            return None
        value = read_float(self.hass, load.value_entity)
        if value is None:
            return None
        return value > price

    # ------------------------------------------------------------------
    # Decision
    # ------------------------------------------------------------------

    async def _async_decide(
        self,
        *,
        now: datetime,
        grid_avg: float | None,
        surplus: float | None,
        headroom: float | None,
        price: float | None,
        battery_holds: bool,
        reasons: dict[str, str],
        wants: dict[str, bool],
    ) -> tuple[str, str]:
        """Pick at most one move and apply it. Returns (status, decision)."""
        for load in self.loads.values():
            wants[load.subentry_id] = bool(self._runtime_for(load.subentry_id).is_on)
            reasons[load.subentry_id] = "no decision this cycle"

        if self.mode == MODE_MANUAL:
            for load in self.loads.values():
                reasons[load.subentry_id] = "manual mode: observing only"
            return STATUS_DISABLED, "manual mode, nothing is commanded"

        # Housekeeping runs in every mode that commands anything: a machine
        # that has been stopped for longer than its minimum off-time has no
        # reason to keep idling, and one that was woken has a run command owed
        # to it. Only `manual` skips it, having returned above.
        await self._async_housekeeping(now)

        if self.mode == MODE_OFF:
            return await self._async_all_off(now, reasons, wants)

        if self.mode == MODE_ALWAYS:
            return await self._async_all_on(now, reasons, wants)

        if self.mode == MODE_EXTERNAL:
            return await self._async_external(now, reasons, wants)

        if grid_avg is None:
            for load in self.loads.values():
                reasons[load.subentry_id] = "grid meter unreadable"
            self._add_streak = self._shed_streak = 0
            return (
                STATUS_NO_SIGNAL,
                f"grid entity {self.grid_entity or '(unset)'} is unreadable",
            )

        warming = self._any_warmup(now)
        if warming is not None:
            # The meter is meaningless while a load ramps up, so the streaks
            # are not advanced either -- counting cycles of an unreliable
            # reading would let a warm-up produce a shed the moment it ends.
            for load in self.loads.values():
                reasons[load.subentry_id] = "waiting for a load to finish starting"
            return STATUS_HOLDING, f"{warming.name} is warming up, meter ignored"

        import_avg = max(0.0, grid_avg)
        shed_trigger = self.grid_setpoint + self.shed_threshold
        # Watts the user has explicitly agreed to import because the load is
        # worth more than the electricity. Without this correction, economic
        # mode would shed the very loads it just started: running from the grid
        # is, by definition, importing above the setpoint.
        allowance = self._economic_allowance(price) if self.mode == MODE_ECONOMIC else 0.0
        effective_import = import_avg - allowance

        if effective_import > shed_trigger:
            self._shed_streak += 1
            self._add_streak = 0
        elif surplus is not None:
            self._add_streak = self._add_streak + 1 if surplus > 0 else 0
            self._shed_streak = 0
        elif import_avg <= self.grid_setpoint:
            # The clamped-meter signal. An import that stays at or below the
            # tolerated setpoint means the site is exporting an unknown amount:
            # the only evidence of surplus this meter can ever produce.
            self._add_streak += 1
            self._shed_streak = 0
        else:
            # Dead band: between the setpoint and the shed trigger, nothing is
            # wrong enough to act on. Both counters reset, which is what makes
            # the debounces mean "consecutive cycles" and not "cycles in total".
            self._add_streak = self._shed_streak = 0

        # Clamped at the debounce, not left to grow. Past the threshold the
        # extra cycles carry no information -- the streak is either enough to
        # act or it is not -- and a loop that has nothing left to shed would
        # otherwise count all night and publish a streak in the hundreds.
        self._add_streak = min(self._add_streak, self.add_debounce)
        self._shed_streak = min(self._shed_streak, self.shed_debounce)

        if self._shed_streak >= self.shed_debounce:
            result = await self._async_shed(
                now, effective_import - self.grid_setpoint, price, reasons, wants
            )
            if result is not None:
                self._shed_streak = 0
                return STATUS_SHEDDING, result

        if self.mode == MODE_ECONOMIC:
            result = await self._async_add_economic(now, price, reasons, wants)
            if result is not None:
                return STATUS_ALLOCATING, result

        if battery_holds:
            for load in self.loads.values():
                reasons[load.subentry_id] = "battery below its minimum state of charge"
            return STATUS_HOLDING, "surplus reserved for the battery"

        if self._add_streak >= self.add_debounce:
            result = await self._async_add(now, headroom, reasons, wants)
            if result is not None:
                self._add_streak = 0
                return STATUS_ALLOCATING, result

        running = sum(1 for r in self.runtime.values() if r.is_on)
        # A saturated streak means the signal is confirmed and the move was
        # refused -- nothing eligible to start, nothing left to shed. Saying
        # "confirming" there would be a lie that never resolves.
        if self._shed_streak >= self.shed_debounce:
            return STATUS_HOLDING, "import confirmed, nothing left to shed"
        if self._add_streak >= self.add_debounce:
            return STATUS_HOLDING, "surplus confirmed, nothing available to start"
        if self._add_streak or self._shed_streak:
            return (
                STATUS_HOLDING,
                f"confirming (add {self._add_streak}/{self.add_debounce},"
                f" shed {self._shed_streak}/{self.shed_debounce})",
            )
        if running:
            return STATUS_HOLDING, f"{running} load(s) running, nothing to change"
        return STATUS_IDLE, "no surplus to allocate"

    def _economic_allowance(self, price: float | None) -> float:
        total = 0.0
        for load in self.loads.values():
            if not self._runtime_for(load.subentry_id).is_on:
                continue
            if self._economic_ok(load, price):
                total += load.estimated_power
        return total

    # ------------------------------------------------------------------
    # Moves
    # ------------------------------------------------------------------

    async def _async_shed(
        self,
        now: datetime,
        excess: float,
        price: float | None,
        reasons: dict[str, str],
        wants: dict[str, bool],
    ) -> str | None:
        """Remove exactly one load's worth of import, or say why it cannot.

        Trimming a power limit comes before stopping anything. A miner whose
        limit drops from 900 W to 700 W keeps hashing, keeps its pool
        connection and costs no start-up cycle; stopping it does all three the
        other way round. Only a load already at its floor gets stopped.
        """
        candidates: list[LoadConfig] = []
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            if not runtime.is_on:
                continue
            blocked, reason = self._eligibility(load)
            if blocked is not None:
                reasons[load.subentry_id] = reason
                continue
            lock = self._locked(load, now)
            if lock is not None:
                reasons[load.subentry_id] = f"would be shed but {lock}"
                continue
            candidates.append(load)

        if not candidates:
            return None

        # Order of sacrifice: whatever is not economically justified first,
        # then the lowest priority. Within a tier, the smallest load that still
        # covers the excess -- shedding 2 kW to save 200 W of import is how an
        # allocator ends up oscillating.
        def rank(load: LoadConfig) -> tuple:
            justified = 1 if self._economic_ok(load, price) else 0
            covers = 0 if load.estimated_power >= excess else 1
            return (justified, load.priority, covers, load.estimated_power)

        victim = min(candidates, key=rank)
        runtime = self._runtime_for(victim.subentry_id)

        trimmed = await self._async_trim(victim, runtime, excess)
        if trimmed is not None:
            reasons[victim.subentry_id] = (
                f"power limit trimmed to {trimmed:.0f} W to cut the import"
            )
            return f"trimmed {victim.name} to {trimmed:.0f} W ({excess:.0f} W over)"

        wants[victim.subentry_id] = False
        reasons[victim.subentry_id] = (
            f"shed: import is {excess:.0f} W above the setpoint"
        )
        await self._async_stop(victim, now)
        return f"shed {victim.name} ({excess:.0f} W over the setpoint)"

    async def _async_trim(
        self, load: LoadConfig, runtime: LoadRuntime, excess: float
    ) -> float | None:
        """Lower a load's power limit by the excess. None if not possible."""
        bounds = read_number_bounds(self.hass, load.power_limit_entity)
        if bounds is None or runtime.power_limit is None:
            return None
        low, high, step = bounds
        if runtime.power_limit <= low + 1e-6:
            return None
        target = snap_to_step(runtime.power_limit - max(excess, step or 1.0), low, high, step)
        if target >= runtime.power_limit:
            return None
        await self._async_call(
            "number", "set_value", load.power_limit_entity, {"value": target}
        )
        runtime.power_limit = target
        return target

    async def _async_add(
        self,
        now: datetime,
        headroom: float | None,
        reasons: dict[str, str],
        wants: dict[str, bool],
    ) -> str | None:
        """Spend the confirmed surplus on exactly one move.

        Raising the power limit of a load that is already running is preferred
        over starting another one at equal priority: it is smaller, instantly
        reversible, and costs no start-up cycle. Priority still wins over it,
        because priority is the user saying which load matters.
        """
        stopped: list[LoadConfig] = []
        raisable: list[tuple[LoadConfig, float]] = []
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            blocked, reason = self._eligibility(load)
            if blocked is not None:
                reasons[load.subentry_id] = reason
                continue
            lock = self._locked(load, now)
            if lock is not None:
                reasons[load.subentry_id] = f"could start but {lock}"
                continue
            if runtime.is_on:
                room = self._raise_room(load, runtime)
                if room is not None:
                    raisable.append((load, room))
                continue
            if headroom is not None and load.estimated_power > headroom:
                reasons[load.subentry_id] = (
                    f"needs about {load.estimated_power:.0f} W,"
                    f" only {headroom:.0f} W estimated available"
                )
                continue
            stopped.append(load)

        best_stopped = (
            min(stopped, key=lambda load: (-load.priority, load.estimated_power))
            if stopped
            else None
        )
        best_raise = max(raisable, key=lambda item: item[0].priority) if raisable else None

        if best_raise is not None and (
            best_stopped is None or best_raise[0].priority >= best_stopped.priority
        ):
            load, room = best_raise
            runtime = self._runtime_for(load.subentry_id)
            target = await self._async_raise(load, runtime, headroom, room)
            if target is not None:
                reasons[load.subentry_id] = f"power limit raised to {target:.0f} W"
                return f"raised {load.name} to {target:.0f} W"

        if best_stopped is None:
            return None

        wants[best_stopped.subentry_id] = True
        reasons[best_stopped.subentry_id] = (
            "started: export confirmed for"
            f" {self.add_debounce} consecutive cycles"
        )
        await self._async_start(best_stopped, now)
        return f"started {best_stopped.name}"

    def _raise_room(self, load: LoadConfig, runtime: LoadRuntime) -> float | None:
        """Watts a running load's power limit could still be raised by."""
        bounds = read_number_bounds(self.hass, load.power_limit_entity)
        if bounds is None or runtime.power_limit is None:
            return None
        _low, high, _step = bounds
        room = high - runtime.power_limit
        return room if room > POWER_NOISE_FLOOR else None

    async def _async_raise(
        self,
        load: LoadConfig,
        runtime: LoadRuntime,
        headroom: float | None,
        room: float,
    ) -> float | None:
        """Raise a power limit by the known headroom, or by one step if blind.

        One step, not one guess: hass-miner's `number.<title>_power_limit`
        declares a step of 100 W, and the entity's own grid is both the finest
        move the hardware accepts and a naturally cautious increment when the
        surplus cannot be measured.
        """
        bounds = read_number_bounds(self.hass, load.power_limit_entity)
        if bounds is None or runtime.power_limit is None:
            return None
        low, high, step = bounds
        increment = headroom if headroom is not None else (step or DEFAULT_POWER_LIMIT_STEP)
        increment = min(increment, room)
        if increment <= POWER_NOISE_FLOOR:
            return None
        target = snap_to_step(runtime.power_limit + increment, low, high, step)
        if target <= runtime.power_limit:
            return None
        await self._async_call(
            "number", "set_value", load.power_limit_entity, {"value": target}
        )
        runtime.power_limit = target
        # A power-limit change is a load change: the meter needs the same
        # blind period afterwards as it does after a start, or the next cycle
        # reads a machine that has not yet ramped and sheds it.
        runtime.warmup_until = dt_util.utcnow() + timedelta(
            seconds=max(30, load.warmup_seconds // 2)
        )
        return target

    async def _async_add_economic(
        self, now: datetime, price: float | None, reasons: dict[str, str], wants: dict
    ) -> str | None:
        """Start one load whose value beats the current price of electricity.

        No surplus debounce here: the decision comes from a price and a
        break-even, both of which move on the scale of hours, not clouds. The
        one-move-per-cycle rule and the warm-up still apply, so the imported
        power grows one load at a time and the shed path can catch a mistake.
        """
        if price is None:
            return None
        best: LoadConfig | None = None
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            if runtime.is_on:
                continue
            if not self._economic_ok(load, price):
                continue
            blocked, reason = self._eligibility(load)
            if blocked is not None:
                reasons[load.subentry_id] = reason
                continue
            lock = self._locked(load, now)
            if lock is not None:
                reasons[load.subentry_id] = f"worth running but {lock}"
                continue
            if best is None or load.priority > best.priority:
                best = load
        if best is None:
            return None
        wants[best.subentry_id] = True
        reasons[best.subentry_id] = (
            f"worth more than {price:.4f} EUR/kWh, running on the grid"
        )
        await self._async_start(best, now)
        return f"started {best.name} on economic grounds"

    async def _async_all_off(
        self, now: datetime, reasons: dict[str, str], wants: dict[str, bool]
    ) -> tuple[str, str]:
        """Mode `off`: stop everything, ignoring the anti-cycling locks.

        Deliberate. The locks exist to stop *this loop* from oscillating; a
        user selecting `off` is not an oscillation, and a heater that keeps
        running for another 25 minutes after being told to stop would be read,
        rightly, as a bug.
        """
        acted = 0
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            wants[load.subentry_id] = False
            blocked, reason = self._eligibility(load)
            if blocked is not None:
                reasons[load.subentry_id] = reason
                continue
            reasons[load.subentry_id] = "mode is off"
            if runtime.is_on is not False:
                await self._async_stop(load, now)
                acted += 1
        if acted:
            return STATUS_SHEDDING, f"mode off: stopped {acted} load(s)"
        return STATUS_DISABLED, "mode off, everything is stopped"

    async def _async_all_on(
        self, now: datetime, reasons: dict[str, str], wants: dict[str, bool]
    ) -> tuple[str, str]:
        """Mode `always`: run everything eligible, surplus or no surplus."""
        acted = 0
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            blocked, reason = self._eligibility(load)
            if blocked is not None:
                wants[load.subentry_id] = False
                reasons[load.subentry_id] = reason
                continue
            wants[load.subentry_id] = True
            reasons[load.subentry_id] = "mode is always-on"
            if runtime.is_on is not True and not self._in_warmup(runtime, now):
                await self._async_start(load, now)
                acted += 1
        if acted:
            return STATUS_ALLOCATING, f"mode always: started {acted} load(s)"
        return STATUS_DISABLED, "mode always, everything eligible is running"

    async def _async_external(
        self, now: datetime, reasons: dict[str, str], wants: dict[str, bool]
    ) -> tuple[str, str]:
        """Mode `external`: obey another optimiser, one entity per load.

        Per load rather than per hub, because that is the shape every existing
        optimiser already publishes: EMHASS has one
        `sensor.p_deferrable0_state` per deferrable load, Solar Optimizer one
        switch per device, PV Excess Control one automation per appliance. A
        single hub-wide entity would force the user to write a template to
        split it again.

        Anti-cycling still applies here, unlike in `off` and `always`: an
        external optimiser re-planning every five minutes is precisely the
        thing minimum on-times protect the hardware from.
        """
        started = stopped = 0
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            blocked, reason = self._eligibility(load)
            if blocked is not None:
                wants[load.subentry_id] = bool(runtime.is_on)
                reasons[load.subentry_id] = reason
                continue
            if not load.external_entity:
                wants[load.subentry_id] = bool(runtime.is_on)
                reasons[load.subentry_id] = "no external command entity configured"
                continue
            command = read_truthy(self.hass, load.external_entity)
            if command is None:
                wants[load.subentry_id] = bool(runtime.is_on)
                reasons[load.subentry_id] = (
                    f"external command {load.external_entity} is unreadable"
                )
                continue
            wants[load.subentry_id] = command
            lock = self._locked(load, now)
            if lock is not None:
                reasons[load.subentry_id] = f"external command held: {lock}"
                continue
            reasons[load.subentry_id] = (
                f"following {load.external_entity}: {'on' if command else 'off'}"
            )
            if command and runtime.is_on is not True:
                await self._async_start(load, now)
                started += 1
            elif not command and runtime.is_on is not False:
                await self._async_stop(load, now)
                stopped += 1
        if started:
            return STATUS_ALLOCATING, f"external: started {started} load(s)"
        if stopped:
            return STATUS_SHEDDING, f"external: stopped {stopped} load(s)"
        return STATUS_HOLDING, "external: following the optimiser"

    async def _async_housekeeping(self, now: datetime) -> None:
        """Deep-off machines that have been idle long enough, finish wakes."""
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)

            # A wake was ordered; the machine has now had time to boot and is
            # owed the run command that could not be sent to a powered-down
            # host.
            if runtime.wake_until is not None and now >= runtime.wake_until:
                runtime.wake_until = None
                await self._async_send_run(load, True)

            if (
                load.allow_deep_off
                and load.stop_button
                and not runtime.deep_off
                and runtime.is_on is False
                and runtime.last_off is not None
                and now - runtime.last_off
                >= timedelta(minutes=load.min_off_minutes)
            ):
                runtime.deep_off = True
                runtime.shutdown_until = now + timedelta(
                    seconds=SHUTDOWN_GRACE_SECONDS
                )
                _LOGGER.debug("%s: idle long enough, shutting it down", load.name)
                await self._async_call("button", "press", load.stop_button)

    async def _async_start(self, load: LoadConfig, now: datetime) -> None:
        """Start a load, waking the machine first if it was shut down.

        The wake is a two-stage move: press the wake button, wait for the
        machine to boot, and only then send the run command. Sending both at
        once would fire a pause/resume button at a host that is not answering
        yet, and the command would simply be lost.
        """
        runtime = self._runtime_for(load.subentry_id)
        runtime.last_on = now
        runtime.assumed_on = True
        runtime.shutdown_until = None
        runtime.baseline_grid = (
            sum(self._samples) / len(self._samples) if self._samples else None
        )

        if runtime.deep_off and load.wake_button:
            # `deep_off` is deliberately *not* cleared here. It describes the
            # machine, not the command: a magic packet that lands on a host
            # with no standby power changes nothing, and clearing the flag on
            # the press would make every later start skip the wake button and
            # fire a resume at a machine that is still powered down -- one
            # useless start every few minutes, for as long as it stays away.
            # Observing the load running is what clears it, in `_observe_loads`.
            warmup = max(load.warmup_seconds, WAKE_WARMUP_SECONDS)
            runtime.wake_until = now + timedelta(seconds=warmup)
            runtime.warmup_until = now + timedelta(seconds=warmup)
            runtime.learn_due = runtime.warmup_until + timedelta(
                seconds=self.control_interval
            )
            runtime.start_check_due = runtime.warmup_until
            await self._async_call("button", "press", load.wake_button)
            return

        runtime.deep_off = False
        runtime.warmup_until = now + timedelta(seconds=load.warmup_seconds)
        runtime.start_check_due = runtime.warmup_until
        # The measurement is taken one cycle *after* the warm-up ends, so that
        # the smoothing window contains only post-start samples. Reading it at
        # the exact end of the ramp would average in the machine's idle draw.
        runtime.learn_due = runtime.warmup_until + timedelta(
            seconds=self.control_interval
        )
        await self._async_send_run(load, True)

    async def _async_stop(self, load: LoadConfig, now: datetime) -> None:
        """Stop a load with the shallow lever.

        Never with a relay. See `_async_send_run` and the README: cutting mains
        to a computer is an unclean shutdown *and* it kills Wake-on-LAN,
        because a network card cannot listen for a magic packet with no standby
        power behind it. The deep lever, when the user has enabled it, is a
        clean shutdown button plus a WoL button -- never a socket.
        """
        runtime = self._runtime_for(load.subentry_id)
        runtime.last_off = now
        runtime.assumed_on = False
        runtime.warmup_until = None
        runtime.wake_until = None
        runtime.learn_due = None
        runtime.baseline_grid = None
        # Stopping settles the question the pending check was going to ask, and
        # a load we asked to stop must not be blamed for not running.
        runtime.start_check_due = None
        runtime.failed_starts = 0

        # For a load whose idle state is pure waste -- a computer keeps drawing
        # tens of watts while its miner is paused -- there is no point pausing
        # first and shutting down five minutes later. Shedding *is* the
        # shutdown, and the anti-cycling minimum off-time still governs when it
        # may be woken again, so this cannot turn into a boot loop.
        await self._async_send_run(load, False)

        # For a load whose idle state is pure waste -- a computer keeps drawing
        # tens of watts while its miner is paused -- the shutdown follows
        # immediately instead of five minutes later. The run command above is
        # still sent first, and deliberately: a shutdown button can fail
        # silently, and a load left mining while the allocator believes it is
        # shed would import from the grid, which is the one outcome this whole
        # loop exists to prevent. Pausing costs nothing and is reversible.
        if load.shed_is_shutdown and load.allow_deep_off and load.stop_button:
            runtime.deep_off = True
            runtime.shutdown_until = now + timedelta(seconds=SHUTDOWN_GRACE_SECONDS)
            _LOGGER.debug("%s: shed as a shutdown, not a pause", load.name)
            await self._async_call("button", "press", load.stop_button)

    async def _async_send_run(self, load: LoadConfig, turn_on: bool) -> None:
        """Drive the load's run control, whichever idiom it exposes.

        Two idioms, both common enough that supporting only one would exclude
        half the hardware: a switch entity (hass-miner, a Shelly relay driving
        a resistive load, a Tasmota), or a pair of buttons (Braiins-OS-HA
        publishes `button.pause_miner` and `button.resume_miner` and no switch
        at all).
        """
        if load.run_switch:
            await self._async_call(
                "switch", "turn_on" if turn_on else "turn_off", load.run_switch
            )
            return
        button = load.run_on_button if turn_on else load.run_off_button
        if button:
            await self._async_call("button", "press", button)

    async def _async_call(
        self,
        domain: str,
        service: str,
        entity_id: str,
        data: dict | None = None,
    ) -> None:
        """Call a Home Assistant service, or pretend to when in dry-run.

        Every command in this integration goes through here, which is what
        makes two guarantees cheap. First, dry-run is total: there is exactly
        one place where a service call can leave, and it returns early. Second,
        nothing is ever driven by importing another integration's code -- a
        miner is paused by pressing the button its integration publishes, which
        keeps working when that integration is rewritten.
        """
        if self.dry_run:
            _LOGGER.info(
                "[dry-run] would call %s.%s on %s%s",
                domain,
                service,
                entity_id,
                f" with {data}" if data else "",
            )
            return
        payload = {ATTR_ENTITY_ID: entity_id, **(data or {})}
        try:
            async with asyncio.timeout(20):
                await self.hass.services.async_call(
                    domain, service, payload, blocking=True
                )
        except TimeoutError:
            _LOGGER.warning("Timed out calling %s.%s on %s", domain, service, entity_id)
        except Exception as err:  # noqa: BLE001
            # Never propagated: a load whose entity has just been renamed must
            # not take the whole control loop down with it, and the failure is
            # visible in the log and in `last_decision`.
            _LOGGER.warning(
                "%s.%s on %s failed: %s", domain, service, entity_id, err
            )

    # ------------------------------------------------------------------
    # Snapshot
    # ------------------------------------------------------------------

    def _build_snapshot(
        self,
        *,
        status: str,
        decision: str,
        grid_raw: float | None,
        grid_avg: float | None,
        surplus: float | None,
        pv_power: float | None,
        price: float | None,
        battery_soc: float | None,
        battery_power: float | None,
        headroom: float | None,
        reasons: dict[str, str],
        wants: dict[str, bool],
        now: datetime,
    ) -> AllocatorSnapshot:
        reports: dict[str, LoadReport] = {}
        for load in self.loads.values():
            runtime = self._runtime_for(load.subentry_id)
            blocked, block_reason = self._eligibility(load)
            lock = self._locked(load, now)

            if runtime.is_on is None:
                state = LOAD_UNKNOWN
            elif blocked == LOAD_UNMANAGED:
                state = LOAD_UNMANAGED
            elif blocked == LOAD_BLOCKED:
                state = LOAD_BLOCKED
            elif lock is not None:
                state = LOAD_LOCKED
            elif runtime.is_on:
                state = LOAD_RUNNING
            else:
                state = LOAD_STOPPED

            reason = reasons.get(load.subentry_id) or block_reason or "no change"
            runtime.last_reason = reason
            runtime.last_state = state
            reports[load.subentry_id] = LoadReport(
                subentry_id=load.subentry_id,
                name=load.name,
                state=state,
                is_on=runtime.is_on,
                should_run=bool(wants.get(load.subentry_id, runtime.is_on)),
                reason=reason,
                managed=runtime.managed,
                priority=load.priority,
                estimated_power=load.estimated_power,
                learned_power=load.learned_power,
                measured_power=read_power(self.hass, load.power_entity),
                power_limit=runtime.power_limit,
                value=read_float(self.hass, load.value_entity),
                runtime_today=runtime.runtime_today,
                locked=lock is not None,
                blocked=blocked == LOAD_BLOCKED,
                deep_off=runtime.deep_off,
                warming_up=self._in_warmup(runtime, now),
            )

        return AllocatorSnapshot(
            mode=self.mode,
            dry_run=self.dry_run,
            status=status,
            last_decision=decision,
            grid_power=grid_avg,
            grid_raw=grid_raw,
            surplus=surplus,
            surplus_known=surplus is not None,
            pv_power=pv_power,
            allocated_power=self._allocated_power(),
            price=price,
            battery_soc=battery_soc,
            battery_power=battery_power,
            headroom=headroom,
            add_streak=self._add_streak,
            shed_streak=self._shed_streak,
            loads=reports,
        )
