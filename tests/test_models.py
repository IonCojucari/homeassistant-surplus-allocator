"""Turning stored data back into a load.

`LoadConfig.from_subentry` is the one place that reads data written by a
possibly older version of this integration, or hand-edited in `.storage`.
Nothing in it may raise: one malformed load must not take the whole site down
at start-up, which is a failure mode the user cannot fix from the UI because
the UI never loads.
"""

from __future__ import annotations

import pytest

from custom_components.surplus_allocator.const import (
    CONF_LEARNED_POWER,
    CONF_MIN_ON_MINUTES,
    CONF_NOMINAL_POWER,
    CONF_PRIORITY,
    CONF_RUN_OFF_BUTTON,
    CONF_RUN_ON_BUTTON,
    CONF_RUN_SWITCH,
    DEFAULT_MIN_ON_MINUTES,
    DEFAULT_NOMINAL_POWER,
    DEFAULT_PRIORITY,
    POWER_NOISE_FLOOR,
)
from custom_components.surplus_allocator.models import LoadConfig


def build(**data) -> LoadConfig:
    return LoadConfig.from_subentry("sub1", "Miner", data)


def test_an_empty_subentry_still_yields_a_usable_load() -> None:
    load = LoadConfig.from_subentry("sub1", "Miner", {})
    assert load.name == "Miner"
    assert load.nominal_power == DEFAULT_NOMINAL_POWER
    assert load.priority == DEFAULT_PRIORITY
    assert load.min_on_minutes == DEFAULT_MIN_ON_MINUTES


@pytest.mark.parametrize("value", ["not a number", None, "", [], {}])
def test_a_corrupt_number_falls_back_to_its_default(value) -> None:
    assert build(**{CONF_NOMINAL_POWER: value}).nominal_power == DEFAULT_NOMINAL_POWER
    assert build(**{CONF_PRIORITY: value}).priority == DEFAULT_PRIORITY
    assert (
        build(**{CONF_MIN_ON_MINUTES: value}).min_on_minutes == DEFAULT_MIN_ON_MINUTES
    )


def test_numbers_stored_as_strings_are_accepted() -> None:
    """A hand-edited `.storage` and some older HA versions both produce these."""
    load = build(**{CONF_NOMINAL_POWER: "244", CONF_PRIORITY: "70"})
    assert load.nominal_power == 244.0
    assert load.priority == 70


def test_empty_entity_fields_become_none_not_empty_strings() -> None:
    """An empty string would be truthy enough to reach `hass.states.get`."""
    load = build(**{CONF_RUN_SWITCH: "", CONF_RUN_ON_BUTTON: ""})
    assert load.run_switch is None
    assert load.run_on_button is None


class TestEstimatedPower:
    """A measured value always beats a typed one."""

    def test_the_nominal_figure_is_used_until_something_is_measured(self) -> None:
        assert build(**{CONF_NOMINAL_POWER: 200}).estimated_power == 200.0

    def test_a_learned_value_wins(self) -> None:
        load = build(**{CONF_NOMINAL_POWER: 200, CONF_LEARNED_POWER: 237.0})
        assert load.estimated_power == 237.0

    def test_a_learned_value_in_the_noise_is_discarded(self) -> None:
        """Below the noise floor the measurement is of the meter, not the load.

        Keeping it would pin the estimate near zero and let the engine start
        every load it has, believing they cost nothing.
        """
        load = build(
            **{CONF_NOMINAL_POWER: 200, CONF_LEARNED_POWER: POWER_NOISE_FLOOR - 1}
        )
        assert load.learned_power is None
        assert load.estimated_power == 200.0


class TestRunControl:
    """What counts as controllable, and what is only observable."""

    def test_a_switch_is_run_control(self) -> None:
        assert build(**{CONF_RUN_SWITCH: "switch.miner"}).has_run_control is True

    def test_a_complete_button_pair_is_run_control(self) -> None:
        """Braiins OS publishes a pause and a resume button and no switch."""
        load = build(
            **{
                CONF_RUN_ON_BUTTON: "button.resume",
                CONF_RUN_OFF_BUTTON: "button.pause",
            }
        )
        assert load.has_run_control is True

    def test_half_a_button_pair_is_not(self) -> None:
        assert build(**{CONF_RUN_ON_BUTTON: "button.resume"}).has_run_control is False

    def test_nothing_at_all_is_not(self) -> None:
        """A legitimate way to use the integration while setting it up."""
        assert build().has_run_control is False
