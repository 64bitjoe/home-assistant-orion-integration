"""Base entity for Orion Sleep."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEFAULT_RELATIVE_TEMP_TABLE, DOMAIN
from . import util
from .coordinator import OrionDataUpdateCoordinator


class OrionBaseEntity(CoordinatorEntity[OrionDataUpdateCoordinator]):
    """Base entity for Orion Sleep."""

    _attr_has_entity_name = True
    # Which part of the official API this entity needs ("live", "schedules",
    # "insights", "away"), or None. Has no effect without an official API key.
    _official_source: str | None = None
    # Set on controls. Home Assistant silently skips service calls to entities
    # that are unavailable, and commands do not need the official API. So with an
    # official key these stay available and show "unknown" without a good reading.
    _is_app_control = False
    # The commands after which an older reading no longer holds; any names that
    # match those given to ``coordinator.async_app_write``.
    _changed_by: tuple[str, ...] = ()

    def __init__(
        self,
        coordinator: OrionDataUpdateCoordinator,
        device_id: str,
        zone_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        # When set, this entity belongs to a per-side sub-device that nests
        # under the hub (device_id) via via_device. When None, the entity
        # lives directly on the hub device.
        self._zone_id = zone_id

    @property
    def available(self) -> bool:
        """Also unavailable when the official API cannot supply the value."""
        if self._is_app_control and self.coordinator.official:
            return True
        return super().available and self._is_source_available()

    async def _async_wait_for_commands(self) -> None:
        """Let a command that is still being read back settle the state first."""
        if self.coordinator.official:
            await self.coordinator.official.async_wait_for_commands(self._changed_by)

    def _check_can_toggle(self, state: object) -> None:
        """Refuse to toggle an unknown state: the direction would be a guess."""
        if self.coordinator.official and state is None:
            raise HomeAssistantError(
                "The current state is not known, so it cannot be toggled. "
                "Use turn on or turn off instead."
            )

    def _is_source_available(self) -> bool:
        return self.coordinator.is_source_available(
            self._official_source, self._device_id
        )

    def _is_state_current(self) -> bool:
        """Whether the reading is good and not older than a command."""
        official = self.coordinator.official
        return official is None or (
            self._is_source_available()
            and official.is_newer_than_commands(
                self._official_source or "", self._device_id, self._changed_by
            )
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Skip the short "unknown" between a command and its reading."""
        official = self.coordinator.official
        if (
            official
            and official.is_awaiting(self._changed_by)
            and not self._is_state_current()
        ):
            return
        super()._handle_coordinator_update()

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info: the hub, or a per-side sub-device."""
        device = self._get_device()
        if self._zone_id is None:
            return DeviceInfo(
                identifiers={(DOMAIN, self._device_id)},
                name=device.get("name", "Orion Sleep"),
                manufacturer="Orion Longevity",
                model=device.get("model", "Orion Sleep"),
                serial_number=device.get("serial_number"),
            )
        desc = util.side_device_descriptor(self._device_id, self._zone_id)
        return DeviceInfo(
            identifiers={(DOMAIN, desc["identifier"])},
            via_device=(DOMAIN, desc["via"]),
            name=desc["name"],
            manufacturer="Orion Longevity",
            model=device.get("model", "Orion Sleep"),
        )

    def _get_device(self) -> dict:
        """Find the device dict from the coordinator's device list."""
        for d in self.coordinator.devices:
            if d.get("id") == self._device_id:
                return d
        return {}

    def _get_relative_temp_table(self) -> list[dict[str, float]]:
        """Get the device's temperature_scale.relative lookup table.

        Falls back to the default table if not available.
        """
        device = self._get_device()
        table = device.get("temperature_scale", {}).get("relative")
        if table and isinstance(table, list) and len(table) > 0:
            return table
        return DEFAULT_RELATIVE_TEMP_TABLE

    def _celsius_to_offset(self, celsius: float | None) -> float | None:
        """Convert absolute Celsius to app-style offset using the device's table."""
        if celsius is None:
            return None
        table = self._get_relative_temp_table()
        best = min(table, key=lambda e: abs(e["out"] - celsius))
        return best["in"]

    def _offset_to_celsius(self, offset: float) -> float | None:
        """Convert app-style offset to absolute Celsius using the device's table."""
        table = self._get_relative_temp_table()
        for entry in table:
            if entry["in"] == offset:
                return entry["out"]
        # Nearest match fallback
        best = min(table, key=lambda e: abs(e["in"] - offset))
        return best["out"]
