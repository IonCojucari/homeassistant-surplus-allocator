"""Reading foreign entities without ever trusting them.

Every number this integration acts on comes from an entity written by somebody
else: an inverter integration, a Shelly, a Modbus register, a template. Any of
them can be missing, `unavailable` during a reload, `unknown` before its first
poll, a string, or expressed in kilowatts on a Tuesday because the user edited
a template. None of that may crash the control loop, and -- worse -- none of it
may be silently read as zero, because zero is a *meaningful* value here: zero
import is the signal that says "you are exporting, add a load".

So the rule throughout: unreadable is None, and None propagates. The engine is
written to hold still when it does not know, never to guess.
"""

from __future__ import annotations

from datetime import time as dt_time

from homeassistant.const import STATE_HOME, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant

# Multipliers onto watts, keyed by the unit an entity declares. Home Assistant
# has unit converters for this, but they raise on unknown units and the whole
# point here is to survive whatever a template author wrote.
#
# VA is accepted as if it were W. That is wrong in the general case -- apparent
# power exceeds active power by the power factor -- but it is the only thing a
# Linky publishes over the TIC, and refusing it would mean refusing the very
# meter this integration was written for. The error is a few percent on a
# resistive-ish house load and always in the pessimistic direction (VA >= W),
# which for a threshold on *import* means acting slightly early. Documented in
# the README rather than silently corrected, because a correction factor would
# be a lie with more decimals.
_POWER_UNITS: dict[str, float] = {
    "W": 1.0,
    "VA": 1.0,
    "kW": 1000.0,
    "kVA": 1000.0,
    "MW": 1_000_000.0,
    "mW": 0.001,
}

_UNAVAILABLE = (STATE_UNAVAILABLE, STATE_UNKNOWN, None, "")

# States that count as "yes" for a gate or an external command. Numbers are
# handled separately: EMHASS publishes its deferrable-load command as a number
# of watts, and Solar Optimizer as an on/off switch.
_TRUTHY = {STATE_ON, STATE_HOME, "true", "yes", "1", "open", "active", "heat"}
_FALSY = {"off", "not_home", "false", "no", "0", "closed", "inactive", "idle"}


def read_raw(hass: HomeAssistant, entity_id: str | None) -> str | None:
    """Return an entity's state string, or None if there is nothing usable."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in _UNAVAILABLE:
        return None
    return state.state


def read_float(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """Return an entity's state as a float, with no unit interpretation.

    For percentages and prices, where the unit is either implied by the field
    or genuinely free-form (EUR/kWh, ct/kWh, whatever the tariff integration
    decided to print).
    """
    raw = read_raw(hass, entity_id)
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def read_power(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """Return an entity's state in watts, converting from its declared unit.

    An entity that declares no unit at all is taken to be in watts: that is
    what a bare template sensor built for this purpose looks like, and guessing
    kilowatts there would be a factor of a thousand in the dangerous direction.
    An entity that declares a unit nobody recognises is refused outright rather
    than assumed -- an unknown unit is a real reason not to switch a heater.
    """
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in _UNAVAILABLE:
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None

    unit = state.attributes.get("unit_of_measurement")
    if unit in (None, ""):
        return value
    factor = _POWER_UNITS.get(str(unit).strip())
    if factor is None:
        return None
    return value * factor


def read_sum_power(hass: HomeAssistant, entity_ids: list[str] | None) -> float | None:
    """Sum several power entities, ignoring the ones that cannot be read.

    Returns None only when *none* of them could be read. A three-string PV
    array whose middle inverter is rebooting still says something useful about
    production, and holding the whole estimate hostage to the weakest member
    would make the fallback estimate disappear exactly during an inverter
    hiccup.
    """
    if not entity_ids:
        return None
    values = [v for e in entity_ids if (v := read_power(hass, e)) is not None]
    if not values:
        return None
    return sum(values)


def read_truthy(hass: HomeAssistant, entity_id: str | None) -> bool | None:
    """Interpret an entity as a yes/no command, or None if it says nothing.

    Numeric states are read as "greater than zero means yes", which is what
    makes an EMHASS `sensor.p_deferrable0_state` (watts to run at) usable as an
    external command without a template in between.
    """
    raw = read_raw(hass, entity_id)
    if raw is None:
        return None
    lowered = raw.strip().lower()
    if lowered in _TRUTHY:
        return True
    if lowered in _FALSY:
        return False
    try:
        return float(lowered) > 0
    except (TypeError, ValueError):
        return None


def read_number_bounds(
    hass: HomeAssistant, entity_id: str | None
) -> tuple[float, float, float] | None:
    """Return (min, max, step) of a `number` entity, or None.

    Read from the live entity rather than configured by hand because the device
    is the authority: hass-miner exposes `number.<title>_power_limit` with the
    bounds the firmware accepts and a step of 100 W, and writing a value off its
    grid is refused by the service call.
    """
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return None
    try:
        low = float(state.attributes["min"])
        high = float(state.attributes["max"])
    except (KeyError, TypeError, ValueError):
        return None
    try:
        step = float(state.attributes.get("step") or 0)
    except (TypeError, ValueError):
        step = 0.0
    return low, high, step


def snap_to_step(value: float, low: float, high: float, step: float) -> float:
    """Clamp a value into a number entity's range and onto its step grid."""
    value = max(low, min(high, value))
    if step > 0:
        value = low + round((value - low) / step) * step
        value = max(low, min(high, value))
    # Two decimals: `number` entities reject values with more precision than
    # they declare, and no power limit in this world needs a microwatt.
    return round(value, 2)


def parse_time(value: str | None) -> dt_time | None:
    """Parse a "HH:MM" or "HH:MM:SS" string coming out of a TimeSelector."""
    if not value:
        return None
    parts = str(value).split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        second = int(parts[2]) if len(parts) > 2 else 0
        return dt_time(hour, minute, second)
    except (TypeError, ValueError, IndexError):
        return None


def in_time_window(now: dt_time, start: str | None, end: str | None) -> bool:
    """Is `now` inside the [start, end) window?

    An absent bound means "no bound on that side"; both absent means the window
    is the whole day, which is the default and the common case.

    A window whose end is before its start wraps around midnight, which is not
    a curiosity but the normal way to say "run overnight on the cheap tariff".
    """
    begin = parse_time(start)
    stop = parse_time(end)
    if begin is None and stop is None:
        return True
    if begin is None:
        return now < stop
    if stop is None:
        return now >= begin
    if begin <= stop:
        return begin <= now < stop
    return now >= begin or now < stop
