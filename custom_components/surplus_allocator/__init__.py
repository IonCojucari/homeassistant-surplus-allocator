"""Surplus allocator: spend a photovoltaic surplus on controllable loads.

One config entry describes one site -- one grid meter and the settings that say
how to read it. Each load is a subentry, which gives it its own device, its own
entities and its own lifecycle: adding, editing or removing a miner does not
disturb the water heater next to it.

The integration is agnostic about what it drives. It knows watts, priorities
and minimum run times; it does not know what a hashrate is. Profitability, when
it matters, is read as a break-even price in EUR/kWh from a sensor somebody else
publishes -- which is what keeps the same code able to drive a water heater.
"""

from __future__ import annotations

import json
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import CONF_LEARNED_POWER
from .coordinator import SurplusCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

type SurplusConfigEntry = ConfigEntry[SurplusCoordinator]


def _fingerprint(entry: SurplusConfigEntry) -> str:
    """Everything in the entry that would change how the loop behaves.

    Pointedly excludes the learned power, which the coordinator itself writes
    back into the subentries several times a day. Without that exclusion, every
    measurement would fire the update listener, reload the entry, and restart
    the very loop that had just learned something -- losing its debounce
    counters, its warm-up timers and its daily run times in the process. Hence
    a content comparison rather than the usual unconditional reload.
    """
    subentries = {
        subentry_id: {
            "title": subentry.title,
            "data": {
                key: value
                for key, value in subentry.data.items()
                if key != CONF_LEARNED_POWER
            },
        }
        for subentry_id, subentry in entry.subentries.items()
    }
    return json.dumps(
        {
            "data": dict(entry.data),
            "options": dict(entry.options),
            "subentries": subentries,
        },
        sort_keys=True,
        default=str,
    )


async def async_setup_entry(hass: HomeAssistant, entry: SurplusConfigEntry) -> bool:
    """Set up one site."""
    coordinator = SurplusCoordinator(hass, entry)
    entry.runtime_data = coordinator

    # Never raises: the coordinator degrades instead of failing (a missing grid
    # sensor is reported as `no_signal`, not as a broken integration), so there
    # is no ConfigEntryNotReady case to handle here.
    await coordinator.async_config_entry_first_refresh()

    coordinator.config_fingerprint = _fingerprint(entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(
    hass: HomeAssistant, entry: SurplusConfigEntry
) -> None:
    """Reload only when something the user changed actually changed.

    Adding, editing or deleting a load has to rebuild the entities, and so does
    a new option; a learned power being written back must not. The fingerprint
    tells the two apart without needing a flag the coordinator would have to
    remember to set and unset around every write.
    """
    coordinator: SurplusCoordinator | None = getattr(entry, "runtime_data", None)
    current = _fingerprint(entry)
    if coordinator is not None and current == getattr(
        coordinator, "config_fingerprint", None
    ):
        coordinator.config_fingerprint = current
        return
    _LOGGER.debug("Configuration of %s changed, reloading", entry.title)
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: SurplusConfigEntry) -> bool:
    """Unload one site."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
