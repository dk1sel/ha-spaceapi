"""Tests for setup, coordinator and the state-change event."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import aiohttp
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_RESTORED,
    CONF_URL,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.loader import Integration, async_get_integration
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spaceapi_client.const import DOMAIN, EVENT_STATE_CHANGED

from .conftest import SPACE_URL, setup_entry

OPEN_ENTITY = "binary_sensor.test_hackspace_open"


async def _refresh(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    **response: Any,
) -> None:
    aioclient_mock.clear_requests()
    aioclient_mock.get(SPACE_URL, **response)
    freezer.tick(timedelta(minutes=5, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_setup_and_unload(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    space_v15: dict[str, Any],
) -> None:
    """Entry sets up and unloads."""
    await setup_entry(hass, config_entry, aioclient_mock, space_v15)
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.update_interval == timedelta(minutes=5)
    assert hass.states.get(OPEN_ENTITY).state == STATE_ON

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.NOT_LOADED


async def test_setup_retry_when_unreachable(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """First refresh failing puts the entry into retry."""
    aioclient_mock.get(SPACE_URL, exc=aiohttp.ClientError())
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_unavailable_and_recover(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    space_v15: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """API outage makes entities unavailable, recovery restores them."""
    await setup_entry(hass, config_entry, aioclient_mock, space_v15)

    await _refresh(hass, freezer, aioclient_mock, exc=TimeoutError())
    assert hass.states.get(OPEN_ENTITY).state == STATE_UNAVAILABLE
    assert hass.states.get("sensor.test_hackspace_temperature_lounge").state == (
        STATE_UNAVAILABLE
    )

    await _refresh(hass, freezer, aioclient_mock, json={"no": "space"})
    assert hass.states.get(OPEN_ENTITY).state == STATE_UNAVAILABLE

    await _refresh(hass, freezer, aioclient_mock, json=space_v15)
    assert hass.states.get(OPEN_ENTITY).state == STATE_ON


async def test_state_changed_event(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    space_v15: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The event fires on open/closed changes, but not on the first fetch."""
    events: list[Event] = async_capture_events(hass, EVENT_STATE_CHANGED)
    await setup_entry(hass, config_entry, aioclient_mock, space_v15)
    assert events == []

    # Same state again: no event.
    await _refresh(hass, freezer, aioclient_mock, json=space_v15)
    assert events == []

    closed = {**space_v15, "state": {**space_v15["state"], "open": False}}
    await _refresh(hass, freezer, aioclient_mock, json=closed)
    assert hass.states.get(OPEN_ENTITY).state == STATE_OFF
    assert len(events) == 1
    assert events[0].data == {
        "entry_id": config_entry.entry_id,
        "space": "Test Hackspace",
        "url": SPACE_URL,
        "open": False,
        "previous": True,
    }

    # Outage in between does not produce an event; the change after it does.
    await _refresh(hass, freezer, aioclient_mock, exc=aiohttp.ClientError())
    await _refresh(hass, freezer, aioclient_mock, json=space_v15)
    assert len(events) == 2
    assert events[1].data["open"] is True
    assert events[1].data["previous"] is False


async def test_no_event_for_unknown_state(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    space_v15: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A change to/from ``null`` is not an open/closed change."""
    events = async_capture_events(hass, EVENT_STATE_CHANGED)
    await setup_entry(hass, config_entry, aioclient_mock, space_v15)
    unknown = {**space_v15, "state": {"open": None}}
    await _refresh(hass, freezer, aioclient_mock, json=unknown)
    assert events == []

    # Back to the same state as before: still no change.
    await _refresh(hass, freezer, aioclient_mock, json=space_v15)
    assert events == []

    # Closed while the state was unknown: the change must not get lost.
    await _refresh(hass, freezer, aioclient_mock, json=unknown)
    closed = {**space_v15, "state": {"open": False}}
    await _refresh(hass, freezer, aioclient_mock, json=closed)
    assert len(events) == 1
    assert events[0].data["open"] is False
    assert events[0].data["previous"] is True


async def test_new_sensors_are_added(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    space_v15: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Measurements that appear later become new entities; vanished ones go unavailable."""
    minimal = {"space": "Test Hackspace", "state": {"open": True}}
    await setup_entry(hass, config_entry, aioclient_mock, minimal)
    assert hass.states.get("sensor.test_hackspace_temperature_lounge") is None

    await _refresh(hass, freezer, aioclient_mock, json=space_v15)
    assert hass.states.get("sensor.test_hackspace_temperature_lounge").state == "21.5"

    await _refresh(hass, freezer, aioclient_mock, json=minimal)
    assert hass.states.get("sensor.test_hackspace_temperature_lounge").state == (
        STATE_UNAVAILABLE
    )


async def test_vanished_entity_can_be_deleted_after_reload(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    space_v15: dict[str, Any],
) -> None:
    """After a reload, Home Assistant marks vanished entities as deletable."""
    entity_id = "sensor.test_hackspace_temperature_lounge"
    await setup_entry(hass, config_entry, aioclient_mock, space_v15)
    assert ATTR_RESTORED not in hass.states.get(entity_id).attributes

    aioclient_mock.clear_requests()
    aioclient_mock.get(SPACE_URL, json={"space": "Test Hackspace"})
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    # The frontend offers "Delete" for entities with this attribute.
    assert hass.states.get(entity_id).attributes[ATTR_RESTORED] is True


async def test_migrate_url_based_ids(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    space_v15: dict[str, Any],
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Entities and devices of 0.1.x keep their registry entries."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Hackspace",
        unique_id=SPACE_URL,
        data={CONF_URL: SPACE_URL},
        version=1,
        minor_version=1,
    )
    entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SPACE_URL)}
    )
    entity = entity_registry.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{SPACE_URL}_open",
        suggested_object_id="my_renamed_space",
        config_entry=entry,
        device_id=device.id,
    )
    aioclient_mock.get(SPACE_URL, json=space_v15)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (entry.version, entry.minor_version) == (1, 2)
    assert entry.unique_id == SPACE_URL
    migrated = entity_registry.async_get(entity.entity_id)
    assert migrated.id == entity.id
    assert migrated.unique_id == f"{entry.entry_id}_open"
    assert hass.states.get(entity.entity_id).state == STATE_ON
    assert hass.states.get(OPEN_ENTITY) is None
    devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert [d.id for d in devices] == [device.id]
    assert devices[0].identifiers == {(DOMAIN, entry.entry_id)}


@pytest.mark.skipif(
    not hasattr(Integration, "has_branding"),
    reason="This Home Assistant version does not support icons in brand/",
)
async def test_brand_icon(hass: HomeAssistant) -> None:
    """The integration ships its own icon in brand/."""
    integration = await async_get_integration(hass, "spaceapi_client")
    assert integration.has_branding
