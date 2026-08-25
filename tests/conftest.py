"""Shared fixtures.

The tests are written against a real Home Assistant core, not against mocks of
it, because most of what can go wrong in a custom integration goes wrong at the
seams: a selector schema core refuses, a subentry shape that changed, an entity
added under the wrong device. Those are invisible to a test that stubs `hass`.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.surplus_allocator.const import (
    CONF_GRID_CONVENTION,
    CONF_GRID_ENTITY,
    CONF_NOMINAL_POWER,
    CONF_RUN_SWITCH,
    DOMAIN,
    GRID_SIGNED,
    SUBENTRY_TYPE_LOAD,
)
from custom_components.surplus_allocator.coordinator import SurplusCoordinator


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load an integration living in `custom_components`.

    Without it every `async_setup` in this suite fails with "Integration
    surplus_allocator not found", which looks like a packaging bug and is not.
    """
    yield


def make_load(
    *,
    name: str = "Miner",
    run_switch: str | None = "switch.miner",
    nominal_power: float = 150.0,
    **extra: Any,
) -> ConfigSubentryData:
    """One load subentry, with only the fields a test cares about spelled out.

    Everything else is left to `LoadConfig.from_subentry`, which is the code
    path a real subentry written by the UI takes as well.
    """
    data: dict[str, Any] = {CONF_NOMINAL_POWER: nominal_power, **extra}
    if run_switch is not None:
        data[CONF_RUN_SWITCH] = run_switch
    return ConfigSubentryData(
        data=data,
        subentry_type=SUBENTRY_TYPE_LOAD,
        title=name,
        unique_id=None,
    )


def make_entry(
    *,
    loads: list[ConfigSubentryData] | None = None,
    **options: Any,
) -> MockConfigEntry:
    """A site entry with sane defaults, overridable field by field."""
    data = {
        CONF_GRID_ENTITY: "sensor.grid",
        CONF_GRID_CONVENTION: GRID_SIGNED,
        **options,
    }
    return MockConfigEntry(
        domain=DOMAIN,
        title="Test site",
        data=data,
        subentries_data=loads or [],
    )


@pytest.fixture
def coordinator_factory(hass: HomeAssistant):
    """Build a coordinator directly, without setting up the platforms.

    The decision engine is the thing under test in most of this suite, and
    driving it through a full entry setup would mean an event loop, entity
    registration and a real update interval for every assertion about a
    threshold. `async_refresh` on a bare coordinator runs exactly one cycle,
    synchronously enough to reason about.
    """

    def _build(entry: MockConfigEntry) -> SurplusCoordinator:
        entry.add_to_hass(hass)
        return SurplusCoordinator(hass, entry)

    return _build


@pytest.fixture
def no_service_calls():
    """Stop the coordinator from actually calling `switch.turn_on` & friends.

    Tests that assert on a *decision* should not depend on a switch entity
    existing; tests that assert on a *command* patch this themselves.
    """
    with patch.object(
        SurplusCoordinator, "_async_call", return_value=None
    ) as mocked:
        yield mocked
