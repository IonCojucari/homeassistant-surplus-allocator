"""The mode selector: the one control that decides how much authority the loop has.

It defaults to `manual` and restores whatever it was set to before a restart.
Defaulting to anything else would mean that installing the integration, filling
in a meter and adding a miner is enough to start switching hardware -- before
the user has had a chance to check that the meter convention is even right. The
first thing a new installation should produce is numbers, not actions.
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import SurplusConfigEntry
from .const import DEFAULT_MODE, MODES
from .coordinator import SurplusCoordinator
from .entity import HubEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SurplusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([ModeSelect(entry.runtime_data)])


class ModeSelect(HubEntity, SelectEntity, RestoreEntity):
    """How the allocator is allowed to behave.

    off       nothing runs; the loop actively stops what is running.
    surplus   loads run only on surplus. The core mode.
    economic  surplus, plus anything whose break-even price beats the current
              price of electricity -- that one is allowed to import.
    always    everything eligible runs, surplus or not.
    manual    the loop watches and explains, and touches nothing.
    external  every load follows its own external command entity, which is how
              an EMHASS or Solar Optimizer plan gets executed by this
              integration's safeguards instead of directly.
    """

    _attr_options = MODES

    def __init__(self, coordinator: SurplusCoordinator) -> None:
        super().__init__(coordinator, "mode")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state in MODES:
            # Restored without asking for a refresh: the coordinator's next
            # scheduled cycle is at most `control_interval` away, and forcing
            # one from inside `async_added_to_hass` would run the engine while
            # the sibling entities of this platform are still being added.
            self.coordinator.restore_mode(last_state.state)

    @property
    def current_option(self) -> str:
        return self.coordinator.mode or DEFAULT_MODE

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_mode(option)
        self.async_write_ha_state()
