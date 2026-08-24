"""Two switches: one that makes the integration safe, one that scopes a load.

`dry_run` defaults to **on**, and that is the design's answer to an awkward
question: how do you convince yourself that an allocator which switches real
hardware on a real meter is doing the right thing, before letting it? With
dry-run on, the whole loop runs -- reads, smooths, debounces, decides, learns
what it would have learned -- and every command it would have sent is logged
and published in `last_decision` instead of being sent. An afternoon of that,
compared against the PV curve, is worth more than any amount of reasoning about
the code.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import SurplusConfigEntry
from .coordinator import SurplusCoordinator
from .entity import HubEntity, LoadEntity
from .models import LoadConfig


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SurplusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([DryRunSwitch(coordinator)])
    for load in coordinator.loads.values():
        async_add_entities(
            [ManagedSwitch(coordinator, load)],
            config_subentry_id=load.subentry_id,
        )


class DryRunSwitch(HubEntity, SwitchEntity, RestoreEntity):
    """Decide everything, command nothing."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SurplusCoordinator) -> None:
        super().__init__(coordinator, "dry_run")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self.coordinator.restore_dry_run(last_state.state == STATE_ON)

    @property
    def is_on(self) -> bool:
        return self.coordinator.dry_run

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_dry_run(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_dry_run(False)
        self.async_write_ha_state()


class ManagedSwitch(LoadEntity, SwitchEntity, RestoreEntity):
    """Include or exclude one load, without deleting it.

    The case this exists for: a miner being worked on, a heater whose tank is
    already hot, a machine lent to somebody for the week. Deleting the subentry
    would lose its history and its learned power; this leaves everything in
    place and simply takes the load out of the engine's reach until it is
    switched back on.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SurplusCoordinator, load: LoadConfig) -> None:
        super().__init__(coordinator, load, "managed")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self.coordinator.restore_managed(
                self.subentry_id, last_state.state == STATE_ON
            )

    @property
    def is_on(self) -> bool:
        report = self.report
        return report.managed if report else True

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_managed(self.subentry_id, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_managed(self.subentry_id, False)
        self.async_write_ha_state()
