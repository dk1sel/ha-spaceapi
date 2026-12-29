"""The SpaceAPI integration."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import DOMAIN
from .coordinator import SpaceApiConfigEntry, SpaceApiCoordinator

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CAMERA,
    Platform.DEVICE_TRACKER,
    Platform.SENSOR,
]


async def async_migrate_entry(hass: HomeAssistant, entry: SpaceApiConfigEntry) -> bool:
    """Migrate old config entries."""
    if entry.version > 1:
        # Created by a newer, incompatible version.
        return False
    if entry.minor_version < 2:
        # 1.1 built entity and device IDs from the URL. Use the entry ID instead,
        # so entities and their history survive a changed URL.
        if old_base := entry.unique_id:
            await _async_replace_base_id(hass, entry, old_base)
        hass.config_entries.async_update_entry(entry, minor_version=2)
    return True


async def _async_replace_base_id(
    hass: HomeAssistant, entry: SpaceApiConfigEntry, old_base: str
) -> None:
    """Replace the URL by the entry ID in the entity and device registries."""

    @callback
    def _new_unique_id(entity: er.RegistryEntry) -> dict[str, str] | None:
        prefix = f"{old_base}_"
        if not entity.unique_id.startswith(prefix):
            return None
        key = entity.unique_id.removeprefix(prefix)
        return {"new_unique_id": f"{entry.entry_id}_{key}"}

    await er.async_migrate_entries(hass, entry.entry_id, _new_unique_id)

    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        if (DOMAIN, old_base) in device.identifiers:
            device_registry.async_update_device(
                device.id, new_identifiers={(DOMAIN, entry.entry_id)}
            )


async def async_setup_entry(hass: HomeAssistant, entry: SpaceApiConfigEntry) -> bool:
    """Set up a hackerspace from a config entry."""
    coordinator = SpaceApiCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SpaceApiConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
