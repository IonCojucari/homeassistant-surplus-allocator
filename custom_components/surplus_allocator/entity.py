"""Base classes for the two kinds of entity this integration creates.

Every entity here is a pure reader of the snapshot the coordinator produced on
its last cycle. None of them re-derives a decision, computes a surplus or looks
at a foreign entity directly. That is deliberate: two entities computing the
same thing from the same inputs will still disagree eventually -- one refreshed
a second later than the other -- and a dashboard where `should_run` says yes
while `status` says idle is impossible to debug.
"""

from __future__ import annotations

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import SurplusCoordinator
from .models import LoadConfig, LoadReport


class HubEntity(CoordinatorEntity[SurplusCoordinator]):
    """An entity belonging to the site as a whole."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SurplusCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = coordinator.device_info


class LoadEntity(CoordinatorEntity[SurplusCoordinator]):
    """An entity belonging to one controllable load.

    The unique id is built on the subentry id rather than on the load's name,
    so renaming a load keeps its history -- and so two loads that happen to be
    called "Miner" cannot collide.
    """

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: SurplusCoordinator, load: LoadConfig, key: str
    ) -> None:
        super().__init__(coordinator)
        self.subentry_id = load.subentry_id
        self._attr_unique_id = f"{load.subentry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = coordinator.load_device_info(load)

    @property
    def report(self) -> LoadReport | None:
        """This load's slice of the last snapshot, or None if it has gone."""
        data = self.coordinator.data
        if data is None:
            return None
        return data.loads.get(self.subentry_id)

    @property
    def available(self) -> bool:
        return super().available and self.report is not None
