"""KaraBooth status sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory

from .entity import MAX_TEXT_LENGTH, KaraBoothEntity

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import KaraBoothConfigEntry
    from .api import KaraBoothStatus


@dataclass(frozen=True, kw_only=True)
class KaraBoothSensorDescription(SensorEntityDescription):
    """Extract a sensor value from the current companion status."""

    value: Callable[[KaraBoothStatus], str | int | None]


SENSORS = (
    KaraBoothSensorDescription(
        key="application_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: data.kara_booth_version,
    ),
    KaraBoothSensorDescription(
        key="room_state",
        device_class=SensorDeviceClass.ENUM,
        options=["stopped", "starting", "online", "reconnecting", "stopping", "failed"],
        value=lambda data: data.room.state if data.room else None,
    ),
    KaraBoothSensorDescription(
        key="join_url", value=lambda data: data.room.join_url if data.room else None
    ),
    KaraBoothSensorDescription(
        key="queued_requests",
        value=lambda data: data.queue.queued if data.queue else None,
    ),
    KaraBoothSensorDescription(
        key="pending_requests",
        value=lambda data: data.queue.pending if data.queue else None,
    ),
    KaraBoothSensorDescription(
        key="playback_state",
        device_class=SensorDeviceClass.ENUM,
        options=["idle", "playing", "paused"],
        value=lambda data: data.playback.status if data.playback else None,
    ),
    KaraBoothSensorDescription(
        key="song_title",
        entity_registry_enabled_default=False,
        value=lambda data: data.playback.title if data.playback else None,
    ),
    KaraBoothSensorDescription(
        key="artist",
        entity_registry_enabled_default=False,
        value=lambda data: data.playback.artist if data.playback else None,
    ),
    KaraBoothSensorDescription(
        key="singer",
        entity_registry_enabled_default=False,
        value=lambda data: data.playback.singer if data.playback else None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KaraBoothConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add all read-only sensors."""
    async_add_entities(KaraBoothSensor(entry, description) for description in SENSORS)


class KaraBoothSensor(KaraBoothEntity, SensorEntity):
    """Expose a single value from the polled status."""

    entity_description: KaraBoothSensorDescription

    def __init__(
        self, entry: KaraBoothConfigEntry, description: KaraBoothSensorDescription
    ) -> None:
        """Set entity metadata and its field selector."""
        super().__init__(entry, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> str | int | None:
        """Read a value within Home Assistant's state length limit."""
        value = self.entity_description.value(self.coordinator.data)
        return value[:MAX_TEXT_LENGTH] if isinstance(value, str) else value
