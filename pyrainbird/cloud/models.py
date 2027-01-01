"""Data models for Rain Bird cloud integration."""

from __future__ import annotations

import datetime
import enum
import json
from dataclasses import dataclass, field
from typing import Any

from mashumaro import DataClassDictMixin, field_options
from mashumaro.config import BaseConfig

from ..const import ProgramFrequency

SUBSCRIBE_DEVICE_STATE_QUERY = """
subscription onUpdateDeviceStateTable($PK : String!) {
  onUpdateDeviceStateTable(PK: $PK) {
    PK
    SK
    Data
    TimeStamp
  }
}
""".strip()

SUBSCRIBE_U2_DEVICE_STATE_QUERY = """
subscription OnU2DeviceStateChangeEvent($deviceUUID: String!) {
  onU2DeviceStateChangeEvent(deviceUUID: $deviceUUID) {
    deviceUUID
    contractName
    domain
    scope
    stateType
    entityKey
    messageReceivedAtEpochMs
    schemaVersion
    station {
      programNum
      stationNum
      wateringTimeSeconds
      cycleTimeSeconds
      isActive
      endedEpochMs
      messageCorrelationID
    }
    rasterTest {
      isRasterTestActive
      messageCorrelationID
    }
    rasterStatusReport {
      isActive
      rasterType
      progress
      deviceUnderTestType
      deviceUnderTestIndex
      rasterCompleteTimestamp
      shortedMVs
      shortedPumps
      shortedStations
      openMVs
      openStations
      messageCorrelationID
    }
    irrigationQueue {
      pageIndex
      messageReceivedAtEpochMs
      areMorePages
      numValidRecords
      stationStatus {
        station
        stationState
        program
        source
        remainingWateringTime
        remainingStateTime
      }
    }
    weatherSensor {
      sensorIndex
      sensorType
      isActiveCurrent
      isActiveSettled
      sensorTimestampEpochMs
      messageCorrelationID
    }
    rainDelay {
      daysRemaining
      isActive
      messageCorrelationID
    }
    deviceHealth {
      batteryLevel
      messageCorrelationID
    }
  }
}
""".strip()


@dataclass
class WebSocketMessage(DataClassDictMixin):
    """Represents a protocol message sent over the AppSync GraphQL WebSocket."""

    type: CloudStreamMessageType
    id: str | None = None
    payload: dict[str, Any] | None = None

    class Config(BaseConfig):
        omit_none = True


@dataclass
class SubscriptionQueryData(DataClassDictMixin):
    """Holds GraphQL query and variable variables for DeviceStateTable updates."""

    query: str
    variables: dict[str, Any]


@dataclass
class SubscriptionAuthorization(DataClassDictMixin):
    """Authorization parameters for AppSync connection headers."""

    host: str
    authorization: str = field(metadata=field_options(alias="Authorization"))


@dataclass
class SubscriptionExtensions(DataClassDictMixin):
    """AppSync WebSocket payload authorization extension envelope."""

    authorization: SubscriptionAuthorization


@dataclass
class SubscriptionStartPayload(DataClassDictMixin):
    """AppSync subscription 'start' payload data."""

    data: str
    extensions: SubscriptionExtensions


class CloudStreamSortKey(enum.StrEnum):
    """Sort Key identifiers in the AWS AppSync DeviceStateTable."""

    RSSI = "RSSI"
    RAIN_SENSOR = "Event#RainSensorState"
    DEVICE_PRESENCE = "DevicePresence"
    STATION_PREFIX = "Station"


class CloudStreamMessageType(enum.StrEnum):
    """Message types used in the AppSync GraphQL WebSocket protocol."""

    CONNECTION_INIT = "connection_init"
    CONNECTION_ACK = "connection_ack"
    START = "start"
    DATA = "data"
    KEEP_ALIVE = "ka"
    CONNECTION_ERROR = "connection_error"
    ERROR = "error"
    COMPLETE = "complete"


@dataclass
class DeviceStateRecord(DataClassDictMixin):
    """Represents a database record pushed by AppSync subscriptions."""

    pk: str = field(metadata=field_options(alias="PK"))
    sk: str = field(metadata=field_options(alias="SK"))
    data: str | None = field(default=None, metadata=field_options(alias="Data"))
    timestamp: int | None = field(
        default=None, metadata=field_options(alias="TimeStamp")
    )

    @property
    def updated_at(self) -> datetime.datetime:
        """Get the record updated_at datetime, falling back to current UTC time."""
        if self.timestamp:
            try:
                return datetime.datetime.fromtimestamp(self.timestamp, datetime.UTC)
            except (ValueError, OSError, OverflowError):
                pass
        return datetime.datetime.now(datetime.UTC)


@dataclass
class RainSensorStateData(DataClassDictMixin):
    """Represents the inner Data payload for Event#RainSensorState."""

    state: int

    @property
    def is_wet(self) -> bool:
        """Return True if the rain sensor is wet."""
        return self.state == 1


@dataclass
class StationStateData(DataClassDictMixin):
    """Represents the inner Data payload for Station<N>."""

    state: int
    remain_sec: int = field(metadata=field_options(alias="remainSec"))
    program_number: int | None = field(
        default=None, metadata=field_options(alias="programNumber")
    )

    @classmethod
    def parse_record(cls, record: DeviceStateRecord) -> StationStateData:
        """Parse a StationStateData from a DeviceStateRecord."""
        if not record.data:
            raise ValueError("No data found in record")
        try:
            record_data = json.loads(record.data)
        except json.JSONDecodeError as err:
            raise ValueError(f"Failed to parse record data: {err}")
        if (
            (remain_sec := record_data.get("remainSec", 0)) > 1000000000
            and record.timestamp
            and remain_sec >= record.timestamp
        ):
            record_data["remainSec"] = remain_sec - record.timestamp
        return cls.from_dict(record_data)

    @property
    def is_watering(self) -> bool:
        """Return True if the station is watering."""
        return self.state == 1


@dataclass
class ConnectedData(DataClassDictMixin):
    """Represents the inner Data payload for DevicePresence."""

    is_connected: bool = field(metadata=field_options(alias="isConnected"))

    @classmethod
    def parse_record(cls, record: DeviceStateRecord) -> ConnectedData:
        """Parse a ConnectedData from a DeviceStateRecord."""
        if not record.data:
            raise ValueError("No data found in record")
        try:
            record_data = json.loads(record.data)
        except json.JSONDecodeError as err:
            raise ValueError(f"Failed to parse record data: {err}") from err
        if not isinstance(record_data, dict):
            raise TypeError(f"Expected JSON object for DevicePresence: {record.data}")
        return cls.from_dict(record_data)


@dataclass
class RssiData(DataClassDictMixin):
    """Represents the inner Data payload for RSSI."""

    value: int

    @classmethod
    def parse_record(cls, record: DeviceStateRecord) -> RssiData:
        """Parse an RssiData from a DeviceStateRecord (JSON object or raw integer)."""
        if not record.data:
            raise ValueError("No data found in record")
        try:
            record_data = json.loads(record.data)
        except json.JSONDecodeError as err:
            raise ValueError(f"Failed to parse record data: {err}") from err
        if isinstance(record_data, dict):
            return cls.from_dict(record_data)
        if not isinstance(record_data, bool) and isinstance(record_data, int | str):
            return cls(value=int(record_data))
        raise ValueError(f"Invalid RSSI data: {record.data}")


@dataclass
class CloudStreamEvent:
    """Base class for real-time cloud satellite events."""

    satellite_id: int
    device_uuid: str
    updated_at: datetime.datetime


@dataclass
class StationStateEvent(CloudStreamEvent):
    """Fired when a specific zone/station starts or stops watering."""

    zone: int
    data: StationStateData

    @property
    def is_watering(self) -> bool:
        """Return True if the station is watering."""
        return self.data.is_watering

    @property
    def remaining_seconds(self) -> int | None:
        """Return the remaining duration in seconds."""
        return self.data.remain_sec

    @property
    def program_number(self) -> int | None:
        """Return the active program number."""
        return self.data.program_number


@dataclass
class RainSensorStateEvent(CloudStreamEvent):
    """Fired when the rain sensor detects wet/dry status changes."""

    data: RainSensorStateData

    @property
    def is_wet(self) -> bool:
        """Return True if the rain sensor is wet."""
        return self.data.is_wet


@dataclass
class ConnectionStatusEvent(CloudStreamEvent):
    """Fired when device presence/connection status changes."""

    data: ConnectedData

    @property
    def is_connected(self) -> bool:
        """Return True if the device is connected."""
        return self.data.is_connected


@dataclass
class RssiStateEvent(CloudStreamEvent):
    """Fired when device RSSI (signal strength) changes."""

    rssi: int


@dataclass
class GenericCloudStreamEvent(CloudStreamEvent):
    """Catch-all event for any unknown/new sort keys (future-proofing)."""

    event_key: str
    raw_data: str | None


class U2StateType(enum.StrEnum):
    """State types pushed by the AppSync OnU2DeviceStateChangeEvent subscription."""

    STATION_ON = "STATION_ON"
    STATION_OFF = "STATION_OFF"
    STATION_CYCLE_START = "STATION_CYCLE_START"
    STATION_CYCLE_END = "STATION_CYCLE_END"
    STATION_SOAK_START = "STATION_SOAK_START"
    STATION_SOAK_END = "STATION_SOAK_END"
    PROGRAM_START = "PROGRAM_START"
    PROGRAM_COMPLETE = "PROGRAM_COMPLETE"
    RAIN_DELAY = "RAIN_DELAY"
    MASTER_VALVE_OPEN = "MASTER_VALVE_OPEN"
    IRRIGATION_STATUS = "IRRIGATION_STATUS"
    IRRIGATION_QUEUE = "IRRIGATION_QUEUE"
    RASTER_TEST = "RASTER_TEST"
    RASTER_STATUS_REPORT = "RASTER_STATUS_REPORT"
    WEATHER_SENSOR = "WEATHER_SENSOR"
    CONTROLLER_DATA_UPDATE = "CONTROLLER_DATA_UPDATE"
    CONFIG_RESET = "CONFIG_RESET"
    BATTERY_LEVEL = "BATTERY_LEVEL"


@dataclass
class U2StationData(DataClassDictMixin):
    """Station state payload in a U2 real-time event."""

    program_num: int | None = field(
        default=None, metadata=field_options(alias="programNum")
    )
    station_num: int | None = field(
        default=None, metadata=field_options(alias="stationNum")
    )
    watering_time_seconds: int | None = field(
        default=None, metadata=field_options(alias="wateringTimeSeconds")
    )
    cycle_time_seconds: int | None = field(
        default=None, metadata=field_options(alias="cycleTimeSeconds")
    )
    is_active: bool | None = field(
        default=None, metadata=field_options(alias="isActive")
    )
    ended_epoch_ms: int | None = field(
        default=None, metadata=field_options(alias="endedEpochMs")
    )


@dataclass
class U2RainDelayData(DataClassDictMixin):
    """Rain delay payload in a U2 real-time event."""

    days_remaining: int | None = field(
        default=None, metadata=field_options(alias="daysRemaining")
    )
    is_active: bool | None = field(
        default=None, metadata=field_options(alias="isActive")
    )


@dataclass
class U2DeviceHealthData(DataClassDictMixin):
    """Device health payload in a U2 real-time event."""

    battery_level: int | None = field(
        default=None, metadata=field_options(alias="batteryLevel")
    )


@dataclass
class U2WeatherSensorData(DataClassDictMixin):
    """Weather sensor payload in a U2 real-time event."""

    sensor_index: int | None = field(
        default=None, metadata=field_options(alias="sensorIndex")
    )
    sensor_type: str | None = field(
        default=None, metadata=field_options(alias="sensorType")
    )
    is_active_current: bool | None = field(
        default=None, metadata=field_options(alias="isActiveCurrent")
    )
    is_active_settled: bool | None = field(
        default=None, metadata=field_options(alias="isActiveSettled")
    )
    sensor_timestamp_epoch_ms: int | None = field(
        default=None, metadata=field_options(alias="sensorTimestampEpochMs")
    )


@dataclass
class U2RasterTestData(DataClassDictMixin):
    """Raster test state payload in a U2 real-time event."""

    is_raster_test_active: bool | None = field(
        default=None, metadata=field_options(alias="isRasterTestActive")
    )
    message_correlation_id: str | None = field(
        default=None, metadata=field_options(alias="messageCorrelationID")
    )


@dataclass
class U2RasterStatusReportData(DataClassDictMixin):
    """Raster test status report payload in a U2 real-time event."""

    is_active: bool | None = field(
        default=None, metadata=field_options(alias="isActive")
    )
    raster_type: str | None = field(
        default=None, metadata=field_options(alias="rasterType")
    )
    progress: int | None = None
    device_under_test_type: str | None = field(
        default=None, metadata=field_options(alias="deviceUnderTestType")
    )
    device_under_test_index: int | None = field(
        default=None, metadata=field_options(alias="deviceUnderTestIndex")
    )
    raster_complete_timestamp: int | None = field(
        default=None, metadata=field_options(alias="rasterCompleteTimestamp")
    )
    shorted_mvs: list[bool] | None = field(
        default=None, metadata=field_options(alias="shortedMVs")
    )
    shorted_pumps: list[bool] | None = field(
        default=None, metadata=field_options(alias="shortedPumps")
    )
    shorted_stations: list[bool] | None = field(
        default=None, metadata=field_options(alias="shortedStations")
    )
    open_mvs: list[bool] | None = field(
        default=None, metadata=field_options(alias="openMVs")
    )
    open_stations: list[bool] | None = field(
        default=None, metadata=field_options(alias="openStations")
    )
    message_correlation_id: str | None = field(
        default=None, metadata=field_options(alias="messageCorrelationID")
    )


@dataclass
class U2IrrigationQueueStationStatus(DataClassDictMixin):
    """Single station entry in a U2 irrigation queue page."""

    station: int | None = None
    station_state: str | None = field(
        default=None, metadata=field_options(alias="stationState")
    )
    program: str | None = None
    source: str | None = None
    remaining_watering_time: int | None = field(
        default=None, metadata=field_options(alias="remainingWateringTime")
    )
    remaining_state_time: int | None = field(
        default=None, metadata=field_options(alias="remainingStateTime")
    )


@dataclass
class U2IrrigationQueuePageData(DataClassDictMixin):
    """Irrigation queue page payload in a U2 real-time event."""

    page_index: int | None = field(
        default=None, metadata=field_options(alias="pageIndex")
    )
    message_received_at_epoch_ms: int | None = field(
        default=None, metadata=field_options(alias="messageReceivedAtEpochMs")
    )
    are_more_pages: bool | None = field(
        default=None, metadata=field_options(alias="areMorePages")
    )
    num_valid_records: int | None = field(
        default=None, metadata=field_options(alias="numValidRecords")
    )
    station_status: list[U2IrrigationQueueStationStatus] | None = field(
        default=None, metadata=field_options(alias="stationStatus")
    )


@dataclass
class U2DeviceStateRecord(DataClassDictMixin):
    """Represents a typed event pushed by onU2DeviceStateChangeEvent."""

    device_uuid: str | None = field(
        default=None, metadata=field_options(alias="deviceUUID")
    )
    state_type: str | None = field(
        default=None, metadata=field_options(alias="stateType")
    )
    message_received_at_epoch_ms: int | None = field(
        default=None, metadata=field_options(alias="messageReceivedAtEpochMs")
    )
    station: U2StationData | None = None
    raster_test: U2RasterTestData | None = field(
        default=None, metadata=field_options(alias="rasterTest")
    )
    raster_status_report: U2RasterStatusReportData | None = field(
        default=None, metadata=field_options(alias="rasterStatusReport")
    )
    rain_delay: U2RainDelayData | None = field(
        default=None, metadata=field_options(alias="rainDelay")
    )
    device_health: U2DeviceHealthData | None = field(
        default=None, metadata=field_options(alias="deviceHealth")
    )
    weather_sensor: U2WeatherSensorData | None = field(
        default=None, metadata=field_options(alias="weatherSensor")
    )
    irrigation_queue: U2IrrigationQueuePageData | None = field(
        default=None, metadata=field_options(alias="irrigationQueue")
    )

    @property
    def updated_at(self) -> datetime.datetime:
        """Get the record updated_at datetime from epoch ms, falling back to UTC now."""
        if self.message_received_at_epoch_ms:
            try:
                return datetime.datetime.fromtimestamp(
                    self.message_received_at_epoch_ms / 1000.0, datetime.UTC
                )
            except (ValueError, OSError, OverflowError):
                pass
        return datetime.datetime.now(datetime.UTC)


@dataclass
class RainDelayStateEvent(CloudStreamEvent):
    """Fired when controller rain delay changes (U2 real-time stream)."""

    days_remaining: int
    is_active: bool


@dataclass
class BatteryLevelStateEvent(CloudStreamEvent):
    """Fired when battery-powered controller health reports battery level."""

    battery_level: int


@dataclass
class U2DeviceStateEvent(CloudStreamEvent):
    """Fired for U2 real-time device state events (queue, weather sensor, raster, etc.)."""

    state_type: str
    record: U2DeviceStateRecord


def deserialize_hhmmss(val: str | None) -> datetime.timedelta:
    """Parse a duration string formatted as HH:MM:SS into a timedelta."""
    if not val:
        return datetime.timedelta()
    try:
        parts = val.split(":")
        if len(parts) == 3:
            h, m, s = map(int, parts)
            return datetime.timedelta(hours=h, minutes=m, seconds=s)
    except (ValueError, TypeError, OverflowError):
        pass
    return datetime.timedelta()


class CloudFrequencyType(enum.IntEnum):
    """Frequency type codes returned by the Rain Bird cloud API."""

    CUSTOM = 0
    ODD = 2
    ODD_31 = 3
    EVEN = 4
    CYCLIC = 5


@dataclass
class CloudProgram(DataClassDictMixin):
    id: int
    name: str
    short_name: str | None = field(
        default=None, metadata=field_options(alias="shortName")
    )
    is_enabled: bool = field(default=True, metadata=field_options(alias="isEnabled"))
    start_time: str | None = field(
        default=None, metadata=field_options(alias="startTime")
    )
    week_days: str = field(default="", metadata=field_options(alias="weekDays"))
    program_adjust: int = field(
        default=100, metadata=field_options(alias="programAdjust")
    )
    type: int | None = None
    skip_days: int | None = field(
        default=None, metadata=field_options(alias="skipDays")
    )
    days_remaining: int | None = field(
        default=None, metadata=field_options(alias="daysRemaining")
    )
    number: int | None = None

    @property
    def frequency(self) -> ProgramFrequency:
        """Map cloud program type to unified ProgramFrequency."""
        if self.type in (CloudFrequencyType.ODD, CloudFrequencyType.ODD_31):
            return ProgramFrequency.ODD
        if self.type == CloudFrequencyType.EVEN:
            return ProgramFrequency.EVEN
        if self.type == CloudFrequencyType.CYCLIC:
            return ProgramFrequency.CYCLIC
        return ProgramFrequency.CUSTOM


@dataclass
class CloudProgramRuntime(DataClassDictMixin):
    program_id: int = field(metadata=field_options(alias="programId"))
    program_short_name: str = field(metadata=field_options(alias="programShortName"))
    base_run_time: datetime.timedelta = field(
        metadata=field_options(alias="baseRunTime", deserialize=deserialize_hhmmss)
    )
    adjusted_run_time: datetime.timedelta = field(
        metadata=field_options(alias="adjustedRunTime", deserialize=deserialize_hhmmss)
    )


@dataclass
class CloudStationRuntime(DataClassDictMixin):
    station_id: int = field(metadata=field_options(alias="stationId"))
    runtime_program_assigned_list: list[CloudProgramRuntime] = field(
        metadata=field_options(alias="runtimeProgramAssignedList"),
        default_factory=list,
    )


@dataclass
class CloudStation(DataClassDictMixin):
    id: int
    station_number: int | None = field(
        default=None, metadata=field_options(alias="stationNumber")
    )
    number: int | None = field(default=None)
    name: str | None = field(default=None)
    terminal: int | None = field(default=None)


@dataclass
class CloudSeasonalAdjust(DataClassDictMixin):
    id: int
    site_id: int = field(metadata=field_options(alias="siteId"))
    seasonal_adjust_pct: int = field(metadata=field_options(alias="seasonalAdjustPct"))
    adjust_type_id: int = field(metadata=field_options(alias="adjustTypeId"))
    jan_adjust: int = field(metadata=field_options(alias="janAdjust"))
    feb_adjust: int = field(metadata=field_options(alias="febAdjust"))
    mar_adjust: int = field(metadata=field_options(alias="marAdjust"))
    apr_adjust: int = field(metadata=field_options(alias="aprAdjust"))
    may_adjust: int = field(metadata=field_options(alias="mayAdjust"))
    jun_adjust: int = field(metadata=field_options(alias="junAdjust"))
    jul_adjust: int = field(metadata=field_options(alias="julAdjust"))
    aug_adjust: int = field(metadata=field_options(alias="augAdjust"))
    sep_adjust: int = field(metadata=field_options(alias="sepAdjust"))
    oct_adjust: int = field(metadata=field_options(alias="octAdjust"))
    nov_adjust: int = field(metadata=field_options(alias="novAdjust"))
    dec_adjust: int = field(metadata=field_options(alias="decAdjust"))


@dataclass
class CloudFlowElement(DataClassDictMixin):
    id: int
    name: str
    flow_rate: float = field(metadata=field_options(alias="flowRate"))
    has_flow_alarm: bool = field(metadata=field_options(alias="hasFlowAlarm"))
    flow_capacity: float = field(metadata=field_options(alias="flowCapacity"))
    satellite_id: int = field(metadata=field_options(alias="satelliteId"))
    description: str | None = None
    ordinal: int | None = None


@dataclass
class CurrentFirmware(DataClassDictMixin):
    id: int
    type: int
    version: str
    site_id: int = field(metadata=field_options(alias="siteID"))
    company_id: int = field(metadata=field_options(alias="companyID"))
    bootloader_version: str = field(metadata=field_options(alias="bootloaderVersion"))
    cic_type: int = field(metadata=field_options(alias="cicType"))
    cic_version: str = field(metadata=field_options(alias="cicVersion"))
    has_mrm: bool = field(metadata=field_options(alias="hasMrm"))


@dataclass
class CloudFirmwareVersions(DataClassDictMixin):
    current: CurrentFirmware


@dataclass
class CloudSatelliteAsset(DataClassDictMixin):
    """Asset metadata associated with a satellite controller."""

    id: int
    uuid: str | None = None


@dataclass
class CloudSatelliteDetails(DataClassDictMixin):
    """Detailed satellite controller configuration returned by Satellite/GetSatellite."""

    id: int
    site_id: int | None = field(default=None, metadata=field_options(alias="siteId"))
    name: str | None = None
    type: int | None = None
    description: str | None = None
    rain_delay_long: int | None = field(
        default=None, metadata=field_options(alias="rainDelayLong")
    )
    rain_delay_days_remaining: int | None = field(
        default=None, metadata=field_options(alias="rainDelayDaysRemaining")
    )
    rain_delay: str | None = field(
        default=None, metadata=field_options(alias="rainDelay")
    )
    iot_gateway_uuid: str | None = field(
        default=None, metadata=field_options(alias="ioTGatewayUUID")
    )
    uuid: str | None = None
    asset_id: int | None = field(default=None, metadata=field_options(alias="assetID"))
    asset: CloudSatelliteAsset | None = None

    @property
    def device_uuid(self) -> str | None:
        """Return the asset UUID used as the AppSync DeviceStateTable PK."""
        return self.asset.uuid if self.asset else None


_IDLE_RUN_STATUSES = {"-", "", "0", "none", "idle"}


@dataclass
class CloudRunStationStatus(DataClassDictMixin):
    """Execution status for a single station step within a program."""

    station_id: int = field(metadata=field_options(alias="stationId"))
    program_step_id: int | None = field(
        default=None, metadata=field_options(alias="programStepId")
    )
    station_terminal: int | None = field(
        default=None, metadata=field_options(alias="stationTerminal")
    )
    status: str = "-"
    base_run_time: datetime.timedelta = field(
        default=datetime.timedelta(),
        metadata=field_options(alias="baseRunTime", deserialize=deserialize_hhmmss),
    )
    adjusted_run_time: datetime.timedelta = field(
        default=datetime.timedelta(),
        metadata=field_options(alias="adjustedRunTime", deserialize=deserialize_hhmmss),
    )

    @property
    def is_running(self) -> bool:
        """Return True if the station step is currently running."""
        return self.status.strip().lower() not in _IDLE_RUN_STATUSES


@dataclass
class CloudProgramRunStatus(DataClassDictMixin):
    """Program execution status returned by ProgramStep/GetRunStationStatusForSatellite."""

    program_id: int = field(metadata=field_options(alias="programId"))
    satellite_id: int | None = field(
        default=None, metadata=field_options(alias="satelliteId")
    )
    run_station_statuses: list[CloudRunStationStatus] = field(
        default_factory=list,
        metadata=field_options(alias="runStationStatuses"),
    )


@dataclass
class CloudSensor(DataClassDictMixin):
    """Sensor metadata and state returned by Sensor/GetSensorListBySatelliteId."""

    id: int
    name: str | None = None
    satellite_id: int | None = field(
        default=None, metadata=field_options(alias="satelliteId")
    )
    type: int | str | None = None
    ordinal: int | None = None
    on_off_state: int | None = field(
        default=None, metadata=field_options(alias="onOffState")
    )
    sensor_type: int | None = field(
        default=None, metadata=field_options(alias="sensorType")
    )
    weather_sensor_model: int | None = field(
        default=None, metadata=field_options(alias="weatherSensorModel")
    )
    local_weather_sensor_type_id: int | None = field(
        default=None, metadata=field_options(alias="localWeatherSensorTypeId")
    )
    settling_time: str | None = field(
        default=None, metadata=field_options(alias="settlingTime")
    )
    state: bool | int | None = None

    @property
    def is_rain_sensor(self) -> bool:
        """Return True if this sensor represents a rain sensor."""
        return (
            self.ordinal == 0
            or self.type == "Rain"
            or (self.name is not None and "rain" in self.name.lower())
        )

    @property
    def is_active(self) -> bool:
        """Return True if the sensor is currently active/triggered."""
        if self.state is not None:
            return bool(self.state)
        return self.on_off_state == 1


@dataclass
class CloudConnectionStatus(DataClassDictMixin):
    """Connection status for a single satellite controller."""

    id: int
    is_connected: bool = field(
        default=False, metadata=field_options(alias="isConnected")
    )
    timestamp: str | None = None


@dataclass
class CloudConnectionStatusList(DataClassDictMixin):
    """Response wrapper returned by Satellite/isConnected."""

    satellites: list[CloudConnectionStatus] = field(default_factory=list)
