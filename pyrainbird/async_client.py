"""An asyncio based client library for Rain Bird.

For asyncio usage, prefer creating an `AsyncRainbirdController` via
`await create_controller(...)`, which accepts the hostname/IP address and
password of the Rain Bird controller and performs local HTTP/HTTPS discovery.

`CreateController` is a legacy factory that does not perform discovery and may
not work with HTTPS-only controllers.

.. note::
   **WIP Migration to Capabilities Abstraction:**
   The library is transitioning to a capability-based interface where callers query
   controller features using `ControllerFeature` enums rather than concrete subclass types.
   New implementations extend `RainbirdController` (e.g., concrete local HTTPS/JSON-RPC and
   cloud REST clients), and utilize `RainbirdTokenProvider` for OAuth/OIDC credential lifetimes.
   Legacy factory functions and `AsyncRainbirdController` remain supported for compatibility.

Most API calls are fairly low level with thin response wrappers that are data classes,
though some static data about the device may have the underlying calls cached.

Note that in general the Rain Bird device can only communicate with one client at
a time and may raise exceptions when the device is busy. Keep this in mind when polling
and querying the device.
"""

import asyncio
import datetime
import enum
import logging
import math
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, TypeVar, cast

import aiohttp
from aiohttp.client_exceptions import (
    ClientConnectionError,
    ClientConnectorCertificateError,
    ClientError,
    ClientResponseError,
)
from aiohttp_retry import JitterRetry, RetryClient, RetryOptionsBase

from . import encryption, rainbird
from .const import DayOfWeek, ProgramFrequency
from .data import (
    AvailableStations,
    ControllerFirmwareVersion,
    ControllerState,
    Feature,
    FirmwareUpdateStatus,
    ModelAndVersion,
    NetworkStatus,
    ProgramInfo,
    Schedule,
    ScheduleAndSettings,
    ServerMode,
    Settings,
    States,
    WaterBudget,
    WeatherAdjustmentMask,
    WeatherAndStatus,
    WifiParams,
    ZipCode,
)
from .exceptions import (
    RainbirdApiException,
    RainbirdAuthException,
    RainbirdAuthLockoutException,
    RainbirdCertificateError,
    RainbirdConnectionError,
    RainbirdDeviceBusyException,
    RainbirdDeviceNackError,
)
from .resources import LENGTH, RAINBIRD_COMMANDS, RESPONSE


class ControllerFeature(enum.StrEnum):
    """Capabilities and features supported by a Rain Bird controller."""

    RAIN_DELAY = "rain_delay"
    """Controller supports setting a rain delay duration."""

    SEASONAL_ADJUST = "seasonal_adjust"
    """Controller supports seasonal adjust (water budget) percentage configuration."""

    FORECAST_DELAY = "forecast_delay"
    """Controller supports automatic rain delays based on weather forecasts."""

    ZONE_IRRIGATION = "zone_irrigation"
    """Controller supports starting and stopping individual zones manually."""

    CALENDAR_SCHEDULE = "calendar_schedule"
    """Controller supports querying or setting the irrigation schedules."""


class RainbirdController:
    """Abstract base class representing a Rain Bird controller's capabilities."""

    @property
    def supported_features(self) -> set[ControllerFeature]:
        """Return the features supported by this specific controller."""
        raise NotImplementedError()

    @property
    def max_zones(self) -> int:
        """Return the maximum number of stations supported."""
        raise NotImplementedError()

    @property
    def max_programs(self) -> int:
        """Return the maximum number of programs supported."""
        raise NotImplementedError()

    async def irrigate_zone(self, zone: int, minutes: int) -> None:
        """Turn on irrigation for a single zone."""
        raise NotImplementedError()

    async def stop_irrigation(self) -> None:
        """Turn off all active irrigation zones."""
        raise NotImplementedError()

    async def get_zone_states(self) -> States:
        """Return which zones are currently active."""
        raise NotImplementedError()

    async def get_rain_sensor_state(self) -> bool:
        """Return True if the rain sensor is active."""
        raise NotImplementedError()

    async def get_rain_delay(self) -> int:
        """Return the remaining rain delay in days."""
        raise NotImplementedError()

    async def set_rain_delay(self, days: int) -> None:
        """Set or clear a rain delay."""
        raise NotImplementedError()

    async def get_schedule(self) -> Schedule:
        """Return the controller's irrigation schedule."""
        raise NotImplementedError()


class RainbirdTokenProvider:
    """Interface for managing OAuth JWT authentication tokens."""

    async def async_get_token(self, force_refresh: bool = False) -> str:
        """Return a valid Bearer token.

        If `force_refresh` is True, bypasses local caches to request a fresh token.
        """
        raise NotImplementedError()


__all__ = [
    "AsyncRainbirdController",
    "ControllerFeature",
    "CreateController",
    "RainbirdController",
    "RainbirdTokenProvider",
    "create_controller",
]

_LOGGER = logging.getLogger(__name__)
T = TypeVar("T")


HEAD = {
    "Accept-Language": "en",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": "RainBird/2.0 CFNetwork/811.5.4 Darwin/16.7.0",
    "Accept": "*/*",
    "Connection": "keep-alive",
    "Content-Type": "application/octet-stream",
}
DATA = "data"
CLOUD_API_URL = "http://rdz-rbcloud.rainbird.com/phone-api"
LOCAL_MIN_DELAY = 0.1

# In general, these devices can handle only one in flight request at a time
# otherwise return a 503. The caller is expected to follow that, however ESP
# ME devices also seem to return 503s more regularly than other devices so we
# include retry behavior for them. We only retry the specific device busy error.
START_TIMEOUT = 1.0
ATTEMPTS = 5


def _retry_delay() -> float:
    return START_TIMEOUT


def _retry_attempts() -> int:
    return ATTEMPTS


def _device_busy_retry() -> JitterRetry:
    return JitterRetry(
        attempts=_retry_attempts(),
        start_timeout=_retry_delay(),
        statuses={HTTPStatus.SERVICE_UNAVAILABLE.value},
        retry_all_server_errors=False,
    )


HTTP_STATUS_PASSWORD_LOCKOUT = 430


@dataclass
class _RequestGate:
    """Shared lock and monotonic timestamp across client retry wrappers."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_request_time: float | None = None


class AsyncRainbirdClient:
    """An asyncio rainbird client.

    This is used by the controller and not expected to be used directly.
    """

    def __init__(
        self,
        websession: aiohttp.ClientSession,
        url: str,
        password: str | None,
        *,
        ssl_context: ssl.SSLContext | bool | None = None,
        min_delay: float = 0.0,
        _gate: _RequestGate | None = None,
    ) -> None:
        self._websession = websession
        self._url = url
        self._ssl_context = ssl_context
        _LOGGER.debug("Using Rain Bird API endpoint: %s", self._url)
        self._password = password
        self._coder = encryption.PayloadCoder(password, _LOGGER)
        self._min_delay = min_delay
        self._gate = _gate or _RequestGate()

    def with_retry_options(
        self, retry_options: RetryOptionsBase
    ) -> "AsyncRainbirdClient":
        """Create a new AsyncRainbirdClient with retry options."""
        return AsyncRainbirdClient(
            cast(
                aiohttp.ClientSession,
                RetryClient(
                    client_session=self._websession, retry_options=retry_options
                ),
            ),
            self._url,
            self._password,
            ssl_context=self._ssl_context,
            min_delay=self._min_delay,
            _gate=self._gate,
        )

    async def request(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Send a request for any command."""
        async with self._gate.lock:
            # Enforce inter-request cooldown pacing if configured
            if self._min_delay > 0.0 and self._gate.last_request_time is not None:
                elapsed = time.monotonic() - self._gate.last_request_time
                if elapsed < self._min_delay:
                    sleep_time = self._min_delay - elapsed
                    _LOGGER.debug(
                        "Pacing requests: sleeping for %f seconds", sleep_time
                    )
                    await asyncio.sleep(sleep_time)

            payload = self._coder.encode_command(method, params or {})
            try:
                try:
                    request_kwargs: dict[str, Any] = {}
                    if self._ssl_context is not None:
                        request_kwargs["ssl"] = self._ssl_context
                    if self._min_delay > 0.0:
                        request_kwargs["timeout"] = aiohttp.ClientTimeout(total=10.0)
                    resp = await self._websession.request(
                        "post", self._url, data=payload, headers=HEAD, **request_kwargs
                    )
                    resp.raise_for_status()
                    content = await resp.read()
                finally:
                    if self._min_delay > 0.0:
                        self._gate.last_request_time = time.monotonic()
            except ClientConnectorCertificateError as err:
                _LOGGER.debug("Certificate verification failed: %s", err)
                raise RainbirdCertificateError(
                    "TLS certificate verification error communicating with Rain Bird device"
                ) from err
            except (ClientConnectionError, TimeoutError) as err:
                _LOGGER.debug(
                    "Connection error communicating with Rain Bird device: %s", err
                )
                raise RainbirdConnectionError(
                    "Connection error communicating with Rain Bird device"
                ) from err
            except ClientResponseError as err:
                _LOGGER.debug("Error response from Rain Bird device: %s", err)
                if err.status == HTTPStatus.SERVICE_UNAVAILABLE:
                    raise RainbirdDeviceBusyException(
                        "Rain Bird device is busy; Wait and try again"
                    ) from err
                if err.status == HTTP_STATUS_PASSWORD_LOCKOUT:
                    raise RainbirdAuthLockoutException(
                        "Rain Bird device is temporarily locked out due to failed password attempts; Wait 15 minutes or reboot the controller and try again"
                    ) from err
                if err.status == HTTPStatus.FORBIDDEN:
                    raise RainbirdAuthException(
                        "Rain Bird device denied authentication; Incorrect Password?"
                    ) from err
                raise RainbirdApiException("Rain Bird responded with an error") from err
            except ClientError as err:
                _LOGGER.debug("Error communicating with Rain Bird device: %s", err)
                raise RainbirdApiException(
                    "Error communicating with Rain Bird device"
                ) from err
        return self._coder.decode_command(content)  # type: ignore


def CreateController(
    websession: aiohttp.ClientSession,
    host: str,
    password: str | None = None,
    min_delay: float = 0.0,
) -> "AsyncRainbirdController":
    """Create an AsyncRainbirdController."""
    local_url = f"http://{host}/stick"
    local_client = AsyncRainbirdClient(
        websession, local_url, password, min_delay=min_delay
    )
    cloud_client = AsyncRainbirdClient(websession, CLOUD_API_URL, None)
    return AsyncRainbirdController(local_client, cloud_client)


async def create_controller(
    websession: aiohttp.ClientSession,
    host: str,
    password: str | None = None,
    min_delay: float = 0.0,
) -> "AsyncRainbirdController":
    """Create an AsyncRainbirdController with local HTTP/HTTPS discovery.

    The local Rain Bird controller API appears to vary by firmware. Some devices
    accept HTTP on port 80, while others require HTTPS (commonly with a
    self-signed certificate). This factory probes the controller to determine
    the correct scheme while keeping the public API hostname-based.

    Notes:
    - The cloud client keeps its default behavior (no TLS relaxation).
    - The local client is probed for HTTPS first using relaxed certificate
      validation, then falls back to HTTP on transport-level errors (e.g.,
      connection refused / TLS handshake).
    """
    host = host.strip()
    host = host.rstrip("/")
    cloud_client = AsyncRainbirdClient(websession, CLOUD_API_URL, None)

    async def _probe(
        *, url: str, ssl_context: ssl.SSLContext | bool | None
    ) -> AsyncRainbirdController:
        local_client = AsyncRainbirdClient(
            websession,
            url,
            password,
            ssl_context=ssl_context,
            min_delay=min_delay,
        )
        controller = AsyncRainbirdController(local_client, cloud_client)
        await controller.get_model_and_version()
        return controller

    https_url = f"https://{host}/stick"
    http_url = f"http://{host}/stick"
    try:
        return await _probe(url=https_url, ssl_context=False)
    except RainbirdConnectionError:
        # Likely wrong scheme (device doesn't speak TLS); fall back to HTTP.
        return await _probe(url=http_url, ssl_context=None)


class AsyncRainbirdController(RainbirdController):
    """Rainbird controller that uses asyncio."""

    def __init__(
        self,
        local_client: AsyncRainbirdClient,
        cloud_client: AsyncRainbirdClient | None = None,
    ) -> None:
        """Initialize AsyncRainbirdController."""
        self._local_client = local_client
        self._cloud_client = cloud_client
        self._cache: dict[str, Any] = {}
        self._model: ModelAndVersion | None = None
        self._model_lock = asyncio.Lock()

    async def get_model_and_version(self) -> ModelAndVersion:
        """Return the model and version."""
        async with self._model_lock:
            response = await self._cacheable_command(
                lambda response: ModelAndVersion(
                    response["modelID"],
                    response["protocolRevisionMajor"],
                    response["protocolRevisionMinor"],
                ),
                "ModelAndVersionRequest",
            )
            if self._model is None:
                self._model = response
                if self._model.model_info.retries:
                    self._local_client = self._local_client.with_retry_options(
                        _device_busy_retry()
                    )
            return response

    async def get_available_stations(self) -> AvailableStations:
        """Get the available stations."""
        model = await self.get_model_and_version()
        max_stations = model.model_info.max_stations
        pages = math.ceil(max_stations / 32) if max_stations else 1

        length = RAINBIRD_COMMANDS["AvailableStationsResponse"]["setStations"][LENGTH]
        mask_format = f"%0{length}X"
        mask = ""
        for page in range(pages):
            mask += await self._cacheable_command(
                lambda resp: mask_format % resp["setStations"],
                "AvailableStationsRequest",
                page,
            )
        return AvailableStations(mask)

    async def get_serial_number(self) -> str:
        """Get the device serial number."""
        try:
            return await self._cacheable_command(
                lambda resp: resp["serialNumber"], "SerialNumberRequest"
            )
        except RainbirdApiException as err:
            _LOGGER.debug("Error while fetching serial number: %s", err)
            raise

    async def get_current_time(self) -> datetime.time:
        """Get the device current time."""
        return await self._process_command(
            lambda resp: datetime.time(resp["hour"], resp["minute"], resp["second"]),
            "CurrentTimeRequest",
        )

    async def set_current_time(self, value: datetime.time) -> None:
        """Set the device current time."""
        await self._process_command(
            lambda resp: True,
            "SetCurrentTimeRequest",
            value.hour,
            value.minute,
            value.second,
        )

    async def get_current_date(self) -> datetime.date:
        """Get the device current date."""
        return await self._process_command(
            lambda resp: datetime.date(resp["year"], resp["month"], resp["day"]),
            "CurrentDateRequest",
        )

    async def set_current_date(self, value: datetime.date) -> None:
        """Set the device current date."""
        await self._process_command(
            lambda resp: True,
            "SetCurrentDateRequest",
            value.day,
            value.month,
            value.year,
        )

    async def get_wifi_params(self) -> WifiParams:
        """Return wifi parameters and other settings."""
        try:
            result = await self._local_client.request("getWifiParams")
        except RainbirdApiException as err:
            _LOGGER.debug("Error while fetching get_wifi_params: %s", err)
            raise
        return WifiParams.from_dict(result)

    async def get_settings(self) -> Settings:
        """Return a combined set of device settings."""
        result = await self._local_client.request("getSettings")
        return Settings.from_dict(result)

    async def get_weather_adjustment_mask(self) -> WeatherAdjustmentMask:
        """Return the weather adjustment mask, subset of the settings."""
        result = await self._local_client.request("getWeatherAdjustmentMask")
        return WeatherAdjustmentMask.from_dict(result)

    async def get_zip_code(self) -> ZipCode:
        """Return zip code and location, a subset of the settings."""
        result = await self._local_client.request("getZipCode")
        return ZipCode.from_dict(result)

    async def get_program_info(self) -> ProgramInfo:
        """Return program information, a subset of the settings."""
        result = await self._local_client.request("getProgramInfo")
        return ProgramInfo.from_dict(result)

    async def get_network_status(self) -> NetworkStatus:
        """Return the device network status."""
        result = await self._local_client.request("getNetworkStatus")
        return NetworkStatus.from_dict(result)

    async def get_server_mode(self) -> ServerMode:
        """Return details about the device server setup."""
        result = await self._local_client.request("getServerMode")
        return ServerMode.from_dict(result)

    async def get_firmware_update_status(self) -> FirmwareUpdateStatus:
        """Return details about firmware update status."""
        result = await self._local_client.request("getFwUpdateStatus")
        return FirmwareUpdateStatus.from_dict(result)

    async def request_firmware_update(
        self, lnk_update_url: str = "", unv_update_url: str = ""
    ) -> dict[str, Any]:
        """Trigger a firmware update on the controller."""
        return await self._local_client.request(
            "requestFwUpdate",
            {
                "lnk_update_url": lnk_update_url,
                "unv_update_url": unv_update_url,
            },
        )

    async def water_budget(self, budget) -> WaterBudget:
        """Return the water budget."""
        return await self._process_command(
            lambda resp: WaterBudget(resp["programCode"], resp["seasonalAdjust"]),
            "WaterBudgetRequest",
            budget,
        )

    async def set_water_budget(self, program: int, seasonal_adjust: int) -> None:
        """Set the water budget (seasonal adjust) of a program.

        The value is a percentage of the programmed runtime where 100 means no
        adjustment, in the range 10 to 200. LCR series devices hold a single
        controller wide value and expect the program code 0xFF.
        """
        await self._process_command(
            lambda resp: True,
            "WaterBudgetSetRequest",
            program,
            seasonal_adjust,
        )

    async def get_rain_sensor_state(self) -> bool:
        """Get the current state for the rain sensor."""
        return await self._process_command(
            lambda resp: bool(resp["sensorState"]),
            "CurrentRainSensorStateRequest",
        )

    async def get_zone_states(self) -> States:
        """Return the current state of all zones."""
        model = await self.get_model_and_version()
        max_stations = model.model_info.max_stations
        pages = math.ceil(max_stations / 32) if max_stations else 1

        length = RAINBIRD_COMMANDS["CurrentStationsActiveResponse"]["activeStations"][
            LENGTH
        ]
        mask_format = f"%0{length}X"
        mask = ""
        for page in range(pages):
            mask += await self._process_command(
                lambda resp: mask_format % resp["activeStations"],
                "CurrentStationsActiveRequest",
                page,
            )
        return States(mask)

    async def get_zone_state(self, zone: int) -> bool:
        """Return the current state of the zone."""
        states = await self.get_zone_states()
        return states.active(zone)

    async def set_program(self, program: int) -> None:
        """Start a program."""
        await self._process_command(
            lambda resp: True, "ManuallyRunProgramRequest", program
        )

    async def test_zone(self, zone: int) -> None:
        """Test a zone."""
        await self._process_command(lambda resp: True, "TestStationsRequest", zone)

    async def irrigate_zone(self, zone: int, minutes: int) -> None:
        """Send the irrigate command."""
        model = await self.get_model_and_version()
        max_sec = model.model_info.limits.max_manual_run_seconds
        if max_sec > 0 and minutes * 60 > max_sec:
            max_min = max_sec // 60
            raise RainbirdDeviceNackError(
                f"Manual irrigation duration of {minutes} minutes exceeds "
                f"the {max_min}-minute limit for {model.model_name}"
            )
        await self._process_command(
            lambda resp: True, "ManuallyRunStationRequest", zone, minutes
        )

    async def stop_irrigation(self) -> None:
        """Send the stop command."""
        await self._process_command(lambda resp: True, "StopIrrigationRequest")

    async def get_rain_delay(self) -> int:
        """Return the current rain delay value."""
        return await self._process_command(
            lambda resp: resp["delaySetting"], "RainDelayGetRequest"
        )

    async def set_rain_delay(self, days: int) -> None:
        """Set the rain delay value in days."""
        await self._process_command(lambda resp: True, "RainDelaySetRequest", days)

    async def advance_zone(self, param: int) -> None:
        """Advance to the specified zone."""
        await self._process_command(lambda resp: True, "AdvanceStationRequest", param)

    async def get_current_irrigation(self) -> bool:
        """Return True if the irrigation state is on."""
        return await self._process_command(
            lambda resp: bool(resp["irrigationState"]),
            "CurrentIrrigationStateRequest",
        )

    async def get_schedule_and_settings(self, stick_id: str) -> ScheduleAndSettings:
        """Request the schedule and settings from the cloud."""
        if not self._cloud_client:
            raise ValueError("Cloud client not configured")
        result = await self._cloud_client.request(
            "requestScheduleAndSettings", {"StickId": stick_id}
        )
        return ScheduleAndSettings.from_dict(result)

    async def get_weather_and_status(
        self, stick_id: str, country: str, zip_code: str
    ) -> WeatherAndStatus:
        """Request the weather and status of the device.

        The results include things like custom station names, program names, etc.
        """
        if not self._cloud_client:
            raise ValueError("Cloud client not configured")
        result = await self._cloud_client.request(
            "requestWeatherAndStatus",
            {
                "Country": country,
                "StickId": stick_id,
                "ZipCode": zip_code,
            },
        )
        return WeatherAndStatus.from_dict(result)

    async def get_combined_controller_state(self) -> ControllerState:
        """Return the combined controller state."""
        return await self._process_command(
            lambda resp: ControllerState.from_dict(resp),
            "CombinedControllerStateRequest",
        )

    async def get_controller_firmware_version(self) -> ControllerFirmwareVersion:
        """Return the controller firmware version."""
        return await self._process_command(
            lambda resp: ControllerFirmwareVersion(
                resp["major"], resp["minor"], resp["patch"]
            ),
            "ControllerFirmwareVersionRequest",
        )

    async def get_schedule(self) -> Schedule:
        """Return the device schedule."""

        model = await self.get_model_and_version()
        programs = model.model_info.programs
        programs_by_id = {
            prog.program: prog for prog in programs if prog.program is not None
        }
        stations = await self.get_available_stations()
        max_stations = model.model_info.max_stations
        if not max_stations:
            # Fallback for unknown models
            max_stations = min(stations.stations.count, 22)

        use_universal = model.model_info.is_feature_supported(
            Feature.UNIVERSAL_MESSAGES
        )
        if use_universal:
            commands = rainbird.encode_universal_schedule_commands(
                len(programs),
                model.model_info.max_run_times,
                max_stations,
            )
        else:
            commands = ["00"]
            if programs_by_id:
                # Legacy ESP-ME / TM2 Schedule Loop
                # Program details
                for program_num in programs_by_id:
                    commands.append("%04x" % (0x10 | program_num))
                # Start times
                for program_num in programs_by_id:
                    commands.append("%04x" % (0x60 | program_num))
                # Run times per zone
                _LOGGER.debug("Loading schedule for %d zones", max_stations)
                for zone_page in range(math.ceil(max_stations / 2)):
                    commands.append("%04x" % (0x80 | zone_page))
            else:
                # LCR Series (ESP-RZXe / ST8) Schedule Loop
                _LOGGER.debug("Loading schedule for %d independent zones", max_stations)
                for zone_page in range(1, max_stations + 1):
                    if zone_page in stations.stations.active_set:
                        commands.append(f"{zone_page:04x}")

        _LOGGER.debug("Sending schedule commands: %s", commands)
        # Run command serially to avoid overwhelming the controller
        schedule_data: dict[str, Any] = {
            "controllerInfo": {},
            "programInfo": [],
            "programStartInfo": [],
            "durations": [],
            "programDurations": [],
            "zoneInfo": {},
        }
        program_info_by_id: dict[int, dict[str, Any]] = {}
        for command in commands:
            try:
                if use_universal:
                    result = await self._process_command(
                        lambda resp: resp,
                        "UniversalMessageRequest",
                        command,
                    )
                else:
                    result = await self._process_command(
                        lambda resp: resp,
                        "RetrieveScheduleRequest",
                        int(command, 16),
                    )
            except RainbirdDeviceNackError as e:
                _LOGGER.debug(
                    "Ignoring schedule request failed with NACK (not supported): %s", e
                )
                continue
            if not isinstance(result, dict):
                continue
            for key, target in schedule_data.items():
                if (value := result.get(key)) is not None:
                    if key == "durations":
                        for entry in value:
                            if (
                                entry.get("zone", 0) + 1
                            ) not in stations.stations.active_set:
                                continue
                            target.append(entry)
                    elif key == "programDurations":
                        for entry in value:
                            filtered = [
                                d
                                for d in entry.get("durations", [])
                                if d.get("zone", 0) in stations.stations.active_set
                            ]
                            target.append(
                                {"program": entry["program"], "durations": filtered}
                            )
                    elif key == "programInfo":
                        items = value if isinstance(value, list) else [value]
                        for item in items:
                            prog_id = item.get("program")
                            if prog_id is not None and (
                                model_prog := programs_by_id.get(prog_id)
                            ):
                                item.setdefault("numbered", model_prog.numbered)
                            if prog_id is not None and prog_id in program_info_by_id:
                                program_info_by_id[prog_id].update(item)
                            else:
                                if prog_id is not None:
                                    program_info_by_id[prog_id] = item
                                target.append(item)
                    elif key == "programStartInfo":
                        if isinstance(value, list):
                            target.extend(value)
                        else:
                            target.append(value)
                    elif key == "controllerInfo" or key == "zoneInfo":
                        target.update(value)
        return Schedule.from_dict(schedule_data)

    async def get_schedule_command(self, command_code: str) -> dict[str, Any]:
        """Run the schedule command for the specified raw command code."""
        return await self._process_command(
            lambda resp: resp,
            "RetrieveScheduleRequest",
            command_code,
        )

    async def set_zone_schedule(
        self,
        zone: int,
        duration: datetime.timedelta,
        starts: list[datetime.time],
        frequency: ProgramFrequency = ProgramFrequency.CUSTOM,
        days_of_week: set[DayOfWeek] | None = None,
        period: int | None = None,
        synchro: int | None = None,
    ) -> None:
        """Set the schedule of a single zone.

        This applies to LCR series devices (ESP-RZXe, ST8), the ones that
        schedule each zone on its own and report `Schedule.zone_schedules`.
        The zone keeps at most six start times, stored with a resolution of ten
        minutes. `days_of_week` only applies to a CUSTOM frequency, `period`
        and `synchro`, the days remaining of the current interval, only to a
        CYCLIC one.

        When `period` or `synchro` is not set, the current value is read from
        the zone and kept. The controller rejects a period of 0 even for a
        CUSTOM frequency.
        """
        if period is None or synchro is None:
            current = await self._process_command(
                lambda resp: resp, "RetrieveScheduleRequest", zone
            )
            zone_info = current["zoneInfo"][zone]
            if period is None:
                period = zone_info["period"]
            if synchro is None:
                synchro = zone_info["synchro"]
        schedule = rainbird.encode_zone_schedule(
            duration=int(duration.total_seconds() // 60),
            starts=[start.hour * 60 + start.minute for start in starts],
            frequency=frequency,
            days_of_week_mask=sum(1 << day for day in days_of_week or set()),
            period=period,
            synchro=synchro,
        )
        await self._process_command(
            lambda resp: True,
            "SetScheduleRequest",
            0,
            zone,
            schedule,
        )

    async def set_program_days(
        self,
        program: int,
        frequency: ProgramFrequency,
        days_of_week: set[DayOfWeek] | None = None,
        period: int | None = None,
        synchro: int | None = None,
    ) -> None:
        """Set the days a program runs on.

        This applies to program based devices (ESP-Me, ESP-TM2, TM2R, TRU),
        the ones that report `Schedule.programs`, with programs numbered from 0
        like `Program.program`. `days_of_week` only applies to a CUSTOM frequency,
        `period` and `synchro`, the days remaining of the current interval, only
        to a CYCLIC one. Any of them left out, and the other settings of the
        program, are kept as they are. The device rejects a period of 0, so a
        program that reports one is given a period of 1 unless it is CYCLIC.
        """
        await self._check_program(program)
        page = 0x10 | program
        info = await self._get_schedule_page(page, "programInfo")
        days_of_week_mask = info["daysOfWeekMask"]
        if days_of_week is not None:
            days_of_week_mask = sum(1 << day for day in days_of_week)
        if period is None:
            period = info["period"]
            if not period and frequency != ProgramFrequency.CYCLIC:
                period = 1
        await self._set_schedule_page(
            page,
            rainbird.encode_program_info(
                days_of_week_mask=days_of_week_mask,
                period=period,
                synchro=info["synchro"] if synchro is None else synchro,
                permanent_days_off=info["permanentDaysOff"],
                reserved=info["reserved"],
                frequency=frequency,
            ),
        )

    async def set_program_start_times(
        self, program: int, starts: list[datetime.time]
    ) -> None:
        """Set the start times of a program.

        This applies to program based devices (ESP-Me, ESP-TM2, TM2R, TRU),
        with programs numbered from 0 like `Program.program`. A program holds
        as many start times as `ModelInfo.max_run_times`, four on an ESP-TM2.
        """
        model = await self._check_program(program)
        slots = model.model_info.max_run_times
        if len(starts) > slots:
            raise RainbirdDeviceNackError(
                f"{len(starts)} start times exceed the limit of {slots} "
                f"for {model.model_name}"
            )
        await self._set_schedule_page(
            0x60 | program,
            rainbird.encode_program_start_times(
                [start.hour * 60 + start.minute for start in starts], slots
            ),
        )

    async def set_program_zone_duration(
        self, program: int, zone: int, duration: datetime.timedelta
    ) -> None:
        """Set how long a program runs a zone, or 0 to leave the zone out.

        This applies to program based devices (ESP-Me, ESP-TM2, TM2R, TRU),
        with programs numbered from 0 like `Program.program` and zones from 1
        like `ZoneDuration.zone`. The device stores the run times of two zones
        for every program together, so the others are kept.
        """
        model = await self._check_program(program, zone)
        if duration < datetime.timedelta(0):
            raise RainbirdDeviceNackError(f"Run time of {duration} is negative")
        max_sec = model.model_info.limits.max_runtime_seconds
        if max_sec > 0 and duration.total_seconds() > max_sec:
            raise RainbirdDeviceNackError(
                f"Run time of {duration} exceeds the {max_sec // 60}-minute limit "
                f"for {model.model_name}"
            )
        page = 0x80 | ((zone - 1) // 2)
        entries = await self._get_schedule_page(page, "durations")
        if len(entries) != 2 or not all(
            program < len(entry["durations"]) for entry in entries
        ):
            raise RainbirdApiException("Unexpected response from Rain Bird device")
        entries[(zone - 1) % 2]["durations"][program] = int(
            duration.total_seconds() // 60
        )
        await self._set_schedule_page(
            page,
            rainbird.encode_program_run_times(
                [value for entry in entries for value in entry["durations"]]
            ),
        )

    async def _check_program(
        self, program: int, zone: int | None = None
    ) -> ModelAndVersion:
        """Raise unless the device is program based and has the program and zone.

        A program or zone out of range would otherwise address the schedule
        page, or the run time, of another one. LCR devices schedule each zone
        on its own, and the battery devices that store run times in seconds use
        a different program page.
        """
        model = await self.get_model_and_version()
        info = model.model_info
        if (
            not info.is_feature_supported(Feature.PROGRAM_BASED)
            or info.is_feature_supported(Feature.UNIVERSAL_MESSAGES)
            or info.is_feature_supported(Feature.SECONDS_BASED)
        ):
            raise RainbirdDeviceNackError(
                f"Editing programs is not supported by {model.model_name}"
            )
        if not 0 <= program < info.max_programs:
            raise RainbirdDeviceNackError(
                f"Program {program} is out of range for {model.model_name}"
            )
        if zone is not None and not 1 <= zone <= info.max_stations:
            raise RainbirdDeviceNackError(
                f"Zone {zone} is out of range for {model.model_name}"
            )
        return model

    async def _get_schedule_page(self, page: int, key: str) -> Any:
        """Return one decoded field of a schedule page of a program based device."""
        resp = await self._process_command(
            lambda resp: resp, "RetrieveScheduleRequest", page
        )
        if key not in resp:
            _LOGGER.error("Rain Bird schedule page %04X missing '%s'", page, key)
            raise RainbirdApiException("Unexpected response from Rain Bird device")
        return resp[key]

    async def _set_schedule_page(self, page: int, body: str) -> None:
        """Write a page of the schedule of a program based device."""
        await self._process_command(
            lambda resp: True, "SetSchedulePageRequest", f"{page:04X}{body}"
        )

    async def test_command_support(self, command_id: int) -> bool:
        """Debugging command to test if the device supports the specified command."""
        return await self._process_command(
            lambda resp: bool(resp["support"]), "CommandSupportRequest", command_id
        )

    async def test_rpc_support(self, rpc: str) -> dict[str, Any]:
        """Debugging command to test device support for a json RPC method."""
        return await self._local_client.request(rpc)

    async def _tunnelSip(self, data: str, length: int) -> str:
        """Send a tunnelSip request."""
        result = await self._local_client.request(
            "tunnelSip", {DATA: data, LENGTH: length}
        )
        if DATA not in result:
            _LOGGER.error(
                "Rain Bird device reply missing required 'data' field in tunnelSip"
            )
            raise RainbirdApiException("Unexpected response from Rain Bird device")
        return result[DATA]

    async def _process_command(
        self, funct: Callable[[dict[str, Any]], T], command: str, *args
    ) -> T:
        data = rainbird.encode(command, *args)
        _LOGGER.debug("Request (%s): %s", command, str(data))
        command_data = RAINBIRD_COMMANDS[command]
        decrypted_data = await self._tunnelSip(
            data,
            command_data.get(LENGTH, len(data) // 2),
        )
        _LOGGER.debug("Response from line: " + str(decrypted_data))
        decoded = rainbird.decode(decrypted_data)
        _LOGGER.debug(f"Response: {decoded}")
        response_code = decrypted_data[:2]
        allowed = {command_data[RESPONSE]}
        if funct is None:
            allowed.add("00")  # Allow NACK
        if response_code not in allowed:
            msg = f"Request ({command}) failed with wrong response! Requested ({allowed}), got {response_code}:\n{decoded}"
            if response_code == "00":
                _LOGGER.debug(msg)
                raise RainbirdDeviceNackError("Device returned a NACK response")
            _LOGGER.error(msg)
            raise RainbirdApiException("Unexpected response from Rain Bird device")
        return funct(decoded)

    async def _cacheable_command(
        self, funct: Callable[[dict[str, Any]], T], command: str, *args
    ) -> T:
        key = f"{command}-{args}"
        if result := self._cache.get(key):
            _LOGGER.debug("Returned cached result for key '%s'", key)
            return result
        result = await self._process_command(funct, command, *args)
        self._cache[key] = result
        return result

    @property
    def supported_features(self) -> set[ControllerFeature]:
        """Return the features supported by this specific controller."""
        return {
            ControllerFeature.RAIN_DELAY,
            ControllerFeature.SEASONAL_ADJUST,
            ControllerFeature.ZONE_IRRIGATION,
            ControllerFeature.CALENDAR_SCHEDULE,
        }

    @property
    def max_zones(self) -> int:
        """Return the maximum number of stations/zones supported."""
        if self._model and self._model.model_info:
            return self._model.model_info.max_stations
        return 0

    @property
    def max_programs(self) -> int:
        """Return the maximum number of programs supported."""
        if self._model and self._model.model_info:
            return self._model.model_info.max_programs
        return 0
