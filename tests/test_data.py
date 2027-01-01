import datetime
import unittest
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from ical.types.recur import Frequency, Recur
from parameterized import parameterized

from pyrainbird.const import DayOfWeek, ProgramFrequency
from pyrainbird.data import (
    ControllerInfo,
    Feature,
    ModelAndVersion,
    ModelInfo,
    ModelLimits,
    Program,
    Schedule,
    States,
    ZoneDuration,
)
from pyrainbird.timeline import ProgramId, RecurringSeries, recurring_timeline


def encode_name_func(testcase_func, param_num, param):
    return f"{testcase_func.__name__}_{param_num}_{parameterized.to_safe_name(param.args[0])}"


class TestSequence(unittest.TestCase):
    @parameterized.expand(
        [
            ("01", (False,) * 0 + (True,) + (False,) * 7),
            ("02", (False,) * 1 + (True,) + (False,) * 6),
            ("04", (False,) * 2 + (True,) + (False,) * 5),
            ("08", (False,) * 3 + (True,) + (False,) * 4),
            ("10", (False,) * 4 + (True,) + (False,) * 3),
            ("20", (False,) * 5 + (True,) + (False,) * 2),
            ("40", (False,) * 6 + (True,) + (False,) * 1),
            ("80", (False,) * 7 + (True,) + (False,) * 0),
            ("01000000", (True,) + (False,) * 31),
            ("02000000", (False,) + (True,) + (False,) * 30),
            ("04000000", (False,) * 2 + (True,) + (False,) * 29),
            ("08000000", (False,) * 3 + (True,) + (False,) * 28),
            ("10000000", (False,) * 4 + (True,) + (False,) * 27),
            ("20000000", (False,) * 5 + (True,) + (False,) * 26),
            ("40000000", (False,) * 6 + (True,) + (False,) * 25),
            ("80000000", (False,) * 7 + (True,) + (False,) * 24),
            ("80000080", (False,) * 7 + (True,) + (False,) * 23 + (True,)),
            (
                "40000040",
                (False,) * 6 + (True,) + (False,) * 23 + (True,) + (False,),
            ),
            (
                "20000020",
                (False,) * 5 + (True,) + (False,) * 23 + (True,) + (False,) * 2,
            ),
        ],
        name_func=encode_name_func,
    )
    def test_states(self, mask, expected):
        states = States(mask)
        self.assertEqual(expected, states.states)
        i = 1
        print(states.active_set)
        for bit in expected:
            print(bit)
            active = i in states.active_set
            assert active == bit
            i = i + 1

    def test_update_zone(self) -> None:
        states = States("0000")
        assert not any(states.states)

        # Turn zone 2 on
        states2 = states.update_zone(2, True)
        assert states2.active(2) is True
        assert states2.active_set == {2}
        assert states2.states[1] is True
        assert states2.states[:8] == (
            False,
            True,
            False,
            False,
            False,
            False,
            False,
            False,
        )

        # Turn zone 2 off
        states3 = states2.update_zone(2, False)
        assert states3.active(2) is False
        assert states3.active_set == set()

        # Turn zone 9 on (across byte boundary)
        states4 = states.update_zone(9, True)
        assert states4.active(9) is True
        assert states4.active_set == {9}
        assert states4.states[8] is True


@pytest.mark.parametrize(
    ("response", "expected_name"),
    [
        (
            {"modelID": 2067, "protocolRevisionMajor": 2, "protocolRevisionMinor": 12},
            "ARC8",
        ),
        (
            {"modelID": 9999, "protocolRevisionMajor": 2, "protocolRevisionMinor": 12},
            "Unknown",
        ),
    ],
)
def test_model_info(response: dict[str, Any], expected_name: str) -> None:
    """Test parsing of ModelInfo responses."""
    mv = ModelAndVersion(
        response["modelID"],
        response["protocolRevisionMajor"],
        response["protocolRevisionMinor"],
    )
    assert mv.model_name == expected_name
    assert mv.model_info.name == expected_name


def test_lcr_series_capabilities() -> None:
    """Test LCR series profile (station-level scheduling architecture and upgraded RZXe2 commands)."""
    # Base ESP-RZXe (0x0003): Zone-based, 8 stations, no combined state or stacked watering
    rzxe = ModelAndVersion(0x0003, 1, 0).model_info
    assert not rzxe.is_feature_supported(Feature.PROGRAM_BASED)
    assert rzxe.max_programs == 0
    assert rzxe.max_stations == 8
    assert rzxe.supports_water_budget is True
    assert rzxe.limits.max_station_pages == 0
    assert rzxe.limits.max_rain_delay_days == 14
    assert rzxe.limits.max_runtime_seconds == 21600
    assert rzxe.limits.max_manual_run_seconds == 6000
    assert not rzxe.is_feature_supported(Feature.COMBINED_STATE)
    assert not rzxe.is_feature_supported(Feature.STACKED_WATERING)
    assert not rzxe.is_feature_supported(Feature.FLOW_SENSOR)

    # Upgraded ESP-RZXe2 (0x0103): Zone-based, but supports combined state and stacked watering
    rzxe2 = ModelAndVersion(0x0103, 2, 0).model_info
    assert not rzxe2.is_feature_supported(Feature.PROGRAM_BASED)
    assert rzxe2.max_stations == 8
    assert rzxe2.supports_water_budget is True
    assert rzxe2.is_feature_supported(Feature.COMBINED_STATE)
    assert rzxe2.is_feature_supported(Feature.STACKED_WATERING)
    assert rzxe2.is_feature_supported(Feature.EVENT_TIMESTAMP)

    # Upgraded ST8x-WiFi2 (0x0008): Zone-based LCR controller with combined state and stacked watering
    st8_2 = ModelAndVersion(0x0008, 2, 0).model_info
    assert not st8_2.is_feature_supported(Feature.PROGRAM_BASED)
    assert st8_2.max_stations == 8
    assert st8_2.supports_water_budget is True
    assert st8_2.is_feature_supported(Feature.COMBINED_STATE)
    assert st8_2.is_feature_supported(Feature.STACKED_WATERING)
    assert st8_2.is_feature_supported(Feature.EVENT_TIMESTAMP)


def test_tm2_series_capabilities() -> None:
    """Test TM2 series profile (baseline vs upgraded TM2 with 0x4C combined state and 0x4A timestamps)."""
    # Base ESP-TM2 (0x0005): 12 stations, supports stacked watering, but not combined state or event timestamp
    tm2 = ModelAndVersion(0x0005, 1, 0).model_info
    assert tm2.is_feature_supported(Feature.PROGRAM_BASED)
    assert tm2.max_programs == 3
    assert tm2.max_run_times == 4
    assert tm2.max_stations == 12
    assert tm2.supports_water_budget is True
    assert tm2.limits.max_station_pages == 0
    assert tm2.limits.max_rain_delay_days == 14
    assert not tm2.is_feature_supported(Feature.COMBINED_STATE)
    assert not tm2.is_feature_supported(Feature.EVENT_TIMESTAMP)
    assert tm2.is_feature_supported(Feature.STACKED_WATERING)

    # Upgraded ESP-TM2v3 (0x010A): 12 stations, adds combined state and event timestamp support
    tm2v3 = ModelAndVersion(0x010A, 2, 0).model_info
    assert tm2v3.is_feature_supported(Feature.PROGRAM_BASED)
    assert tm2v3.max_stations == 12
    assert tm2v3.limits.max_station_pages == 0
    assert tm2v3.is_feature_supported(Feature.COMBINED_STATE)
    assert tm2v3.is_feature_supported(Feature.EVENT_TIMESTAMP)
    assert tm2v3.is_feature_supported(Feature.STACKED_WATERING)


def test_commercial_lx_series_capabilities() -> None:
    """Test commercial LX series profile (30-day rain delay, 96h runtimes, 300% seasonal adjust, multi-bank pages)."""
    # LXME2 (0x000C): 48 stations, 2 pages (pages 0-1), 40 programs, 10 starts, 30 days rain delay, 96h runtime
    lxme2 = ModelAndVersion(0x000C, 1, 3).model_info
    assert lxme2.is_feature_supported(Feature.PROGRAM_BASED)
    assert lxme2.max_programs == 40
    assert lxme2.max_run_times == 10
    assert lxme2.max_stations == 48
    assert lxme2.limits.max_station_pages == 1
    assert lxme2.limits.max_rain_delay_days == 30
    assert lxme2.limits.max_runtime_seconds == 345600
    assert lxme2.limits.max_seasonal_adjust == 300
    assert lxme2.is_feature_supported(Feature.EVENT_TIMESTAMP)
    assert lxme2.is_feature_supported(Feature.STACKED_WATERING)
    assert lxme2.is_feature_supported(Feature.UNIVERSAL_MESSAGES)
    assert not lxme2.is_feature_supported(Feature.COMBINED_STATE)

    # LX-IVM (0x000D): 60 stations, 2 pages, 10 programs, 8 starts, 3 flow/weather sensors
    lxivm = ModelAndVersion(0x000D, 1, 0).model_info
    assert lxivm.max_stations == 60
    assert lxivm.limits.max_station_pages == 1
    assert lxivm.max_programs == 10
    assert lxivm.max_run_times == 8
    assert lxivm.limits.max_sensors == 3
    assert lxivm.limits.max_rain_delay_days == 30
    assert lxivm.limits.max_runtime_seconds == 345600
    assert lxivm.is_feature_supported(Feature.FLOW_SENSOR)
    assert lxivm.is_feature_supported(Feature.STACKED_WATERING)
    assert lxivm.is_feature_supported(Feature.UNIVERSAL_MESSAGES)

    # LX-IVM-PRO (0x000E): 240 stations, 8 pages (pages 0-7), 40 programs, 8 starts, 7 sensors
    lxivm_pro = ModelAndVersion(0x000E, 1, 0).model_info
    assert lxivm_pro.max_stations == 240
    assert lxivm_pro.limits.max_station_pages == 7
    assert lxivm_pro.max_programs == 40
    assert lxivm_pro.max_run_times == 8
    assert lxivm_pro.limits.max_sensors == 7
    assert lxivm_pro.limits.max_rain_delay_days == 30
    assert lxivm_pro.limits.max_runtime_seconds == 345600
    assert lxivm_pro.is_feature_supported(Feature.FLOW_SENSOR)
    assert lxivm_pro.is_feature_supported(Feature.STACKED_WATERING)
    assert lxivm_pro.is_feature_supported(Feature.UNIVERSAL_MESSAGES)


def test_isk_series_capabilities() -> None:
    """Test ISK series profile (compact 8-station architecture, 0x4A timestamps, non-combined polling)."""
    for model_id in (0x0812, 0x0813):
        isk = ModelAndVersion(model_id, 2, 0).model_info
        assert isk.max_stations == 8
        assert isk.limits.max_station_pages == 0
        assert isk.max_programs == 3
        assert isk.max_run_times == 4
        assert isk.limits.max_rain_delay_days == 14
        assert isk.limits.max_runtime_seconds == 21600
        assert isk.is_feature_supported(Feature.EVENT_TIMESTAMP)
        assert isk.is_feature_supported(Feature.UNIVERSAL_MESSAGES)
        assert not isk.is_feature_supported(Feature.COMBINED_STATE)
        assert not isk.is_feature_supported(Feature.STACKED_WATERING)
        assert not isk.is_feature_supported(Feature.FLOW_SENSOR)


def test_me3_and_2wire_capabilities() -> None:
    """Test modular expansion profile (ESP-ME3 and ESP-2Wire 2-page capacity and flow sensor telemetry)."""
    # ESP-ME3 (0x0009): 22 stations, 2 pages, flow sensor, schedule timestamp
    me3 = ModelAndVersion(0x0009, 1, 0).model_info
    assert me3.max_stations == 22
    assert me3.limits.max_station_pages == 1
    assert me3.max_programs == 4
    assert me3.max_run_times == 6
    assert me3.is_feature_supported(Feature.FLOW_SENSOR)
    assert me3.is_feature_supported(Feature.EVENT_TIMESTAMP)
    assert me3.is_feature_supported(Feature.UNIVERSAL_MESSAGES)
    assert not me3.is_feature_supported(Feature.STACKED_WATERING)
    assert not me3.is_feature_supported(Feature.COMBINED_STATE)

    # ESP-2WIRE (0x0011): 50 stations, 2 pages, flow sensor, event timestamp
    esp2wire = ModelAndVersion(0x0011, 1, 0).model_info
    assert esp2wire.max_stations == 50
    assert esp2wire.limits.max_station_pages == 1
    assert esp2wire.is_feature_supported(Feature.FLOW_SENSOR)
    assert esp2wire.is_feature_supported(Feature.EVENT_TIMESTAMP)
    assert esp2wire.is_feature_supported(Feature.UNIVERSAL_MESSAGES)
    assert not esp2wire.is_feature_supported(Feature.STACKED_WATERING)


def test_unknown_model_capabilities_fallback() -> None:
    """Test unknown model ID fallback to safe default capabilities."""
    unknown = ModelAndVersion(0x9999, 1, 0).model_info
    assert unknown.max_stations == 0
    assert unknown.max_programs == 0
    assert unknown.limits.max_station_pages == 0
    assert unknown.limits.max_rain_delay_days == 0
    assert unknown.limits.max_runtime_seconds == 0
    assert unknown.limits.max_manual_run_seconds == 0
    assert not unknown.is_feature_supported(Feature.COMBINED_STATE)
    assert not unknown.is_feature_supported(Feature.FLOW_SENSOR)


def test_feature_flag_and_limits_structures() -> None:
    """Test the Feature(Flag) enum and ModelLimits dataclass directly."""
    me3 = ModelAndVersion(0x0009, 1, 0).model_info
    assert isinstance(me3.limits, ModelLimits)
    assert me3.limits.max_stations == 22
    assert me3.limits.max_station_pages == 1
    assert me3.limits.max_programs == 4
    assert me3.limits.max_run_times == 6

    assert isinstance(me3.features, Feature)
    assert Feature.FLOW_SENSOR in me3.features
    assert me3.is_feature_supported(Feature.FLOW_SENSOR)
    assert Feature.EVENT_TIMESTAMP in me3.features
    assert Feature.WATER_BUDGET in me3.features
    assert Feature.PROGRAM_BASED in me3.features
    assert Feature.COMBINED_STATE not in me3.features
    assert not me3.is_feature_supported(Feature.COMBINED_STATE)
    assert Feature.STACKED_WATERING not in me3.features

    lxme2 = ModelAndVersion(0x000C, 1, 3).model_info
    assert isinstance(lxme2.limits, ModelLimits)
    assert lxme2.limits.max_stations == 48
    assert lxme2.limits.max_rain_delay_days == 30
    assert Feature.STACKED_WATERING in lxme2.features
    assert lxme2.is_feature_supported(Feature.STACKED_WATERING)
    assert Feature.EVENT_TIMESTAMP in lxme2.features
    assert Feature.FLOW_SENSOR not in lxme2.features
    assert not lxme2.is_feature_supported(Feature.FLOW_SENSOR)


def test_model_info_from_dict_compatibility() -> None:
    """Test ModelInfo.from_dict handles structured, direct object, and string list formats."""
    # Structured dictionary (as parsed from models.yaml)
    structured = ModelInfo.from_dict(
        {
            "device_id": "0009",
            "code": "ESP_ME3",
            "name": "ESP-ME3",
            "limits": {
                "max_stations": 22,
                "max_programs": 4,
                "max_run_times": 6,
                "max_station_pages": 1,
            },
            "features": [
                "PROGRAM_BASED",
                "SECONDS_BASED",
                "WATER_BUDGET",
                "COMBINED_STATE",
                "FLOW_SENSOR",
            ],
            "retries": True,
        }
    )
    assert structured.limits.max_stations == 22
    assert structured.max_stations == 22
    assert structured.retries is True
    assert structured.is_feature_supported(Feature.SECONDS_BASED)
    assert structured.is_feature_supported(Feature.COMBINED_STATE)
    assert structured.is_feature_supported(Feature.FLOW_SENSOR)

    # Direct Feature instance and ModelLimits instance
    direct_obj = ModelInfo.from_dict(
        {
            "device_id": "0009",
            "code": "ESP_ME3",
            "name": "ESP-ME3",
            "limits": ModelLimits(max_stations=22),
            "features": Feature.WATER_BUDGET | Feature.FLOW_SENSOR,
        }
    )
    assert direct_obj.limits.max_stations == 22
    assert direct_obj.is_feature_supported(Feature.WATER_BUDGET)
    assert direct_obj.is_feature_supported(Feature.FLOW_SENSOR)

    # List of Feature enums or strings
    enum_list = ModelInfo.from_dict(
        {
            "device_id": "0009",
            "code": "ESP_ME3",
            "name": "ESP-ME3",
            "features": [Feature.FLOW_SENSOR, "WATER_BUDGET", "UNKNOWN_FEATURE", 123],
        }
    )
    assert enum_list.is_feature_supported(Feature.FLOW_SENSOR)
    assert enum_list.is_feature_supported(Feature.WATER_BUDGET)
    assert enum_list.limits.max_stations == 0

    # Minimal dictionary with defaults
    defaults = ModelInfo.from_dict(
        {
            "device_id": "0003",
            "code": "ESP_RZXe",
            "name": "ESP-RZXe",
        }
    )
    assert defaults.limits.max_stations == 0
    assert defaults.features == Feature.NONE
    assert defaults.retries is False


def test_battery_bluetooth_series_capabilities() -> None:
    """Test battery-operated Bluetooth controller architecture profile (TBOS-BT, BAT-BT, BAT-PRO)."""
    tbos = ModelAndVersion(0x0099, 1, 0).model_info
    assert tbos.code == "TBOS_BT"
    assert tbos.limits.max_stations == 6
    assert tbos.max_stations == 6
    assert tbos.limits.max_programs == 3
    assert tbos.limits.max_run_times == 8
    assert tbos.limits.max_runtime_seconds == 32400
    assert tbos.limits.max_manual_run_seconds == 43200
    assert tbos.is_feature_supported(Feature.SECONDS_BASED)
    assert tbos.is_feature_supported(Feature.PROGRAM_BASED)

    bat_bt = ModelAndVersion(0x000B, 1, 0).model_info
    assert bat_bt.code == "ESP_BAT_BT"
    assert bat_bt.limits.max_stations == 6
    assert bat_bt.limits.max_programs == 4
    assert bat_bt.limits.max_run_times == 8
    assert bat_bt.limits.max_manual_run_seconds == 32400
    assert bat_bt.is_feature_supported(Feature.SECONDS_BASED)
    assert bat_bt.is_feature_supported(Feature.COMBINED_STATE)
    assert bat_bt.is_feature_supported(Feature.STACKED_WATERING)

    bat_pro = ModelAndVersion(0x0016, 1, 0).model_info
    assert bat_pro.code == "ESP_BAT_PRO"
    assert bat_pro.limits.max_programs == 12
    assert bat_pro.limits.max_rain_delay_days == 30
    assert bat_pro.limits.max_stations == 6
    assert bat_pro.limits.max_runtime_seconds == 345600
    assert bat_pro.limits.max_manual_run_seconds == 345600
    assert bat_pro.limits.max_seasonal_adjust == 300

    bat_pro_flow = ModelAndVersion(0x0018, 1, 0).model_info
    assert bat_pro_flow.code == "ESP_BAT_PRO_FLOW"
    assert bat_pro_flow.limits.max_programs == 12
    assert bat_pro_flow.is_feature_supported(Feature.FLOW_SENSOR)


@freeze_time("2026-06-15 09:00:00")
@pytest.mark.parametrize(
    "program",
    [
        Program(
            program=0,
            frequency=ProgramFrequency.OFF,
            starts=[datetime.time(6, 0)],
            durations=[ZoneDuration(zone=1, duration=datetime.timedelta(minutes=15))],
        ),
        Program(
            program=0,
            frequency=ProgramFrequency.CUSTOM,
            days_of_week=set(),
            starts=[datetime.time(6, 0)],
            durations=[ZoneDuration(zone=1, duration=datetime.timedelta(minutes=15))],
        ),
        Program(
            program=0,
            frequency=ProgramFrequency.CYCLIC,
            period=0,
            synchro=0,
            starts=[datetime.time(6, 0)],
            durations=[ZoneDuration(zone=1, duration=datetime.timedelta(minutes=15))],
        ),
        Program(
            program=0,
            frequency=ProgramFrequency.ODD,
            starts=[datetime.time(6, 0)],
            durations=[],
        ),
    ],
)
def test_program_timeline_inactive_cases_emit_no_events(program: Program) -> None:
    """Verify disabled, zero-day custom, zero-interval cyclic, and zero-duration programs emit no events."""
    start = datetime.datetime(2026, 6, 15, 0, 0, 0)
    end = datetime.datetime(2026, 7, 15, 0, 0, 0)
    assert list(program.timeline.overlapping(start, end)) == []
    assert list(program.zone_timeline.overlapping(start, end)) == []
    schedule = Schedule(controller_info=None, programs=[program])
    assert list(schedule.timeline.overlapping(start, end)) == []


def test_schedule_merges_multi_chunk_universal_program_durations() -> None:
    """Verify Schedule.__pre_deserialize__ merges multiple programDurations station chunks."""
    schedule = Schedule.from_dict(
        {
            "controllerInfo": {"rainDelay": 0, "rainSensor": 0},
            "programInfo": [
                {"program": 0, "frequency": ProgramFrequency.ODD},
            ],
            "programStartInfo": [
                {"program": 0, "startTime": [360, 1440, 1440, 1440]},
            ],
            "programDurations": [
                {"program": 0, "durations": [{"zone": 1, "duration": 10}]},
                {"program": 0, "durations": [{"zone": 30, "duration": 20}]},
            ],
        }
    )
    assert [(d.zone, d.duration) for d in schedule.programs[0].durations] == [
        (1, datetime.timedelta(minutes=10)),
        (30, datetime.timedelta(minutes=20)),
    ]


@pytest.mark.parametrize(
    ("program_idx", "zone", "numbered", "expected_pgm_name", "expected_id_name"),
    [
        (0, None, False, "PGM A", "PGM A"),
        (3, 5, False, "PGM D", "PGM D: Zone 5"),
        (4, None, False, "PGM 5", "PGM 5"),
        (0, None, True, "PGM 1", "PGM 1"),
        (3, 2, True, "PGM 4", "PGM 4: Zone 2"),
        (9, None, True, "PGM 10", "PGM 10"),
        (39, 12, True, "PGM 40", "PGM 40: Zone 12"),
    ],
)
def test_program_name_formatting(
    program_idx: int,
    zone: int | None,
    numbered: bool,
    expected_pgm_name: str,
    expected_id_name: str,
) -> None:
    """Verify Program.name and ProgramId.name use A-D for <=4-program models and 1-N for >4-program models."""
    program = Program(
        program=program_idx, frequency=ProgramFrequency.OFF, numbered=numbered
    )
    assert program.program_id == ProgramId(program=program_idx, numbered=numbered)
    assert program.name == expected_pgm_name
    assert (
        ProgramId(program=program_idx, zone=zone, numbered=numbered).name
        == expected_id_name
    )


@freeze_time("2026-06-15 00:00:00")
@pytest.mark.parametrize(
    ("program_count", "expected_first", "expected_last", "expected_last_zone"),
    [
        (4, "PGM A", "PGM D", "PGM D: Zone 2"),
        (10, "PGM 1", "PGM 10", "PGM 10: Zone 2"),
        (40, "PGM 1", "PGM 40", "PGM 40: Zone 2"),
    ],
)
def test_schedule_numbered_program_names(
    program_count: int,
    expected_first: str,
    expected_last: str,
    expected_last_zone: str,
) -> None:
    """Verify Schedule names programs A-D when count <= 4 and 1-N across all programs when count > 4."""
    programs = [
        Program(
            program=idx,
            frequency=ProgramFrequency.ODD,
            starts=[datetime.time(idx // 60, idx % 60)],
            durations=[ZoneDuration(zone=2, duration=datetime.timedelta(minutes=5))],
        )
        for idx in range(program_count)
    ]
    schedule = Schedule(controller_info=None, programs=programs)
    assert schedule.programs[0].name == expected_first
    assert schedule.programs[-1].name == expected_last
    assert schedule.programs[0].program_id == ProgramId(0, numbered=program_count > 4)
    assert schedule.programs[-1].program_id == ProgramId(
        program_count - 1, numbered=program_count > 4
    )

    start = datetime.datetime(2026, 6, 15, 0, 0, 0)
    end = datetime.datetime(2026, 6, 16, 0, 0, 0)
    sched_events = list(schedule.timeline.overlapping(start, end))
    assert sched_events[0].program_id == schedule.programs[0].program_id
    assert sched_events[0].program_id.name == expected_first
    assert sched_events[-1].program_id == schedule.programs[-1].program_id
    assert sched_events[-1].program_id.name == expected_last

    prog_events = list(schedule.programs[-1].timeline.overlapping(start, end))
    assert prog_events[0].program_id.name == expected_last

    zone_events = list(schedule.programs[-1].zone_timeline.overlapping(start, end))
    assert zone_events[0].program_id.name == expected_last_zone


@pytest.mark.parametrize(
    ("model_id", "expected_programs", "expected_names"),
    [
        pytest.param(0x9999, [], [], id="unknown"),
        pytest.param(0x0003, [], [], id="esp_rzxe_zone_based"),
        pytest.param(0x0103, [], [], id="esp_rzxe2_zone_based"),
        pytest.param(0x0008, [], [], id="st8x_wf2_zone_based"),
        pytest.param(
            0x0813,
            [ProgramId(0), ProgramId(1), ProgramId(2)],
            ["PGM A", "PGM B", "PGM C"],
            id="arc8_three_letter_programs",
        ),
        pytest.param(
            0x0005,
            [ProgramId(0), ProgramId(1), ProgramId(2)],
            ["PGM A", "PGM B", "PGM C"],
            id="esp_tm2_three_letter_programs",
        ),
        pytest.param(
            0x0009,
            [ProgramId(0), ProgramId(1), ProgramId(2), ProgramId(3)],
            ["PGM A", "PGM B", "PGM C", "PGM D"],
            id="esp_me3_four_letter_programs",
        ),
        pytest.param(
            0x000D,
            [ProgramId(idx, numbered=True) for idx in range(10)],
            [f"PGM {idx + 1}" for idx in range(10)],
            id="lx_ivm_ten_numbered_programs",
        ),
        pytest.param(
            0x0016,
            [ProgramId(idx, numbered=True) for idx in range(12)],
            [f"PGM {idx + 1}" for idx in range(12)],
            id="esp_bat_pro_twelve_numbered_programs",
        ),
        pytest.param(
            0x000C,
            [ProgramId(idx, numbered=True) for idx in range(40)],
            [f"PGM {idx + 1}" for idx in range(40)],
            id="lxme2_forty_numbered_programs",
        ),
    ],
)
def test_model_info_programs(
    model_id: int,
    expected_programs: list[ProgramId],
    expected_names: list[str],
) -> None:
    """Verify ModelInfo.programs returns lettered or numbered ProgramIds for program-based models."""
    model_info = ModelAndVersion(model_id, 1, 0).model_info
    assert model_info.programs == expected_programs
    assert [prog.name for prog in model_info.programs] == expected_names


def test_recurring_timeline_merges_seeks_and_excludes() -> None:
    """Verify recurring_timeline merges series, handles exdates, tzinfo, and in-progress seeking."""
    tz = ZoneInfo("America/Los_Angeles")
    timeline = recurring_timeline(
        [
            RecurringSeries(
                dtstart=datetime.datetime(2026, 6, 1, 6, 0, tzinfo=tz),
                duration=datetime.timedelta(minutes=30),
                recur=Recur(freq=Frequency.DAILY),
                factory=lambda start, end: ("morning", start, end),
                exdates=[datetime.datetime(2026, 6, 15, 6, 0, tzinfo=tz)],
            ),
            RecurringSeries(
                dtstart=datetime.datetime(2026, 6, 1, 18, 0, tzinfo=tz),
                duration=datetime.timedelta(minutes=45),
                recur=Recur(freq=Frequency.DAILY),
                factory=lambda start, end: ("evening", start, end),
            ),
            RecurringSeries(
                dtstart=datetime.datetime(2026, 6, 1, 12, 0, tzinfo=tz),
                duration=datetime.timedelta(0),
                recur=Recur(freq=Frequency.DAILY),
                factory=lambda start, end: ("zero", start, end),
            ),
        ],
        tzinfo=tz,
    )

    # Date-based query uses the timeline's tzinfo and respects exdates
    day_events = list(timeline.on_date(datetime.date(2026, 6, 15)))
    assert [label for label, _, _ in day_events] == ["evening"]

    # Query starting mid-event still includes the in-progress occurrence
    in_progress = list(
        timeline.overlapping(
            datetime.datetime(2026, 6, 16, 6, 15, tzinfo=tz),
            datetime.datetime(2026, 6, 16, 6, 20, tzinfo=tz),
        )
    )
    assert len(in_progress) == 1
    assert in_progress[0] == (
        "morning",
        datetime.datetime(2026, 6, 16, 6, 0, tzinfo=tz),
        datetime.datetime(2026, 6, 16, 6, 30, tzinfo=tz),
    )


@freeze_time("2026-06-15 00:00:00-07:00")
def test_program_zone_timeline_tz_and_in_progress() -> None:
    """Verify zone_timeline_tz propagates timezone, handles rain delay, and finds in-progress runs."""
    tz = ZoneInfo("America/Los_Angeles")
    program = Program(
        program=0,
        frequency=ProgramFrequency.CUSTOM,
        starts=[datetime.time(6, 0)],
        durations=[
            ZoneDuration(zone=1, duration=datetime.timedelta(minutes=20)),
            ZoneDuration(zone=2, duration=datetime.timedelta(minutes=30)),
        ],
        days_of_week={DayOfWeek.MONDAY, DayOfWeek.TUESDAY},
        controller_info=ControllerInfo(rain_delay=1),
    )

    timeline = program.zone_timeline_tz(tz)

    # Monday 2026-06-15 is excluded by 1-day rain delay
    assert list(timeline.on_date(datetime.date(2026, 6, 15))) == []

    # Tuesday 2026-06-16 runs Zone 1 (06:00-06:20) then Zone 2 (06:20-06:50)
    tuesday = list(timeline.on_date(datetime.date(2026, 6, 16)))
    assert [(e.program_id.name, e.start, e.end, e.rrule_str) for e in tuesday] == [
        (
            "PGM A: Zone 1",
            datetime.datetime(2026, 6, 16, 6, 0, tzinfo=tz),
            datetime.datetime(2026, 6, 16, 6, 20, tzinfo=tz),
            "FREQ=WEEKLY;BYDAY=MO,TU",
        ),
        (
            "PGM A: Zone 2",
            datetime.datetime(2026, 6, 16, 6, 20, tzinfo=tz),
            datetime.datetime(2026, 6, 16, 6, 50, tzinfo=tz),
            "FREQ=WEEKLY;BYDAY=MO,TU",
        ),
    ]

    # Query starting mid-Zone-2 still returns Zone 2
    mid_zone2 = list(
        timeline.overlapping(
            datetime.datetime(2026, 6, 16, 6, 35, tzinfo=tz),
            datetime.datetime(2026, 6, 16, 6, 40, tzinfo=tz),
        )
    )
    assert [e.program_id.name for e in mid_zone2] == ["PGM A: Zone 2"]


@freeze_time("2026-01-01 00:00:00")
@pytest.mark.parametrize(
    ("seasonal_adjust", "expected_z1", "expected_z2", "expected_total"),
    [
        pytest.param(
            None,
            datetime.timedelta(minutes=30),
            datetime.timedelta(minutes=40),
            datetime.timedelta(minutes=70),
            id="none",
        ),
        pytest.param(
            100,
            datetime.timedelta(minutes=30),
            datetime.timedelta(minutes=40),
            datetime.timedelta(minutes=70),
            id="100_percent",
        ),
        pytest.param(
            182,
            datetime.timedelta(minutes=54, seconds=36),
            datetime.timedelta(minutes=72, seconds=48),
            datetime.timedelta(minutes=127, seconds=24),
            id="182_percent",
        ),
        pytest.param(
            40,
            datetime.timedelta(minutes=12),
            datetime.timedelta(minutes=16),
            datetime.timedelta(minutes=28),
            id="40_percent",
        ),
        pytest.param(
            0xFFFF,
            datetime.timedelta(minutes=30),
            datetime.timedelta(minutes=40),
            datetime.timedelta(minutes=70),
            id="sentinel_0xffff",
        ),
        pytest.param(
            -1,
            datetime.timedelta(minutes=30),
            datetime.timedelta(minutes=40),
            datetime.timedelta(minutes=70),
            id="negative_invalid",
        ),
    ],
)
def test_program_seasonal_adjust(
    seasonal_adjust: int | None,
    expected_z1: datetime.timedelta,
    expected_z2: datetime.timedelta,
    expected_total: datetime.timedelta,
) -> None:
    """Verify seasonal_adjust scales adjusted_durations, duration, timeline, and zone_timeline."""
    program = Program(
        program=1,
        frequency=ProgramFrequency.CUSTOM,
        starts=[datetime.time(1, 30)],
        durations=[
            ZoneDuration(zone=1, duration=datetime.timedelta(minutes=30)),
            ZoneDuration(zone=2, duration=datetime.timedelta(minutes=40)),
        ],
        days_of_week={DayOfWeek.THURSDAY},
        seasonal_adjust=seasonal_adjust,
    )

    # Raw programmed durations remain unchanged
    assert [(d.zone, d.duration) for d in program.durations] == [
        (1, datetime.timedelta(minutes=30)),
        (2, datetime.timedelta(minutes=40)),
    ]
    assert [(d.zone, d.duration) for d in program.adjusted_durations] == [
        (1, expected_z1),
        (2, expected_z2),
    ]
    assert program.duration == expected_total

    start_dt = datetime.datetime(2026, 1, 1, 1, 30, 0)
    prog_events = list(program.timeline.on_date(datetime.date(2026, 1, 1)))
    assert [(e.program_id.name, e.start, e.end) for e in prog_events] == [
        ("PGM B", start_dt, start_dt + expected_total),
    ]

    zone_events = list(program.zone_timeline.on_date(datetime.date(2026, 1, 1)))
    assert [(e.program_id.name, e.start, e.end) for e in zone_events] == [
        ("PGM B: Zone 1", start_dt, start_dt + expected_z1),
        ("PGM B: Zone 2", start_dt + expected_z1, start_dt + expected_z1 + expected_z2),
    ]


@freeze_time("2026-01-01 00:00:00")
def test_program_seasonal_adjust_zero_suppresses_events() -> None:
    """Verify 0% seasonal adjust yields zero duration and emits no timeline events."""
    schedule = Schedule.from_dict(
        {
            "controllerInfo": {"rainDelay": 0, "rainSensor": 0},
            "programInfo": [
                {
                    "program": 0,
                    "frequency": ProgramFrequency.ODD,
                    "seasonalAdjust": 0,
                },
            ],
            "programStartInfo": [
                {"program": 0, "startTime": [360, 1440, 1440, 1440]},
            ],
            "programDurations": [
                {"program": 0, "durations": [{"zone": 1, "duration": 20}]},
            ],
        }
    )

    program = schedule.programs[0]
    assert program.seasonal_adjust == 0
    assert program.durations == [
        ZoneDuration(zone=1, duration=datetime.timedelta(minutes=20))
    ]
    assert program.adjusted_durations == [
        ZoneDuration(zone=1, duration=datetime.timedelta(0))
    ]
    assert program.duration == datetime.timedelta(0)
    assert list(program.timeline.on_date(datetime.date(2026, 1, 1))) == []
    assert list(program.zone_timeline.on_date(datetime.date(2026, 1, 1))) == []
    assert list(schedule.timeline.on_date(datetime.date(2026, 1, 1))) == []


@freeze_time("2026-01-01 00:00:00")
def test_schedule_from_dict_seasonal_adjust() -> None:
    """Verify Schedule.from_dict deserializes seasonalAdjust and scales timeline events."""
    schedule = Schedule.from_dict(
        {
            "controllerInfo": {"rainDelay": 0, "rainSensor": 0},
            "programInfo": [
                {
                    "program": 1,
                    "frequency": ProgramFrequency.ODD,
                    "seasonalAdjust": 182,
                },
            ],
            "programStartInfo": [
                {"program": 0, "startTime": [90, 1440, 1440, 1440]},
            ],
            "programDurations": [
                {
                    "program": 0,
                    "durations": [
                        {"zone": 1, "duration": 30},
                        {"zone": 2, "duration": 40},
                    ],
                },
            ],
        }
    )

    program = schedule.programs[0]
    assert program.seasonal_adjust == 182
    assert program.duration == datetime.timedelta(minutes=127, seconds=24)
    events = list(schedule.timeline.on_date(datetime.date(2026, 1, 1)))
    assert [(e.program_id.name, e.start, e.end) for e in events] == [
        (
            "PGM B",
            datetime.datetime(2026, 1, 1, 1, 30, 0),
            datetime.datetime(2026, 1, 1, 3, 37, 24),
        ),
    ]


@freeze_time("2024-01-25 00:00:00")
def test_odd_frequency_skips_31st_and_feb_29() -> None:
    """Verify ODD schedules skip the 31st of every month and Feb 29 in leap years."""
    program = Program(
        program=0,
        frequency=ProgramFrequency.ODD,
        starts=[datetime.time(6, 0)],
        durations=[ZoneDuration(zone=1, duration=datetime.timedelta(minutes=15))],
    )

    jan_to_feb = [
        e.start
        for e in program.timeline.overlapping(
            datetime.datetime(2024, 1, 27, 0, 0, 0),
            datetime.datetime(2024, 2, 4, 0, 0, 0),
        )
    ]
    assert jan_to_feb == [
        datetime.datetime(2024, 1, 27, 6, 0, 0),
        datetime.datetime(2024, 1, 29, 6, 0, 0),
        # Jan 31 skipped
        datetime.datetime(2024, 2, 1, 6, 0, 0),
        datetime.datetime(2024, 2, 3, 6, 0, 0),
    ]

    feb_to_mar = [
        e.start
        for e in program.timeline.overlapping(
            datetime.datetime(2024, 2, 25, 0, 0, 0),
            datetime.datetime(2024, 3, 4, 0, 0, 0),
        )
    ]
    assert feb_to_mar == [
        datetime.datetime(2024, 2, 25, 6, 0, 0),
        datetime.datetime(2024, 2, 27, 6, 0, 0),
        # Feb 29 (leap day) skipped
        datetime.datetime(2024, 3, 1, 6, 0, 0),
        datetime.datetime(2024, 3, 3, 6, 0, 0),
    ]

    # 29th of non-February months still runs, 31st still skipped
    mar_end = [
        e.start
        for e in program.timeline.overlapping(
            datetime.datetime(2024, 3, 27, 0, 0, 0),
            datetime.datetime(2024, 4, 2, 0, 0, 0),
        )
    ]
    assert mar_end == [
        datetime.datetime(2024, 3, 27, 6, 0, 0),
        datetime.datetime(2024, 3, 29, 6, 0, 0),
        datetime.datetime(2024, 4, 1, 6, 0, 0),
    ]


@freeze_time("2026-06-15 00:00:00")
def test_zone_schedule_name_and_rain_delay() -> None:
    """Verify zone-only schedules format as 'Zone N' and respect controller rain_delay."""
    assert ProgramId(zone=3).name == "Zone 3"
    assert ProgramId().name == "Unknown"

    schedule = Schedule.from_dict(
        {
            "controllerInfo": {"rainDelay": 2, "rainSensor": 0},
            "zoneInfo": {
                1: {
                    "zone": 1,
                    "duration": 15,
                    "startTime": [360],
                    "frequency": ProgramFrequency.CUSTOM,
                    "daysOfWeekMask": 0x7F,
                },
            },
        }
    )

    zone = schedule.zone_schedules[1]
    assert zone.controller_info is not None
    assert zone.delay_days == 2

    # June 15 and June 16 are excluded by the 2-day rain delay; June 17 runs
    for timeline in (schedule.timeline, zone.timeline):
        events = list(
            timeline.overlapping(
                datetime.datetime(2026, 6, 15, 0, 0, 0),
                datetime.datetime(2026, 6, 18, 0, 0, 0),
            )
        )
        assert [(e.program_id, e.program_id.name, e.start, e.end) for e in events] == [
            (
                ProgramId(zone=1),
                "Zone 1",
                datetime.datetime(2026, 6, 17, 6, 0, 0),
                datetime.datetime(2026, 6, 17, 6, 15, 0),
            ),
        ]
