"""The forms, and the schemas behind them.

A config flow is the one part of an integration that can be completely broken
without anything in the log saying so: a selector core refuses raises while the
module is being imported, and the integration simply never appears in the "add
integration" list. That exact bug shipped in this project's companion
integration -- a `NumberSelector` with a step below the 0.001 core allows -- and
it is why the first test here does nothing but build every schema.
"""

from __future__ import annotations

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.surplus_allocator.config_flow import (
    _clean,
    _hub_schema,
    _load_schema,
    _validate_load,
)
from custom_components.surplus_allocator.const import (
    CONF_ALLOW_DEEP_OFF,
    CONF_GRID_CONVENTION,
    CONF_GRID_ENTITY,
    CONF_NOMINAL_POWER,
    CONF_RUN_OFF_BUTTON,
    CONF_RUN_ON_BUTTON,
    CONF_RUN_SWITCH,
    CONF_STOP_BUTTON,
    CONF_WAKE_BUTTON,
    DOMAIN,
    GRID_IMPORT_ONLY,
    SUBENTRY_TYPE_LOAD,
)

from .conftest import make_load


def test_every_schema_can_be_built() -> None:
    """Selectors are validated when the schema is constructed, not when shown.

    Cheap, and it is the check that would have caught the shipped bug.
    """
    assert _hub_schema({}, with_name=True) is not None
    assert _hub_schema({CONF_GRID_ENTITY: "sensor.grid"}, with_name=False) is not None
    assert _load_schema({}) is not None
    assert _load_schema({CONF_RUN_SWITCH: "switch.miner"}) is not None


class TestHubFlow:
    async def test_a_site_can_be_added(self, hass: HomeAssistant) -> None:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "name": "Site",
                CONF_GRID_ENTITY: "sensor.linky",
                CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
            },
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "Site"
        assert result["data"][CONF_GRID_ENTITY] == "sensor.linky"
        # The name is the entry title, not a setting stored alongside it.
        assert "name" not in result["data"]

    async def test_the_same_meter_cannot_be_added_twice(
        self, hass: HomeAssistant
    ) -> None:
        """Two entries on one meter would each read the other's effects as
        their own signal and fight over the same loads."""
        MockConfigEntry(
            domain=DOMAIN, data={CONF_GRID_ENTITY: "sensor.linky"}
        ).add_to_hass(hass)

        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "name": "Duplicate",
                CONF_GRID_ENTITY: "sensor.linky",
                CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
            },
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"

    async def test_cleared_fields_are_dropped_rather_than_stored(
        self, hass: HomeAssistant
    ) -> None:
        """Clearing a field has to really clear it.

        Note what the schema does before `_clean` ever runs: an `EntitySelector`
        refuses an empty string outright, so a cleared entity field reaches the
        flow as an absent key, and an empty multi-select as an empty list. Both
        must end up absent from the stored data -- an export sensor removed in
        the UI that kept being read would silently re-enable the measurable
        path.
        """
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "name": "Site",
                CONF_GRID_ENTITY: "sensor.linky",
                CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
                "pv_entities": [],
            },
        )
        assert "export_entity" not in result["data"]
        assert "pv_entities" not in result["data"]

    def test_clean_drops_empty_values(self) -> None:
        """The guard behind the schema, tested on its own.

        `_clean` also has to cope with the empty string, because a text field
        and an options flow replaying stored data can both produce one where a
        selector would not.
        """
        assert _clean(
            {"a": "kept", "b": "", "c": None, "d": [], "e": 0, "f": False}
        ) == {"a": "kept", "e": 0, "f": False}


class TestOptionsFlow:
    async def test_a_setting_can_be_changed_without_losing_the_loads(
        self, hass: HomeAssistant
    ) -> None:
        """Re-adding the entry would delete every load and everything learned
        about them, which is why all of the site settings live here."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Site",
            data={
                CONF_GRID_ENTITY: "sensor.linky",
                CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
            },
            subentries_data=[make_load(name="Miner")],
        )
        entry.add_to_hass(hass)

        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM

        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_GRID_ENTITY: "sensor.linky",
                CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
                "grid_setpoint": 80.0,
            },
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options["grid_setpoint"] == 80.0
        assert len(entry.subentries) == 1


class TestLoadValidation:
    """Configurations the engine could only half-honour are refused up front."""

    def test_a_load_with_no_run_control_is_refused(self) -> None:
        assert _validate_load({CONF_NOMINAL_POWER: 200})["base"] == "no_run_control"

    def test_half_a_button_pair_is_refused(self) -> None:
        """Startable and never stoppable is worse than refusing the form."""
        errors = _validate_load({CONF_RUN_ON_BUTTON: "button.resume"})
        assert errors["base"] in ("no_run_control", "incomplete_buttons")

        errors = _validate_load(
            {CONF_RUN_ON_BUTTON: "button.resume", CONF_RUN_OFF_BUTTON: ""}
        )
        assert errors["base"] in ("no_run_control", "incomplete_buttons")

    def test_a_switch_alone_is_enough(self) -> None:
        assert _validate_load({CONF_RUN_SWITCH: "switch.miner"}) == {}

    def test_a_complete_button_pair_is_enough(self) -> None:
        assert (
            _validate_load(
                {
                    CONF_RUN_ON_BUTTON: "button.resume",
                    CONF_RUN_OFF_BUTTON: "button.pause",
                }
            )
            == {}
        )

    def test_deep_off_without_a_wake_button_is_refused(self) -> None:
        """A deep off with no way back is a one-way trip that ends in a trip to
        the site to press a power button."""
        errors = _validate_load(
            {
                CONF_RUN_SWITCH: "switch.miner",
                CONF_ALLOW_DEEP_OFF: True,
                CONF_STOP_BUTTON: "button.shutdown",
            }
        )
        assert errors["base"] == "deep_off_needs_buttons"

    def test_deep_off_with_both_buttons_is_accepted(self) -> None:
        assert (
            _validate_load(
                {
                    CONF_RUN_SWITCH: "switch.miner",
                    CONF_ALLOW_DEEP_OFF: True,
                    CONF_STOP_BUTTON: "button.shutdown",
                    CONF_WAKE_BUTTON: "button.wake",
                }
            )
            == {}
        )


class TestLoadSubentryFlow:
    async def test_a_load_can_be_added(self, hass: HomeAssistant) -> None:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Site",
            data={
                CONF_GRID_ENTITY: "sensor.linky",
                CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
            },
        )
        entry.add_to_hass(hass)

        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM

        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                "name": "Miner 2",
                CONF_RUN_SWITCH: "switch.miner_2",
                CONF_NOMINAL_POWER: 244.0,
            },
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "Miner 2"
        assert result["data"][CONF_NOMINAL_POWER] == 244.0

    async def test_an_invalid_load_shows_the_error_instead_of_creating_it(
        self, hass: HomeAssistant
    ) -> None:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Site",
            data={
                CONF_GRID_ENTITY: "sensor.linky",
                CONF_GRID_CONVENTION: GRID_IMPORT_ONLY,
            },
        )
        entry.add_to_hass(hass)

        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"name": "Broken", CONF_NOMINAL_POWER: 200.0}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "no_run_control"}
