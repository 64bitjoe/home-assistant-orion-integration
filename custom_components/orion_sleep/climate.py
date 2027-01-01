"""Climate platform for Orion Sleep.

One climate entity per device *zone* (zone_a, zone_b). Each entity reads
and writes the verified live per-zone primitive
(``PUT /v1/devices/{serial_number}/live/zones/{zoneId}``):

* current temperature  <- live measured temp (status.zones[].temp)
* target temperature   <- live setpoint (zones[].temp)
* hvac mode            <- live zone ``on`` flag
* set temperature / turn on / turn off  -> live per-zone write

The live endpoint path uses the device ``serial_number``, NOT its UUID.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import OrionDataUpdateCoordinator
from .entity import OrionBaseEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one climate entity per device zone (zone_a, zone_b)."""
    coordinator: OrionDataUpdateCoordinator = entry.runtime_data
    entities: list[OrionZoneClimateEntity] = []

    for device in coordinator.devices:
        device_id = device.get("id")
        serial = device.get("serial_number")
        if not device_id or not serial:
            continue
        for zone in device.get("zones") or []:
            zone_id = zone.get("id")
            if not zone_id:
                continue
            entities.append(
                OrionZoneClimateEntity(coordinator, device_id, serial, zone_id, device)
            )

    async_add_entities(entities)


class OrionZoneClimateEntity(OrionBaseEntity, ClimateEntity):
    """Climate entity for a single Orion bed zone.

    All state is read from the live per-zone snapshot and all writes go
    through the live per-zone endpoint, so the two sides are fully
    independent. The entity works in absolute Celsius so HA's C->F unit
    conversion applies.
    """

    _official_source = "live"
    _is_app_control = True
    _attr_hvac_modes = [HVACMode.HEAT_COOL, HVACMode.OFF]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _enable_turn_on_off_backwards_compat = False

    def __init__(
        self,
        coordinator: OrionDataUpdateCoordinator,
        device_id: str,
        serial: str,
        zone_id: str,
        device: dict,
    ) -> None:
        super().__init__(coordinator, device_id, zone_id=zone_id)
        self._serial = serial
        self._zone_id = zone_id
        self._changed_by = (f"{device_id}:{zone_id}", "away")
        self._attr_unique_id = f"{device_id}_climate_{zone_id}"
        self._attr_translation_key = f"bed_climate_{zone_id}"

        temp_range = device.get("temperature_range", {})
        self._attr_min_temp = float(temp_range.get("min", 10))
        self._attr_max_temp = float(temp_range.get("max", 45))
        self._attr_target_temperature_step = 0.5

    @property
    def current_temperature(self) -> float | None:
        """Measured temperature for this zone from the live snapshot."""
        if not self._is_source_available():
            return None
        return self.coordinator.zone_measured_temp(self._device_id, self._zone_id)

    @property
    def target_temperature(self) -> float | None:
        """Setpoint temperature for this zone from the live snapshot."""
        if not self._is_state_current():
            return None
        return self.coordinator.zone_setpoint(self._device_id, self._zone_id)

    def _is_state_unknown(self) -> bool:
        """With an official key, a missing or old reading is not taken for off."""
        return self.coordinator.official is not None and (
            not self._is_state_current()
            or self.coordinator.zone_is_on(self._device_id, self._zone_id) is None
        )

    @property
    def hvac_mode(self) -> HVACMode | None:
        """HEAT_COOL when the zone is on, otherwise OFF."""
        if self._is_state_unknown():
            return None
        if self.coordinator.zone_is_on(self._device_id, self._zone_id) is True:
            return HVACMode.HEAT_COOL
        return HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction | None:
        """Heating/idle/off from the zone's measured thermal state."""
        if self._is_state_unknown():
            return None
        if self.coordinator.zone_is_on(self._device_id, self._zone_id) is not True:
            return HVACAction.OFF
        state = self.coordinator.zone_thermal_state(self._device_id, self._zone_id)
        if state is None:
            return None
        if "heat" in state.lower():
            return HVACAction.HEATING
        # Only "standby" has been observed; treat anything else (when on) as idle.
        return HVACAction.IDLE

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set this zone's target temperature.

        If the zone is currently off, also turn it on so the setpoint
        takes effect (standard HA expectation). With an official key this is
        always sent, as that API can still report "on" after a power-off.
        """
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            return
        is_on = self.coordinator.zone_is_on(self._device_id, self._zone_id) is True
        surely_on = is_on and self.coordinator.official is None
        await self._async_write(on=None if surely_on else True, temp=temp)

    async def _async_write(self, **changes: Any) -> None:
        """Send on/temp for this zone to the app API, then read the result."""
        await self.coordinator.async_app_write(
            self.coordinator.api_client.update_live_device_zone(
                self._serial, self._zone_id, **changes
            ),
            f"{self._device_id}:{self._zone_id}",
            f"{self._device_id}:power",
        )
        await self.coordinator.async_refresh_after_control()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Turn the zone on (HEAT_COOL) or off (OFF)."""
        await self._async_write(on=(hvac_mode == HVACMode.HEAT_COOL))

    async def async_turn_on(self) -> None:
        """Turn this zone on."""
        await self._async_write(on=True)

    async def async_turn_off(self) -> None:
        """Turn this zone off."""
        await self._async_write(on=False)

    async def async_toggle(self) -> None:
        """Toggle, unless an official-API outage leaves the state unknown."""
        await self._async_wait_for_commands()
        self._check_can_toggle(self.hvac_mode)
        await super().async_toggle()
