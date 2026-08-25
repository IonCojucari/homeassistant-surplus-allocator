"""Setting the integration up the way Home Assistant does.

Everything else in this suite drives the coordinator directly, which is fast
and precise but skips the part that actually breaks in production: platforms
being forwarded, entities landing on the right device, a subentry that gained
or lost a field, and the reload listener. This module pays for a full setup a
handful of times to cover exactly that.
"""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.surplus_allocator.const import (
    CONF_GRID_CONVENTION,
    CONF_LEARNED_POWER,
    CONF_SMOOTHING,
    DEFAULT_MODE,
    DOMAIN,
    GRID_IMPORT_ONLY,
    MODE_SURPLUS,
)

from .conftest import make_entry, make_load


@pytest.fixture
async def loaded(hass: HomeAssistant):
    """A site with two loads, fully set up."""
    hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("switch.miner_a", "off")
    hass.states.async_set("switch.miner_b", "off")

    entry = make_entry(
        **{CONF_GRID_CONVENTION: GRID_IMPORT_ONLY, CONF_SMOOTHING: 1},
        loads=[
            make_load(name="Miner A", run_switch="switch.miner_a"),
            make_load(name="Miner B", run_switch="switch.miner_b"),
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_the_entry_loads(hass: HomeAssistant, loaded) -> None:
    assert loaded.state is ConfigEntryState.LOADED
    assert loaded.runtime_data is not None


async def test_the_entry_unloads_cleanly(hass: HomeAssistant, loaded) -> None:
    assert await hass.config_entries.async_unload(loaded.entry_id)
    await hass.async_block_till_done()
    assert loaded.state is ConfigEntryState.NOT_LOADED


async def test_the_site_controls_exist_and_are_safe_by_default(
    hass: HomeAssistant, loaded
) -> None:
    """The two settings that decide whether anything can be commanded at all.

    Manual and dry-run: an entry that has just been added must command nothing
    until the user says otherwise.
    """
    mode = hass.states.get("select.test_site_mode")
    assert mode is not None
    assert mode.state == DEFAULT_MODE

    dry_run = hass.states.get("switch.test_site_dry_run")
    assert dry_run is not None
    assert dry_run.state == "on"


async def test_each_load_gets_its_own_device(hass: HomeAssistant, loaded) -> None:
    """A device per load is what lets one be deleted without touching the rest."""
    devices = dr.async_entries_for_config_entry(
        dr.async_get(hass), loaded.entry_id
    )
    names = {device.name for device in devices}
    assert "Miner A" in names
    assert "Miner B" in names


async def test_load_entities_are_attached_to_their_own_subentry(
    hass: HomeAssistant, loaded
) -> None:
    """Not merely to the entry: an entity registered against the hub would
    survive its load being deleted, and haunt the dashboard."""
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, loaded.entry_id)
    subentry_ids = set(loaded.subentries)

    per_load = [e for e in entities if e.config_subentry_id in subentry_ids]
    assert per_load, "no entity was registered against a load subentry"
    # Five per load: state, learned power, run time, managed, should run.
    assert len(per_load) == 2 * 5


async def test_the_hub_publishes_its_decision(hass: HomeAssistant, loaded) -> None:
    """`last_decision` is the sensor a user reads to understand a dry run, so
    it must say something from the very first cycle."""
    decision = hass.states.get("sensor.test_site_last_decision")
    assert decision is not None
    assert decision.state not in ("unknown", "unavailable", "")


async def test_changing_a_setting_reloads_the_entry(
    hass: HomeAssistant, loaded
) -> None:
    coordinator = loaded.runtime_data
    assert coordinator.mode == DEFAULT_MODE

    hass.config_entries.async_update_entry(
        loaded, options={**loaded.options, "grid_setpoint": 90.0}
    )
    await hass.async_block_till_done()

    assert loaded.state is ConfigEntryState.LOADED
    assert loaded.runtime_data.grid_setpoint == 90.0


async def test_a_learned_power_write_does_not_reload_the_entry(
    hass: HomeAssistant, loaded
) -> None:
    """The subtlest failure mode in this integration.

    The coordinator writes a measured power back into the subentry several
    times a day. If that counted as a configuration change, every measurement
    would reload the entry and restart the very loop that had just learned
    something -- losing its debounce counters, its warm-up timers and its daily
    run times each time. The identity check below is the assertion: a reload
    would replace the coordinator object.
    """
    coordinator = loaded.runtime_data
    coordinator.restore_mode(MODE_SURPLUS)

    subentry_id, subentry = next(iter(loaded.subentries.items()))
    hass.config_entries.async_update_subentry(
        loaded, subentry, data={**subentry.data, CONF_LEARNED_POWER: 237.0}
    )
    await hass.async_block_till_done()

    assert loaded.runtime_data is coordinator
    assert coordinator.mode == MODE_SURPLUS


async def test_a_missing_grid_sensor_still_loads(hass: HomeAssistant) -> None:
    """Not a failure of the integration but a fact about the site.

    Raising `ConfigEntryNotReady` here would mark every entity unavailable,
    including the one sensor that explains what is wrong.
    """
    entry = make_entry(
        **{CONF_GRID_CONVENTION: GRID_IMPORT_ONLY},
        loads=[make_load(name="Miner A", run_switch="switch.miner_a")],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    # In the default manual mode the meter is never consulted, so the status is
    # `disabled` and says so -- the mode, not the missing sensor, is the reason
    # nothing is happening.
    assert hass.states.get("sensor.test_site_status").state == "disabled"

    # Only a mode that commands something has an opinion about the meter.
    await entry.runtime_data.async_set_mode(MODE_SURPLUS)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.test_site_status").state == "no_signal"
