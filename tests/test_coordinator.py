"""Tests for coordinator.py."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.gabb.const import (
    CONF_UPDATE_INTERVAL,
    DEFAULT_UNAVAILABLE_THRESHOLD,
    DEFAULT_UPDATE_INTERVAL,
)
from custom_components.gabb.coordinator import GabbDataUpdateCoordinator
from custom_components.gabb.exceptions import GabbAuthError, GabbConnectionError
from custom_components.gabb.models import GabbCoordinatorData
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.config_entries import ConfigEntry


@pytest.fixture
def api():
    return AsyncMock()


def make_coordinator(api, config_entry, hass=None):
    return GabbDataUpdateCoordinator(
        hass=hass or MagicMock(),
        api=api,
        entry=config_entry,
    )


async def test_successful_update(api, config_entry, location_response, device_response):
    api.get_locations.return_value = location_response
    api.get_devices.return_value = device_response
    coordinator = make_coordinator(api, config_entry)
    result = await coordinator._async_update_data()
    assert isinstance(result, GabbCoordinatorData)
    assert "device-abc" in result.devices


async def test_auth_error_refreshes_and_retries(api, config_entry, location_response, device_response):
    api.get_locations.side_effect = [GabbAuthError("auth failed"), location_response]
    api.get_devices.return_value = device_response
    coordinator = make_coordinator(api, config_entry)
    result = await coordinator._async_update_data()
    api.refresh_access_token.assert_called_once()
    assert isinstance(result, GabbCoordinatorData)


async def test_auth_error_on_retry_raises_config_entry_auth_failed(api, config_entry):
    api.get_locations.side_effect = [GabbAuthError("first"), GabbAuthError("second")]
    api.get_devices.return_value = []
    coordinator = make_coordinator(api, config_entry)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_connection_error_on_retry_with_no_prior_data_raises(api, config_entry, device_response):
    api.get_locations.side_effect = [GabbAuthError("first"), GabbConnectionError("retry")]
    api.get_devices.return_value = device_response
    coordinator = make_coordinator(api, config_entry)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_connection_error_on_first_fetch_with_no_prior_data_raises(api, config_entry):
    api.get_locations.side_effect = GabbConnectionError("network down")
    coordinator = make_coordinator(api, config_entry)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_generic_error_with_no_prior_data_raises(api, config_entry):
    api.get_locations.side_effect = RuntimeError("unexpected")
    coordinator = make_coordinator(api, config_entry)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


def test_update_interval_from_options(api):
    entry = ConfigEntry(options={CONF_UPDATE_INTERVAL: 120})
    coordinator = make_coordinator(api, entry)
    assert coordinator.update_interval == timedelta(seconds=120)


def test_update_interval_default_when_not_set(api, config_entry):
    coordinator = make_coordinator(api, config_entry)
    assert coordinator.update_interval == timedelta(seconds=DEFAULT_UPDATE_INTERVAL)


# --- Unavailable threshold tests ---


async def test_connection_error_returns_stale_data_within_threshold(
    api, config_entry, location_response, device_response
):
    """A connection error after a successful poll should return stale data."""
    coordinator = make_coordinator(api, config_entry)

    # First poll succeeds — populates last-good data
    api.get_locations.return_value = location_response
    api.get_devices.return_value = device_response
    result = await coordinator._async_update_data()
    assert "device-abc" in result.devices

    # Second poll fails — should return stale data, not raise
    api.get_locations.side_effect = GabbConnectionError("network blip")
    result = await coordinator._async_update_data()
    assert "device-abc" in result.devices


async def test_repeated_failures_eventually_raises(
    api, config_entry, location_response, device_response
):
    """After N consecutive failures, UpdateFailed should be raised."""
    coordinator = make_coordinator(api, config_entry)

    # First poll succeeds
    api.get_locations.return_value = location_response
    api.get_devices.return_value = device_response
    await coordinator._async_update_data()

    # Fail repeatedly until threshold is exceeded
    api.get_locations.side_effect = GabbConnectionError("still down")
    for _ in range(DEFAULT_UNAVAILABLE_THRESHOLD - 1):
        result = await coordinator._async_update_data()
        assert "device-abc" in result.devices

    # Next failure should raise
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_successful_poll_resets_miss_count(
    api, config_entry, location_response, device_response
):
    """A successful poll after failures should reset the miss counter."""
    coordinator = make_coordinator(api, config_entry)

    # Initial success
    api.get_locations.return_value = location_response
    api.get_devices.return_value = device_response
    await coordinator._async_update_data()

    # Fail twice (under threshold of 3)
    api.get_locations.side_effect = GabbConnectionError("blip")
    await coordinator._async_update_data()
    await coordinator._async_update_data()

    # Recover — should reset counter
    api.get_locations.side_effect = None
    api.get_locations.return_value = location_response
    result = await coordinator._async_update_data()
    assert "device-abc" in result.devices

    # Fail again — should survive since counter was reset
    api.get_locations.side_effect = GabbConnectionError("another blip")
    result = await coordinator._async_update_data()
    assert "device-abc" in result.devices


async def test_device_missing_from_response_backfilled_within_threshold(
    api, config_entry, location_response, device_response
):
    """A device missing from the API response should be backfilled with stale data."""
    coordinator = make_coordinator(api, config_entry)

    # First poll has the device
    api.get_locations.return_value = location_response
    api.get_devices.return_value = device_response
    result = await coordinator._async_update_data()
    assert "device-abc" in result.devices

    # Second poll — device absent from both responses
    api.get_locations.return_value = []
    api.get_devices.return_value = []
    result = await coordinator._async_update_data()
    assert "device-abc" in result.devices  # backfilled


async def test_device_missing_eventually_drops(
    api, config_entry, location_response, device_response
):
    """After threshold misses, the device should no longer appear in results."""
    coordinator = make_coordinator(api, config_entry)

    # First poll has the device
    api.get_locations.return_value = location_response
    api.get_devices.return_value = device_response
    await coordinator._async_update_data()

    # Device disappears from API
    api.get_locations.return_value = []
    api.get_devices.return_value = []
    for _ in range(DEFAULT_UNAVAILABLE_THRESHOLD - 1):
        result = await coordinator._async_update_data()
        assert "device-abc" in result.devices

    # Threshold exceeded — device gone
    result = await coordinator._async_update_data()
    assert "device-abc" not in result.devices


async def test_generic_error_returns_stale_data_within_threshold(
    api, config_entry, location_response, device_response
):
    """Unexpected errors should also use the stale data fallback."""
    coordinator = make_coordinator(api, config_entry)

    # Successful first poll
    api.get_locations.return_value = location_response
    api.get_devices.return_value = device_response
    await coordinator._async_update_data()

    # Unexpected error — should return stale data
    api.get_locations.side_effect = RuntimeError("surprise")
    result = await coordinator._async_update_data()
    assert "device-abc" in result.devices
