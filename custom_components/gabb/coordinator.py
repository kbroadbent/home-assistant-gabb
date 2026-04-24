"""DataUpdateCoordinator for the Gabb integration."""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import GabbAPI
from .const import (
    CONF_UPDATE_INTERVAL,
    DEFAULT_UNAVAILABLE_THRESHOLD,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
)
from .exceptions import GabbAuthError, GabbConnectionError, GabbError
from .models import GabbCoordinatorData, GabbDeviceData

_LOGGER = logging.getLogger(__name__)

type GabbConfigEntry = ConfigEntry[GabbDataUpdateCoordinator]


class GabbDataUpdateCoordinator(DataUpdateCoordinator[GabbCoordinatorData]):
    """Coordinator to fetch Gabb device data."""

    config_entry: GabbConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        api: GabbAPI,
        entry: GabbConfigEntry,
    ) -> None:
        interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
        )
        self.api = api
        self._device_miss_count: dict[str, int] = {}
        self._last_good_data: dict[str, GabbDeviceData] = {}

    async def _async_update_data(self) -> GabbCoordinatorData:
        """Fetch data from the Gabb API."""
        try:
            locations, device_infos = await self._fetch_data()
        except GabbAuthError:
            try:
                await self.api.refresh_access_token()
                locations, device_infos = await self._fetch_data()
            except GabbAuthError as err:
                raise ConfigEntryAuthFailed(
                    f"Authentication failed: {err}"
                ) from err
            except GabbError as err:
                return self._handle_fetch_failure(
                    f"Error during reauth/retry: {err}"
                )
        except GabbConnectionError as err:
            return self._handle_fetch_failure(f"Connection error: {err}")
        except Exception as err:
            return self._handle_fetch_failure(f"Unexpected error: {err}")

        result = GabbCoordinatorData.from_api_responses(locations, device_infos)
        return self._apply_availability_threshold(result)

    def _handle_fetch_failure(self, message: str) -> GabbCoordinatorData:
        """Handle a failed fetch by serving stale data if within threshold.

        Increments miss counts for all known devices. If any devices are still
        within the unavailable threshold, returns their last-good data instead
        of raising UpdateFailed.
        """
        _LOGGER.debug("%s — checking stale data for %d device(s)", message, len(self._last_good_data))

        if not self._last_good_data:
            raise UpdateFailed(message)

        for gabb_id in self._last_good_data:
            self._device_miss_count[gabb_id] = (
                self._device_miss_count.get(gabb_id, 0) + 1
            )

        surviving = {
            gid: data
            for gid, data in self._last_good_data.items()
            if self._device_miss_count.get(gid, 0) < DEFAULT_UNAVAILABLE_THRESHOLD
        }

        if not surviving:
            raise UpdateFailed(message)

        return GabbCoordinatorData(devices=surviving)

    def _apply_availability_threshold(
        self, result: GabbCoordinatorData
    ) -> GabbCoordinatorData:
        """Reset or increment per-device miss counts and backfill stale data."""
        all_known = set(self._last_good_data) | set(result.devices)

        for gabb_id in all_known:
            if gabb_id in result.devices:
                self._device_miss_count[gabb_id] = 0
                self._last_good_data[gabb_id] = result.devices[gabb_id]
            else:
                self._device_miss_count[gabb_id] = (
                    self._device_miss_count.get(gabb_id, 0) + 1
                )
                if (
                    self._device_miss_count[gabb_id] < DEFAULT_UNAVAILABLE_THRESHOLD
                    and gabb_id in self._last_good_data
                ):
                    _LOGGER.debug(
                        "Device %s missing from response (%d/%d before unavailable)",
                        gabb_id,
                        self._device_miss_count[gabb_id],
                        DEFAULT_UNAVAILABLE_THRESHOLD,
                    )
                    result.devices[gabb_id] = self._last_good_data[gabb_id]

        return result

    async def _fetch_data(self) -> tuple[list, list]:
        """Fetch both locations and device info."""
        locations = await self.api.get_locations()
        device_infos = await self.api.get_devices()
        return locations, device_infos
