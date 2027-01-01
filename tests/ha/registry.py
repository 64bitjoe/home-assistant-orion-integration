"""Snapshot of everything whose identity must never change."""

from homeassistant.helpers import device_registry as dr, entity_registry as er


def identity(hass, entry) -> dict:
    return {
        "entry_unique_id": entry.unique_id,
        "entities": sorted(
            [e.unique_id, e.entity_id]
            for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        ),
        "devices": sorted(
            sorted(list(i) for i in d.identifiers)[0]
            for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        ),
    }
