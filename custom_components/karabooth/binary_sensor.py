"""KaraBooth connectivity and queue diagnostics."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory

from .entity import KaraBoothEntity

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import KaraBoothConfigEntry
    from .api import KaraBoothStatus


@dataclass(frozen=True, kw_only=True)
class KaraBoothBinarySensorDescription(BinarySensorEntityDescription):
    """Extract a binary diagnostic from the current companion status."""

    value: Callable[[KaraBoothStatus], bool | None]


BINARY_SENSORS = (
    KaraBoothBinarySensorDescription(
        key="host_online",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        value=lambda data: data.host_online,
    ),
    KaraBoothBinarySensorDescription(
        key="queue_truncated",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: data.queue.truncated if data.queue else None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KaraBoothConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add connectivity and queue diagnostics."""
    async_add_entities(
        KaraBoothBinarySensor(entry, description) for description in BINARY_SENSORS
    )


class KaraBoothBinarySensor(KaraBoothEntity, BinarySensorEntity):
    """Expose one diagnostic field."""

    entity_description: KaraBoothBinarySensorDescription

    def __init__(
        self, entry: KaraBoothConfigEntry, description: KaraBoothBinarySensorDescription
    ) -> None:
        """Set entity metadata and its field selector."""
        super().__init__(entry, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Read this diagnostic without issuing another request."""
        return self.entity_description.value(self.coordinator.data)
