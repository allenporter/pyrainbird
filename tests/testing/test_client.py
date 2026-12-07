"""Tests for high-level local controller client commands using the testing server."""

import asyncio
import datetime
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from freezegun import freeze_time

from pyrainbird import async_client
from pyrainbird.async_client import (
    AsyncRainbirdClient,
    AsyncRainbirdController,
    CreateController,
)
from pyrainbird.const import DayOfWeek, ProgramFrequency
from pyrainbird.data import WaterBudget, ZoneDuration
from pyrainbird.encryption import ErrorCode, PayloadCoder, encrypt
from pyrainbird.exceptions import (
    RainbirdApiException,
    RainbirdAuthException,
    RainbirdAuthLockoutException,
    RainbirdConnectionError,
    RainbirdDeviceBusyException,
    RainbirdDeviceNackError,
)
from pyrainbird.testing.emulator import RainbirdDeviceEmulator
from pyrainbird.testing.server import RainbirdFakeServer

from .test_server import create_self_signed_ssl_context

PASSWORD = "keepsecret"


@pytest.fixture
async def fake_server() -> AsyncIterator[RainbirdFakeServer]:
    """Fixture to start and stop the RainbirdFakeServer."""
    async with RainbirdFakeServer(password=PASSWORD) as server:
        yield server


@pytest.fixture
async def controller(
    fake_server: RainbirdFakeServer,
) -> AsyncIterator[AsyncRainbirdController]:
    """Fixture to create the client controller pointing to the fake server."""
    async with aiohttp.ClientSession() as session:
        controller = await async_client.create_controller(
            session, fake_server.host_port, PASSWORD
        )
        yield controller


@pytest.mark.asyncio
async def test_get_model_and_version(
    controller: AsyncRainbirdController,
) -> None:
    """Test getting model and version capability."""
    model_and_ver = await controller.get_model_and_version()
    assert model_and_ver.model == 5
    assert model_and_ver.model_code == "ESP_TM2"
    assert model_and_ver.major == 1
    assert model_and_ver.minor == 3


@pytest.mark.asyncio
async def test_get_serial_number(
    fake_server: RainbirdFakeServer, controller: AsyncRainbirdController
) -> None:
    """Test getting serial number capability across standard and LCR (zero-serial) models."""
    serial = await controller.get_serial_number()
    assert serial == 0x12635436566

    fake_server.device.set_model("ESP_RZXe")
    assert fake_server.device.serial_number == 0

    fake_server.device.set_model("ESP_TM2")
    assert fake_server.device.serial_number == 0x12635436566

    async with (
        RainbirdFakeServer(password=PASSWORD, model="ESP_RZXe") as rzxe_server,
        aiohttp.ClientSession() as session,
    ):
        rzxe_ctrl = await async_client.create_controller(
            session, rzxe_server.host_port, PASSWORD
        )
        assert await rzxe_ctrl.get_serial_number() == 0


@pytest.mark.asyncio
async def test_rain_delay(
    fake_server: RainbirdFakeServer, controller: AsyncRainbirdController
) -> None:
    """Test reading and setting rain delay capability."""
    fake_server.device.rain_delay = 2
    delay = await controller.get_rain_delay()
    assert delay == 2

    await controller.set_rain_delay(5)
    assert fake_server.device.rain_delay == 5


@pytest.mark.asyncio
async def test_get_zone_state(
    fake_server: RainbirdFakeServer, controller: AsyncRainbirdController
) -> None:
    """Test reading active/inactive zone states capability."""
    fake_server.device.zone_states = {"00": "BF0001000000"}  # Active zone 1
    zone_state = await controller.get_zone_state(1)
    assert zone_state is True

    fake_server.device.zone_states = {"00": "BF0000000000"}  # Inactive zone 1
    zone_state = await controller.get_zone_state(1)
    assert zone_state is False


@pytest.mark.asyncio
async def test_firmware_update_status(
    fake_server: RainbirdFakeServer, controller: AsyncRainbirdController
) -> None:
    """Test getting firmware update status."""
    fake_server.device.update_status = 0
    fake_server.device.lnk_progress = 50
    fake_server.device.unv_progress = 75

    status = await controller.get_firmware_update_status()
    assert status.update_status == 0
    assert status.lnk_progress == 50
    assert status.unv_progress == 75


@pytest.mark.asyncio
async def test_request_firmware_update(
    controller: AsyncRainbirdController,
) -> None:
    """Test triggering a firmware update."""
    res = await controller.request_firmware_update(
        lnk_update_url="http://test/lnk",
        unv_update_url="http://test/unv",
    )
    assert res == {"status": "OK"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_name", "expected_code", "expected_programs", "expected_zone_schedules"),
    [
        ("ESP_RZXe", "ESP_RZXe", 0, 8),
        ("ESP_RZXe2", "ESP_RZXe2", 0, 8),
        ("ST8X_WF", "ST8X_WF", 0, 8),
        ("ST8X_WF2", "ST8X_WF2", 0, 8),
        ("ESP_TM2", "ESP_TM2", 3, 0),
        ("ESP_ME", "ESP_ME", 4, 0),
        ("ESP_TM2v3", "ESP_TM2v3", 3, 0),
        ("ESP_ME3", "ESP_ME3", 4, 0),
        ("ESP_2WIRE", "ESP_2WIRE", 4, 0),
        ("RC2", "RC2", 3, 0),
        ("ARC8", "ARC8", 3, 0),
    ],
)
async def test_client_across_common_device_models(
    model_name: str,
    expected_code: str,
    expected_programs: int,
    expected_zone_schedules: int,
) -> None:
    """Verify AsyncRainbirdController end-to-end across LCR, legacy SIP, and Universal CDT controllers."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        mv = await ctrl.get_model_and_version()
        assert mv.model_code == expected_code

        stations = await ctrl.get_available_stations()
        assert len(stations.active_set) > 0

        await ctrl.set_current_time(datetime.time(9, 45, 0))
        assert await ctrl.get_current_time() == datetime.time(9, 45, 0)

        await ctrl.set_current_date(datetime.date(2026, 6, 15))
        assert await ctrl.get_current_date() == datetime.date(2026, 6, 15)

        await ctrl.set_rain_delay(4)
        assert await ctrl.get_rain_delay() == 4

        await ctrl.irrigate_zone(2, 5)
        assert await ctrl.get_zone_state(2) is True
        await ctrl.stop_irrigation()
        assert await ctrl.get_zone_state(2) is False

        sched = await ctrl.get_schedule()
        assert len(sched.programs) == expected_programs
        assert len(sched.zone_schedules) == expected_zone_schedules
        assert (
            list(
                sched.timeline_tz(datetime.UTC).overlapping(
                    datetime.datetime(2026, 6, 15, 0, 0, tzinfo=datetime.UTC),
                    datetime.datetime(2026, 6, 22, 0, 0, tzinfo=datetime.UTC),
                )
            )
            == []
        )

        wifi = await ctrl.get_wifi_params()
        assert wifi.mac_address is not None
        net = await ctrl.get_network_status()
        assert net.network_up is True
        settings = await ctrl.get_settings()
        assert settings.num_programs > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["ESP_RZXe", "ESP_RZXe2", "ST8X_WF", "ST8X_WF2"])
async def test_lcr_zone_schedule_roundtrip(model_name: str) -> None:
    """Verify set_zone_schedule and get_schedule roundtrip on LCR controllers."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        await ctrl.set_zone_schedule(
            zone=1,
            duration=datetime.timedelta(minutes=15),
            starts=[datetime.time(6, 0)],
            frequency=ProgramFrequency.CUSTOM,
            days_of_week={DayOfWeek.MONDAY, DayOfWeek.WEDNESDAY},
        )
        sched = await ctrl.get_schedule()
        assert len(sched.zone_schedules) == 8
        assert sched.zone_schedules[1].duration == datetime.timedelta(minutes=15)
        assert sched.zone_schedules[1].starts == [datetime.time(6, 0)]
        assert sched.zone_schedules[1].days_of_week == {
            DayOfWeek.MONDAY,
            DayOfWeek.WEDNESDAY,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["ESP_RZXe", "ESP_RZXe2", "ST8X_WF", "ST8X_WF2"])
async def test_lcr_water_budget_roundtrip(model_name: str) -> None:
    """Verify LCR controllers use selector 0xFF for water budget and NAK program 0."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        with pytest.raises(RainbirdDeviceNackError):
            await ctrl.water_budget(0)

        assert await ctrl.water_budget(0xFF) == WaterBudget(0xFF, 100)
        await ctrl.set_water_budget(0xFF, 90)
        assert await ctrl.water_budget(0xFF) == WaterBudget(0xFF, 90)


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["ESP_RZXe", "ST8X_WF2"])
@pytest.mark.xfail(
    strict=True,
    reason=(
        "Issue: decode_schedule ignores 8-hex-char LCR Page 0 (A0 00 00 SS), and "
        "Schedule.__pre_deserialize__ does not propagate controllerInfo to zone_schedules"
    ),
)
async def test_lcr_schedule_page_0_controller_info(model_name: str) -> None:
    """Verify get_schedule decodes LCR Page 0 rain sensor state and attaches controller_info to zones."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        server.device.device.rain_sensor_bypassed = True
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        sched = await ctrl.get_schedule()
        assert sched.controller_info is not None
        assert sched.controller_info.rain_sensor is True
        assert sched.zone_schedules[1].controller_info == sched.controller_info


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    reason="Issue: set_zone_schedule rejects duration=0, which LCR uses to disable a zone",
)
async def test_lcr_set_zone_schedule_disabled_zone() -> None:
    """Verify set_zone_schedule allows disabling an LCR zone with duration=0."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model="ESP_RZXe") as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        await ctrl.set_zone_schedule(
            zone=1,
            duration=datetime.timedelta(minutes=15),
            starts=[datetime.time(6, 0)],
            frequency=ProgramFrequency.CUSTOM,
            days_of_week={DayOfWeek.MONDAY},
        )
        await ctrl.set_zone_schedule(
            zone=1,
            duration=datetime.timedelta(0),
            starts=[],
            frequency=ProgramFrequency.CUSTOM,
        )
        sched = await ctrl.get_schedule()
        assert sched.zone_schedules[1].duration == datetime.timedelta(0)
        assert sched.zone_schedules[1].starts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["ESP_ME", "ESP_TM2", "ESP_TM2v3", "TRU"])
async def test_program_schedule_roundtrip(model_name: str) -> None:
    """Verify the program setters and get_schedule roundtrip on program based controllers."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        before = await ctrl.get_schedule()

        await ctrl.set_program_start_times(
            1, [datetime.time(5, 30), datetime.time(20, 0)]
        )
        await ctrl.set_program_days(
            1, ProgramFrequency.CUSTOM, {DayOfWeek.MONDAY, DayOfWeek.THURSDAY}
        )
        await ctrl.set_program_zone_duration(1, 3, datetime.timedelta(minutes=15))

        sched = await ctrl.get_schedule()
        program = sched.programs[1]
        assert program.starts == [datetime.time(5, 30), datetime.time(20, 0)]
        assert program.frequency == ProgramFrequency.CUSTOM
        assert program.days_of_week == {DayOfWeek.MONDAY, DayOfWeek.THURSDAY}
        assert ZoneDuration(zone=3, duration=datetime.timedelta(minutes=15)) in (
            program.durations
        )
        # The programs sharing the run time page are left as they were
        assert sched.programs[0] == before.programs[0]
        assert sched.programs[2] == before.programs[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", ["ESP_RZXe2", "ST8X_WF2", "ESP_TM2v3"])
async def test_combined_controller_state(model_name: str) -> None:
    """Verify get_combined_controller_state on controllers supporting 0x4C."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        await ctrl.set_rain_delay(4)
        state = await ctrl.get_combined_controller_state()
        assert state.delay_setting == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_name", "minutes"),
    [
        ("ESP_RZXe", 100),
        ("ESP_ME3", 100),
        ("ESP_BAT_BT", 180),
    ],
)
async def test_manual_irrigation_within_model_limit(
    model_name: str, minutes: int
) -> None:
    """Verify irrigate_zone succeeds when duration is within max_manual_run_seconds."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        await ctrl.irrigate_zone(1, minutes)
        assert await ctrl.get_zone_state(1) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_name", "display_name"),
    [
        ("ESP_RZXe", "ESP-RZXe"),
        ("ESP_RZXe2", "ESP-RZXe2"),
        ("ESP_ME", "ESP-Me"),
        ("ESP_ME3", "ESP-ME3"),
    ],
)
async def test_manual_irrigation_exceeding_model_limit_nacks(
    model_name: str, display_name: str
) -> None:
    """Verify irrigate_zone raises RainbirdDeviceNackError locally before sending when exceeding the limit."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        expected_msg = (
            "Manual irrigation duration of 101 minutes exceeds "
            f"the 100-minute limit for {display_name}"
        )
        with pytest.raises(RainbirdDeviceNackError) as exc_info:
            await ctrl.irrigate_zone(1, 101)
        assert str(exc_info.value) == expected_msg
        assert await ctrl.get_zone_state(1) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_name", "expected_programs"),
    [
        ("ESP_TM2", 3),
        ("ESP_ME", 4),
        ("ESP_TM2v3", 3),
        ("ESP_ME3", 4),
        ("RC2", 3),
        ("ARC8", 3),
    ],
)
@freeze_time("2026-06-15 00:00:00")
async def test_program_schedule_and_timeline(
    model_name: str, expected_programs: int
) -> None:
    """Verify schedule decoding and calendar timeline across SIP and Universal controllers."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        server.device.set_program(
            0,
            frequency=ProgramFrequency.CUSTOM,
            days_of_week={
                DayOfWeek.MONDAY,
                DayOfWeek.WEDNESDAY,
                DayOfWeek.FRIDAY,
            },
            starts=[datetime.time(6, 0)],
            durations={
                1: datetime.timedelta(minutes=10),
                2: datetime.timedelta(minutes=15),
            },
        )
        server.device.set_program(
            1,
            frequency=ProgramFrequency.ODD,
            starts=[datetime.time(7, 0)],
            durations={3: datetime.timedelta(minutes=20)},
        )
        server.device.set_program(
            2,
            frequency=ProgramFrequency.OFF,
            starts=[datetime.time(8, 0)],
            durations={4: datetime.timedelta(minutes=30)},
        )

        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        sched = await ctrl.get_schedule()
        assert len(sched.programs) == expected_programs

        pgm_a, pgm_b, pgm_c = sched.programs[:3]
        assert pgm_a.frequency == ProgramFrequency.CUSTOM
        assert pgm_a.days_of_week == {
            DayOfWeek.MONDAY,
            DayOfWeek.WEDNESDAY,
            DayOfWeek.FRIDAY,
        }
        assert pgm_a.starts == [datetime.time(6, 0)]
        assert [(d.zone, d.duration) for d in pgm_a.durations] == [
            (1, datetime.timedelta(minutes=10)),
            (2, datetime.timedelta(minutes=15)),
        ]

        assert pgm_b.frequency == ProgramFrequency.ODD
        assert pgm_b.starts == [datetime.time(7, 0)]
        assert [(d.zone, d.duration) for d in pgm_b.durations] == [
            (3, datetime.timedelta(minutes=20)),
        ]

        assert pgm_c.frequency == ProgramFrequency.OFF
        assert pgm_c.starts == [datetime.time(8, 0)]
        assert [(d.zone, d.duration) for d in pgm_c.durations] == [
            (4, datetime.timedelta(minutes=30)),
        ]

        events = list(
            sched.timeline_tz(datetime.UTC).overlapping(
                datetime.datetime(2026, 6, 15, 0, 0, tzinfo=datetime.UTC),
                datetime.datetime(2026, 6, 19, 0, 0, tzinfo=datetime.UTC),
            )
        )
        assert [(e.program_id.name, e.start, e.end) for e in events] == [
            (
                "PGM A",
                datetime.datetime(2026, 6, 15, 6, 0, tzinfo=datetime.UTC),
                datetime.datetime(2026, 6, 15, 6, 25, tzinfo=datetime.UTC),
            ),
            (
                "PGM B",
                datetime.datetime(2026, 6, 15, 7, 0, tzinfo=datetime.UTC),
                datetime.datetime(2026, 6, 15, 7, 20, tzinfo=datetime.UTC),
            ),
            (
                "PGM A",
                datetime.datetime(2026, 6, 17, 6, 0, tzinfo=datetime.UTC),
                datetime.datetime(2026, 6, 17, 6, 25, tzinfo=datetime.UTC),
            ),
            (
                "PGM B",
                datetime.datetime(2026, 6, 17, 7, 0, tzinfo=datetime.UTC),
                datetime.datetime(2026, 6, 17, 7, 20, tzinfo=datetime.UTC),
            ),
        ]


@pytest.mark.asyncio
async def test_universal_multi_chunk_station_schedule_esp_2wire() -> None:
    """Verify Universal schedule retrieval preserves runtimes across >25-station chunks."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model="ESP_2WIRE") as server,
        aiohttp.ClientSession() as session,
    ):
        server.device.set_program(
            0,
            frequency=ProgramFrequency.CYCLIC,
            period=3,
            synchro=1,
            starts=[datetime.time(5, 30)],
            durations={
                1: datetime.timedelta(minutes=12),
                30: datetime.timedelta(minutes=18),
            },
        )
        server.device.set_program(
            1,
            frequency=ProgramFrequency.EVEN,
            starts=[datetime.time(6, 30)],
            durations={50: datetime.timedelta(minutes=10)},
        )
        server.device.set_program(2, frequency=ProgramFrequency.OFF)
        server.device.set_program(3, frequency=ProgramFrequency.OFF)

        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        sched = await ctrl.get_schedule()
        assert len(sched.programs) == 4
        assert sched.programs[0].frequency == ProgramFrequency.CYCLIC
        assert sched.programs[0].period == 3
        assert sched.programs[0].synchro == 1
        assert [(d.zone, d.duration) for d in sched.programs[0].durations] == [
            (1, datetime.timedelta(minutes=12)),
            (30, datetime.timedelta(minutes=18)),
        ]
        assert sched.programs[1].frequency == ProgramFrequency.EVEN
        assert [(d.zone, d.duration) for d in sched.programs[1].durations] == [
            (50, datetime.timedelta(minutes=10)),
        ]
        assert sched.programs[2].frequency == ProgramFrequency.OFF
        assert sched.programs[3].frequency == ProgramFrequency.OFF


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "model_name",
        "expected_programs",
        "last_prog",
        "expected_last_name",
        "last_station",
    ),
    [
        ("LX_IVM", 10, 9, "PGM 10", 60),
        ("LXME2", 40, 39, "PGM 40", 48),
        ("LX_IVM_PRO", 40, 39, "PGM 40", 240),
    ],
)
@freeze_time("2026-06-15 00:00:00")
async def test_lx_commercial_universal_schedule_and_timeline(
    model_name: str,
    expected_programs: int,
    last_prog: int,
    expected_last_name: str,
    last_station: int,
) -> None:
    """Verify multi-program and multi-station Universal schedule chunking on LX controllers."""
    async with (
        RainbirdFakeServer(password=PASSWORD, model=model_name) as server,
        aiohttp.ClientSession() as session,
    ):
        server.device.set_program(
            0,
            frequency=ProgramFrequency.CUSTOM,
            days_of_week={DayOfWeek.MONDAY},
            starts=[datetime.time(5, 0)],
            durations={
                1: datetime.timedelta(minutes=10),
                30: datetime.timedelta(minutes=20),
            },
        )
        server.device.set_program(
            last_prog,
            frequency=ProgramFrequency.ODD,
            starts=[datetime.time(7, 0)],
            durations={last_station: datetime.timedelta(minutes=15)},
        )

        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        sched = await ctrl.get_schedule()
        assert len(sched.programs) == expected_programs

        assert sched.programs[0].name == "PGM 1"
        assert [(d.zone, d.duration) for d in sched.programs[0].durations] == [
            (
                1,
                datetime.timedelta(minutes=10),
            ),
            (
                30,
                datetime.timedelta(minutes=20),
            ),
        ]
        assert sched.programs[1].frequency == ProgramFrequency.CUSTOM
        assert sched.programs[1].days_of_week == set()
        assert sched.programs[1].starts == []
        assert sched.programs[1].durations == []

        tail = sched.programs[last_prog]
        assert tail.name == expected_last_name
        assert tail.frequency == ProgramFrequency.ODD
        assert tail.starts == [datetime.time(7, 0)]
        assert [(d.zone, d.duration) for d in tail.durations] == [
            (last_station, datetime.timedelta(minutes=15)),
        ]

        events = list(
            sched.timeline_tz(datetime.UTC).overlapping(
                datetime.datetime(2026, 6, 15, 0, 0, tzinfo=datetime.UTC),
                datetime.datetime(2026, 6, 16, 0, 0, tzinfo=datetime.UTC),
            )
        )
        assert [(e.program_id.name, e.start, e.end) for e in events] == [
            (
                "PGM 1",
                datetime.datetime(2026, 6, 15, 5, 0, tzinfo=datetime.UTC),
                datetime.datetime(2026, 6, 15, 5, 30, tzinfo=datetime.UTC),
            ),
            (
                expected_last_name,
                datetime.datetime(2026, 6, 15, 7, 0, tzinfo=datetime.UTC),
                datetime.datetime(2026, 6, 15, 7, 15, tzinfo=datetime.UTC),
            ),
        ]


@pytest.mark.parametrize(
    ("model_name", "program", "kwargs", "exc_type", "match"),
    [
        ("ESP_RZXe", 0, {}, TypeError, "does not support program schedules"),
        ("IQ_GATEWAY", 0, {}, TypeError, "does not support program schedules"),
        ("ESP_TM2", 3, {}, ValueError, "Program index 3 out of range"),
        ("ARC8", 3, {}, ValueError, "Program index 3 out of range"),
        (
            "ARC8",
            0,
            {"starts": [datetime.time(h, 0) for h in range(5)]},
            ValueError,
            "Too many start times",
        ),
        (
            "ARC8",
            0,
            {"durations": {9: datetime.timedelta(minutes=5)}},
            ValueError,
            "Zone 9 out of range",
        ),
    ],
)
def test_emulator_set_program_validation(
    model_name: str,
    program: int,
    kwargs: dict[str, Any],
    exc_type: type[Exception],
    match: str,
) -> None:
    """Verify set_program validates controller family and model limits."""
    emulator = RainbirdDeviceEmulator(model_name)
    with pytest.raises(exc_type, match=match):
        emulator.set_program(program, **kwargs)


@pytest.mark.asyncio
async def test_arc8_https_single_socket_concurrent_gather() -> None:
    """Verify ARC8 HTTPS requests serialize over a single socket with default min_delay=0.0."""
    ssl_ctx = create_self_signed_ssl_context()
    async with (
        RainbirdFakeServer(
            password=PASSWORD,
            model="ARC8",
            ssl_context=ssl_ctx,
            max_concurrent_requests=1,
            request_delay=0.02,
        ) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port, PASSWORD)
        serial, wifi, sched = await asyncio.gather(
            ctrl.get_serial_number(),
            ctrl.get_wifi_params(),
            ctrl.get_schedule(),
        )
        assert serial == 0x12635436566
        assert wifi.mac_address == "D8:B6:73:01:02:03"
        assert len(sched.programs) == 3
        assert server.max_observed_concurrency == 1


@pytest.mark.asyncio
async def test_unprimed_controller_concurrent_model_init_and_monotonic_pacing() -> None:
    """Verify CreateController deduplicates concurrent ModelAndVersionRequest and shares min_delay pacing."""
    async with (
        RainbirdFakeServer(
            password=PASSWORD,
            model="ARC8",
            max_concurrent_requests=1,
        ) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = CreateController(session, server.host_port, PASSWORD, min_delay=0.05)
        start = time.monotonic()
        stations, wifi, serial = await asyncio.gather(
            ctrl.get_available_stations(),
            ctrl.get_wifi_params(),
            ctrl.get_serial_number(),
        )
        elapsed = time.monotonic() - start
        # 4 total RPCs (1 deduplicated ModelAndVersionRequest + AvailableStations + getWifiParams + SerialNumber)
        # require 3 inter-request sleeps of 0.05s = >= 0.15s total
        assert stations.active_set == set(range(1, 9))
        assert wifi.mac_address == "D8:B6:73:01:02:03"
        assert serial == 0x12635436566
        assert server.max_observed_concurrency == 1
        assert len(server.device.request_log) == 4
        assert elapsed >= 0.14


@pytest.mark.asyncio
@pytest.mark.parametrize("client_pwd", ["", None])
async def test_arc8_https_empty_password(client_pwd: str | None) -> None:
    """Verify ARC8 with an empty local password accepts unencrypted /stick over HTTPS."""
    ssl_ctx = create_self_signed_ssl_context()
    async with (
        RainbirdFakeServer(
            password="",
            model="ARC8",
            ssl_context=ssl_ctx,
            max_concurrent_requests=1,
        ) as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(
            session, server.host_port, client_pwd
        )
        model_info = await ctrl.get_model_and_version()
        assert model_info.model_code == "ARC8"
        serial, wifi = await asyncio.gather(
            ctrl.get_serial_number(),
            ctrl.get_wifi_params(),
        )
        assert serial == 0x12635436566
        assert wifi.mac_address == "D8:B6:73:01:02:03"
        assert server.max_observed_concurrency == 1


@pytest.mark.asyncio
async def test_create_controller_omitted_default_password() -> None:
    """Verify create_controller and CreateController work when password argument is omitted."""
    async with (
        RainbirdFakeServer(password="", model="ARC8") as server,
        aiohttp.ClientSession() as session,
    ):
        ctrl = await async_client.create_controller(session, server.host_port)
        assert (await ctrl.get_model_and_version()).model_code == "ARC8"

        legacy_ctrl = CreateController(session, server.host_port)
        assert (await legacy_ctrl.get_serial_number()) == 0x12635436566


@pytest.mark.asyncio
async def test_create_controller_https_abort_falls_back_to_http() -> None:
    """Verify create_controller falls back from HTTPS to HTTP when TLS socket is aborted."""
    ssl_ctx = create_self_signed_ssl_context()
    async with (
        RainbirdFakeServer(password=PASSWORD, model="ESP-TM2") as http_server,
        aiohttp.ClientSession() as session,
    ):
        # Stand up an HTTPS listener that immediately aborts the connection mid-request
        async def _abort_handler(request: web.Request) -> web.Response:
            assert request.transport is not None
            request.transport.abort()
            return web.Response(status=503)

        abort_app = web.Application()
        abort_app.router.add_post("/stick", _abort_handler)
        runner = web.AppRunner(abort_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ssl_ctx)
        await site.start()
        https_port = runner.addresses[0][1]
        try:
            # Verify raw HTTPS abort raises RainbirdConnectionError
            https_client = AsyncRainbirdClient(
                session,
                f"https://127.0.0.1:{https_port}/stick",
                PASSWORD,
                ssl_context=False,
            )
            with pytest.raises(RainbirdConnectionError):
                await https_client.request("getWifiParams")

            # Verify create_controller falls back cleanly to HTTP server
            ctrl = await async_client.create_controller(
                session, http_server.host_port, PASSWORD
            )
            assert (await ctrl.get_model_and_version()).model_code == "ESP_TM2"
        finally:
            await site.stop()
            await runner.cleanup()


@pytest.mark.asyncio
async def test_arc8_https_wrong_password_and_430_lockout() -> None:
    """Verify ARC8 raises RainbirdAuthException on 403 and RainbirdAuthLockoutException on 430."""
    assert issubclass(RainbirdAuthLockoutException, RainbirdApiException)
    assert not issubclass(RainbirdAuthLockoutException, RainbirdAuthException)

    ssl_ctx = create_self_signed_ssl_context()
    async with (
        RainbirdFakeServer(
            password="123456",
            model="ARC8",
            ssl_context=ssl_ctx,
        ) as server,
        aiohttp.ClientSession() as session,
    ):
        server.device.device.lockout_tries = 2

        with pytest.raises(RainbirdAuthException) as err_1:
            await async_client.create_controller(session, server.host_port, "000000")
        assert not isinstance(err_1.value, RainbirdAuthLockoutException)
        assert server.device.device.failed_attempts == 1
        assert len(server.device.request_log) == 1

        with pytest.raises(RainbirdAuthException):
            await async_client.create_controller(session, server.host_port, "000000")
        assert server.device.device.failed_attempts == 2
        assert len(server.device.request_log) == 2

        with pytest.raises(
            RainbirdAuthLockoutException, match="temporarily locked out"
        ) as err_lockout:
            await async_client.create_controller(session, server.host_port, "123456")
        assert isinstance(err_lockout.value, RainbirdApiException)
        assert not isinstance(err_lockout.value, RainbirdAuthException)
        assert len(server.device.request_log) == 2


@pytest.mark.parametrize(
    ("pwd", "raw_payload", "exc_type", "match"),
    [
        ("123456", b"too-short", RainbirdApiException, "Unable to decode response"),
        ("123456", b"A" * 48, RainbirdApiException, "Unable to decode response"),
        ("123456", b"A" * 50, RainbirdApiException, "Unable to decode response"),
        (
            "123456",
            encrypt(json.dumps({"result": {"ok": 1}}), "wrong-key"),
            RainbirdApiException,
            "Unable to decode response",
        ),
        (
            "123456",
            b"\x00" * 32 + encrypt(json.dumps({"result": {"ok": 1}}), "123456")[32:],
            RainbirdApiException,
            "Unable to decode response",
        ),
        (None, b"\xff\xfe", RainbirdApiException, "Unable to decode response"),
        ("", b"not-json", RainbirdApiException, "Unable to decode response"),
        ("", b"null", RainbirdApiException, "Unable to decode response"),
        ("", b"[]", RainbirdApiException, "Unable to decode response"),
        ("", b"123", RainbirdApiException, "Unable to decode response"),
        ("", b"{}", RainbirdApiException, "Unable to decode response"),
        (
            "",
            b'{"error": "string-error"}',
            RainbirdApiException,
            "string-error",
        ),
        (
            "123456",
            encrypt(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "error": {
                            "code": ErrorCode.LOCKOUT_ACTIVE,
                            "message": "Password protected",
                        },
                    }
                ),
                "123456",
            ),
            RainbirdAuthException,
            "Password protected",
        ),
        (
            "",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {
                        "code": ErrorCode.CONTROLLER_BUSY,
                        "message": "Busy",
                    },
                }
            ).encode("utf-8"),
            RainbirdDeviceBusyException,
            "Busy",
        ),
    ],
)
def test_payload_coder_decode_errors_and_lockout(
    pwd: str | None,
    raw_payload: bytes,
    exc_type: type[Exception],
    match: str,
) -> None:
    """Verify PayloadCoder handles malformed payloads, bad digests, empty passwords, and lockout errors."""
    coder = PayloadCoder(pwd, logging.getLogger(__name__))
    with pytest.raises(exc_type, match=match):
        coder.decode_command(raw_payload)


@pytest.mark.asyncio
async def test_client_connection_reset_maps_to_rainbird_connection_error() -> None:
    """Verify mid-request socket disconnects map to RainbirdConnectionError."""
    async with (
        RainbirdFakeServer(
            password=PASSWORD,
            model="ARC8",
            max_concurrent_requests=0,
        ) as server,
        aiohttp.ClientSession() as session,
    ):
        client = AsyncRainbirdClient(
            session, f"http://{server.host_port}/stick", PASSWORD
        )
        with pytest.raises(RainbirdConnectionError):
            await client.request("getWifiParams")
