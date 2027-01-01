"""Number platform for Orion Sleep — adjustable temperature offsets."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import OrionDataUpdateCoordinator
from .entity import OrionBaseEntity
from .official_reader import APP_SCHEDULE

_LOGGER = logging.getLogger(__name__)

# (key, translation_key, icon, schedule_field)
OFFSET_NUMBER_DEFS: tuple[tuple[str, str, str, str], ...] = (
    ("bedtime_temp_offset", "bedtime_temp_offset", "mdi:thermometer", "bedtime_temp"),
    (
        "phase_1_temp_offset",
        "phase_1_temp_offset",
        "mdi:thermometer-chevron-down",
        "phase_1_temp",
    ),
    (
        "phase_2_temp_offset",
        "phase_2_temp_offset",
        "mdi:thermometer-chevron-up",
        "phase_2_temp",
    ),
    (
        "wakeup_temp_offset",
        "wakeup_temp_offset",
        "mdi:thermometer-alert",
        "wakeup_temp",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Orion Sleep number entities."""
    coordinator: OrionDataUpdateCoordinator = entry.runtime_data
    entities: list[NumberEntity] = []

    for device in coordinator.devices:
        device_id = device.get("id")
        if not device_id:
            continue
        for key, trans_key, icon, field in OFFSET_NUMBER_DEFS:
            entities.append(
                OrionTempOffsetNumber(
                    coordinator, device_id, key, trans_key, icon, field
                )
            )
        entities.append(OrionLedBrightnessNumber(coordinator, device_id))

    async_add_entities(entities)


class OrionTempOffsetNumber(OrionBaseEntity, NumberEntity):
    """Adjustable temperature offset for a schedule phase.

    Displays and accepts values in the app's offset scale (-10 to +10).
    When the user sets a value, the offset is converted to absolute Celsius
    via the device's non-linear lookup table and sent to the API as a
    schedule update for today's day-of-week.
    """

    _official_source = APP_SCHEDULE
    _changed_by = ("schedule",)
    _is_app_control = True
    _attr_native_min_value = -10
    _attr_native_max_value = 10
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        coordinator: OrionDataUpdateCoordinator,
        device_id: str,
        key: str,
        translation_key: str,
        icon: str,
        schedule_field: str,
    ) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_{key}"
        self._attr_translation_key = translation_key
        self._attr_icon = icon
        self._schedule_field = schedule_field

    @property
    def native_value(self) -> float | None:
        """Return the current offset value from today's schedule."""
        if not self._is_state_current():
            return None
        schedule = self.coordinator.get_app_schedule()
        if not schedule:
            return None
        celsius = schedule.get(self._schedule_field)
        return self._celsius_to_offset(celsius)

    async def async_set_native_value(self, value: float) -> None:
        """Set the temperature offset — converts to Celsius and updates schedule."""
        celsius = self._offset_to_celsius(value)
        if celsius is None:
            _LOGGER.error("Could not convert offset %s to Celsius", value)
            return

        self.coordinator.require_app_user()
        # The dict on display also names the day to write, so both always match.
        schedule = self.coordinator.get_app_schedule()
        if self.coordinator.official and (schedule or {}).get("day") is None:
            raise HomeAssistantError(
                "Today's schedule could not be read from Orion, so nothing was "
                "changed. This is retried automatically; try again in a few minutes."
            )
        if not schedule:
            _LOGGER.error("No schedule available to update")
            return

        day = schedule.get("day")
        if day is None:
            _LOGGER.error("No day field in today's schedule")
            return

        await self.coordinator.async_app_write(
            self.coordinator.api_client.update_schedule_temperature(
                day=day,
                field=self._schedule_field,
                celsius=celsius,
            ),
            *self._changed_by,
        )
        await self.coordinator.async_refresh_after_control(live_only=False)


class OrionLedBrightnessNumber(OrionBaseEntity, NumberEntity):
    """LED brightness (0-100). Reads live state; writes via device_action."""

    _official_source = "live"
    _is_app_control = True
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER
    _attr_translation_key = "led_brightness"
    _attr_icon = "mdi:brightness-6"

    def __init__(
        self,
        coordinator: OrionDataUpdateCoordinator,
        device_id: str,
    ) -> None:
        super().__init__(coordinator, device_id)
        self._changed_by = (f"{device_id}:led",)
        self._attr_unique_id = f"{device_id}_led_brightness"

    @property
    def native_value(self) -> float | None:
        if not self._is_state_current():
            return None
        return self.coordinator.led_brightness(self._device_id)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_app_write(
            self.coordinator.api_client.device_action(
                self._device_id, "device_led_brightness", value=int(value)
            ),
            *self._changed_by,
        )
        await self.coordinator.async_refresh_after_control()
