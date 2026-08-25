"""Reading foreign entities.

Every number the engine acts on is written by somebody else, so these are the
tests that decide whether a Shelly publishing kilowatts silently becomes a
factor-of-a-thousand error in a switching decision.
"""

from __future__ import annotations

from datetime import time as dt_time

import pytest
from homeassistant.core import HomeAssistant

from custom_components.surplus_allocator.helpers import (
    in_time_window,
    parse_time,
    read_float,
    read_number_bounds,
    read_power,
    read_sum_power,
    read_truthy,
    snap_to_step,
)


def set_power(hass: HomeAssistant, entity_id: str, value, unit: str | None) -> None:
    attrs = {"unit_of_measurement": unit} if unit is not None else {}
    hass.states.async_set(entity_id, value, attrs)


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("1500", "W", 1500.0),
        ("1.5", "kW", 1500.0),
        ("1500", "VA", 1500.0),
        ("1.5", "kVA", 1500.0),
        ("0.0015", "MW", 1500.0),
        ("1500000", "mW", 1500.0),
        # No unit at all is the shape of a bare template sensor written for
        # this integration, and watts is the only safe guess.
        ("1500", None, 1500.0),
        ("1500", "", 1500.0),
    ],
)
async def test_read_power_converts_declared_units(
    hass: HomeAssistant, value, unit, expected
) -> None:
    set_power(hass, "sensor.p", value, unit)
    assert read_power(hass, "sensor.p") == pytest.approx(expected)


async def test_read_power_refuses_an_unknown_unit(hass: HomeAssistant) -> None:
    """An unrecognised unit is None, never a bare number.

    Guessing here would mean switching a load on the strength of a figure whose
    scale nobody knows.
    """
    set_power(hass, "sensor.p", "1500", "horsepower")
    assert read_power(hass, "sensor.p") is None


@pytest.mark.parametrize("state", ["unavailable", "unknown", "not a number", ""])
async def test_read_power_survives_junk(hass: HomeAssistant, state) -> None:
    set_power(hass, "sensor.p", state, "W")
    assert read_power(hass, "sensor.p") is None


async def test_read_power_of_a_missing_entity_is_none(hass: HomeAssistant) -> None:
    assert read_power(hass, "sensor.never_created") is None
    assert read_power(hass, None) is None


async def test_read_sum_power_ignores_the_unreadable_member(
    hass: HomeAssistant,
) -> None:
    """One inverter rebooting must not erase the whole production estimate."""
    set_power(hass, "sensor.pv1", "800", "W")
    set_power(hass, "sensor.pv2", "unavailable", "W")
    set_power(hass, "sensor.pv3", "0.4", "kW")
    assert read_sum_power(hass, ["sensor.pv1", "sensor.pv2", "sensor.pv3"]) == 1200.0


async def test_read_sum_power_is_none_when_nothing_reads(hass: HomeAssistant) -> None:
    """None, not zero. Zero would mean "the sun has set", which is a lie."""
    set_power(hass, "sensor.pv1", "unavailable", "W")
    assert read_sum_power(hass, ["sensor.pv1"]) is None
    assert read_sum_power(hass, []) is None
    assert read_sum_power(hass, None) is None


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("on", True),
        ("home", True),
        ("true", True),
        ("Open", True),
        ("off", False),
        ("not_home", False),
        ("closed", False),
        # EMHASS publishes a deferrable load's command as watts to run at.
        ("1200", True),
        ("0", False),
        ("gibberish", None),
    ],
)
async def test_read_truthy(hass: HomeAssistant, state, expected) -> None:
    hass.states.async_set("binary_sensor.gate", state)
    assert read_truthy(hass, "binary_sensor.gate") is expected


async def test_read_float_does_not_interpret_units(hass: HomeAssistant) -> None:
    """A price in EUR/kWh must survive being read; it is not a power."""
    hass.states.async_set("sensor.price", "0.2016", {"unit_of_measurement": "EUR/kWh"})
    assert read_float(hass, "sensor.price") == pytest.approx(0.2016)


async def test_read_number_bounds(hass: HomeAssistant) -> None:
    hass.states.async_set(
        "number.limit", "600", {"min": 100, "max": 1200, "step": 100}
    )
    assert read_number_bounds(hass, "number.limit") == (100.0, 1200.0, 100.0)


async def test_read_number_bounds_needs_min_and_max(hass: HomeAssistant) -> None:
    hass.states.async_set("number.limit", "600", {"step": 100})
    assert read_number_bounds(hass, "number.limit") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (640, 600.0),  # onto the step grid
        (660, 700.0),
        (50, 100.0),  # clamped low
        (5000, 1200.0),  # clamped high
    ],
)
def test_snap_to_step(value, expected) -> None:
    assert snap_to_step(value, 100.0, 1200.0, 100.0) == expected


def test_snap_to_step_without_a_step_only_clamps() -> None:
    assert snap_to_step(637.891, 100.0, 1200.0, 0.0) == 637.89


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("22:30", dt_time(22, 30)),
        ("22:30:15", dt_time(22, 30, 15)),
        ("7", dt_time(7, 0)),
        ("", None),
        (None, None),
        ("not a time", None),
        ("25:00", None),
    ],
)
def test_parse_time(value, expected) -> None:
    assert parse_time(value) == expected


class TestTimeWindow:
    """The overnight window is the one that breaks naive implementations."""

    def test_no_bounds_is_always_open(self) -> None:
        assert in_time_window(dt_time(3, 0), None, None) is True

    def test_ordinary_daytime_window(self) -> None:
        assert in_time_window(dt_time(10, 0), "08:00", "18:00") is True
        assert in_time_window(dt_time(7, 59), "08:00", "18:00") is False
        assert in_time_window(dt_time(18, 0), "08:00", "18:00") is False

    def test_window_wrapping_midnight(self) -> None:
        """"22:00 to 06:00" is a night tariff, not an empty window."""
        assert in_time_window(dt_time(23, 0), "22:00", "06:00") is True
        assert in_time_window(dt_time(2, 0), "22:00", "06:00") is True
        assert in_time_window(dt_time(12, 0), "22:00", "06:00") is False

    def test_one_sided_windows(self) -> None:
        assert in_time_window(dt_time(9, 0), "08:00", None) is True
        assert in_time_window(dt_time(7, 0), "08:00", None) is False
        assert in_time_window(dt_time(7, 0), None, "08:00") is True
        assert in_time_window(dt_time(9, 0), None, "08:00") is False
