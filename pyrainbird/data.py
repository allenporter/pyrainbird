"""Data model for rainbird client api."""

import datetime
import logging
from dataclasses import dataclass, field
from enum import Flag, IntEnum, auto
from typing import Any

from mashumaro import DataClassDictMixin, field_options
from mashumaro.types import SerializationStrategy

from .const import DayOfWeek, ProgramFrequency
from .resources import RAINBIRD_MODELS
from .timeline import (
    MAX_LETTER_PROGRAMS,
    ProgramId,
    ProgramTimeline,
    ScheduleSpec,
    build_program_timeline,
)

_LOGGER = logging.getLogger(__name__)

_MAX_ZONES = 32


@dataclass
class Echo:
    """Echo response from the API."""

    echo: int
    """Return the input command."""

    def __str__(self):
        return f"echo: {self.echo:02X}"


@dataclass
class CommandSupport:
    """Command support response from the API."""

    support: int
    """Return if the command is supported."""

    echo: int
    """Return the input command."""

    def __str__(self):
        return f"command support: {self.support:02X}, echo: {self.echo}"


class Feature(Flag):
    """Controller feature capabilities."""

    NONE = 0
    PROGRAM_BASED = auto()
    """Controller uses program-based scheduling (vs per-zone/LCR)."""

    SECONDS_BASED = auto()
    """Controller operates on seconds-based runtimes (vs minutes)."""

    WATER_BUDGET = auto()
    """Controller supports seasonal adjustment / water budgets."""

    COMBINED_STATE = auto()
    """Controller supports combined controller state request (0x4C)."""

    EVENT_TIMESTAMP = auto()
    """Controller supports controller event/schedule timestamp (0x4A)."""

    STACKED_WATERING = auto()
    """Controller supports stacked manual run station requests (0x4B)."""

    FLOW_SENSOR = auto()
    """Controller supports flow sensor monitoring."""

    UNIVERSAL_MESSAGES = auto()
    """Controller uses universal message transport (0x0C / 0x8C) for schedules."""


@dataclass
class ModelLimits:
    """Quantitative hardware and firmware limits for a controller model."""

    max_stations: int = 0
    """The maximum number of stations supported by the device."""

    max_programs: int = 0
    """The maximum number of programs supported by the device."""

    max_run_times: int = 0
    """The maximum number of run times supported by the device."""

    max_station_pages: int = 0
    """The maximum 32-station page index queried by the device."""

    max_rain_delay_days: int = 14
    """The maximum rain delay duration in days supported by the device."""

    max_runtime_seconds: int = 21600
    """The maximum run time duration in seconds supported by the device."""

    max_manual_run_seconds: int = 6000
    """The maximum manual run time duration in seconds supported by the device."""

    max_seasonal_adjust: int = 200
    """The maximum seasonal adjustment percentage."""

    max_sensors: int = 0
    """The maximum number of external sensor inputs supported by the device."""


@dataclass
class ModelInfo:
    """Details about capabilities of a specific model."""

    device_id: str
    """The device identifier string."""

    code: str
    """The model code string."""

    name: str
    """The human readable model name."""

    limits: ModelLimits = field(default_factory=ModelLimits)
    """Quantitative hardware and firmware limits."""

    features: Feature = Feature.NONE
    """Supported feature flags."""

    retries: bool = False
    """If device busy errors should be retried."""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ModelInfo":
        """Construct ModelInfo from a dictionary."""
        limits = data.get("limits")
        if not isinstance(limits, ModelLimits):
            limits = ModelLimits(**limits) if limits else ModelLimits()

        features = data.get("features", Feature.NONE)
        if not isinstance(features, Feature):
            raw_features = features
            features = Feature.NONE
            for f in raw_features:
                if isinstance(f, Feature):
                    features |= f
                elif isinstance(f, str) and f in Feature.__members__:
                    features |= Feature[f]

        return cls(
            device_id=data["device_id"],
            code=data["code"],
            name=data["name"],
            limits=limits,
            features=features,
            retries=data.get("retries", False),
        )

    def is_feature_supported(self, feature: Feature) -> bool:
        """Return True if the specified feature is supported."""
        return feature in self.features

    @property
    def max_stations(self) -> int:
        """The maximum number of stations supported by the device."""
        return self.limits.max_stations

    @property
    def max_programs(self) -> int:
        """The maximum number of programs supported by the device."""
        return self.limits.max_programs

    @property
    def programs(self) -> list[ProgramId]:
        """Return the program identifiers supported by the device."""
        if not self.is_feature_supported(Feature.PROGRAM_BASED):
            return []
        numbered = self.max_programs > MAX_LETTER_PROGRAMS
        return [
            ProgramId(program, numbered=numbered)
            for program in range(self.max_programs)
        ]

    @property
    def max_run_times(self) -> int:
        """The maximum number of run times supported by the device."""
        return self.limits.max_run_times

    @property
    def supports_water_budget(self) -> bool:
        """If the mode supports seasonal adjustment/water budgets."""
        return Feature.WATER_BUDGET in self.features


@dataclass
class ModelAndVersion:
    """Model and version response from the API."""

    model: int
    """The device model number hex code."""

    major: int
    """The major version string."""

    minor: int
    """The minor version string."""

    @property
    def model_code(self) -> str:
        """The device model code string."""
        return self.model_info.code

    @property
    def model_name(self) -> str:
        """The device model name."""
        return self.model_info.name

    @property
    def model_info(self) -> ModelInfo:
        """Return details about a device model capabilities."""
        key = f"{self.model:04x}"
        data = RAINBIRD_MODELS.get(key, RAINBIRD_MODELS["UNKNOWN"])
        return ModelInfo.from_dict(data)

    def __str__(self):
        return f"model: {self.model:04X} ({self.model_name}), version: {self.major}.{self.minor}"


@dataclass
class ControllerFirmwareVersion:
    """Controller firmware version."""

    major: str
    """The controller firmware major version."""

    minor: str
    """The controller firmware minor version."""

    patch: str
    """The controller firmware patch version."""


@dataclass
class States:
    """Rainbird controller response containing a bitmask string e.g. active zones."""

    count: int
    mask: int
    states: tuple

    def __init__(self, mask: str) -> None:
        """Initialize States."""
        self.count = len(mask) * 4
        self.mask = int(mask, 16)
        self.states = ()
        rest = mask
        while rest:
            current = int(rest[:2], 16)
            rest = rest[2:]
            for i in range(8):
                self.states = self.states + (bool((1 << i) & current),)

    def active(self, number: int) -> bool:
        """Return true if the specified zone is active."""
        if number > len(self.states):
            return False
        return self.states[number - 1]

    @property
    def active_set(self):
        """Return the set of active zones."""
        return {number for number in range(1, self.count + 1) if self.active(number)}

    def __str__(self):
        result = tuple(
            f"{i + 1}:{1 if self.states[i] else 0}" for i in range(self.count)
        )
        return f"states: {', '.join(result)}"

    def update_zone(self, zone: int, active: bool) -> "States":
        """Return a new States instance with the specified zone state updated."""
        new_states = list(self.states)
        while len(new_states) < zone:
            new_states.append(False)
        new_states[zone - 1] = active

        # Recompute mask bytes in groups of 8 states
        mask_bytes = []
        for i in range(0, len(new_states), 8):
            chunk = new_states[i : i + 8]
            byte_val = sum((1 << j) for j, val in enumerate(chunk) if val)
            mask_bytes.append(f"{byte_val:02X}")
        return States("".join(mask_bytes))


@dataclass
class AvailableStations:
    """Information about stations available in a controller."""

    stations: States
    """Return information about available stations."""

    def __init__(self, mask: str):
        self.stations = States(mask)

    @property
    def active_set(self):
        """Return the set of active zones."""
        return self.stations.active_set

    def __str__(self):
        return f"available stations: {self.stations.mask:X}, {super().__str__()}"


@dataclass
class WaterBudget:
    program: int
    adjust: int


@dataclass
class WifiParams(DataClassDictMixin):
    """Wifi parameters for the device."""

    mac_address: str | None = field(
        metadata=field_options(alias="macAddress"), default=None
    )
    """The mac address for the device, also referred to as the stick id."""

    local_ip_address: str | None = field(
        metadata=field_options(alias="localIpAddress"), default=None
    )
    local_netmask: str | None = field(
        metadata=field_options(alias="localNetmask"), default=None
    )
    local_gateway: str | None = field(
        metadata=field_options(alias="localGateway"), default=None
    )
    rssi: int | None = None
    wifi_ssid: str | None = field(
        metadata=field_options(alias="wifiSsid"), default=None
    )
    wifi_password: str | None = field(
        metadata=field_options(alias="wifiPassword"), default=None
    )
    wifi_security: str | None = field(
        metadata=field_options(alias="wifiSecurity"), default=None
    )
    ap_timeout_no_lan: int | None = field(
        metadata=field_options(alias="apTimeoutNoLan"), default=None
    )
    ap_timeout_idle: int | None = field(
        metadata=field_options(alias="apTimeoutIdle"), default=None
    )
    ap_security: str | None = field(
        metadata=field_options(alias="apSecurity"), default=None
    )
    sick_version: str | None = field(
        metadata=field_options(alias="stickVersion"), default=None
    )


class SoilType(IntEnum):
    """Soil type."""

    NONE = 0
    CLAY = 1
    SAND = 2
    OTHER = 3


@dataclass
class ProgramInfo(DataClassDictMixin):
    """Program information for the device.

    The values are repeated once for each program.
    """

    soil_types: list[SoilType] = field(
        default_factory=list, metadata=field_options(alias="SoilTypes")
    )
    flow_rates: list[int] = field(
        default_factory=list, metadata=field_options(alias="FlowRates")
    )
    flow_units: list[int] = field(
        default_factory=list, metadata=field_options(alias="FlowUnits")
    )

    @classmethod
    def __pre_deserialize__(cls, d: dict[Any, Any]) -> dict[Any, Any]:
        if soil_type := d.get("soilTypes"):
            d["SoilTypes"] = soil_type
        return d


@dataclass
class Settings(DataClassDictMixin):
    """Settings for the device."""

    num_programs: int = field(metadata=field_options(alias="numPrograms"))
    program_opt_out_mask: str = field(metadata=field_options(alias="programOptOutMask"))
    global_disable: bool = field(metadata=field_options(alias="globalDisable"))

    code: str | None = None
    """Zip code for the device."""

    country: str | None = None
    """Country location of the device."""

    # Program information
    soil_types: list[SoilType] = field(
        default_factory=list, metadata=field_options(alias="SoilTypes")
    )
    flow_rates: list[int] = field(
        default_factory=list, metadata=field_options(alias="FlowRates")
    )
    flow_units: list[int] = field(
        default_factory=list, metadata=field_options(alias="FlowUnits")
    )

    @classmethod
    def __pre_deserialize__(cls, d: dict[Any, Any]) -> dict[Any, Any]:
        if soil_type := d.get("soilTypes"):
            d["SoilTypes"] = soil_type
        return d


@dataclass
class WeatherAdjustmentMask(DataClassDictMixin):
    """Weather adjustment mask response."""

    num_programs: int = field(metadata=field_options(alias="numPrograms"))
    program_opt_out_mask: str = field(metadata=field_options(alias="programOptOutMask"))
    global_disable: bool = field(metadata=field_options(alias="globalDisable"))


@dataclass
class ZipCode(DataClassDictMixin):
    """Get the zip code of the device."""

    code: str | None = None
    """Zip code for the device."""

    country: str | None = None
    """Country location of the device."""


class ScheduleAndSettings:
    """Schedule and settings form the cloud API."""

    def __init__(self, status: str | None, settings: Settings | None) -> None:
        self._status = status
        self._settings = settings

    @property
    def status(self) -> str:
        """Return device status."""
        return self._status or "unknown"

    @property
    def settings(self) -> Settings | None:
        """Return device settings."""
        return self._settings

    @classmethod
    def from_dict(cls, data: dict[str, Any]):
        """Parse a ScheduleAndSettings from an API response."""
        status = data.get("status", None)
        settings = Settings.from_dict(data["settings"]) if "settings" in data else None
        return ScheduleAndSettings(status, settings)


@dataclass
class Controller(DataClassDictMixin):
    """Settings for the controller."""

    available_stations: list[int] = field(
        metadata=field_options(alias="availableStations"), default_factory=list
    )
    custom_name: str | None = field(
        metadata=field_options(alias="customName"), default=None
    )
    custom_program_names: dict[str, str] = field(
        metadata=field_options(alias="customProgramNames"), default_factory=dict
    )
    custom_station_names: dict[str, str] = field(
        metadata=field_options(alias="customStationNames"), default_factory=dict
    )


@dataclass
class Forecast(DataClassDictMixin):
    """Weather forecast data from the cloud API."""

    date_time: int | None = field(metadata=field_options(alias="dateTime"))
    icon: str | None = None
    description: str | None = None
    high: int | None = None
    low: int | None = None
    chance_of_rain: int | None = None
    precip: float | None = None


@dataclass
class Weather(DataClassDictMixin):
    """Weather settings from the cloud API."""

    city: str | None = None
    forecast: list[Forecast] = field(default_factory=list)
    location: str | None = None
    time_zone_id: str | None = field(
        metadata=field_options(alias="timeZoneId"), default=None
    )
    time_zone_raw_offset: str | None = field(
        metadata=field_options(alias="timeZoneRawOffset"), default=None
    )


@dataclass
class WeatherAndStatus(DataClassDictMixin):
    """Weather and status from the cloud API."""

    stick_id: str | None = field(metadata=field_options(alias="StickId"), default=None)
    controller: Controller | None = field(
        metadata=field_options(alias="Controller"), default=None
    )
    forecasted_rain: dict[str, Any] | None = field(
        metadata=field_options(alias="ForecastedRain"), default=None
    )
    weather: Weather | None = field(
        metadata=field_options(alias="Weather"), default=None
    )


@dataclass
class NetworkStatus(DataClassDictMixin):
    """Get the device network status."""

    network_up: bool = field(metadata=field_options(alias="networkUp"))
    internet_up: bool = field(metadata=field_options(alias="internetUp"))


@dataclass
class ServerMode(DataClassDictMixin):
    """Details about the device server connection."""

    server_mode: bool = field(metadata=field_options(alias="serverMode"))
    check_in_interval: int = field(metadata=field_options(alias="checkInInterval"))
    server_url: str = field(metadata=field_options(alias="serverUrl"))
    relay_timeout: int = field(metadata=field_options(alias="relayTimeout"))
    missed_checkins: int = field(metadata=field_options(alias="missedCheckins"))


class DeviceTime(SerializationStrategy):
    """Validate different ways the device time parameter is handled."""

    def serialize(self, value: Any) -> Any:
        raise ValueError("serialize not implemented")

    def deserialize(self, value: dict[str, Any]) -> datetime.datetime:
        """Deserialize the device time fields."""
        for f in ("year", "month", "day", "hour", "minute", "second"):
            if f not in value:
                raise ValueError(f"Missing field '{f}' in values")
        return datetime.datetime(
            int(value["year"]),
            int(value["month"]),
            int(value["day"]),
            int(value["hour"]),
            int(value["minute"]),
            int(value["second"]),
        )


@dataclass
class ControllerState(DataClassDictMixin):
    """Details about the controller state."""

    delay_setting: int = field(metadata=field_options(alias="delaySetting"))
    """Number of days that irrigation is paused."""

    sensor_state: int = field(metadata=field_options(alias="sensorState"))
    """Rain sensor status."""

    irrigation_state: int = field(metadata=field_options(alias="irrigationState"))
    """State of irrigation."""

    seasonal_adjust: int = field(metadata=field_options(alias="seasonalAdjust"))
    remaining_runtime: int = field(metadata=field_options(alias="remainingRuntime"))

    # TODO: Likely need to make this a mask w/ States
    active_station: int = field(metadata=field_options(alias="activeStation"))

    device_time: datetime.datetime = field(
        metadata=field_options(serialization_strategy=DeviceTime())
    )

    @classmethod
    def __pre_deserialize__(cls, d: dict[Any, Any]) -> dict[Any, Any]:
        d["device_time"] = {
            k: d[k] for k in ("year", "month", "day", "hour", "minute", "second")
        }
        return d


@dataclass
class ControllerInfo(DataClassDictMixin):
    """Data about the controller settings."""

    station_delay: int = field(metadata=field_options(alias="stationDelay"), default=0)
    rain_delay: int = field(metadata=field_options(alias="rainDelay"), default=0)
    rain_sensor: bool = field(metadata=field_options(alias="rainSensor"), default=False)

    @property
    def delay_days(self) -> int:
        """Return the amount of delay before starting the schedule."""
        return max(self.station_delay, self.rain_delay)


@dataclass
class ZoneDuration(DataClassDictMixin):
    """Program runtime for a specific zone."""

    zone: int
    """Zone the program irrigates."""

    duration: datetime.timedelta
    """Runtime of the program in the specified zone."""

    @property
    def name(self) -> str:
        return f"Zone {self.zone}"

    @classmethod
    def __pre_deserialize__(cls, d: dict[Any, Any]) -> dict[Any, Any]:
        if duration := d.get("duration"):
            d["duration"] = duration * 60  # datetime.timedelta(minutes=duration)
        return d


class TimeSerializationStrategy(SerializationStrategy):
    """Validate different ways the device time parameter is handled."""

    def serialize(self, value: list[datetime.time]) -> list[str]:
        """Serialize the start times, matching the default for ZoneSchedule."""
        return [start.isoformat() for start in value]

    def deserialize(self, value: list[int]) -> list[datetime.time]:
        """Deserialize the device time fields."""
        result: list[datetime.time] = []
        for start in value:
            if start >= 1440:
                continue
            result.append(datetime.time(hour=int(start / 60), minute=start % 60))
        return result


class DayOfWeekSerializationStrategy(SerializationStrategy):
    """Validate different ways the device time parameter is handled."""

    def serialize(self, value: set[DayOfWeek]) -> list[int]:
        """Serialize the days of the week, matching the default for ZoneSchedule."""
        return sorted(day.value for day in value)

    def deserialize(self, value: int) -> set[DayOfWeek]:
        """Deserialize the device time fields."""
        _LOGGER.debug("DayOfWeekSerializationStrategy=%s", value)
        result: set[DayOfWeek] = set()
        for day in range(7):
            if value & (1 << day):
                result.add(DayOfWeek(day))
        return result


@dataclass
class Program(DataClassDictMixin):
    """Details about a program.

    The frequency determines which fields of the program are relevant. A
    CUSTOM program looks at days_of_week. A CYCLIC program looks at period.
    ODD/EVEN are odd/even days of the month.
    """

    program: int
    """The program number."""

    frequency: ProgramFrequency
    """Determines how often the program runs."""

    days_of_week: set[DayOfWeek] = field(
        metadata=field_options(
            alias="daysOfWeekMask",
            serialization_strategy=DayOfWeekSerializationStrategy(),
        ),
        default_factory=set,
    )
    """For a CUSTOM program determines the days of the week."""

    period: int | None = None
    """For a CYCLIC program determines how often to run."""

    synchro: int | None = None
    """Days from today before starting the first day of the program."""

    starts: list[datetime.time] = field(
        default_factory=list,
        metadata=field_options(serialization_strategy=TimeSerializationStrategy()),
    )
    """Time of day the program starts."""

    durations: list[ZoneDuration] = field(default_factory=list)
    """Durations for run times for each zone."""

    controller_info: ControllerInfo | None = field(
        metadata=field_options(alias="controllerInfo"), default=None
    )
    """Information about the controller as input into the programs."""

    numbered: bool = False
    """Whether all programs on the controller use 1-based numbers instead of letters."""

    seasonal_adjust: int | None = field(
        metadata=field_options(alias="seasonalAdjust"), default=None
    )
    """Seasonal adjustment percentage applied to the programmed run times."""

    def _adjusted_duration(self, duration: datetime.timedelta) -> datetime.timedelta:
        """Scale a programmed run time by the program's seasonal adjustment."""
        adjust = self.seasonal_adjust
        if adjust is None or adjust == 100 or adjust < 0 or adjust >= 0xFFFF:
            return duration
        return datetime.timedelta(
            seconds=round(duration.total_seconds() * adjust / 100)
        )

    @property
    def adjusted_durations(self) -> list[ZoneDuration]:
        """Return zone durations scaled by the program's seasonal adjustment."""
        return [
            ZoneDuration(
                zone=zone_duration.zone,
                duration=self._adjusted_duration(zone_duration.duration),
            )
            for zone_duration in self.durations
        ]

    @property
    def program_id(self) -> ProgramId:
        """Identifier of the program."""
        return ProgramId(self.program, numbered=self.numbered)

    @property
    def name(self) -> str:
        """Name of the program."""
        return self.program_id.name

    @property
    def timeline(self) -> ProgramTimeline:
        """Return a timeline of events for the program."""
        return self.timeline_tz(None)

    def timeline_tz(self, tzinfo: datetime.tzinfo | None) -> ProgramTimeline:
        """Return a timeline of events for the program."""
        now = datetime.datetime.now(tzinfo)
        return build_program_timeline(self._timeline_specs(now), tzinfo=tzinfo)

    def _timeline_specs(
        self, now: datetime.datetime, *, delay_days: int | None = None
    ) -> list[ScheduleSpec]:
        """Return schedule specifications for this program."""
        effective_delay = self.delay_days if delay_days is None else delay_days
        return [
            ScheduleSpec(
                program_id=self.program_id,
                frequency=self.frequency,
                dtstart=now.replace(hour=start.hour, minute=start.minute, second=0),
                duration=self.duration,
                synchro=self.synchro or 0,
                days_of_week=frozenset(self.days_of_week),
                interval=self.period or 0,
                delay_days=effective_delay,
            )
            for start in self.starts
        ]

    @property
    def zone_timeline(self) -> ProgramTimeline:
        """Return a timeline of zone events for the program."""
        return self.zone_timeline_tz(None)

    def zone_timeline_tz(self, tzinfo: datetime.tzinfo | None) -> ProgramTimeline:
        """Return a timeline of zone events for the program."""
        specs: list[ScheduleSpec] = []
        now = datetime.datetime.now(tzinfo)
        adjusted_durations = self.adjusted_durations
        for start in self.starts:
            dtstart = now.replace(hour=start.hour, minute=start.minute, second=0)
            for zone_duration in adjusted_durations:
                specs.append(
                    ScheduleSpec(
                        program_id=ProgramId(
                            self.program,
                            zone_duration.zone,
                            numbered=self.numbered,
                        ),
                        frequency=self.frequency,
                        dtstart=dtstart,
                        duration=zone_duration.duration,
                        synchro=self.synchro or 0,
                        days_of_week=frozenset(self.days_of_week),
                        interval=self.period or 0,
                        delay_days=self.delay_days,
                    )
                )
                dtstart += zone_duration.duration
        return build_program_timeline(specs, tzinfo=tzinfo)

    @property
    def duration(self) -> datetime.timedelta:
        """Total duration of the program, adjusted for seasonal adjust."""
        return sum(
            (self._adjusted_duration(delta.duration) for delta in self.durations),
            datetime.timedelta(seconds=0),
        )

    @property
    def delay_days(self) -> int:
        """Return the number of delays programs are delayed."""
        return self.controller_info.delay_days if self.controller_info else 0

    def __post_init__(self):
        if self.frequency != ProgramFrequency.CUSTOM:
            self.days_of_week = set()
        if self.frequency != ProgramFrequency.CYCLIC:
            self.period = None


@dataclass
class ZoneSchedule(DataClassDictMixin):
    """Complete schedule information for an individual zone."""

    zone: int
    """Zone the program irrigates."""

    duration: datetime.timedelta
    """Runtime of the zone."""

    starts: list[datetime.time] = field(
        default_factory=list,
        metadata=field_options(
            alias="startTime",
            deserialize=TimeSerializationStrategy().deserialize,
        ),
    )
    """Start-times for the zone."""

    frequency: ProgramFrequency = field(default=ProgramFrequency.CUSTOM)
    """How the zone triggers."""

    days_of_week: set[DayOfWeek] = field(
        default_factory=set,
        metadata=field_options(
            alias="daysOfWeekMask",
            deserialize=DayOfWeekSerializationStrategy().deserialize,
        ),
    )
    """Custom days of week."""

    period: int | None = None
    """Interval for cyclic frequency."""

    synchro: int | None = None
    """Days remaining in interval for cyclic schedule."""

    controller_info: ControllerInfo | None = field(
        metadata=field_options(alias="controllerInfo"), default=None
    )
    """Controller settings that apply to this zone."""

    @classmethod
    def __pre_deserialize__(cls, d: dict[Any, Any]) -> dict[Any, Any]:
        if duration := d.get("duration"):
            d["duration"] = duration * 60
        return d

    @property
    def timeline(self) -> ProgramTimeline:
        """Return a timeline of events for the zone."""
        return self.timeline_tz(None)

    def timeline_tz(self, tzinfo: datetime.tzinfo | None) -> ProgramTimeline:
        """Return a timeline of events for the zone."""
        now = datetime.datetime.now(tzinfo)
        return build_program_timeline(self._timeline_specs(now), tzinfo=tzinfo)

    def _timeline_specs(
        self, now: datetime.datetime, *, delay_days: int | None = None
    ) -> list[ScheduleSpec]:
        """Return schedule specifications for this zone."""
        effective_delay = self.delay_days if delay_days is None else delay_days
        return [
            ScheduleSpec(
                program_id=ProgramId(zone=self.zone),
                frequency=self.frequency,
                dtstart=now.replace(hour=start.hour, minute=start.minute, second=0),
                duration=self.duration,
                synchro=self.synchro or 0,
                days_of_week=frozenset(self.days_of_week),
                interval=self.period or 0,
                delay_days=effective_delay,
            )
            for start in self.starts
        ]

    @property
    def delay_days(self) -> int:
        """Return the number of delays this zone is delayed."""
        return self.controller_info.delay_days if self.controller_info else 0

    def __post_init__(self):
        if self.frequency != ProgramFrequency.CUSTOM:
            self.days_of_week = set()
        if self.frequency != ProgramFrequency.CYCLIC:
            self.period = None


@dataclass
class Schedule(DataClassDictMixin):
    """Details about program schedules."""

    controller_info: ControllerInfo | None = field(
        metadata=field_options(alias="controllerInfo")
    )
    """Information about the controller used in the schedule."""

    programs: list[Program] = field(
        default_factory=list, metadata=field_options(alias="programInfo")
    )
    """Details about the currently scheduled programs."""

    zone_schedules: dict[int, ZoneSchedule] = field(
        default_factory=dict, metadata=field_options(alias="zoneInfo")
    )
    """Details about the individual zone schedules, if no programs exist."""

    @property
    def timeline(self) -> ProgramTimeline:
        """Return a timeline of all programs."""
        return self.timeline_tz(None)

    def timeline_tz(self, tzinfo: datetime.tzinfo | None) -> ProgramTimeline:
        """Return a timeline of all programs and zones."""
        now = datetime.datetime.now(tzinfo)
        specs: list[ScheduleSpec] = []
        for program in self.programs:
            specs.extend(program._timeline_specs(now, delay_days=self.delay_days))
        for zone in self.zone_schedules.values():
            specs.extend(zone._timeline_specs(now, delay_days=self.delay_days))
        return build_program_timeline(specs, tzinfo=tzinfo)

    @property
    def delay_days(self) -> int:
        """Return the number of delays programs are delayed."""
        return self.controller_info.delay_days if self.controller_info else 0

    def __post_init__(self) -> None:
        if len(self.programs) > MAX_LETTER_PROGRAMS:
            for program in self.programs:
                program.numbered = True

    @classmethod
    def __pre_deserialize__(cls, d: dict[Any, Any]) -> dict[Any, Any]:
        """Parse the input values from the response into a usable format."""
        for zone_info in d.get("zoneInfo", {}).values():
            zone_info.setdefault("controllerInfo", d.get("controllerInfo"))
        program_info = d.get("programInfo", [])
        numbered = len(program_info) > MAX_LETTER_PROGRAMS
        for prog in program_info:
            prog.setdefault("frequency", ProgramFrequency.CUSTOM)
            prog.setdefault("durations", [])
            prog.setdefault("controllerInfo", d.get("controllerInfo"))
            if numbered:
                prog.setdefault("numbered", True)
        programs = d.get("programStartInfo", [])
        if not programs:
            return d
        for program_start_info in programs:
            program = program_start_info.get("program")
            if program is None or program >= len(program_info):
                continue
            program_info[program]["starts"] = program_start_info.get("startTime", [])
            program_info[program]["controllerInfo"] = d.get("controllerInfo")
        for program in range(min(len(programs), len(program_info))):
            program_info[program]["durations"] = []
        for zone_durations in d.get("durations", []):
            zone = zone_durations.get("zone")
            if zone is None:
                continue
            duration_values = zone_durations.get("durations", [])
            if len(duration_values) != len(programs):
                _LOGGER.debug(
                    "Mismatched number of program durations: %d != %d: %s",
                    len(duration_values),
                    len(programs),
                    d,
                )
                continue
            for program in range(len(programs)):
                duration = duration_values[program]
                if not duration:
                    continue
                program_info[program]["durations"].append(
                    {
                        "zone": zone + 1,
                        "duration": duration,
                    }
                )
        for prog_durations in d.get("programDurations", []):
            program = prog_durations.get("program")
            if program is None or program >= len(program_info):
                continue
            program_info[program]["durations"].extend(
                prog_durations.get("durations", [])
            )
        return d


@dataclass
class CloudSatellite(DataClassDictMixin):
    """Registered satellite/controller under a cloud account."""

    id: int
    name: str
    type: int
    site_id: int = field(metadata=field_options(alias="siteId"))
    site_name: str = field(metadata=field_options(alias="siteName"))
    device_uuid: str = field(metadata=field_options(alias="deviceUUID"))
    station_count: int = field(metadata=field_options(alias="stationCount"))
    satellite_enabled: bool = field(metadata=field_options(alias="satelliteEnabled"))
    description: str | None = None


@dataclass
class FirmwareUpdateStatus(DataClassDictMixin):
    """Firmware update status response."""

    update_status: int = field(metadata=field_options(alias="updateStatus"))
    lnk_progress: int = field(metadata=field_options(alias="lnkProgress"))
    unv_progress: int = field(metadata=field_options(alias="unvProgress"))
