"""Real-time cloud updates stream client using AWS AppSync GraphQL subscriptions over WebSockets.

This module implements the persistent WebSocket streaming protocol used by the newer 2.0 cloud protocol
to receive real-time controller updates (such as active station, remaining watering seconds, and
rain delay) from the AWS AppSync service without polling.

Protocol Overview:
1. Handshake URL Construction:
   AppSync requires the OIDC Authorization token and API host to be passed during the initial
   HTTP Upgrade request. These parameters must be URL-safe base64-encoded JSON strings passed
   as query parameters:
     - `header`: Contains `host` (GraphQL API host) and `Authorization` (raw OIDC JWT access token).
     - `payload`: Contains an empty JSON object `{}` (encoded as `e30=`).

2. Protocol Handshake:
   Upon opening the connection, the client sends a `connection_init` message. The server
   replies with a `connection_ack` containing connection keep-alive timeout configuration.

3. Subscription Registration:
   Once the connection is established, the client starts the legacy
   `onUpdateDeviceStateTable($PK: String!)` subscription by sending a `start`
   type message, and optionally starts `onU2DeviceStateChangeEvent($deviceUUID: String!)`
   when `subscribe_u2=True`:
     - `PK` / `deviceUUID` represents the satellite's `device_uuid`, i.e.
       `deviceUUID` from `Satellite/GetSatelliteList` or `asset.uuid` from
       `Satellite/GetSatellite`, not `ioTGatewayUUID`.
     - `SK` represents the Sort Key in the legacy stream (indicating the type of status/update).
     - U2 is used for `SeriesBatPro` controllers (`ESP_BAT_PRO*`, cloud model IDs 83–86).
       `subscribe_u2` stays opt-in so `AsyncRainbirdCloudStream` does not issue implicit REST calls.

4. Message Handling:
   - `ka`: Keep-alive message sent periodically by the server to maintain the connection.
   - `data`: Pushed event update payload (`PK`, `SK`, `Data`, `TimeStamp`).
"""

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import aiohttp

from pyrainbird.async_client import RainbirdTokenProvider
from pyrainbird.exceptions import RainbirdAuthException

from .models import (
    SUBSCRIBE_DEVICE_STATE_QUERY,
    SUBSCRIBE_U2_DEVICE_STATE_QUERY,
    BatteryLevelStateEvent,
    CloudStreamEvent,
    CloudStreamMessageType,
    CloudStreamSortKey,
    ConnectedData,
    ConnectionStatusEvent,
    DeviceStateRecord,
    GenericCloudStreamEvent,
    RainDelayStateEvent,
    RainSensorStateData,
    RainSensorStateEvent,
    RssiData,
    RssiStateEvent,
    StationStateData,
    StationStateEvent,
    SubscriptionAuthorization,
    SubscriptionExtensions,
    SubscriptionQueryData,
    SubscriptionStartPayload,
    U2DeviceStateEvent,
    U2DeviceStateRecord,
    U2StateType,
    WebSocketMessage,
)

_LOGGER = logging.getLogger(__name__)

API_HOST = "m3iuhu3l3zbjpkctbnh2of4chm.appsync-api.us-west-2.amazonaws.com"
REALTIME_HOST = (
    "m3iuhu3l3zbjpkctbnh2of4chm.appsync-realtime-api.us-west-2.amazonaws.com"
)
WS_ENDPOINT = f"wss://{REALTIME_HOST}/graphql"

# Reconnection backoff parameters
INITIAL_BACKOFF = 2.0
MAX_BACKOFF = 60.0
BACKOFF_FACTOR = 2.0


class AsyncRainbirdCloudStream:
    """Manages a real-time WebSocket subscription stream to AWS AppSync."""

    def __init__(
        self,
        token_provider: RainbirdTokenProvider,
        satellite_id: int,
        device_uuid: str,
        session: aiohttp.ClientSession,
        *,
        subscribe_u2: bool = False,
    ) -> None:
        """Initialize the real-time cloud stream manager.

        `device_uuid` is the AppSync `DeviceStateTable` partition key (`PK`),
        which corresponds to `CloudSatellite.device_uuid` or
        `CloudSatelliteDetails.device_uuid` (`deviceUUID` from
        `Satellite/GetSatelliteList` or `asset.uuid` from
        `Satellite/GetSatellite`, not `ioTGatewayUUID`).

        `subscribe_u2` is opt-in (default `False`) and additionally registers
        `onU2DeviceStateChangeEvent` on the same WebSocket; enable it for
        `ESP_BAT_PRO*` controllers (`CloudSatellite.type` in `{83, 84, 85, 86}`).
        """
        self._token_provider = token_provider
        self._satellite_id = satellite_id
        self._device_uuid = device_uuid
        self._session = session
        self._subscribe_u2 = subscribe_u2
        self._force_refresh_token = False

    def _get_connection_url(self, token: str) -> str:
        """Construct the authenticated AppSync WebSocket handshake URL."""
        headers = {
            "host": API_HOST,
            "Authorization": token,
        }
        headers_json = json.dumps(headers).encode("utf-8")
        headers_b64 = base64.urlsafe_b64encode(headers_json).decode("utf-8").rstrip("=")
        # AppSync requires payload to be base64-encoded '{}' -> 'e30='
        return f"{WS_ENDPOINT}?header={headers_b64}&payload=e30="

    def _parse_u2_event(self, u2_payload: dict[str, Any]) -> CloudStreamEvent | None:
        """Parse a pushed OnU2DeviceStateChangeEvent message payload."""
        try:
            record = U2DeviceStateRecord.from_dict(u2_payload)
        except (ValueError, TypeError) as err:
            _LOGGER.warning("Failed to parse U2 device state record: %s", err)
            return None

        updated_at = record.updated_at
        device_uuid = record.device_uuid or self._device_uuid
        state_type = record.state_type or ""

        if (
            state_type in (U2StateType.STATION_ON, U2StateType.STATION_OFF)
            and record.station is not None
            and record.station.station_num is not None
        ):
            is_active = state_type == U2StateType.STATION_ON
            return StationStateEvent(
                satellite_id=self._satellite_id,
                device_uuid=device_uuid,
                updated_at=updated_at,
                zone=record.station.station_num,
                data=StationStateData(
                    state=1 if is_active else 0,
                    remain_sec=record.station.watering_time_seconds or 0,
                    program_number=record.station.program_num,
                ),
            )

        if state_type == U2StateType.RAIN_DELAY and record.rain_delay is not None:
            return RainDelayStateEvent(
                satellite_id=self._satellite_id,
                device_uuid=device_uuid,
                updated_at=updated_at,
                days_remaining=record.rain_delay.days_remaining or 0,
                is_active=bool(record.rain_delay.is_active),
            )

        if (
            state_type == U2StateType.BATTERY_LEVEL
            and record.device_health is not None
            and record.device_health.battery_level is not None
        ):
            return BatteryLevelStateEvent(
                satellite_id=self._satellite_id,
                device_uuid=device_uuid,
                updated_at=updated_at,
                battery_level=record.device_health.battery_level,
            )

        return U2DeviceStateEvent(
            satellite_id=self._satellite_id,
            device_uuid=device_uuid,
            updated_at=updated_at,
            state_type=state_type,
            record=record,
        )

    def _parse_event(self, data: dict[str, Any]) -> CloudStreamEvent | None:
        """Parse a pushed GraphQL subscription message payload."""
        if not isinstance(data, dict):
            return None

        payload_data = data.get("payload", {}).get("data", {})
        if not isinstance(payload_data, dict):
            return None

        u2_state = payload_data.get("onU2DeviceStateChangeEvent")
        if isinstance(u2_state, dict):
            return self._parse_u2_event(u2_state)

        device_state = payload_data.get("onUpdateDeviceStateTable")
        if not isinstance(device_state, dict):
            return None

        try:
            record = DeviceStateRecord.from_dict(device_state)
        except (ValueError, TypeError) as err:
            _LOGGER.warning("Failed to parse device state record: %s", err)
            return None

        updated_at = record.updated_at

        # Route parsing based on Sort Key (SK) type
        match record.sk:
            case CloudStreamSortKey.RSSI:
                try:
                    rssi_data = RssiData.parse_record(record)
                except (ValueError, TypeError, KeyError):
                    return None
                return RssiStateEvent(
                    satellite_id=self._satellite_id,
                    device_uuid=record.pk,
                    updated_at=updated_at,
                    rssi=rssi_data.value,
                )

            case CloudStreamSortKey.RAIN_SENSOR:
                if not record.data:
                    return None
                try:
                    sensor_data = RainSensorStateData.from_dict(json.loads(record.data))
                except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                    return None
                return RainSensorStateEvent(
                    satellite_id=self._satellite_id,
                    device_uuid=record.pk,
                    updated_at=updated_at,
                    data=sensor_data,
                )

            case sk if sk.startswith(CloudStreamSortKey.STATION_PREFIX):
                try:
                    zone_num = int(sk[len(CloudStreamSortKey.STATION_PREFIX) :])
                except ValueError:
                    return None
                if not record.data:
                    return None

                try:
                    station_data = StationStateData.parse_record(record)
                except (ValueError, TypeError, KeyError):
                    return None

                return StationStateEvent(
                    satellite_id=self._satellite_id,
                    device_uuid=record.pk,
                    updated_at=updated_at,
                    zone=zone_num,
                    data=station_data,
                )

            case CloudStreamSortKey.DEVICE_PRESENCE:
                try:
                    conn_data = ConnectedData.parse_record(record)
                except (ValueError, TypeError, KeyError):
                    return None

                return ConnectionStatusEvent(
                    satellite_id=self._satellite_id,
                    device_uuid=record.pk,
                    updated_at=updated_at,
                    data=conn_data,
                )

            case _:
                # Fallback for unrecognized sort keys (future proofing)
                return GenericCloudStreamEvent(
                    satellite_id=self._satellite_id,
                    device_uuid=record.pk,
                    updated_at=updated_at,
                    event_key=record.sk,
                    raw_data=record.data,
                )

    async def listen(self) -> AsyncIterator[CloudStreamEvent]:
        """Establish a connection to the WebSocket and yield events in real-time.

        Automatically manages heartbeats, reconnections, and token lifecycle.
        """
        backoff = INITIAL_BACKOFF
        max_backoff = MAX_BACKOFF

        while True:
            ws = None
            try:
                # 1. Fetch current access token
                try:
                    token = await self._token_provider.async_get_token(
                        force_refresh=self._force_refresh_token
                    )
                    # Reset force refresh on successful token retrieval
                    self._force_refresh_token = False
                except (
                    RainbirdAuthException,
                    aiohttp.ClientError,
                    TimeoutError,
                    ConnectionError,
                    OSError,
                ) as token_err:
                    _LOGGER.error(
                        "Failed to retrieve authentication token: %s", token_err
                    )
                    raise RainbirdAuthException(
                        "Token acquisition failed"
                    ) from token_err

                url = self._get_connection_url(token)
                _LOGGER.debug("Connecting to AppSync WebSocket endpoint...")

                async with self._session.ws_connect(
                    url, protocols=["graphql-ws"]
                ) as ws:
                    _LOGGER.debug(
                        "WebSocket connection opened. Initializing protocol..."
                    )
                    backoff = (
                        INITIAL_BACKOFF  # Reset backoff upon successful connection
                    )

                    # 2. Send connection_init
                    await ws.send_json(
                        WebSocketMessage(
                            type=CloudStreamMessageType.CONNECTION_INIT
                        ).to_dict()
                    )

                    # 3. Read message loop
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                data = msg.json()
                            except (ValueError, TypeError) as json_err:
                                _LOGGER.warning(
                                    "Received invalid JSON message: %s", json_err
                                )
                                continue
                            msg_type = data.get("type")

                            if msg_type == CloudStreamMessageType.CONNECTION_ACK:
                                _LOGGER.info(
                                    "Connection acknowledged. Registering subscription..."
                                )
                                # Subscribe once connection is acknowledged
                                query_data = SubscriptionQueryData(
                                    query=SUBSCRIBE_DEVICE_STATE_QUERY,
                                    variables={"PK": self._device_uuid},
                                )
                                extensions = SubscriptionExtensions(
                                    authorization=SubscriptionAuthorization(
                                        host=API_HOST,
                                        authorization=token,
                                    )
                                )
                                start_payload = SubscriptionStartPayload(
                                    data=json.dumps(query_data.to_dict()),
                                    extensions=extensions,
                                )
                                sub_message = WebSocketMessage(
                                    id="sub_device_state",
                                    type=CloudStreamMessageType.START,
                                    payload=start_payload.to_dict(),
                                )
                                await ws.send_json(sub_message.to_dict())

                                if self._subscribe_u2:
                                    u2_query_data = SubscriptionQueryData(
                                        query=SUBSCRIBE_U2_DEVICE_STATE_QUERY,
                                        variables={"deviceUUID": self._device_uuid},
                                    )
                                    u2_start_payload = SubscriptionStartPayload(
                                        data=json.dumps(u2_query_data.to_dict()),
                                        extensions=extensions,
                                    )
                                    u2_sub_message = WebSocketMessage(
                                        id="sub_u2_device_state",
                                        type=CloudStreamMessageType.START,
                                        payload=u2_start_payload.to_dict(),
                                    )
                                    await ws.send_json(u2_sub_message.to_dict())

                            elif msg_type == CloudStreamMessageType.DATA:
                                event = self._parse_event(data)
                                if event:
                                    yield event

                            elif msg_type == CloudStreamMessageType.KEEP_ALIVE:
                                # Keep-alive heartbeat received
                                _LOGGER.debug(
                                    "AppSync WebSocket keep-alive heartbeat received."
                                )

                            elif msg_type in (
                                CloudStreamMessageType.CONNECTION_ERROR,
                                CloudStreamMessageType.ERROR,
                            ):
                                payload = data.get("payload", {})
                                errors = payload.get("errors", [])
                                error_msg = (
                                    errors[0].get("message")
                                    if errors
                                    else "Unknown error"
                                )
                                _LOGGER.error(
                                    "AppSync server returned error: %s (type: %s)",
                                    error_msg,
                                    msg_type,
                                )

                                is_auth_error = False
                                # Check if authorization failed
                                for err in errors:
                                    if (
                                        "unauthorized" in err.get("message", "").lower()
                                        or err.get("errorType")
                                        == "UnauthorizedException"
                                    ):
                                        _LOGGER.warning(
                                            "Authorization error detected. Forcing token refresh."
                                        )
                                        self._force_refresh_token = True
                                        is_auth_error = True

                                if is_auth_error:
                                    break
                                else:
                                    raise RainbirdAuthException(
                                        f"WebSocket protocol error: {error_msg}"
                                    )

                            elif msg_type == CloudStreamMessageType.COMPLETE:
                                _LOGGER.info(
                                    "Subscription registration was terminated by server."
                                )
                                break

                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSE,
                            aiohttp.WSMsgType.CLOSING,
                            aiohttp.WSMsgType.CLOSED,
                        ):
                            _LOGGER.warning("WebSocket closing/closed: %s", msg.data)
                            break

            except asyncio.CancelledError:
                _LOGGER.info("WebSocket connection cancelled by caller.")
                if ws and not ws.closed:
                    await ws.close()
                break

            except RainbirdAuthException as auth_err:
                _LOGGER.error(
                    "Fatal authentication error in WebSocket stream: %s", auth_err
                )
                if ws and not ws.closed:
                    await ws.close()
                raise

            except (
                aiohttp.ClientError,
                TimeoutError,
                ConnectionError,
                OSError,
            ) as e:
                _LOGGER.warning(
                    "WebSocket error encountered: %s. Retrying in %ss...", e, backoff
                )
                # If we get a 401 response status, force a token refresh next time
                if isinstance(e, aiohttp.ClientResponseError) and e.status == 401:
                    _LOGGER.warning(
                        "Received 401 response status. Forcing token refresh."
                    )
                    self._force_refresh_token = True

            # Reconnection backoff
            await asyncio.sleep(backoff)
            backoff = min(backoff * BACKOFF_FACTOR, max_backoff)
