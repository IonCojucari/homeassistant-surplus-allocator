"""One binary sensor per load: should it be running, and why.

The `reason` attribute is the point of this entity. `should_run` on its own
answers a question nobody actually has -- the interesting question is always
"why is that miner not running while the sun is out", and the answer is one of
a dozen perfectly good reasons: a gate is off, a minimum off-time has not
elapsed, the surplus estimate is short of what the load needs, the export has
only been confirmed for four of the six cycles required. All of them are
written out in a sentence, on the entity of the load concerned.
"""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SurplusConfigEntry
from .coordinator import SurplusCoordinator
from .entity import LoadEntity
from .models import LoadConfig


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SurplusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    for load in coordinator.loads.values():
        async_add_entities(
            [ShouldRunBinarySensor(coordinator, load)],
            config_subentry_id=load.subentry_id,
        )


class ShouldRunBinarySensor(LoadEntity, BinarySensorEntity):
    """What the engine wants for this load, whether or not it acted on it.

    In dry-run, and in `manual` mode, this is the whole output of the
    integration for that load: the decision without the command. It is also
    what an automation should key off if the user would rather drive their
    hardware themselves -- the allocator then becomes a recommendation engine
    and nothing more, which is a legitimate way to run it forever.
    """

    def __init__(self, coordinator: SurplusCoordinator, load: LoadConfig) -> None:
        super().__init__(coordinator, load, "should_run")

    @property
    def is_on(self) -> bool | None:
        report = self.report
        return report.should_run if report else None

    @property
    def extra_state_attributes(self) -> dict:
        report = self.report
        if report is None:
            return {}
        return {
            "reason": report.reason,
            "state": report.state,
            "priority": report.priority,
            "estimated_power": report.estimated_power,
        }
