"""Shapes passed between the engine and the entities.

Three kinds of object live here and they are deliberately kept apart:

* `LoadConfig` -- what the user configured. Frozen; rebuilt from the subentry
  on every cycle, so editing a load takes effect without a reload.
* `LoadRuntime` -- what the engine remembers between cycles: timers, locks, the
  measurement in progress. Mutable, lost on restart, and that is on purpose
  (see the note on locks in `coordinator.py`).
* `LoadReport` / `AllocatorSnapshot` -- what the entities read. Plain values
  only, computed once per cycle, so that no entity ever re-derives a decision
  and disagrees with the sensor next to it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .const import (
    CONF_ALLOW_DEEP_OFF,
    CONF_SHED_IS_SHUTDOWN,
    CONF_CONTROL_FROM,
    CONF_CONTROL_UNTIL,
    CONF_EXTERNAL_ENTITY,
    CONF_GATE_ENTITY,
    CONF_LEARNED_POWER,
    CONF_MIN_OFF_MINUTES,
    CONF_MIN_ON_MINUTES,
    CONF_NOMINAL_POWER,
    CONF_POWER_ENTITY,
    CONF_POWER_LIMIT_ENTITY,
    CONF_PRIORITY,
    CONF_RUN_OFF_BUTTON,
    CONF_RUN_ON_BUTTON,
    CONF_RUN_SWITCH,
    CONF_STOP_BUTTON,
    CONF_VALUE_ENTITY,
    CONF_WAKE_BUTTON,
    CONF_WARMUP_SECONDS,
    DEFAULT_MIN_OFF_MINUTES,
    DEFAULT_MIN_ON_MINUTES,
    DEFAULT_NOMINAL_POWER,
    DEFAULT_PRIORITY,
    DEFAULT_WARMUP_SECONDS,
    LOAD_UNKNOWN,
    POWER_NOISE_FLOOR,
)


def _as_float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _as_int(value: Any, fallback: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return fallback


@dataclass(frozen=True, slots=True)
class LoadConfig:
    """One controllable load, as configured in its subentry."""

    subentry_id: str
    name: str
    run_switch: str | None
    run_on_button: str | None
    run_off_button: str | None
    stop_button: str | None
    wake_button: str | None
    power_limit_entity: str | None
    power_entity: str | None
    nominal_power: float
    gate_entity: str | None
    priority: int
    value_entity: str | None
    external_entity: str | None
    min_on_minutes: int
    min_off_minutes: int
    warmup_seconds: int
    allow_deep_off: bool
    shed_is_shutdown: bool
    control_from: str | None
    control_until: str | None
    learned_power: float | None

    @classmethod
    def from_subentry(cls, subentry_id: str, title: str, data: dict) -> LoadConfig:
        """Build from raw subentry data, coercing anything the UI may have stored.

        Nothing here raises: a subentry written by an older version of the
        integration, or hand-edited in `.storage`, must still yield a usable
        load rather than break the whole entry at start-up.
        """
        learned = data.get(CONF_LEARNED_POWER)
        learned_power = _as_float(learned, 0.0) if learned is not None else None
        if learned_power is not None and learned_power <= POWER_NOISE_FLOOR:
            learned_power = None

        return cls(
            subentry_id=subentry_id,
            name=title,
            run_switch=data.get(CONF_RUN_SWITCH) or None,
            run_on_button=data.get(CONF_RUN_ON_BUTTON) or None,
            run_off_button=data.get(CONF_RUN_OFF_BUTTON) or None,
            stop_button=data.get(CONF_STOP_BUTTON) or None,
            wake_button=data.get(CONF_WAKE_BUTTON) or None,
            power_limit_entity=data.get(CONF_POWER_LIMIT_ENTITY) or None,
            power_entity=data.get(CONF_POWER_ENTITY) or None,
            nominal_power=_as_float(
                data.get(CONF_NOMINAL_POWER), DEFAULT_NOMINAL_POWER
            ),
            gate_entity=data.get(CONF_GATE_ENTITY) or None,
            priority=_as_int(data.get(CONF_PRIORITY), DEFAULT_PRIORITY),
            value_entity=data.get(CONF_VALUE_ENTITY) or None,
            external_entity=data.get(CONF_EXTERNAL_ENTITY) or None,
            min_on_minutes=_as_int(
                data.get(CONF_MIN_ON_MINUTES), DEFAULT_MIN_ON_MINUTES
            ),
            min_off_minutes=_as_int(
                data.get(CONF_MIN_OFF_MINUTES), DEFAULT_MIN_OFF_MINUTES
            ),
            warmup_seconds=_as_int(
                data.get(CONF_WARMUP_SECONDS), DEFAULT_WARMUP_SECONDS
            ),
            allow_deep_off=bool(data.get(CONF_ALLOW_DEEP_OFF, False)),
            shed_is_shutdown=bool(data.get(CONF_SHED_IS_SHUTDOWN, False)),
            control_from=data.get(CONF_CONTROL_FROM) or None,
            control_until=data.get(CONF_CONTROL_UNTIL) or None,
            learned_power=learned_power,
        )

    @property
    def estimated_power(self) -> float:
        """Best available guess of what this load draws, in watts.

        A measured value always beats a typed one. The nominal figure exists
        only to give the engine something to reason with before the first
        successful measurement -- and for the Linky case, where a measurement
        may never become possible at all.
        """
        return self.learned_power if self.learned_power else self.nominal_power

    @property
    def has_run_control(self) -> bool:
        """Can this load be started and stopped at all?

        A load with neither a switch nor a pair of buttons is not controllable;
        it can still be observed, which is a legitimate way to use this
        integration while setting it up.
        """
        return bool(self.run_switch or (self.run_on_button and self.run_off_button))


@dataclass(slots=True)
class LoadRuntime:
    """Mutable per-load memory carried from one control cycle to the next."""

    is_on: bool | None = None
    # What we last commanded, for a load whose run state cannot be read back
    # (Braiins-style pause/resume buttons publish no state of their own).
    assumed_on: bool | None = None
    last_on: datetime | None = None
    last_off: datetime | None = None
    warmup_until: datetime | None = None
    # Set when the wake button has been pressed and the run command still has
    # to follow, once the machine has had time to boot.
    wake_until: datetime | None = None
    deep_off: bool = False
    # Starts commanded that never produced a running load. A machine that is
    # powered down, unplugged or off the network answers every start the same
    # way -- silently -- and without this tally the loop would order one every
    # few minutes for as long as it stays away.
    failed_starts: int = 0
    # Set when a clean shutdown has been ordered: until it passes, the run
    # state still reads `on` and must not be believed.
    shutdown_until: datetime | None = None
    # When to check whether the last start actually worked. Set to the end of
    # the warm-up, because before that a load is legitimately not running yet.
    start_check_due: datetime | None = None
    # Smoothed grid reading captured just before a start, used to measure what
    # the load actually drew once it is up.
    baseline_grid: float | None = None
    learn_due: datetime | None = None
    runtime_today: float = 0.0
    managed: bool = True
    power_limit: float | None = None
    last_reason: str = "not evaluated yet"
    last_state: str = LOAD_UNKNOWN


@dataclass(slots=True)
class LoadReport:
    """Everything the entities of one load need, computed once per cycle."""

    subentry_id: str
    name: str
    state: str
    is_on: bool | None
    should_run: bool
    reason: str
    managed: bool
    priority: int
    estimated_power: float
    learned_power: float | None
    measured_power: float | None
    power_limit: float | None
    value: float | None
    runtime_today: float
    locked: bool
    blocked: bool
    deep_off: bool
    warming_up: bool


@dataclass(slots=True)
class AllocatorSnapshot:
    """The whole picture at the end of one control cycle."""

    mode: str
    dry_run: bool
    status: str
    last_decision: str
    grid_power: float | None
    grid_raw: float | None
    surplus: float | None
    surplus_known: bool
    pv_power: float | None
    allocated_power: float
    price: float | None
    battery_soc: float | None
    battery_power: float | None
    headroom: float | None
    add_streak: int
    shed_streak: int
    loads: dict[str, LoadReport] = field(default_factory=dict)
