"""Reolink Baichuan API"""

from __future__ import annotations

import asyncio
import logging
import ssl
from calendar import monthrange
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from inspect import getmembers
from math import ceil
from time import monotonic
from time import time as time_now
from typing import TYPE_CHECKING, Any, Coroutine, Literal, overload
from urllib.parse import urlsplit
from xml.etree import ElementTree as XML

from Cryptodome.Cipher import AES
from meteorjson import JSONDecodeError  # pylint: disable=no-name-in-module
from meteorjson import loads as json_loads  # pylint: disable=no-name-in-module

from ..const import (
    AI_DETECT_CONVERSION,
    MAX_COLOR_TEMP,
    MIN_COLOR_TEMP,
    NONE_WAKING_COMMANDS,
    RETRY_ATTEMPTS,
    TIMEOUT,
    UNKNOWN,
    YOLO_CONVERSION,
    YOLO_DETECT_TYPES,
    YOLO_DETECTS,
)
from ..enums import (
    ANTI_FLICKER_MAP,
    AntiFlickerEnum,
    BatteryEnum,
    BatteryModeIntEnum,
    BatteryModeStrEnum,
    ConnectionEnum,
    DayNightEnum,
    EncodingEnum,
    ExposureEnum,
    HardwiredChimeTypeEnum,
    SpotlightEventModeEnum,
)
from ..exceptions import (
    ApiError,
    CredentialsInvalidError,
    InvalidContentTypeError,
    InvalidParameterError,
    LoginAccountDeviceError,
    LoginError,
    NotSupportedError,
    ReolinkConnectionError,
    ReolinkError,
    ReolinkTimeoutError,
    ReolinkTimeoutSendACK,
    SubscriptionError,
    UnexpectedDataError,
)
from ..software_version import SoftwareVersion
from ..typings import VOD_file, VOD_search_status, VOD_trigger, cmd_list_type
from ..utils import (
    datetime_to_reolink_time,
    reolink_time_to_datetime,
    to_reolink_time_id,
)
from . import xmls
from .audio import TalkSession, bcmedia_adpcm_frame
from .media_decoder import MediaStream
from .tcp_protocol import BaichuanTcpConnection
from .udp_protocol import BaichuanUdpConnection
from .util import (
    AES_IV,
    DEFAULT_BC_PORT,
    HEADER_MAGIC,
    EncType,
    PortType,
    decrypt_baichuan,
    encrypt_baichuan,
    get_keys_from_xml,
    get_value_from_xml,
    http_cmd,
    md5_str_modern,
    pretty_xml,
    xml_time_range,
)
from .webhook_server import WebhookServer

if TYPE_CHECKING:
    from ..api import Host

_LOGGER = logging.getLogger(__name__)

KEEP_ALLIVE_INTERVAL = 30  # seconds
MIN_KEEP_ALLIVE_INTERVAL = 9  # seconds
BATTERY_CLOSE_TIME = 5  # seconds
WEBHOOK_TLS_CHECK_TIMEOUT = 5  # seconds
MAX_MESS_SIZE = 38000  # bytes, max size of message including header. If mess size exceeds 40.000, the connection is closed by the camera.
TALK_LEAD = 0.25  # seconds of audio kept buffered in the camera ahead of playback
TALK_MAX_IN_FLIGHT = 16  # unacknowledged talk audio frames before waiting on the camera
TALK_ACK_TIMEOUT = 5  # seconds
TALK_PLAYOUT_MARGIN = 1.5  # seconds, the camera plays about 1 s behind, resetting the session earlier cuts off the end

AI_DETECTS = {"people", "vehicle", "dog_cat", "state"}
SMART_AI = {
    "crossline": (527, 528),
    "intrusion": (529, 530),
    "loitering": (531, 532),
    "legacy": (549, 550),
    "loss": (551, 552),
}

TIME_STR_TO_INT_SEC = {
    "8 Seconds": 8,
    "15 Seconds": 15,
    "30 Seconds": 30,
    "45 Seconds": 45,
    "1 Minute": 60,
    "2 Minutes": 120,
    "5 Minutes": 300,
    "10 Minutes": 600,
    "30 Minutes": 1800,
    "45 Minutes": 2700,
    "60 Minutes": 3600,
}
TIME_INT_SEC_TO_STR = {v: k for k, v in TIME_STR_TO_INT_SEC.items()}

WHITELED_MODE_BC_TO_HTTP = {
    0: 0,
    1: 1,
    2: 2,
    3: 3,
    4: -4,  # Floodlight: the schedule_plus has number 4 and a unknown HTTP number
    5: 4,
    6: 5,
    7: -6,  # Floodlight: the auto_pir has number 7 and a unknown HTTP number
}
WHITELED_MODE_HTTP_TO_BC = {v: k for k, v in WHITELED_MODE_BC_TO_HTTP.items()}


class Baichuan:
    """Reolink Baichuan API class."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        http_api: Host,
        port: int = DEFAULT_BC_PORT,
        connection_type: ConnectionEnum = ConnectionEnum.unknown,
    ) -> None:
        self.http_api = http_api

        self._host: str = host
        self.port: int = port
        self._username: str = username
        self._password: str = password
        self._nonce: str | None = None
        self._account_device: bool = False
        self._user_hash: str | None = None
        self._password_hash: str | None = None
        self._aes_key: bytes | None = None
        self._log_once: set[str] = set()
        self._log_error: bool = True
        self.last_privacy_check: float = 0
        self.last_privacy_on: float = 0

        # TCP/UDP connection
        self._connection: BaichuanTcpConnection | BaichuanUdpConnection | None = None
        self.connection_type: ConnectionEnum = connection_type
        self._login_mutex = asyncio.Lock()
        self._loop = asyncio.get_event_loop()
        self._logged_in: bool = False
        self._login_sucess: bool = False
        self._last_login: float = 0
        self._first_login: bool = True
        self._mess_id = 0
        self._battery_close_task: asyncio.Task | None = None

        # Event subscription
        self._subscribed: bool = False
        self._webhook_subscribed: bool = False
        self._webhook_server: WebhookServer | None = None
        self._webhook_tls_1_2_refused: dict[str, bool] = {}
        self._events_active: bool = False
        self._keepalive_task: asyncio.Task | None = None
        self._keepalive_interval: float = KEEP_ALLIVE_INTERVAL
        self._time_keepalive_loop: float = 0
        self._time_reestablish: float = 0
        self._time_keepalive_increase: float = 0
        self._time_connection_lost: float = 0
        self._ext_callback: dict[int | None, dict[int | None, dict[str, Callable[[], None]]]] = {}

        # http_cmd functions, set by the http_cmd decorator
        self.cmd_funcs: dict[str, Callable] = {}
        for _name, func in getmembers(self, lambda o: hasattr(o, "http_cmds")):
            for cmd in func.http_cmds:
                self.cmd_funcs[cmd] = func

        # supported
        self.capabilities: dict[int | None, dict[int | None, set[str]]] = {}
        self._abilities: dict[int | None, dict[int | None, XML.Element]] = {}
        self._has_subStream: dict[int, bool] = {}

        # host states
        self._ports: dict[str, dict[str, int | bool | str]] = {}
        self._scenes: dict[int, str] = {}
        self._active_scene: int = -1
        self._day_night_state: dict[int, str] = {}
        self._dev_type: str = ""
        self._wired_power: bool = False
        self._new_firmware: int = 0
        self._upgrade_state: int | bool = False  # online upgrade progress in %, False = not in progress

        # channel states
        self._channel_online: dict[int, bool] = {}
        self._dev_info: dict[int | None, dict[str, str]] = {}
        self._network_info: dict[int | None, dict[str, str]] = {}
        self._wifi_connection: dict[int, bool] = {}
        self._work_mode_battery: dict[int, str] = {}
        self._work_mode_battery_list: dict[int, list[str]] = {}
        self._work_mode_powered: dict[int, str] = {}
        self._work_mode_powered_list: dict[int, list[str]] = {}
        self._ptz_running: dict[int, bool] = {}
        self._ptz_position: dict[int, dict[str, str]] = {}
        self._ptz_patrol_cruising: dict[int, dict[int | None, bool | None]] = {}  # channel -> sub_channel (None if no sub_channel) -> cruising
        self._lens_type: dict[int, dict[int | None, str]] = {}  # channel -> sub_channel -> lens type
        self._privacy_mode: dict[int, bool] = {}
        self._ai_detect: dict[tuple[int, int | None], dict[str, dict[int, dict[str, Any]]]] = {}
        self._tamper_states: dict[int, bool] = {}
        self._tamper_enabled: dict[int, bool] = {}
        self._hardwired_chime_settings: dict[int, dict[str, str | int]] = {}
        self._ir_brightness: dict[int, int] = {}
        self._cry_sensitivity: dict[int, int] = {}
        self._pre_record_state: dict[int, dict] = {}
        self._siren_state: dict[int, bool] = {}
        self._siren_play_time: dict[int | None, float] = {}
        self._noise_reduction: dict[int, int] = {}
        self._talk_ability: dict[int, dict[str, Any]] = {}
        self._talk_sessions: dict[int, TalkSession] = {}
        self._ai_yolo_600: dict[int, dict[str, bool]] = {}
        self._ai_yolo_696: dict[int, dict[str, bool]] = {}
        self._ai_yolo_sub_type: dict[int, dict[str, str | None]] = {}
        self._rule_ids: set[int] = set()
        self._rules: dict[int, dict[int, dict[str, Any]]] = {}
        self._io_inputs: dict[int | None, list[int]] = {}
        self._io_outputs: dict[int | None, list[int]] = {}
        self._io_input: dict[int | None, dict[int, bool]] = {}

        # payloads
        self._payload_lock: dict[tuple[int, int | None], asyncio.Lock] = {}  # one payload request at a time per (cmd_id, ch_id), ch_id None for the whole device
        self._payload_queue: dict[tuple[int, int], asyncio.Queue[bytes]] = {}  # received payload chunks per (cmd_id, full_mess_id), an empty chunk marks the end

    async def _connect_if_needed(self):
        """Initialize the protocol and make the connection if needed."""
        if self._connection is None or self.connection_type == ConnectionEnum.unknown:
            if self.connection_type in {ConnectionEnum.udp, ConnectionEnum.udp_tcp}:
                self._connection = BaichuanUdpConnection(self._host, 0, self._push_callback, self._close_callback, uid=self.http_api.uid)
            elif self.connection_type == ConnectionEnum.tcp:
                self._connection = BaichuanTcpConnection(self._host, self.port, self._push_callback, self._close_callback)
            elif self.connection_type == ConnectionEnum.unknown:
                await self._connect_find_type()
            else:
                raise ReolinkConnectionError(f"Baichuan host {self._host}: invalid connection type '{self.connection_type}'")
        await self._connection.connect()

    async def _connect_find_type(self) -> None:
        """Open a TCP and a UDP connection concurrently, the first connection that succeeds is used"""
        if self.connection_type != ConnectionEnum.unknown:
            raise ReolinkConnectionError(f"Baichuan host {self._host}: _connect_find_type should only be used with {ConnectionEnum.unknown}")

        tcp_con = BaichuanTcpConnection(self._host, self.port, self._push_callback, self._close_callback)
        udp_con = BaichuanUdpConnection(self._host, 0, self._push_callback, self._close_callback, uid=self.http_api.uid)
        tasks: dict[asyncio.Task, BaichuanTcpConnection | BaichuanUdpConnection] = {
            self._loop.create_task(tcp_con.connect()): tcp_con,
            self._loop.create_task(udp_con.connect()): udp_con,
        }

        error: ReolinkError | None = None
        try:
            pending = set(tasks)
            while pending and self.connection_type == ConnectionEnum.unknown:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    try:
                        task.result()
                    except ReolinkError as err:
                        if pending or len(done) > 1:  # last error gets thrown
                            _LOGGER.debug("%s, %s connection failed", err, tasks[task].con_type.value.upper())
                        if not isinstance(error, LoginAccountDeviceError):
                            error = err  # keep the more informative account device error
                        continue
                    if self.connection_type == ConnectionEnum.unknown:
                        self._connection = tasks[task]
                        self.connection_type = self._connection.con_type
        finally:
            for task, con in tasks.items():
                if con is self._connection:
                    continue
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)  # wait for the cancelation
                # close the unused (possibly partially opened) connection in the background
                self._loop.create_task(con.drop_connection())

        if self.connection_type == ConnectionEnum.unknown:
            if TYPE_CHECKING:
                assert error is not None
            raise error

        _LOGGER.debug("Baichuan host %s: using %s connection", self._host, self.connection_type.value.upper())

    async def send(
        self,
        cmd_id: int,
        channel: int | None = None,
        sub_channel: int | None = None,
        body: str | XML.Element = "",
        extension: str = "",
        payload: bytes = b"",
        enc_type: EncType = EncType.AES,
        message_class: str = "1464",
        ch_id: int | None = None,
        mess_id: int | None = None,
        retry: int = RETRY_ATTEMPTS,
    ) -> str:
        """Generic baichuan send method."""
        retry = retry - 1

        if not self._logged_in and cmd_id > 2:
            # not logged in and requesting a non login/logout cmd, first login
            await self.login()

        # ch_id: 0/251 = push, 1-100 = channel, 250 = host
        if ch_id is None:
            if channel is None:
                ch_id = 250
            else:
                ch_id = channel + 1

        ext = extension  # do not overwrite the original arguments for retries
        if channel is not None:
            if extension:
                raise InvalidParameterError(f"Baichuan host {self._host}: cannot specify both channel and extension")
            if sub_channel is not None:
                ext = xmls.SUB_CHANNEL_EXTENSION_XML.format(channel=channel, sub_channel=sub_channel)
            else:
                ext = xmls.CHANNEL_EXTENSION_XML.format(channel=channel)

        if isinstance(body, XML.Element):
            body = XML.tostring(body, encoding="unicode", xml_declaration=True)

        body_bytes = body.encode("utf8")
        ext_bytes = ext.encode("utf8")
        ext_len = len(ext_bytes)
        mess_len = ext_len + len(body_bytes) + len(payload)
        payload_offset = ext_len
        if mess_id is None:
            self._mess_id = (self._mess_id + 1) % 16777216
        else:
            self._mess_id = mess_id

        cmd_id_bytes = (cmd_id).to_bytes(4, byteorder="little")
        mess_len_bytes = (mess_len).to_bytes(4, byteorder="little")
        mess_id_bytes = (ch_id).to_bytes(1, byteorder="little") + (self._mess_id).to_bytes(3, byteorder="little")
        full_mess_id = int.from_bytes(mess_id_bytes, byteorder="little")
        payload_offset_bytes = (payload_offset).to_bytes(4, byteorder="little")

        if message_class == "1465":
            encrypt = "12dc"
            header = bytes.fromhex(HEADER_MAGIC) + cmd_id_bytes + mess_len_bytes + mess_id_bytes + bytes.fromhex(encrypt + message_class)
        elif message_class == "1464":
            status_code = "0000"
            header = bytes.fromhex(HEADER_MAGIC) + cmd_id_bytes + mess_len_bytes + mess_id_bytes + bytes.fromhex(status_code + message_class) + payload_offset_bytes
        else:
            raise InvalidParameterError(f"Baichuan host {self._host}: invalid param message_class '{message_class}'")

        if len(header) + mess_len > MAX_MESS_SIZE:
            raise InvalidParameterError(f"Baichuan host {self._host}: cmd_id {cmd_id} message size {len(header) + mess_len} exceeds the maximum of {MAX_MESS_SIZE} bytes")

        enc_body_bytes = b""
        if payload and message_class != "1464":
            raise InvalidParameterError(f"Baichuan host {self._host}: a binary payload requires message_class '1464'")
        if mess_len > 0:
            if enc_type == EncType.BC:
                enc_body_bytes = encrypt_baichuan(ext_bytes, ch_id) + encrypt_baichuan(body_bytes, ch_id)  # enc_offset = ch_id
            elif enc_type == EncType.AES:
                enc_body_bytes = self._aes_encrypt(ext_bytes) + self._aes_encrypt(body_bytes)
            else:
                raise InvalidParameterError(f"Baichuan host {self._host}: invalid param enc_type '{enc_type}'")
            enc_body_bytes += payload

        # send message
        try:
            await self._connect_if_needed()
        except (ReolinkTimeoutError, ReolinkConnectionError) as err:
            if retry <= 0 or cmd_id == 2:
                raise
            _LOGGER.debug("%s, trying again", err)
            return await self.send(cmd_id, channel, sub_channel, body, extension, payload, enc_type, message_class, ch_id, mess_id, retry)
        if TYPE_CHECKING:
            assert self._connection is not None

        log_mess = ""
        if _LOGGER.isEnabledFor(logging.DEBUG):
            if mess_len > 0:
                ext_entr = "\n" if ext and body else ""
                payload_str = f" with payload length {len(payload)}" if payload else ""
                log_mess = (
                    f"Baichuan host {self._host}: writing cmd_id {cmd_id}{payload_str}, body:\n{self._style_hide_password(ext) + ext_entr + self._style_hide_password(body)}"
                )
            else:
                log_mess = f"Baichuan host {self._host}: writing cmd_id {cmd_id}, without body"

        try:
            data, len_header, rec_payload = await self._connection.send(header + enc_body_bytes, cmd_id, full_mess_id, channel, log_mess)
        except ApiError as err:
            if retry <= 0 or err.rspCode != 400 or cmd_id == 2:
                raise err
            _LOGGER.debug("%s, trying again in 1.5 s", str(err))
            await asyncio.sleep(1.5)  # give the battery cam time to wake
            return await self.send(cmd_id, channel, sub_channel, body, extension, payload, enc_type, message_class, ch_id, mess_id, retry)
        except (ReolinkTimeoutError, ReolinkConnectionError) as err:
            if retry <= 0 or cmd_id == 2:
                raise
            _LOGGER.debug("%s, trying again", err)
            return await self.send(cmd_id, channel, sub_channel, body, extension, payload, enc_type, message_class, ch_id, mess_id, retry)

        # check full message id
        rec_mess_id = int.from_bytes(data[12:16], byteorder="little")
        if full_mess_id != rec_mess_id:
            err_str = f"Baichuan host {self._host}: message id error for cmd_id {cmd_id}, send mess_id {full_mess_id} received mess_id {rec_mess_id}"
            if retry <= 0:
                raise UnexpectedDataError(err_str)
            _LOGGER.debug("%s, trying again", str(err_str))
            return await self.send(cmd_id, channel, sub_channel, body, extension, payload, enc_type, message_class, ch_id, mess_id, retry)

        # decryption
        rec_body = self._decrypt(data, len_header, cmd_id, enc_type)

        if _LOGGER.isEnabledFor(logging.DEBUG):
            ch_str = f" ch {channel}" if channel is not None else ""
            payload_str = f" with payload length {len(rec_payload)}" if len(rec_payload) > 0 else ""
            if len(rec_body) > 0:
                _LOGGER.debug("Baichuan host %s: received cmd_id %s%s%s:\n%s", self._host, cmd_id, ch_str, payload_str, self._style_hide_password(rec_body))
            else:
                _LOGGER.debug("Baichuan host %s: received cmd_id %s%s status 200:OK without body%s", self._host, cmd_id, ch_str, payload_str)

        return rec_body

    async def send_payload(
        self,
        cmd_id: int,
        channel: int | None = None,
        body: str = "",
        extension: str = "",
    ) -> tuple[str, bytes]:
        """Generic send method which expects a binary payload as return."""
        responses: list[str] = []
        payload: list[bytes] = []
        async for chunk in self.send_payload_stream(cmd_id, channel, body, extension, on_response=responses.append):
            payload.append(chunk)
        return (responses[0], b"".join(payload))

    async def send_payload_stream(
        self,
        cmd_id: int,
        channel: int | None = None,
        body: str = "",
        extension: str = "",
        on_response: Callable[[str], None] | None = None,
        stop_cmd_id: int | None = None,
        lock_per_device: bool = False,
    ) -> AsyncGenerator[bytes, None]:
        """
        Generic send method which yields the binary payload in chunks while it is being received.
        stop_cmd_id is send to the camera to abort the payload if the consumer stops before the end of the payload.
        on_response is called with the body of the response to the command, before the payload is received.
        lock_per_device allows only one payload of this cmd_id at a time for the whole device instead of per channel.
        """
        mess_id = (self._mess_id + 1) % 16777216
        self._mess_id = mess_id

        # ch_id: 0/251 = push, 1-100 = channel, 250 = host
        if channel is None:
            ch_id = 250
        else:
            ch_id = channel + 1

        full_mess_id = (mess_id << 8) + ch_id

        # protect the camera from sending multiple payloads of the same cmd_id simultaneously on the same channel (or device)
        lock = self._payload_lock.setdefault((cmd_id, None if lock_per_device else ch_id), asyncio.Lock())
        try:
            async with asyncio.timeout(TIMEOUT):
                await lock.acquire()
        except asyncio.TimeoutError as err:
            raise ReolinkError(
                f"Baichuan host {self._host}: timeout waiting for the previous cmd_id {cmd_id} payload request of channel {channel} to finish, "
                "cannot receive multiple payloads simultaneously"
            ) from err
        payload_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._payload_queue[(cmd_id, full_mess_id)] = payload_queue

        finished = False
        try:
            # send the cmd_id
            try:
                rec_body = await self.send(cmd_id=cmd_id, channel=channel, body=body, extension=extension, mess_id=mess_id)
            except ReolinkError:
                finished = True  # the camera did not start sending the payload
                raise
            # set the received body
            if on_response is not None:
                on_response(rec_body)
            # stream the payload
            while True:
                try:
                    async with asyncio.timeout(TIMEOUT):
                        chunk = await payload_queue.get()
                except asyncio.TimeoutError as err:
                    raise ReolinkTimeoutError(f"Baichuan host {self._host}: Timeout error waiting on payload for cmd_id {cmd_id} channel {channel}") from err
                if not chunk:
                    finished = True
                    return  # end of the payload, only when sending a empty chunk b""
                yield chunk
        except asyncio.CancelledError:
            _LOGGER.debug("Baichuan host %s: cmd_id %s channel %s mess_id %s got cancelled", self._host, cmd_id, channel, full_mess_id)
            raise
        finally:
            # also runs when the consumer stops early or is cancelled
            self._payload_queue.pop((cmd_id, full_mess_id), None)  # drop remaining chunks of this payload
            if not finished and stop_cmd_id is not None:
                # do not await in the finally, that would delay cancellation
                self._loop.create_task(self._stop_payload_stream(stop_cmd_id, channel, lock))
            else:
                lock.release()  # allow the next payload request of this cmd_id on this channel

    async def _stop_payload_stream(self, stop_cmd_id: int, channel: int | None, lock: asyncio.Lock) -> None:
        """Abort a streamed payload and release the lock for the next payload request afterwards"""
        try:
            await self.send(cmd_id=stop_cmd_id, channel=channel)
        except ReolinkError as err:
            _LOGGER.debug("Baichuan host %s: failed to abort payload with cmd_id %s channel %s: %s", self._host, stop_cmd_id, channel, err)
        finally:
            lock.release()  # allow the next payload request of this cmd_id on this channel

    async def send_binary(self, cmd_id: int, channel: int, payload: bytes, full_mess_id: int) -> None:
        """Send a binary payload without waiting on the reply.

        Only the extension XML is encrypted, the binary payload is sent as-is.
        Used to stream two-way audio frames (cmd_id 202), which the camera
        acknowledges asynchronously using the same message id.
        """
        ext = self._aes_encrypt(xmls.BINARY_EXTENSION_XML.format(channel=channel).encode("utf8"))
        header = (
            bytes.fromhex(HEADER_MAGIC)
            + cmd_id.to_bytes(4, byteorder="little")
            + (len(ext) + len(payload)).to_bytes(4, byteorder="little")
            + full_mess_id.to_bytes(4, byteorder="little")
            + bytes.fromhex("00001464")
            + len(ext).to_bytes(4, byteorder="little")
        )
        await self._connect_if_needed()
        if TYPE_CHECKING:
            assert self._connection is not None
        await self._connection.send_without_wait(header + ext + payload, cmd_id)

    def _aes_encrypt(self, body: bytes) -> bytes:
        """Encrypt a message using AES encryption"""
        if not body:
            return b""
        if self._aes_key is None:
            raise InvalidParameterError(f"Baichuan host {self._host}: first login before using AES encryption")

        cipher = AES.new(key=self._aes_key, mode=AES.MODE_CFB, iv=AES_IV, segment_size=128)
        return cipher.encrypt(body)

    @overload
    def _aes_decrypt(self, data: bytes, header: bytes) -> str: ...
    @overload
    def _aes_decrypt(self, data: bytes, header: bytes, decode: Literal[True]) -> str: ...
    @overload
    def _aes_decrypt(self, data: bytes, header: bytes, decode: Literal[False]) -> bytes: ...

    def _aes_decrypt(self, data: bytes, header: bytes, decode: bool = True) -> str | bytes:
        """Decrypt a message using AES decryption"""
        if self._aes_key is None:
            raise InvalidParameterError(f"Baichuan host {self._host}: first login before using AES decryption, header: {header.hex()}")

        cipher = AES.new(key=self._aes_key, mode=AES.MODE_CFB, iv=AES_IV, segment_size=128)
        decrypted = cipher.decrypt(data)
        if not decode:
            return decrypted
        return decrypted.decode("utf8")

    def _decrypt(self, data: bytes, len_header: int, cmd_id: int, enc_type: EncType = EncType.AES) -> str:
        """Figure out the encryption method and decrypt the message"""
        rec_enc_offset = int.from_bytes(data[12:13], byteorder="little")  # enc_offset = ch_id
        rec_enc_type = data[16:18].hex()
        enc_body = data[len_header::]
        header = data[0:len_header]

        rec_body = ""
        if len(enc_body) == 0:
            return rec_body

        # decryption
        if (len_header == 20 and rec_enc_type in ["01dd", "12dd"]) or enc_type == EncType.BC:
            # Baichuan Encryption
            rec_body = decrypt_baichuan(enc_body, rec_enc_offset)
            enc_type = EncType.BC
        elif (len_header == 20 and rec_enc_type in ["02dd", "03dd"]) or (len_header == 24 and enc_type == EncType.AES):
            # AES Encryption
            try:
                rec_body = self._aes_decrypt(enc_body, header)
            except UnicodeDecodeError as err:
                _LOGGER.debug("Baichuan host %s: AES decryption failed for cmd_id %s with UnicodeDecodeError: %s, trying Baichuan decryption", self._host, cmd_id, err)
        elif rec_enc_type == "00dd":  # Unencrypted
            rec_body = enc_body.decode("utf8")
        else:
            raise InvalidContentTypeError(f"Baichuan host {self._host}: received unknown encryption type '{rec_enc_type}', data: {data.hex()}")

        # check if decryption suceeded
        if not rec_body.startswith("<?xml"):
            if rec_enc_type == "00dd":
                rec_body = enc_body.decode("utf8")
            if not rec_body.startswith("<?xml") and enc_type != EncType.BC:
                rec_body = decrypt_baichuan(enc_body, rec_enc_offset)
            if not rec_body.startswith("<?xml"):
                raise UnexpectedDataError(
                    f"Baichuan host {self._host}: unable to decrypt message with cmd_id {cmd_id}, "
                    f"header '{header.hex()}', decrypted data startswith '{rec_body[0:5]}', "
                    f"encrypted data startswith '{enc_body[0:5].hex()}' instead of '<?xml'"
                )

        return rec_body

    def _hide_password(self, content: str | bytes | dict | list) -> str:
        """Redact sensitive informtation from the logs"""
        redacted = str(content)
        if self._password:
            redacted = redacted.replace(self._password, "<password>")
        if self._nonce:
            redacted = redacted.replace(self._nonce, "<nonce>")
        if self._user_hash:
            redacted = redacted.replace(self._user_hash, "<user_md5_hash>")
        if self._password_hash:
            redacted = redacted.replace(self._password_hash, "<password_md5_hash>")
        return redacted

    def _style_hide_password(self, content: str | bytes | dict | list) -> str:
        """Style the XML and redact sensitive informtation from the logs"""
        if isinstance(content, str):
            content = pretty_xml(content)
        return self._hide_password(content)

    def _push_callback(self, cmd_id: int, data: bytes, len_header: int, payload: bytes) -> None:
        """Callback to parse a received message that was pushed"""
        payload_len = len(payload)
        mess_id: int = int.from_bytes(data[12:16], byteorder="little")

        if cmd_id == 202:  # two-way audio frame acknowledgement
            for session in self._talk_sessions.values():
                if session.full_mess_id == mess_id:
                    session.acknowledge()
            return

        payload_offset = int.from_bytes(data[20:24], byteorder="little") if len_header == 24 else None
        payload_queue = self._payload_queue.get((cmd_id, mess_id))

        if mess_id == 0 and self._payload_queue and payload_queue is None:
            # some cameras (Argus PT) send the payload messages with mess_id 0 instead of the mess_id of the request,
            # only match if there is exactly one pending payload request for this cmd_id
            queues = [queue for (queue_cmd_id, _), queue in self._payload_queue.items() if queue_cmd_id == cmd_id]
            if len(queues) == 1:
                payload_queue = queues[0]

        if payload_queue is not None and payload_offset == 0 and len(data) > len_header:
            # unencrypted payload stream without extension (payload offset 0 in the header)
            rec_body = ""
            payload = data[len_header:]
            payload_len = len(payload)
        else:
            # decryption
            try:
                rec_body = self._decrypt(data, len_header, cmd_id)
                if payload_len != 0 and rec_body:
                    encryptLen = get_value_from_xml(rec_body.lower(), "encryptlen", int)
                    if encryptLen is not None:
                        payload = self._aes_decrypt(payload[0:encryptLen], b"", decode=False) + payload[encryptLen::]
            except (ReolinkError, UnicodeDecodeError) as err:
                _LOGGER.debug("Baichuan host %s: failed to decrypt cmd_id %s: %s", self._host, cmd_id, err)
                return

        if _LOGGER.isEnabledFor(logging.DEBUG):
            if payload_queue is not None:
                end_str = "" if payload_len else ", end of payload"
                _LOGGER.debug("Baichuan host %s: received cmd_id %s mess_id %s payload of %s bytes%s", self._host, cmd_id, mess_id, payload_len, end_str)
            elif len(rec_body) == 0:
                if payload_len != 0:
                    _LOGGER.debug("Baichuan host %s: received push cmd_id %s without body but with %s bytes payload without payload_queue", self._host, cmd_id, payload_len)
                elif cmd_id != 234:  # UDP heartbeat is logged elsewhere
                    _LOGGER.debug("Baichuan host %s: received push cmd_id %s without body", self._host, cmd_id)
            else:
                payload_str = ""
                if payload_len != 0:
                    payload_str = f" mess_id {mess_id} with payload length {payload_len} without payload_queue"
                _LOGGER.debug("Baichuan host %s: received push cmd_id %s%s:\n%s", self._host, cmd_id, payload_str, self._style_hide_password(rec_body))

        if payload_queue is not None:
            payload_queue.put_nowait(payload)  # an empty payload marks the end
            return

        if len(rec_body) == 0:
            if cmd_id == 234 and payload_len == 0 and self._connection is not None:  # UDP heartbeat
                self._connection.send_heartbeat_response(mess_id)
            return

        self._parse_xml(cmd_id, rec_body, mess_id=mess_id)

    def webhook_push_callback(self, data: bytes) -> None:
        """Callback to parse a received message that was pushed through the webhook"""
        try:
            text = data.decode("utf-8")
        except Exception as err:
            _LOGGER.debug("Baichuan host %s: error during decoding webhook data: %s", self._host, err)
            return

        try:
            mess: dict[str, Any] = json_loads(text)
        except JSONDecodeError as err:
            _LOGGER.debug("Baichuan host %s: error during decoding webhook json data:\n%s\n%s", self._host, text, err)
            return

        uid: str = mess.get("uid", "")
        cmd_id: int | None = mess.get("cmd")
        xml: str | None = mess.get("xml")
        ext_xml: str = mess.get("ext_xml", "")

        if uid != self.http_api.uid:
            if not uid:
                _LOGGER.debug("Baichuan host %s: received webhook push with malformed data:\n%s", self._host, mess)
                return
            _LOGGER.debug("Baichuan host %s: received webhook push with uid %s which does not match device uid %s", self._host, uid, self.http_api.uid)
            return

        if cmd_id is None or xml is None:
            event_data: dict[str, str] = mess.get("data", {})
            if not event_data:
                _LOGGER.debug("Baichuan host %s: received webhook push with malformed data:\n%s", self._host, mess)
                return
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug("Baichuan host %s: received webhook push event:\n%s", self._host, self._hide_password(event_data))
            self._parse_event(event_data)
            return

        if _LOGGER.isEnabledFor(logging.DEBUG):
            ext_str = ""
            if ext_xml:
                ext_str = f", ext_xml:\n{self._hide_password(ext_xml)}\n\nxml"
            _LOGGER.debug("Baichuan host %s: received webhook push cmd_id %s%s:\n%s", self._host, cmd_id, ext_str, self._hide_password(xml))

        self._parse_xml(cmd_id, xml)

    def _close_callback(self, con_type: ConnectionEnum) -> None:
        """Callback for when the connection is closed"""
        if self._connection is not None and con_type != self._connection.con_type:  # self.connection_type may change to indicate better connection next time
            _LOGGER.debug("Baichuan host %s: closed unused %s connection", self._host, con_type.value.upper())
            return

        self._logged_in = False
        if self._webhook_subscribed or self.http_api.is_battery:
            return

        events_active = self._events_active
        self._events_active = False
        if self._subscribed:
            now = time_now()
            if not events_active:  # Their was no proper connection, or close_callback is beeing called multiple times
                self._time_connection_lost = now
                _LOGGER.debug("Baichuan host %s: disconnected while event subscription was not active", self._host)
                return
            if self.http_api._updating:
                _LOGGER.debug("Baichuan host %s: lost event subscription during firmware reboot", self._host)
                return
            if self._connection is not None:
                time_since_recv = now - self._connection.time_recv
            else:
                time_since_recv = 0
            if now - self._time_reestablish > 60:  # limit the amount of reconnects to prevent fast loops
                self._time_reestablish = now
                self._loop.create_task(self._reestablish_connection(time_since_recv))
                return

            self._time_connection_lost = now
            _LOGGER.error("Baichuan host %s: lost event subscription after %.2f s, last reestablish %.2f s ago", self._host, time_since_recv, now - self._time_reestablish)

    async def _reestablish_connection(self, time_since_recv: float) -> None:
        """Try to reestablish the connection after a connection is closed"""
        time_start = time_now()
        try:
            await self.send(cmd_id=31, ch_id=251)  # Subscribe to events
        except Exception as err:
            _LOGGER.error("Baichuan host %s: lost event subscription after %.2f s and failed to reestablished connection", self._host, time_since_recv)
            _LOGGER.debug("Baichuan host %s: failed to reestablished connection: %s", self._host, str(err))
            self._time_connection_lost = time_start
        else:
            _LOGGER.debug("Baichuan host %s: lost event subscription after %.2f s, but reestablished connection immediately", self._host, time_since_recv)
            if time_now() - time_start < 5:
                origianal_keepalive = self._keepalive_interval
                self._keepalive_interval = max(MIN_KEEP_ALLIVE_INTERVAL, min(time_since_recv - 2, self._keepalive_interval - 1))
                _LOGGER.debug("Baichuan host %s: reducing keepalive interval from %.2f to %.2f s", self._host, origianal_keepalive, self._keepalive_interval)

    def _get_channel_from_xml_element(self, xml_element: XML.Element, key: str = "channelId", check: bool = True) -> int | None:
        channel = get_value_from_xml(xml_element, key, int)
        if check and channel not in self.http_api._stream_channels and channel not in self.http_api._channels:
            return None
        return channel

    def _get_sub_channel_from_xml_element(
        self, xml_element: XML.Element, key: str = "channelId", sub_key: str = "subChannel", check: bool = True
    ) -> tuple[int | None, int | None]:
        channel = self._get_channel_from_xml_element(xml_element, key, check)
        sub_ch = get_value_from_xml(xml_element, sub_key, int)
        if check and (channel is None or sub_ch not in self.http_api.sub_channels(channel)):
            return (channel, None)
        return (channel, sub_ch)

    def _uid_xml(self, channel: int, cmd: str) -> str:
        """Return the uid xml element of a channel, empty when the UID is unknown (kit cameras connected to a NVR without UID)"""
        uid = self.http_api.camera_uid(channel).split("_")[0]
        if uid == UNKNOWN:
            _LOGGER.debug("Baichuan host %s: %s: UID of channel %s unknown, sending request without UID", self._host, cmd, channel)
            return ""
        return f"\n<uid>{uid}</uid>"

    async def _get_nonce(self, retry: int = RETRY_ATTEMPTS) -> str:
        """Get the nonce needed for the modern login"""
        retry = retry - 1
        self._nonce = None
        self._account_device = False

        # First connect, it may already provide the nonce
        try:
            await self._connect_if_needed()
        except (ReolinkTimeoutError, ReolinkConnectionError) as err:
            if retry <= 0:
                raise
            _LOGGER.debug("%s, trying again", err)
            return await self._get_nonce(retry)
        if self._connection is not None:
            self._nonce = self._connection.nonce
            self._account_device = self._connection.account_device

        if self._nonce is None:
            # send only a header to receive the nonce (alternatively use legacy login)
            mess = await self.send(cmd_id=1, enc_type=EncType.BC, message_class="1465")
            if get_value_from_xml(mess, "sigVer") == "v3":
                self._account_device = True  # login may be blocked, LoginAccountDeviceError is raised if login fails
            self._nonce = get_value_from_xml(mess, "nonce")
            if self._nonce is None:
                if self._account_device:
                    raise self._account_device_error()
                raise UnexpectedDataError(f"Baichuan host {self._host}: could not find nonce in response:\n{mess}")

        aes_key_str = md5_str_modern(f"{self._nonce}-{self._password}")[0:16]
        self._aes_key = aes_key_str.encode("utf8")

        return self._nonce

    def _account_device_error(self) -> LoginAccountDeviceError:
        return LoginAccountDeviceError(
            f"Baichuan host {self._host}: is setup as 'account device' which blocks local login, "
            "please switch the device back to a 'local device' by resetting it, for more instructions see "
            "https://support.reolink.com/articles/61043321354265-Introduction-to-Reolink-Local-Device-and-Account-Device/"
        )

    async def _send_and_parse(self, cmd_id: int, channel: int | None = None, sub_channel: int | None = None) -> None:
        """Send the command and parse the response"""
        rec_body = await self.send(cmd_id=cmd_id, channel=channel, sub_channel=sub_channel)
        mess_id = channel + 1 if channel is not None else None
        self._parse_xml(cmd_id, rec_body, mess_id=mess_id, sub_channel=sub_channel)

    def _parse_xml(self, cmd_id: int, xml: str, mess_id: int | None = None, sub_channel: int | None = None) -> None:
        """parce received xml"""
        root = XML.fromstring(xml)

        state: Any
        channels: set[int | None] = {None}
        cmd_ids: set[int | None] = {None, cmd_id}
        if cmd_id in {26, 78}:
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)

            if (VideoInput := root.find(".//VideoInput")) is not None:
                data = get_keys_from_xml(
                    VideoInput,
                    {
                        "bright": ("bright", int),
                        "contrast": ("contrast", int),
                        "saturation": ("saturation", int),
                        "hue": ("hue", str),
                        "sharpen": ("sharpen", int),
                    },
                )
                self.http_api._image_settings.setdefault(channel, {}).setdefault("Image", {}).update(data)

            isp = self.http_api._isp_settings.setdefault(channel, {})
            if (DayNight := root.find(".//DayNight")) is not None:
                value = get_value_from_xml(DayNight, "mode")
                if value is not None:
                    value = value.replace("And", "&")
                    value = value[0].upper() + value[1:]
                    isp["dayNight"] = DayNightEnum(value).value

            if (PowerLineFrequency := root.find(".//PowerLineFrequency")) is not None:
                data = get_keys_from_xml(PowerLineFrequency, {"mode": ("mode", str), "enable": ("enable", int)})
                if data.get("enable", 0) == 1:
                    value = ANTI_FLICKER_MAP.get(data.get("mode", "off"), "Off")
                    isp["antiFlicker"] = AntiFlickerEnum(value).value
                else:
                    isp["antiFlicker"] = AntiFlickerEnum.off.value

            data = get_keys_from_xml(root, {"hdrSwitch": ("hdr", int), "binning_mode": ("binningMode", int)})
            data["channel"] = channel
            exposure = get_value_from_xml(root, "InputAdvanceCfg/Exposure/mode", str, recursive=False)
            for val in ExposureEnum:
                if val.value.lower() == exposure:  # ensure the proper upper-case
                    data["exposure"] = val.value
            isp.update(data)

        elif cmd_id == 33:  # Motion/AI/Visitor/Tamper event | DayNightEvent
            for event_list in root:
                for event in event_list:
                    channel, sub_ch = self._get_sub_channel_from_xml_element(event)
                    if channel is None:
                        continue
                    channels.add(channel)

                    if event.tag == "AlarmEvent":
                        states = get_value_from_xml(event, "status")
                        ai_types = get_value_from_xml(event, "AItype")
                        if not self._events_active and self._subscribed:
                            self._events_active = True

                        sub_str = f" sub channel {sub_ch}" if sub_ch is not None else ""
                        motion_state = False
                        if states is not None:
                            motion_state = "MD" in states
                            visitor_state = "visitor" in states
                            tamper_state = "tamper" in states
                            if _LOGGER.isEnabledFor(logging.DEBUG):
                                if motion_state != self.http_api._motion_detection_states.get((channel, sub_ch), motion_state):
                                    _LOGGER.debug("Reolink %s TCP event channel %s%s, motion: %s", self.http_api.nvr_name, channel, sub_str, motion_state)
                                if visitor_state != self.http_api._visitor_states.get(channel, visitor_state):
                                    _LOGGER.debug("Reolink %s TCP event channel %s, visitor: %s", self.http_api.nvr_name, channel, visitor_state)
                                if tamper_state != self._tamper_states.get(channel, False):
                                    _LOGGER.debug("Reolink %s TCP event channel %s, tamper: %s", self.http_api.nvr_name, channel, tamper_state)
                            self.http_api._motion_detection_states[(channel, sub_ch)] = motion_state
                            self.http_api._visitor_states[channel] = visitor_state
                            self._tamper_states[channel] = tamper_state

                        if ai_types is not None:
                            ai_states = self.http_api._ai_detection_states.get((channel, sub_ch), {})
                            for ai_type_key in ai_states:
                                ai_state = ai_type_key in ai_types
                                if ai_state != ai_states[ai_type_key]:
                                    _LOGGER.debug("Reolink %s TCP event channel %s%s, %s: %s", self.http_api.nvr_name, channel, sub_str, ai_type_key, ai_state)
                                ai_states[ai_type_key] = ai_state

                            if sub_ch is not None:
                                # the channel as a whole has an AI detection if any of its sub channels has that AI detection
                                ch_ai_states = self.http_api._ai_detection_states.get((channel, None), {})
                                for ai_type_key in ch_ai_states:
                                    ch_ai_states[ai_type_key] = any(
                                        self.http_api._ai_detection_states.get((channel, sub), {}).get(ai_type_key, False)
                                        for sub in self.http_api.sub_channels(channel)
                                        if sub is not None
                                    )

                            if not motion_state:
                                self.http_api._motion_detection_states[(channel, sub_ch)] = "other" in ai_types

                            ai_type_list = ai_types.split(",")
                            for ai_type in ai_type_list:
                                if ai_type in ("none", "other"):
                                    continue
                                if ai_type not in ai_states and f"TCP_event_unknown_{ai_type}" not in self._log_once:
                                    self._log_once.add(f"TCP_event_unknown_{ai_type}")
                                    _LOGGER.warning("Reolink %s TCP event channel %s%s, received unknown event %s", self.http_api.nvr_name, channel, sub_str, ai_type)

                        if sub_ch is not None:
                            # the channel as a whole has motion if any of its sub channels has motion
                            self.http_api._motion_detection_states[(channel, None)] = any(
                                self.http_api._motion_detection_states.get((channel, sub), False) for sub in self.http_api.sub_channels(channel) if sub is not None
                            )

                        # reset all smart AI events to False
                        for smart_type_dict in self._ai_detect.get((channel, sub_ch), {}).values():
                            for smart_ai_dict in smart_type_dict.values():
                                ai_type_set = AI_DETECTS.intersection(smart_ai_dict)
                                for ai_type in ai_type_set:
                                    smart_ai_dict[ai_type] = False
                        # set all detected smart AI events to True
                        smart_list = event.find("smartAiTypeList")
                        if smart_list is not None:
                            for smart_ai in smart_list.findall(".//smartAiType"):
                                smart_type = get_value_from_xml(smart_ai, "type")
                                if smart_type is None:
                                    continue
                                smart_ai_locs = self._ai_detect.setdefault((channel, sub_ch), {}).setdefault(smart_type, {})
                                sub_list = smart_ai.findall("subList")
                                index_bit_ob = smart_ai.find("index")
                                if index_bit_ob is not None and index_bit_ob.text is not None:
                                    # The index is based on bits, bit 0 = loc 0, bit 1 = loc 1, index 7 = loc 1, 2 and 3.
                                    index_bit = int(index_bit_ob.text)
                                    loop_bit = 1
                                    while index_bit >= loop_bit:
                                        location = loop_bit.bit_length() - 1
                                        detected = index_bit & loop_bit > 0
                                        smart_ai_dict = smart_ai_locs.setdefault(location, {})
                                        smart_ai_dict["state"] = detected
                                        if not sub_list and detected:
                                            _LOGGER.debug(
                                                "Reolink %s TCP event channel %s%s, %s location %s detected", self.http_api.nvr_name, channel, sub_str, smart_type, location
                                            )
                                            for ai_type in self.smart_ai_type_list(channel, smart_type, location):  # AI types from the settings of the channel
                                                smart_ai_dict[ai_type] = True
                                        loop_bit <<= 1
                                for sub in sub_list:
                                    location_ob = sub.find("index")
                                    ai_type_ob = sub.find("type")
                                    if location_ob is None or location_ob.text is None:
                                        continue
                                    location = int(location_ob.text)
                                    if ai_type_ob is None or ai_type_ob.text is None:
                                        _LOGGER.debug(
                                            "Reolink %s TCP event channel %s%s, %s location %s detected", self.http_api.nvr_name, channel, sub_str, smart_type, location
                                        )
                                        smart_ai_dict = smart_ai_locs.setdefault(location, {})
                                        smart_ai_dict["state"] = True
                                        for ai_type in self.smart_ai_type_list(channel, smart_type, location):  # AI types from the settings of the channel
                                            smart_ai_dict[ai_type] = True
                                        continue
                                    ai_type = ai_type_ob.text
                                    smart_ai_locs.setdefault(location, {})[ai_type] = True
                                    _LOGGER.debug(
                                        "Reolink %s TCP event channel %s%s, %s location %s detected %s",
                                        self.http_api.nvr_name,
                                        channel,
                                        sub_str,
                                        smart_type,
                                        location,
                                        ai_type,
                                    )

                    elif event.tag == "DayNightEvent":
                        state = get_value_from_xml(event, "mode")
                        if state is not None:
                            self._day_night_state[channel] = state
                            _LOGGER.debug("Reolink %s TCP event channel %s, day night state: %s", self.http_api.nvr_name, channel, state)
                    else:
                        if f"TCP_event_tag_{event.tag}" not in self._log_once:
                            self._log_once.add(f"TCP_event_tag_{event.tag}")
                            _LOGGER.warning("Reolink %s TCP event cmd_id %s, channel %s, received unknown event tag %s", self.http_api.nvr_name, cmd_id, channel, event.tag)

        elif cmd_id == 54:  # RecordCfg
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            data = get_keys_from_xml(root, {"recordDelayTime": ("postRec_int", int), "packageTime": ("packTime_int", int)})
            data["postRec"] = TIME_INT_SEC_TO_STR.get(data.get("postRec_int", 0), "")
            data["packTime"] = TIME_INT_SEC_TO_STR.get(data.get("packTime_int", 0) * 60, "")
            self.http_api._recording_settings.setdefault(channel, {}).update(data)

            time_range = []
            for time in root.findall(".//timeList/time"):
                value = time.text
                if value is None:
                    continue
                time_range.append(TIME_INT_SEC_TO_STR.get(int(value), ""))
            if time_range:
                self.http_api._recording_range.setdefault(channel, {})["postRec"] = time_range

        elif cmd_id == 56:  # Enc
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            audio = 1
            if (main := root.find(".//mainStream")) is not None:
                data = get_keys_from_xml(
                    main,
                    {
                        "audio": ("audio", int),
                        "width": ("width", int),
                        "height": ("height", int),
                        "videoEncType": ("vType_int", int),
                        "frame": ("frameRate", int),
                        "bitRate": ("bitRate", int),
                    },
                )
                data["vType"] = list(EncodingEnum)[data.get("vType_int", 0)].value
                self.http_api._enc_settings.setdefault(channel, {}).setdefault("mainStream", {}).update(data)
                audio = audio and data.get("audio", 0)
            if (subStream := root.find(".//subStream")) is not None:
                data = get_keys_from_xml(
                    subStream,
                    {
                        "audio": ("audio", int),
                        "width": ("width", int),
                        "height": ("height", int),
                        "videoEncType": ("vType_int", int),
                        "frame": ("frameRate", int),
                        "bitRate": ("bitRate", int),
                    },
                )
                data["vType"] = list(EncodingEnum)[data.get("vType_int", 0)].value
                self.http_api._enc_settings.setdefault(channel, {}).setdefault("subStream", {}).update(data)
                audio = audio and data.get("audio", 0)
            self.http_api._enc_settings.setdefault(channel, {})["audio"] = audio
            self.http_api._enc_settings[channel]["channel"] = channel

        elif cmd_id == 70:  # Ftp
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            data = get_keys_from_xml(root, {"enable": ("enable", int)})
            data["scheduleEnable"] = data["enable"]
            data["schedule"] = {"enable": data["enable"]}
            self.http_api._ftp_settings.setdefault(channel, {}).update(data)

        elif cmd_id == 81:  # Record
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            enable = get_value_from_xml(root, "enable", int)
            rec_set = self.http_api._recording_settings.setdefault(channel, {})
            rec_set.setdefault("schedule", {})["enable"] = enable
            rec_set["schedule"]["channel"] = channel
            if self.http_api.api_version("GetRec") >= 1:
                rec_set["scheduleEnable"] = enable

        elif cmd_id == 145:  # ChannelInfoList: Online and sleep status
            for event in root.findall(".//ChannelInfo"):
                # also store channels not (yet) known, the initial message is pushed before the channels are discovered
                channel = self._get_channel_from_xml_element(event, check=False)
                if channel is None:
                    continue
                channels.add(channel)
                state = get_value_from_xml(event, "loginState") == "standby"
                if state != self.http_api._sleep.get(channel):
                    _LOGGER.debug("Reolink %s TCP event channel %s, sleeping: %s", self.http_api.nvr_name, channel, state)
                self.http_api._sleep[channel] = state
                if (state := get_value_from_xml(event, "state")) is not None:
                    online = state == "connect"
                    if online != self._channel_online.get(channel):
                        _LOGGER.debug("Reolink %s TCP event channel %s, online: %s", self.http_api.nvr_name, channel, online)
                    self._channel_online[channel] = online

        if cmd_id == 208:  # PowerLed/IrLights
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            data = get_keys_from_xml(
                root,
                {
                    "IRLedBrightness": ("ir_brightness", int),
                    "state": ("ir_state", str),
                    "lightState": ("state", str),
                    "doorbellLightState": ("eDoorbellLightState", str),
                    "doorbellAbility": ("doorbellAbility", int),
                },
            )

            if (value := data.get("state")) is not None:
                if value == "open":
                    data["state"] = "On"
                else:
                    data["state"] = "Off"

            if (value := data.get("eDoorbellLightState")) is not None:
                value = value[:1].upper() + value[1:]  # capitalize first letter.
                if value == "Close":
                    value = "Off"
                elif value == "Open":
                    value = "On"
                data["eDoorbellLightState"] = value
                if (abi := data.get("doorbellAbility")) is not None:
                    if (abi >> 1) & 1:  # shift 1
                        ver = self.http_api._api_version.setdefault("supportDoorbellLightKeepOff", {})
                        if TYPE_CHECKING:
                            assert isinstance(ver, dict)
                        ver[channel] = 1
                    if (abi >> 2) & 1:  # shift 2
                        ver = self.http_api._api_version.setdefault("supportDoorbellLightKeepOn", {})
                        if TYPE_CHECKING:
                            assert isinstance(ver, dict)
                        ver[channel] = 1

            if (ir_brightness := data.get("ir_brightness")) is not None:
                self._ir_brightness[channel] = ir_brightness

            self.http_api._status_led_settings.setdefault(channel, {}).update(data)
            if "ir_state" in data:
                self.http_api._ir_settings.setdefault(channel, {})["state"] = data["ir_state"].capitalize()

        elif cmd_id == 212:  # PirInfo
            if mess_id is None:
                return
            channel = mess_id % 256 - 1
            if channel < 0 or channel > 100:
                return
            channels.add(channel)
            data = get_keys_from_xml(
                root,
                {
                    "enable": ("enable", int),
                    "sensiValue": ("sensitive", int),
                    "reduceFalseAlarm": ("reduceAlarm", int),
                    "interval": ("interval", int),
                    "intervalSecMax": ("interval_max", int),
                },
            )
            self.http_api._pir.setdefault(channel, {}).update(data)

        elif cmd_id == 217:  # Email
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            data = get_keys_from_xml(root, {"enable": ("enable", int)})
            data["scheduleEnable"] = data["enable"]
            data["schedule"] = {"enable": data["enable"]}
            self.http_api._email_settings.setdefault(channel, {}).update(data)

        elif cmd_id == 232:  # AudioAlarm
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            data = get_keys_from_xml(root, {"enable": ("enable", int)})
            data["enable"] = data["enable"]
            data["schedule"] = {"enable": data["enable"]}
            self.http_api._audio_alarm_settings.setdefault(channel, {}).update(data)

        elif cmd_id in {252, 253}:  # BatteryInfo
            for event in root.findall(".//BatteryInfo"):
                channel = self._get_channel_from_xml_element(event)
                if channel is None:
                    continue
                channels.add(channel)
                data = get_keys_from_xml(
                    event,
                    {
                        "adapterStatus": ("adapterStatus", str),
                        "batteryPercent": ("batteryPercent", int),
                        "batteryVersion": ("batteryVersion", int),
                        "chargeStatus": ("chargeStatus", str),
                        "current": ("current", int),
                        "lowPower": ("lowPowerFlag", int),
                        "temperature": ("temperature", int),
                        "voltage": ("voltage", int),
                        "powerSupplyStatus": ("powerSupplyStatus", str),
                    },
                )
                if data["chargeStatus"] == "none":
                    data["chargeStatus"] = "discharging"
                try:
                    data["chargeStatus"] = BatteryEnum[data["chargeStatus"].lower()].value
                except KeyError:
                    _LOGGER.warning("BatteryInfo cmd_id %s push contained unknown chargeStatus: %s, assuming discharging", cmd_id, data["chargeStatus"])
                    data["chargeStatus"] = BatteryEnum.discharging.value
                self.http_api._battery.setdefault(channel, {}).update(data)
                self._wired_power = data.get("powerSupplyStatus") == "normal"
                if cmd_id == 252:
                    _LOGGER.debug("Reolink %s TCP event channel %s, BatteryInfo", self.http_api.nvr_name, channel)

        elif cmd_id == 264:  # AudioCfg
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            data = get_keys_from_xml(
                root,
                {
                    "volume": ("volume", int),
                    "talkAndReplyVolume": ("talkAndReplyVolume", int),
                    "visitorVolume": ("visitorVolume", int),
                    "visitorLoudspeaker": ("visitorLoudspeaker", int),
                    "preAlarm": ("preAlarm", int),
                },
            )
            self.http_api._audio_settings.setdefault(channel, {}).update(data)

        elif cmd_id in [289, 438]:  # Floodlight
            channel = self._get_channel_from_xml_element(root, "channel")
            if channel is None:
                return
            channels.add(channel)
            values = get_keys_from_xml(
                root,
                {
                    "brightness_cur": ("bright", int),
                    "alarmMode": ("mode_bc", int),
                    "newColorTemperature": ("ColorTemp", int),
                    "alarmLightEnabledSL": ("event_mode_enabled", int),
                    "alarmLightModeSL": ("event_mode", str),
                    "brightnessAlarmSL": ("event_brightness", int),
                    "duration": ("event_on_time", int),
                    "flickerDurationSL": ("event_flash_time", int),
                },
            )
            if (mode_bc := values.get("mode_bc")) is not None:
                # Baichuan uses different mode numbers then HTTP, translate
                values["mode"] = WHITELED_MODE_BC_TO_HTTP.get(mode_bc, mode_bc)
            if (flash_time_list := root.find(".//flickerDurationListSL")) is not None:
                durations = [int(d.text) for d in flash_time_list.findall(".//duration") if d.text]
                if durations:
                    values["event_flash_time_range"] = (min(durations), max(durations))
            if (on_time_list := root.find(".//configList")) is not None:
                durations = [int(d.text) for d in on_time_list.findall(".//duration") if d.text]
                if durations:
                    values["event_on_time_range"] = (min(durations), max(durations))
            self.http_api._whiteled_settings.setdefault(channel, {}).update(values)

        elif cmd_id == 291:  # Floodlight
            for event_list in root:
                for event in event_list:
                    channel = self._get_channel_from_xml_element(event, "channel")
                    if channel is None:
                        continue
                    channels.add(channel)
                    state = get_value_from_xml(event, "status", int)
                    if state is not None:
                        self.http_api._whiteled_settings.setdefault(channel, {})["state"] = state
                        _LOGGER.debug("Reolink %s TCP event channel %s, Floodlight: %s", self.http_api.nvr_name, channel, state)

        elif cmd_id == 294:  # ZoomFocus
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            for zoom in root.findall(".//zoom"):
                data = get_keys_from_xml(zoom, {"curPos": ("pos", int), "minPos": ("min", int), "maxPos": ("max", int)})
                self.http_api._zoom_focus_settings.setdefault(channel, {}).setdefault("zoom", {}).update(data)
            for focus in root.findall(".//focus"):
                data = get_keys_from_xml(focus, {"curPos": ("pos", int), "minPos": ("min", int), "maxPos": ("max", int)})
                self.http_api._zoom_focus_settings.setdefault(channel, {}).setdefault("focus", {}).update(data)

        elif cmd_id == 296:  # DayNight
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            data = get_keys_from_xml(root, {"stat": ("stat", str), "cur": ("dayNightThreshold", int)})
            self._day_night_state[channel] = data["stat"]
            if (threshold := data.get("dayNightThreshold")) is not None:
                self.http_api._isp_settings.setdefault(channel, {})["dayNightThreshold"] = threshold

        elif cmd_id == 342:  # AiAlarm
            channel = self._get_channel_from_xml_element(root, "chn")
            if channel is None:
                return
            channels.add(channel)
            data = get_keys_from_xml(root, {"sensitivity": ("sensitivity", int), "stayTime": ("stay_time", int), "type": ("type", str)})
            ai_typ = data.get("type")
            if ai_typ is None:
                return
            self.http_api._ai_alarm_settings.setdefault(channel, {}).setdefault(ai_typ, {}).update(data)

        elif cmd_id == 433:  # PTZ position
            if mess_id is None:
                return
            channel = mess_id % 256 - 1
            channels.add(channel)
            ptz_position = get_keys_from_xml(root, {"pPos": ("Ppos", int), "tPos": ("Tpos", int)})
            self.http_api._ptz_position.setdefault(channel, {}).setdefault(sub_channel, {}).update(ptz_position)

        elif cmd_id == 464:  # network link type wire/wifi
            # get_value_from_xml(root, "net_type")
            if (signal := get_value_from_xml(root, "signal")) is not None:
                self.http_api._wifi_signal[None] = int(signal)

        elif cmd_id == 527:  # crossline detection
            self._parse_smart_ai_settings(root, channels, "crossline")
        elif cmd_id == 529:  # intrusion detection
            self._parse_smart_ai_settings(root, channels, "intrusion")
        elif cmd_id == 531:  # linger detection
            self._parse_smart_ai_settings(root, channels, "loitering")
        elif cmd_id == 542:  # PTZ moving
            channel = self._get_channel_from_xml_element(root)
            if channel is None:
                return
            channels.add(channel)
            state = get_value_from_xml(root, "ptzRunning", int)
            if state is not None:
                self._ptz_running[channel] = state == 1
                for sub_ch in self.http_api.sub_channels(channel):
                    if self.supported(channel, "ptz_position", sub_ch):
                        self._loop.create_task(self._send_and_parse(433, channel, sub_ch))  # fetch PTZ pos
                self._loop.create_task(self._send_and_parse(294, channel))  # fetch ZoomFocus

        elif cmd_id == 549:  # forgotten item
            self._parse_smart_ai_settings(root, channels, "legacy")
        elif cmd_id == 551:  # taken item
            self._parse_smart_ai_settings(root, channels, "loss")

        elif cmd_id == 547:  # siren status
            for item in root.findall(".//SirenStatus"):
                channel = self._get_channel_from_xml_element(item, "channel")
                state = get_value_from_xml(item, "status", int)
                if channel is None or state is None:
                    continue
                channels.add(channel)
                self._siren_state[channel] = state == 1
                _LOGGER.debug("Reolink %s TCP event channel %s, Siren status: %s", self.http_api.nvr_name, channel, state == 1)

        elif cmd_id == 574:  # privacy mode
            if mess_id is None:
                return
            channel = mess_id % 256 - 1
            if channel < 0 or channel > 100:
                return
            channels.add(channel)
            sleep = get_value_from_xml(root, "sleep", bool)
            if sleep is None:
                return
            self._privacy_mode[channel] = sleep
            now = time_now()
            self.last_privacy_check = now
            if sleep:
                self.last_privacy_on = now

            self.capabilities.setdefault(channel, {}).setdefault(None, set())
            self._add_capability("privacy_mode", channel)
            if not self.http_api.is_nvr:
                self.capabilities.setdefault(None, {}).setdefault(None, set())
                self._add_capability("privacy_mode")

        elif cmd_id == 580:  # modify Cfg
            channel = self._get_channel_from_xml_element(root)
            cmd_id_modified = get_value_from_xml(root, "cmdId", int)
            if cmd_id_modified == 342 and channel is not None:
                self._loop.create_task(self.GetAllAiAlarm(channel))
                return
            if cmd_id_modified in {54, 81} and channel is not None:
                self._loop.create_task(self.GetRec(channel))  # both 81 and 54 refresh needed
                return
            if cmd_id_modified not in {26, 56, 70, 208, 212, 217, 232, 264, 527, 529, 531, 549, 551, 574}:
                return
            self._loop.create_task(self._send_and_parse(cmd_id_modified, channel))
            return

        elif cmd_id == 588:  # manual record
            for item in root.findall(".//manualRec"):
                channel = self._get_channel_from_xml_element(item, "channel")
                if channel is None:
                    continue
                channels.add(channel)
                state = get_value_from_xml(item, "stat", int)
                if state is not None:
                    self.http_api._manual_record_settings.setdefault(channel, {})["enable"] = state
                    _LOGGER.debug("Reolink %s TCP event channel %s, Manual record: %s", self.http_api.nvr_name, channel, state)

        elif cmd_id == 600:  # AI YOLO world basic detection
            for chan, item_dict in self._ai_yolo_600.items():
                channels.add(chan)
                for key in item_dict:
                    item_dict[key] = False

            for event_list in root:
                for event in event_list:
                    channel = self._get_channel_from_xml_element(event, "channel")
                    if channel is None:
                        continue
                    channels.add(channel)

                    for event_type in event.findall("YoloWorldType"):
                        yolo_type = get_value_from_xml(event_type, "type")
                        if yolo_type is None:
                            continue
                        if not self._events_active and self._subscribed:
                            self._events_active = True
                        yolo_type = YOLO_CONVERSION.get(yolo_type, yolo_type)
                        if not self.http_api.supported(channel, f"ai_{yolo_type}", any_sub=True) or yolo_type not in YOLO_DETECTS:
                            if f"TCP_yolo_event_unknown_{yolo_type}" not in self._log_once:
                                self._log_once.add(f"TCP_yolo_event_unknown_{yolo_type}")
                                _LOGGER.warning("Reolink %s TCP event channel %s, received unknown yolo AI event %s", self.http_api.nvr_name, channel, yolo_type)
                            continue

                        _LOGGER.debug("Reolink %s TCP yolo event channel %s, %s: True", self.http_api.nvr_name, channel, yolo_type)
                        self._ai_yolo_600.setdefault(channel, {})[yolo_type] = True

        elif cmd_id == 626:  # BatteryMode
            if mess_id is None:
                return
            channel = mess_id % 256 - 1
            if channel < 0 or channel > 100:
                return
            channels.add(channel)
            # The other settings like PIR enabled/sensitivity etc. are the configuration of the custom mode, they do not reflect the current status.

            data = get_keys_from_xml(
                root,
                {
                    "batteryMode": ("batteryMode", int),
                    "batteryModeStr": ("batteryModeStr", str),
                    "supportBatteryMode": ("supportBatteryMode", str),
                    "supportBatteryAovMode": ("supportBatteryAovMode", str),
                },
            )
            if (bat_mode := data.get("batteryMode")) is not None:
                try:
                    self._work_mode_battery[channel] = BatteryModeIntEnum(bat_mode).name
                except ValueError:
                    _LOGGER.debug("Reolink %s unknown battery mode int %s", self.http_api.nvr_name, bat_mode)
            if (bat_mode_str := data.get("batteryModeStr")) is not None:
                bat_mode_str = bat_mode_str.removesuffix("V2")
                try:
                    self._work_mode_battery[channel] = BatteryModeStrEnum(bat_mode_str).name
                except ValueError:
                    _LOGGER.debug("Reolink %s unknown battery mode str %s", self.http_api.nvr_name, bat_mode_str)
                    self._work_mode_battery[channel] = bat_mode_str.lower()
            modes = []
            if (mode_list1 := data.get("supportBatteryMode")) is not None:
                modes.extend(mode_list1.split(","))
            if (mode_list2 := data.get("supportBatteryAovMode")) is not None:
                modes.extend(mode_list2.split(","))
            if modes:
                self._work_mode_battery_list[channel] = modes

        elif cmd_id == 655:  # aiExtendRecord
            if mess_id is None:
                return
            channel = mess_id % 256 - 1
            if channel < 0 or channel > 100:
                return
            channels.add(channel)
            data = {"postRecAi": get_value_from_xml(root, "enable", int) == 1}
            self.http_api._recording_settings.setdefault(channel, {}).update(data)

        elif cmd_id == 677:  # IO input
            for event_list in root.findall(".//statusList"):
                channel = self._get_channel_from_xml_element(event_list, "channel")
                if channel is None:
                    continue
                channels.add(channel)
                for event in event_list.findall(".//ioItem"):
                    index = get_value_from_xml(event, "index", int)
                    state = get_value_from_xml(event, "result", bool)
                    if index is None or state is None:
                        continue
                    self._io_input.setdefault(channel, {})[index] = state
                    _LOGGER.debug("Reolink %s TCP IO input event channel %s, index %s: %s", self.http_api.nvr_name, channel, index, state)

        elif cmd_id == 696:  # AI YOLO world detailed detection
            for event_list in root:
                for event in event_list:
                    channel = self._get_channel_from_xml_element(event, "channel")
                    if channel is None:
                        continue
                    channels.add(channel)

                    yolo_dict = self._ai_yolo_696.setdefault(channel, {})
                    sub_type_dict = self._ai_yolo_sub_type.setdefault(channel, {})
                    for key in yolo_dict:
                        yolo_dict[key] = False
                    for key in sub_type_dict:
                        sub_type_dict[key] = None

                    for event_type in event.findall("YoloWorldType"):
                        yolo_type = get_value_from_xml(event_type, "type")
                        if yolo_type is None:
                            continue
                        if not self._events_active and self._subscribed:
                            self._events_active = True
                        yolo_type = YOLO_CONVERSION.get(yolo_type, yolo_type)
                        if not self.http_api.supported(channel, f"ai_{yolo_type}", any_sub=True) or yolo_type not in YOLO_DETECTS:
                            if f"TCP_yolo_event_unknown_{yolo_type}" not in self._log_once:
                                self._log_once.add(f"TCP_yolo_event_unknown_{yolo_type}")
                                _LOGGER.warning("Reolink %s TCP event channel %s, received unknown yolo AI event '%s'", self.http_api.nvr_name, channel, yolo_type)
                            continue

                        _LOGGER.debug("Reolink %s TCP yolo event channel %s, %s: True", self.http_api.nvr_name, channel, yolo_type)
                        yolo_dict[yolo_type] = True

                        sub_type = None
                        for type_item in event_type.findall("subTypeList"):
                            new_sub_type = get_value_from_xml(type_item, "subType")
                            if new_sub_type is None:
                                continue
                            new_sub_type = new_sub_type.replace(" ", "_")
                            if new_sub_type not in YOLO_DETECT_TYPES.get(yolo_type, []):
                                if f"TCP_yolo_type_unknown_{new_sub_type}" not in self._log_once:
                                    self._log_once.add(f"TCP_yolo_type_unknown_{new_sub_type}")
                                    _LOGGER.warning(
                                        "Reolink %s TCP event channel %s, received unknown yolo AI event sub type '%s' of type '%s'",
                                        self.http_api.nvr_name,
                                        channel,
                                        new_sub_type,
                                        yolo_type,
                                    )
                                continue
                            if sub_type is None:
                                sub_type = new_sub_type
                            else:
                                sub_type = f"{sub_type}, {new_sub_type}"
                        sub_type_dict[yolo_type] = sub_type

        elif cmd_id == 603:  # sceneListID
            for scene_id in root.findall(".//id"):
                if scene_id.text is not None:
                    self._scenes[int(scene_id.text)] = UNKNOWN

        elif cmd_id == 623:  # Privacy mode
            items = root.findall(".//status")
            if not items:
                items.append(root)
            for item in items:
                channel = self._get_channel_from_xml_element(item)
                if channel is None:
                    channel = 0
                channels.add(channel)
                state = get_value_from_xml(item, "sleep", bool)
                if state is not None:
                    self._privacy_mode[channel] = state
                    _LOGGER.debug("Reolink %s TCP event channel %s, Privacy mode: %s", self.http_api.nvr_name, channel, state)

        elif cmd_id == 723:  # PTZ coordinate point report, pushed when the PTZ finished moving
            for item in root.findall(".//coordinatePoint"):
                channel = self._get_channel_from_xml_element(item, "channel")
                if channel is None:
                    channel = self._get_channel_from_xml_element(item)
                if channel is None:
                    continue
                for sub_ch in self.http_api.sub_channels(channel):
                    if self.supported(channel, "ptz_position", sub_ch):
                        self._loop.create_task(self._send_and_parse(433, channel, sub_ch))  # fetch PTZ pos
            return

        elif cmd_id == 763:  # Tamper alarm
            if mess_id is None:
                return
            channel = mess_id % 256 - 1
            if channel < 0 or channel > 100:
                return
            channels.add(channel)
            self._tamper_enabled[channel] = get_value_from_xml(root, "enable", int) == 1

        elif cmd_id == 771:  # AdapterWorkModeCfg
            if mess_id is None:
                return
            channel = mess_id % 256 - 1
            if channel < 0 or channel > 100:
                return
            channels.add(channel)

            data = get_keys_from_xml(root, {"adapterWorkMode": ("adapterWorkMode", str), "supportAdapterWorkMode": ("supportAdapterWorkMode", str)})
            self._work_mode_powered[channel] = data["adapterWorkMode"]
            self._work_mode_powered_list[channel] = data["supportAdapterWorkMode"].split(",")

        # call the callbacks
        for cmd in cmd_ids:
            for ch in channels:
                for callback in self._ext_callback.get(cmd, {}).get(ch, {}).values():
                    callback()

    def _parse_event(self, data: dict[str, str]) -> None:
        """parce received webhook event"""
        event = data.get("event")
        cmd_ids: set[int | None] = {None}

        if self.http_api._num_channels != 1:
            _LOGGER.warning("Reolink %s received webhook event without knowing which channel of %s", self.http_api.nvr_name, self.http_api._channels)
            return
        channel = self.http_api._channels[0]

        if event == "sleep":
            if not self.http_api._sleep.get(channel):
                _LOGGER.debug("Reolink %s webhook event, sleeping: True", self.http_api.nvr_name)
            self.http_api._sleep[channel] = True
            cmd_ids.add(145)
            if self._tamper_states.get(channel, False):
                # Reset tamper state when going to sleep
                self._tamper_states[channel] = False
                cmd_ids.add(33)

        elif event == "wake":
            if self.http_api._sleep.get(channel):
                _LOGGER.debug("Reolink %s webhook event, sleeping: False", self.http_api.nvr_name)
            self.http_api._sleep[channel] = False
            cmd_ids.add(145)
            reason = data.get("reason")
            if reason == "doorbell":
                _LOGGER.debug("Reolink %s webhook event, visitor: True", self.http_api.nvr_name)
                self.http_api._visitor_states[channel] = True
                cmd_ids.add(33)
            elif reason == "pir":
                _LOGGER.debug("Reolink %s webhook event, motion: True", self.http_api.nvr_name)
                self.http_api._motion_detection_states[(channel, None)] = True
                cmd_ids.add(33)
            elif reason not in {None, "network", "other"} and f"Webhook_wake_reason_{reason}" not in self._log_once:
                self._log_once.add(f"Webhook_wake_reason_{reason}")
                _LOGGER.warning("Reolink %s unknown webhook wake reason '%s' received", self.http_api.nvr_name, reason)

        elif event == "test":
            if not self._events_active:
                self._events_active = True

        elif f"Webhook_event_unknown_{event}" not in self._log_once:
            self._log_once.add(f"Webhook_event_unknown_{event}")
            _LOGGER.warning("Reolink %s unknown webhook event '%s' received", self.http_api.nvr_name, event)

        # call the callbacks
        for cmd in cmd_ids:
            for callback in self._ext_callback.get(cmd, {}).get(channel, {}).values():
                callback()

    def _parse_smart_ai_settings(self, root: XML.Element, channels: set[int | None], smart_type: str) -> None:
        """Parse smart ai settings response"""
        channel = self._get_channel_from_xml_element(root)
        if channel is None:
            return
        channels.add(channel)

        original_index_dict = {}
        for loc in self.smart_location_list(channel, smart_type):
            idx = self.smart_ai_index(channel, smart_type, loc)
            original_index_dict[f"{loc}_{idx}"] = self.smart_ai_type_list(channel, smart_type, loc)

        index_dict = {}
        for item in root.findall(f".//{smart_type}DetectItem"):
            location = get_value_from_xml(item, "location", int)
            if location is None:
                continue
            smart_ai = self._ai_detect.setdefault((channel, None), {}).setdefault(smart_type, {}).setdefault(location, {})
            smart_ai["name"] = get_value_from_xml(item, "name", str)
            smart_ai["sensitivity"] = get_value_from_xml(item, "sesensitivity", int)
            if (delay := get_value_from_xml(item, "stayTime", int)) is not None:
                smart_ai["delay"] = delay
            if (delay := get_value_from_xml(item, "timeThresh", int)) is not None:
                smart_ai["delay"] = delay
            smart_ai["index"] = get_value_from_xml(item, "index", int)
            smart_ai.setdefault("state", False)
            if (ai_types := get_value_from_xml(item, "aiType", str)) is not None:
                ai_type_list = ai_types.split(",")
                for ai_type in ai_type_list:
                    smart_ai.setdefault(ai_type, False)

            index_dict[f"{location}_{smart_ai['index']}"] = self.smart_ai_type_list(channel, smart_type, location)

        if not self.http_api._startup and index_dict != original_index_dict:
            _LOGGER.info(
                "New Reolink %s smart detection zone discovered for %s",
                smart_type,
                self.http_api.camera_name(channel),
            )
            self.http_api._new_devices = True

    async def _keepalive_loop(self) -> None:
        """Loop which keeps the TCP connection allive when subscribed for events"""
        now: float = 0
        while True:
            try:
                while self._connection is not None:
                    now = time_now()
                    self._time_keepalive_loop = now
                    sleep_t = min(self._keepalive_interval - (now - self._connection.time_recv), self._keepalive_interval)
                    if sleep_t < 0.5:
                        break
                    await asyncio.sleep(sleep_t)

                self._time_keepalive_loop = time_now()
                _LOGGER.debug("Baichuan host %s: sending keepalive for event subscription", self._host)
                try:
                    if self._events_active:
                        await self.send(cmd_id=93)  # LinkType is used as keepalive
                    else:
                        await self.send(cmd_id=31, ch_id=251)  # Subscribe to events
                except Exception as err:
                    _LOGGER.debug("Baichuan host %s: error while sending keepalive for event subscription: %s", self._host, str(err))

                if (
                    self._keepalive_interval < KEEP_ALLIVE_INTERVAL
                    and self._connection is not None
                    and now - self._connection.time_connect > 3600
                    and now - self._time_keepalive_increase > 3600
                ):
                    self._time_keepalive_increase = now
                    origianal_keepalive = self._keepalive_interval
                    self._keepalive_interval = min(KEEP_ALLIVE_INTERVAL, self._keepalive_interval + 1)
                    _LOGGER.debug("Baichuan host %s: increasing keepalive interval from %.2f to %.2f s", self._host, origianal_keepalive, self._keepalive_interval)

                await asyncio.sleep(self._keepalive_interval)
            except Exception as err:
                _LOGGER.exception("Baichuan host %s: error during keepalive loop: %s", self._host, str(err))

    async def subscribe_events(self, webhook_url: str = "") -> None:
        """Subscribe to baichuan push events, keeping the connection open"""
        if self._subscribed:
            _LOGGER.debug("Baichuan host %s: already subscribed to events", self._host)
            return
        if self.http_api.is_battery:
            try:
                await self._subscribe_webhook(webhook_url)
            except Exception as err:
                _LOGGER.debug("Baichuan host %s: error while subscribing to webhook: %s", self._host, str(err))
                return
        self._subscribed = True
        self._time_keepalive_loop = time_now()

        try:
            await self.send(cmd_id=31, ch_id=251)
        except Exception as err:
            _LOGGER.debug("Baichuan host %s: error while subscribing: %s", self._host, str(err))

        if self._keepalive_task is None and not self.http_api.is_battery:
            self._keepalive_task = self._loop.create_task(self._keepalive_loop())

    async def unsubscribe_events(self) -> None:
        """Unsubscribe from the baichuan push events"""
        await self._unsubscribe_webhook()
        self._subscribed = False
        self._events_active = False
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            self._keepalive_task = None
        await self.logout()

    async def check_subscribe_events(self) -> None:
        """Subscribe to baichuan push events, keeping the connection open"""
        if not self._subscribed:
            await self.subscribe_events()
            return

        if self._webhook_subscribed or self.http_api.is_battery:
            return

        if time_now() - self._time_keepalive_loop > 5 * KEEP_ALLIVE_INTERVAL:
            # keepalive loop seems to have stopped running, restart
            _LOGGER.error("Baichuan host %s: keepalive loop seems to have stopped running, restarting", self._host)
            self._events_active = False
            if self._keepalive_task is not None:
                self._keepalive_task.cancel()
            self._keepalive_task = self._loop.create_task(self._keepalive_loop())

    async def _battery_close_loop(self) -> None:
        """Loop which closes the battery connection when idle"""
        while True:
            try:
                if self._connection is None or not self._logged_in:
                    break

                if self._talk_sessions:
                    # talk audio is sent without a response, keep the connection open while talking
                    await asyncio.sleep(BATTERY_CLOSE_TIME)
                    continue

                now = time_now()
                sleep_t = min(BATTERY_CLOSE_TIME - (now - self._connection.time_send), BATTERY_CLOSE_TIME)
                if self._connection.receive_futures or self._payload_queue:
                    sleep_t = BATTERY_CLOSE_TIME
                elif sleep_t < 0.05:
                    _LOGGER.debug("Baichuan host %s: closing connection to preserve battery life", self._host)
                    break

                await asyncio.sleep(sleep_t)
            except Exception as err:
                _LOGGER.exception("Baichuan host %s: error during battery close loop: %s", self._host, str(err))

        self._battery_close_task = None
        await self.logout()

    def _close_battery_connection(self) -> None:
        """Start a task to close the battery connenction when idle to preserve battery life"""
        if not self.http_api.is_battery:
            return
        if self._battery_close_task is not None:
            return
        self._battery_close_task = self._loop.create_task(self._battery_close_loop())

    async def _webhook_refuses_tls_1_2(self, url: str) -> bool:
        """Return True if a https webhook URL refuses TLS 1.2 (the only TLS version supported by the webhook client of Reolink battery cameras) but accepts newer TLS."""
        try:
            url_parts = urlsplit(url)
            host, port = url_parts.hostname, url_parts.port or 443
        except ValueError:
            return False
        if url_parts.scheme != "https" or not host:
            return False
        key = f"{host}:{port}"
        if key in self._webhook_tls_1_2_refused:
            return self._webhook_tls_1_2_refused[key]

        async def tls_accepted(max_version: ssl.TLSVersion) -> bool:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            context.maximum_version = max_version
            try:
                async with asyncio.timeout(WEBHOOK_TLS_CHECK_TIMEOUT):
                    _, writer = await asyncio.open_connection(host, port, ssl=context, server_hostname=host)
            except OSError:  # includes ssl.SSLError, ConnectionError and TimeoutError
                return False
            writer.close()
            return True

        tls_1_2 = await tls_accepted(ssl.TLSVersion.TLSv1_2)
        tls_max = None if tls_1_2 else await tls_accepted(ssl.TLSVersion.MAXIMUM_SUPPORTED)
        _LOGGER.debug(
            "Baichuan host %s: webhook server %s accepts TLS 1.2: %s, accepts newer TLS: %s", self._host, key, tls_1_2, "not checked" if tls_max is None else tls_max
        )
        refused = tls_1_2 is False and tls_max is True
        if refused:
            _LOGGER.warning(
                "Reolink %s: webhook server %s refuses TLS 1.2, battery model '%s' only supports TLS 1.2 for webhook pushes, using the internal HTTP webhook server "
                "of reolink_aio instead, allow TLS 1.2 on the webhook server (reverse proxy or Home Assistant SSL profile) to solve this",
                self.http_api.nvr_name,
                key,
                self.http_api.model,
            )
        self._webhook_tls_1_2_refused[key] = refused
        return refused

    async def _subscribe_webhook(self, url: str = "") -> None:
        """Subscribe to baichuan webhook"""
        if self._webhook_subscribed:
            return

        if not self.supported(None, "bc_webhook"):
            raise NotSupportedError(f"Battery model '{self.http_api.model}', firmware {self.http_api.sw_version} does not support webhooks, no motion/AI push updates")

        if not url or await self._webhook_refuses_tls_1_2(url):
            # start a internall webhook server and use that
            if self._webhook_server is None:
                self._webhook_server = WebhookServer(host=self._host, push_callback=self.webhook_push_callback)
            await self._webhook_server.start()
            url = self._webhook_server.adress

        xml = xmls.WEBHOOK_PUSH.format(enable=1, url=url)
        await self.send(cmd_id=807, body=xml)

        mess = await self.send(cmd_id=806)
        data = get_keys_from_xml(mess, ["enable", "url"])
        if data.get("enable") != "1" or data.get("url") != url:
            raise SubscriptionError(f"Baichuan host {self._host}: set webhook subscribtion URL '{url}' did not match response '{data.get('url')}'")
        self._webhook_subscribed = True

    async def _unsubscribe_webhook(self) -> None:
        """Unsubscribe to baichuan webhook"""
        self._events_active = False
        try:
            if not self._webhook_subscribed:
                return
            xml = xmls.WEBHOOK_PUSH.format(enable=0, url="")
            try:
                await self.send(cmd_id=807, body=xml)
            except ReolinkError as err:
                _LOGGER.error("Baichuan host %s: failed to unsubscribe webhook: %s", self._host, err)
                return
            self._webhook_subscribed = False
        finally:
            if self._webhook_server is not None:
                await self._webhook_server.stop()

    async def login(self) -> None:
        """Login using the Baichuan protocol"""
        async with self._login_mutex:
            if self._logged_in:
                return

            # protect against continues login attempts
            if time_now() - self._last_login < 5:
                raise LoginError(f"Baichuan host {self._host}: Last login attempt was only {time_now() - self._last_login} sec ago, not allowing another attempt")

            set_last_login = True
            try:
                # get nonce
                nonce = await self._get_nonce()

                # modern login
                self._user_hash = md5_str_modern(f"{self._username}{nonce}")
                self._password_hash = md5_str_modern(f"{self._password}{nonce}")
                xml = xmls.LOGIN_XML.format(userName=self._user_hash, password=self._password_hash)

                try:
                    mess = await self.send(cmd_id=1, enc_type=EncType.BC, body=xml)
                except ApiError as err:
                    if err.rspCode == 401:
                        set_last_login = False  # Allow direct throwing of the CredentialsInvalidError again
                        raise CredentialsInvalidError(f"Baichuan host {self._host}: Invalid credentials during login") from err
                    if self._account_device:  # Normally rspCode 406 is returned when setup as Account device
                        raise self._account_device_error() from err
                    raise
                except ReolinkError as err:
                    if self._account_device:
                        raise self._account_device_error() from err
                    raise
                self._logged_in = True
                self._login_sucess = True
            except ReolinkError:
                self._login_sucess = False
                raise
            finally:
                if set_last_login:
                    self._last_login = time_now()
                # start task to close the battery cam connection when idle
                self._close_battery_connection()

        # parse response
        root = XML.fromstring(mess)
        if (dev_info := root.find(".//DeviceInfo")) is not None:
            if self._first_login:
                # is_nvr / is_hub
                dev_type_ob = dev_info.find("type")
                dev_type_info_ob = dev_info.find("typeInfo")
                if dev_type_ob is not None and dev_type_info_ob is not None:
                    if dev_type_ob.text is not None:
                        self._dev_type = dev_type_ob.text
                    dev_type_info = dev_type_info_ob.text
                    if not self.http_api._is_nvr:
                        self.http_api._is_nvr = self._dev_type in ["nvr", "wifi_nvr", "homehub"] or dev_type_info in ["NVR", "WIFI_NVR", "HOMEHUB"]
                    if not self.http_api._is_hub:
                        self.http_api._is_hub = self._dev_type == "homehub" or dev_type_info == "HOMEHUB"

            data = get_keys_from_xml(
                dev_info, {"sleep": ("sleep", bool), "channelNum": ("channelNum", int), "analogChnNum": ("analogChnNum", int), "binoType": ("binoType", int)}
            )
            # privacy mode
            if "sleep" in data:
                self._privacy_mode[0] = data["sleep"]
            # channels
            if self._first_login and not self.http_api._is_nvr:
                num_stream_channels = data.get("channelNum", 0)
                num_channels = data.get("analogChnNum", 0)
                if num_channels <= 0:
                    num_channels = num_stream_channels
                if num_stream_channels <= 0:
                    num_stream_channels = num_channels
                if num_channels > 0:
                    self.http_api._channels.clear()
                    self.http_api._num_channels = num_channels
                    for ch in range(num_channels):
                        self.http_api._channels.append(ch)
                if num_stream_channels > 0:
                    self.http_api._stream_channels.clear()
                    for ch in range(num_stream_channels):
                        self.http_api._stream_channels.append(ch)
                    self.http_api._is_dual_lens = not self.http_api._is_nvr and num_stream_channels > self.http_api._num_channels
                if self.http_api._is_dual_lens and data.get("binoType") in (1, 3):
                    self._lens_type.setdefault(0, {}).setdefault(None, "wide")
                    self._lens_type.setdefault(1, {}).setdefault(None, "telephoto")

        if not self.http_api._enc_range:
            self._parse_stream_info(root)

        self._first_login = False

    async def logout(self) -> None:
        """Close the Baichuan session and cleanup"""
        async with self._login_mutex:
            await self._logout_no_mutex()

    async def _logout_no_mutex(self) -> None:
        """
        ONLY USE INSIDE LOGIN METHOD TO PREVENT DEADLOCK
        Close the Baichuan session and cleanup
        """
        if self._subscribed and not self.http_api.is_battery:
            # first call unsubscribe_events
            _LOGGER.debug("Baichuan host %s: logout called while still subscribed, keeping connection", self._host)
            return

        if self._battery_close_task is not None:
            self._battery_close_task.cancel()
            self._battery_close_task = None

        if self._logged_in and self._connection is not None:
            # wait on responses of already send cmds
            try:
                async with asyncio.timeout(5):
                    while self._connection.receive_futures:
                        waiting_cmd_ids = self._connection.expected_cmd_ids
                        _LOGGER.debug("Baichuan host %s: waiting for cmd_id %s before logout...", self._host, waiting_cmd_ids)
                        await asyncio.wait(self._connection.receive_futures.values(), return_when=asyncio.ALL_COMPLETED)
            except asyncio.TimeoutError:
                _LOGGER.warning("Baichuan host %s: timeout of 5 sec waiting for cmd_id %s, continuing with logout", self._host, waiting_cmd_ids)

            try:
                await self.send(cmd_id=2, body=xmls.LOGOUT_XML)
            except (ReolinkConnectionError, ReolinkTimeoutSendACK):
                _LOGGER.debug("Baichuan host %s: connection closed before logout confirmation", self._host)
            except ReolinkError as err:
                _LOGGER.error("Baichuan host %s: failed to logout: %s", self._host, err)

            try:
                await self._connection.close()
            except ConnectionResetError as err:
                _LOGGER.debug("Baichuan host %s: connection already reset when trying to close: %s", self._host, err)

        if not self._webhook_subscribed:
            self._events_active = False

        self._logged_in = False
        self._last_login = 0  # rest to allow direct new login
        self._nonce = None
        self._aes_key = None
        self._user_hash = None
        self._password_hash = None

    def register_callback(self, callback_id: str, callback: Callable[[], None], cmd_id: int | None = None, channel: int | None = None) -> None:
        """Register a callback which is called when a push event is received"""
        self._ext_callback.setdefault(cmd_id, {})
        self._ext_callback[cmd_id].setdefault(channel, {})
        if callback_id in self._ext_callback[cmd_id][channel]:
            _LOGGER.warning("Baichuan host %s: callback id '%s', cmd_id %s, ch %s already registered, overwriting", self._host, callback_id, cmd_id, channel)
        self._ext_callback[cmd_id][channel][callback_id] = callback

    def unregister_callback(self, callback_id: str) -> None:
        """Unregister a callback"""
        for cmd_id in list(self._ext_callback):
            for channel in list(self._ext_callback[cmd_id]):
                self._ext_callback[cmd_id][channel].pop(callback_id, None)
                if not self._ext_callback[cmd_id][channel]:
                    self._ext_callback[cmd_id].pop(channel)
            if not self._ext_callback[cmd_id]:
                self._ext_callback.pop(cmd_id)

    def _parse_stream_info(self, root: XML.Element) -> None:
        """Parse the stream info from cmd_id 1 or 146, 146 is more reliable"""
        self.http_api._enc_range = {}
        for info in root.findall(".//StreamInfo"):
            channelBits = get_value_from_xml(info, "channelBits", int)
            if channelBits is None:
                continue
            for ch in range(0, channelBits.bit_length(), 1):
                if not (channelBits >> ch) & 1:
                    continue
                encodeTable: dict[str, str] = {}
                enc_range = self.http_api._enc_range.setdefault(ch, [])
                enc_data: dict[str, Any] = {"chnBit": channelBits}
                for encoding in info.findall(".//encodeTable"):
                    stream_type = get_value_from_xml(encoding, "type", str)
                    if stream_type is None:
                        continue
                    encodeTable[stream_type] = XML.canonicalize(XML.tostring(encoding, encoding="unicode"), exclude_tags={"type", "videoEncType"})
                    enc_data[stream_type] = get_keys_from_xml(encoding, {"width": ("width", int), "height": ("height", int)})
                    framerateTable = get_value_from_xml(encoding, "framerateTable", str)
                    if framerateTable is not None:
                        enc_data[stream_type]["frameRate"] = [int(val) for val in framerateTable.split(",")]
                    bitrateTable = get_value_from_xml(encoding, "bitrateTable", str)
                    if bitrateTable is not None:
                        enc_data[stream_type]["bitRate"] = [int(val) for val in bitrateTable.split(",")]
                enc_range.append(enc_data)
                self._has_subStream[ch] = encodeTable.get("mainStream", "main") != encodeTable.get("subStream", "sub")

    async def get_abilities(self) -> None:
        """Fetch the Baichuan abilities and check if the HTTP(s) API is supported."""
        mess = await self.send(cmd_id=199)

        root = XML.fromstring(mess)
        for support in root:
            for item in support.findall("item"):
                channel = self._get_channel_from_xml_element(item, "chnID")
                if channel is None:
                    continue
                # check for sub channels
                self.http_api._sub_channels.setdefault(channel, {None})
                for sub_item in item.findall("subItem"):
                    sub_channel = get_value_from_xml(sub_item, "chnID", int)
                    if sub_channel is None:
                        continue
                    self.http_api._sub_channels[channel].add(sub_channel)
                    self._abilities.setdefault(channel, {})[sub_channel] = sub_item
                    item.remove(sub_item)
                # channel item
                self._abilities.setdefault(channel, {})[None] = item
                support.remove(item)

            self._abilities.setdefault(None, {})[None] = support

        # check if HTTP(s) API is supported
        netPort = self.api_version("netPort", no_key_return=55)
        self.http_api.baichuan_only = (netPort & 0x3F) <= 1
        if bool(netPort & 0x40):
            self.connection_type = ConnectionEnum.udp_tcp

    async def get_host_data(self) -> None:
        """Fetch the host settings/capabilities."""
        # Get Baichuan capabilities
        try:
            await self.get_abilities()
        except (CredentialsInvalidError, LoginAccountDeviceError):
            raise
        except ReolinkError as err:
            _LOGGER.debug("Baichuan host %s: Could not obtain abilities (cmd_id 199): %s", self._host, str(err).replace(f"Baichuan host {self._host}: ", ""))

        # Host capabilities
        self.capabilities.setdefault(None, {}).setdefault(None, set())
        self.http_api._is_battery = not self.http_api.is_nvr and self.api_version("battery", 0) > 0
        for channel in self.http_api._stream_channels:
            for sub_channel in self.http_api.sub_channels(channel):
                self.capabilities.setdefault(channel, {}).setdefault(sub_channel, set())
        if self.api_version("reboot") > 0:
            self._add_capability("reboot")
        if (io_inputs := self.api_version("IOInputPortNum")) > 0:
            io_channel = None if self.http_api._is_nvr else 0
            self._io_inputs[io_channel] = list(range(0, io_inputs))
        if (io_outputs := self.api_version("IOOutputPortNum")) > 0:
            io_channel = None if self.http_api._is_nvr else 0
            self._io_outputs[io_channel] = list(range(0, io_outputs))
        host_coroutines: list[tuple[Any, Coroutine]] = []
        host_coroutines.append(("network_info", self.get_network_info()))
        host_coroutines.append(("ability_info", self._get_ability_info()))
        host_coroutines.append((146, self.send(cmd_id=146)))
        if self.api_version("sceneModeCfg") > 0:
            host_coroutines.append((603, self.send(cmd_id=603)))
        if self.api_version("wifi") > 0:
            self._add_capability("wifi")
        if self.api_version("rtsp") > 0 and self.http_api._rtsp_port is not None:
            self._add_capability("RTSP")
        if self.api_version("onvif") > 0 and self.http_api._onvif_port is not None and not self.http_api.is_battery:
            self._add_capability("ONVIF")
        if self.http_api.is_hub and ((self.api_version("doorbellVersion") >> 0) & 1 or (self.api_version("doorbellVersion") >> 4) & 1):
            host_coroutines.append(("dingdonglist", self.GetDingDongList()))
        if self.api_version("timeFormat") > 0:
            self._add_capability("sync_time")
        if self.api_version("upgrade") > 0:
            self._add_capability("update")
        replayVersion = self.api_version("replayVersion")
        if (replayVersion >> 1) & 1:  # bit 1
            self._add_capability("replay_trigger")

        if self.http_api.is_battery:
            host_coroutines.append((806, self.send(cmd_id=806)))
            host_coroutines.append(("battery_info", self.get_battery_info(0)))  # determine "wired_power"

        if host_coroutines:
            try:
                async with asyncio.timeout(3 * TIMEOUT):
                    results = await asyncio.gather(*[cor[1] for cor in host_coroutines], return_exceptions=True)
            except asyncio.TimeoutError:
                _LOGGER.warning("Baichuan host %s: Timeout of 3*%s sec getting host capabilities", self._host, TIMEOUT)
                results = []
            for i, result in enumerate(results):
                cmd_id, _ = host_coroutines[i]
                if isinstance(result, ReolinkError):
                    _LOGGER.debug("%s, during getting of host capabilities cmd_id %s", result, cmd_id)
                    continue
                if isinstance(result, BaseException):
                    raise result

                if cmd_id == 146:  # StreamInfoList
                    self._parse_stream_info(XML.fromstring(result))
                elif cmd_id == 603:  # sceneListID
                    self._add_capability("scenes")
                    self._scenes[-1] = "off"
                    self._parse_xml(cmd_id, result)
                elif cmd_id == 806:
                    self._add_capability("bc_webhook")
                elif cmd_id == "dingdonglist":
                    if self.http_api._GetDingDong_present.get(None):
                        self._add_capability("chime")

        if self.http_api.is_battery and not self.supported(None, "bc_webhook"):
            _LOGGER.warning(
                "Baichuan host %s: Battery model '%s', firmware %s does not support webhooks, no motion/AI push updates",
                self._host,
                self.http_api.model,
                self.http_api.sw_version,
            )

        for channel in self.http_api._stream_channels:
            for sub_ch in self.http_api.sub_channels(channel):
                ptz_ver = self.api_version("ptzType", channel, sub_ch)
                ptz_ctr = self.api_version("ptzControl", channel, sub_ch)
                if (ptz_ctr >> 4) & 1:  # bit 4 DigitalZoom
                    self._add_capability_once("zoom_basic", channel, sub_ch)
                if ptz_ver != 0:
                    self._add_capability_once("ptz", channel, sub_ch)
                    if ptz_ver in [1, 2, 5]:
                        self._add_capability_once("zoom_basic", channel, sub_ch)
                        if self.api_version("supportPtz3DLocation", channel, sub_ch) > 0:
                            self._add_capability_once("ptz_3d_zoom", channel, sub_ch)
                    if ptz_ver in [2, 3, 5, 6]:
                        self._add_capability_once("tilt", channel, sub_ch)
                    if ptz_ver in [2, 3, 5, 6, 7]:
                        self._add_capability_once("pan_tilt", channel, sub_ch)
                        self._add_capability_once("pan", channel, sub_ch)
                        if self.api_version("ptzPreset", channel, sub_ch) > 0:
                            self._add_capability_once("ptz_preset_basic", channel, sub_ch)
                        if self.api_version("autoPt", channel, sub_ch) > 0:
                            self._add_capability_once("ptz_auto", channel, sub_ch)

                        if not (ptz_ctr >> 1) & 1:  # 2th bit (2), shift 1
                            self._add_capability_once("ptz_diagonal", channel, sub_ch)
                        if (ptz_ctr >> 2) & 1:  # 3th bit (4), shift 2
                            self._add_capability_sub("ptz_guard", channel, sub_ch, once=True)
                        if (ptz_ctr >> 3) & 1:  # 4th bit (8), shift 3
                            self._add_capability_once("ptz_callibrate", channel, sub_ch)
                        if (ptz_ctr >> 6) & 1:  # 7th bit (64), shift 6
                            self._add_capability_once("ptz_speed", channel, sub_ch)

        for channel in self.http_api._channels:
            doorbellVersion = self.api_version("doorbellVersion", channel)
            if doorbellVersion > 0:
                self.http_api._is_doorbell[channel] = True
                self.http_api._visitor_states.setdefault(channel, False)
                if (doorbellVersion >> 0) & 1 or (doorbellVersion >> 5) & 1:
                    # bit 0 = bidirectional chime, bit 5 = unidirectional chime
                    ver = self.http_api._api_version.setdefault("supportDingDongCtrl", {})
                    if TYPE_CHECKING:
                        assert isinstance(ver, dict)
                    ver[channel] = 1
                if (doorbellVersion >> 1) & 1:
                    self._add_capability("hardwired_chime", channel)
                    # cmd_id 483 makes the chime rattle a bit, just assume its supported

            if self.http_api.is_nvr:
                batteryMode = self.api_version("batteryMode", channel)
            else:
                batteryMode = self.api_version("batteryMode")
            if batteryMode > 0:
                self._add_capability("work_mode_battery", channel)
                if (batteryMode >> 6) & 1:  # bit 6
                    self._add_capability("work_mode_powered", channel)

    async def get_channel_data(self) -> None:
        """Fetch the channel settings/capabilities."""
        # Stream capabilities
        RtspVersion = self.api_version("rtsp")
        RtmpVersion = self.api_version("rtmp")
        replayVersion = self.api_version("replayVersion")
        noExternStream = self.api_version("noExternStream", no_key_return=0)
        coroutines: list[tuple[Any, int | tuple[int, int | None], Coroutine]] = []
        for channel in self.http_api._stream_channels:
            for sub_channel in self.http_api.sub_channels(channel):
                self.capabilities.setdefault(channel, {}).setdefault(sub_channel, set())

            snapshot = RtspVersion > 0 or self.api_version("encCtrl", channel) > 0 or self.api_version("osdCfg", channel) > 0
            if snapshot and replayVersion > 0:
                self._add_capability("replay", channel)

            if self.supported(channel, "zoom_basic"):
                min_zoom = self.http_api._zoom_focus_settings.get(channel, {}).get("zoom", {}).get("min")
                max_zoom = self.http_api._zoom_focus_settings.get(channel, {}).get("zoom", {}).get("max")
                if min_zoom is not None and max_zoom is not None:
                    self._add_capability("zoom", channel)

            # dual lens cameras use the ext stream slot for the telephoto lens, so they do not have a balanced stream
            dual_lens = self.http_api.supported(channel, "autotrack_stream") or len(self.http_api.sub_channels(channel)) > 1

            for sub_ch in self.http_api.sub_channels(channel):
                if snapshot:
                    self._add_capability_sub("snapshot", channel, sub_ch)
                    self._add_capability_sub("main", channel, sub_ch)
                if self._has_subStream.get(channel, True):
                    self._add_capability_sub("sub", channel, sub_ch)
                if RtspVersion > 0:
                    self._add_capability_sub("stream", channel, sub_ch)
                if noExternStream == 0 and RtmpVersion > 0 and not dual_lens:
                    self._add_capability_sub("ext_stream", channel, sub_ch)

                if self.supported(channel, "pan_tilt", sub_ch):
                    coroutines.append(("ptz_position", (channel, sub_ch), self.get_ptz_position(channel, sub_ch)))
                if sub_ch is not None:
                    if (self.api_version("newIspCfg", channel) >> 19) & 1:  # bit 19: lens type info
                        coroutines.append(("lens_type", (channel, sub_ch), self.get_lens_type(channel, sub_ch)))
                    if self.supported(channel, "ptz_guard", sub_ch):
                        coroutines.append(("ptz_guard", (channel, sub_ch), self.get_ptz_guard(channel, sub_ch)))
                    if self.supported(channel, "privacy_mask_basic"):
                        coroutines.append(("privacy_mask", (channel, sub_ch), self.GetMask(channel, sub_ch)))
                    if self.supported(channel, "ptz_preset_basic", sub_ch):
                        coroutines.append(("ptz_preset", (channel, sub_ch), self.get_ptz_preset(channel, sub_ch)))
                        coroutines.append(("ptz_patrol", (channel, sub_ch), self.get_ptz_patrol(channel, sub_ch)))

        # Channel capabilities
        for channel in self.http_api._channels:
            if self.http_api.is_nvr and self.http_api.wifi_connection(channel) and (self.http_api.api_version("supportWiFi", channel) > 0 or self.http_api._is_hub):
                coroutines.append(("wifi", channel, self.get_wifi_signal(channel)))

            if (
                self.http_api.api_version("talk", channel) > 0
                or self.api_version("ipcAudioTalk", channel) > 0
                or (not self.http_api.is_nvr and self.api_version("audioTalk") > 0)
            ):
                coroutines.append((10, channel, self.send(cmd_id=10, channel=channel)))

            if (self.http_api.is_nvr or self.privacy_mode() is not None) and self.api_version("remoteAbility", channel) > 0:
                coroutines.append(("privacy_mode", channel, self.get_privacy_mode(channel)))  # capability added in get_privacy_mode

            if self.http_api.api_version("supportIfttt", channel) > 0 or self.api_version("linkages", channel) > 0:
                coroutines.append(("rules", channel, self.get_rule_ids(channel)))

            if self.api_version("battery", channel) > 0:
                self._add_capability("battery", channel)
                if self.http_api.baichuan_only:
                    self._add_capability("sleep", channel)
                    self._add_capability("sleep")

            SmartaiVersion = self.api_version("smartAI", channel)
            if (SmartaiVersion >> 1) & 1:  # 2th bit (2), shift 1
                coroutines.append((527, channel, self.send(cmd_id=527, channel=channel)))  # crossline
            if (SmartaiVersion >> 2) & 1:  # 3th bit (4), shift 2
                coroutines.append((529, channel, self.send(cmd_id=529, channel=channel)))  # intrusion
            if (SmartaiVersion >> 3) & 1:  # 4th bit (8), shift 3
                coroutines.append((531, channel, self.send(cmd_id=531, channel=channel)))  # loitering/linger
            if (SmartaiVersion >> 4) & 1:  # 5th bit (16), shift 4
                coroutines.append((549, channel, self.send(cmd_id=549, channel=channel)))  # legacy/forgotten item
            if (SmartaiVersion >> 5) & 1:  # 6th bit (32), shift 5
                coroutines.append((551, channel, self.send(cmd_id=551, channel=channel)))  # loss/taken item

            aiVersion = self.api_version("aitype", channel)
            if (aiVersion >> 7) & 1 or (aiVersion >> 22) & 1:  # bit 7 or 22
                coroutines.append(("GetAiCfg", channel, self.GetAiCfg(channel)))
            if (aiVersion >> 8) & 1:  # 9th bit (256), shift 8
                self._add_capability("ai_delay", channel)
            if (aiVersion >> 9) & 1:  # 10th bit (512), shift 9
                self._add_capability("ai_sensitivity", channel)
            if (aiVersion >> 13) & 1:  # bit 13
                self._add_capability("auto_track_limit", channel)
            if (aiVersion >> 23) & 1:  # 24th bit (8388608), shift 23 Yolo World
                self._add_capability("ai_non-motor vehicle", channel)
                self._add_capability("ai_yolo", channel)
                if (self.api_version("aiAnimalType", channel) >> 1) & 1:  # 2th bit (2), shift 1
                    self._add_capability("ai_yolo_type", channel)
            if (aiVersion >> 25) & 1:  # bit 25
                self._add_capability("tamper", channel)

            for sub_ch in self.http_api.sub_channels(channel):  # includes None for the channel as a whole
                aiVersion = self.api_version("aitype", channel, sub_ch)
                for bit, ai_type in ((1, "people"), (2, "vehicle"), (3, "face"), (4, "dog_cat"), (17, "package"), (23, "package")):
                    if (aiVersion >> bit) & 1:
                        self.http_api._ai_detection_states.setdefault((channel, sub_ch), {}).setdefault(ai_type, False)
                        self._add_capability_sub(f"ai_{ai_type}", channel, sub_ch)
                if (self.api_version("aiAnimalType", channel) >> 0) & 1 and (aiVersion >> 4) & 1:
                    self._add_capability_sub("ai_animal", channel, sub_ch)
                if self.api_version("motion", channel, no_key_return=1) > 0 or (aiVersion >> 6) & 1:  # bit 6: other detection (PIR)
                    self._add_capability_sub("motion_detection", channel, sub_ch)
                    self.http_api._motion_detection_states.setdefault((channel, sub_ch), False)

            ledVersion = self.api_version("ledCtrl", channel)
            if (ledVersion >> 0) & 1:  # 1th bit (1), shift 0
                self._add_capability("status_led", channel)  # internal use only
                self._add_capability("power_led", channel)
            if (ledVersion >> 1) & 1 and (ledVersion >> 2) & 1:  # 2nd bit (2), shift 1, 3nd bit (4), shift 2
                self._add_capability("floodLight", channel)
            if (ledVersion >> 12) & 1:  # 13 th bit (4096) shift 12
                self._add_capability("ir_brightness", channel)
            if (ledVersion >> 17) & 1:  # 18 th bit (131072) shift 17
                self._add_capability("color_temp", channel)
            if (ledVersion >> 19) & 1:  # 20 th bit (524288) shift 19
                self._add_capability("floodlight_event", channel)

            if (self.api_version("recordCfg", channel) >> 7) & 1 or (self.api_version("recordCfg") >> 7) & 1:  # 8 th bit (128) shift 7
                self._add_capability("pre_record", channel)

            if self.http_api.is_nvr and self.api_version("reboot", channel) > 0:
                self._add_capability("reboot", channel)

            audioVersion = self.api_version("audioVersion", channel)
            if (audioVersion >> 2) & 1:  # 3 th bit (4) shift 2
                self._add_capability("siren_play", channel)
                if self.http_api.api_version("supportIfttt", channel) <= 0 and self.api_version("linkages", channel) <= 0:
                    self._add_capability("siren", channel)
            if (audioVersion >> 4) & 1 or (audioVersion >> 5) & 1 or (audioVersion >> 9) & 1:  # 5 & 6 & 10 th bit (16 & 32 & 512) shift 4 & 5 & 9
                coroutines.append(("GetAudioCfg", channel, self.GetAudioCfg(channel)))
            if (audioVersion >> 6) & 1 and (audioVersion >> 7) & 1:  # shift 6 & 7
                if not self.http_api.supported(channel, "quick_reply"):
                    coroutines.append(("GetAudioFileList", channel, self.GetAudioFileList(channel)))
            if self.http_api.api_version("supportAIDenoise", channel) > 0:
                coroutines.append(("GetAudioNoise", channel, self.GetAudioNoise(channel)))

            if self.api_version("motion", channel, no_key_return=1) == 0 or self._dev_type == "light":
                self._add_capability("PIR_sensitivity", channel)
                if not self.http_api.is_battery or not self._wired_power:
                    self._add_capability("PIR", channel)
            if self.http_api.supported(channel, "PIR") or self.supported(channel, "PIR"):
                # check for pir interval compatability
                coroutines.append(("GetPirInfo", channel, self.GetPirInfo(channel)))

            coroutines.append(("network_info", channel, self.get_network_info(channel)))
            # Fallback for missing information
            if self.http_api.camera_hardware_version(channel) == UNKNOWN:
                coroutines.append(("ch_info", channel, self.get_info(channel)))

            if not any("snapshot" in sub_caps for sub_caps in self.capabilities.get(channel, {}).values()):
                # No camera stream/snapshots e.g. Floodlight WiFi
                continue

            if self.http_api._enc_settings.get(channel, {}).get("audio") is not None:
                self._add_capability("audio", channel)

            if self.http_api.frame_rate(channel) is not None and (
                len(self.http_api.frame_rate_list(channel, "main")) > 1 or len(self.http_api.frame_rate_list(channel, "sub")) > 1
            ):
                self._add_capability("frame_rate", channel)
            if self.http_api.bit_rate(channel) is not None and (len(self.http_api.bit_rate_list(channel, "main")) > 1 or len(self.http_api.bit_rate_list(channel, "sub")) > 1):
                self._add_capability("bit_rate", channel)

            if (self.api_version("recordCfg") >> 8) & 1:  # bit 8, aiExtendRecord
                coroutines.append((655, channel, self._send_and_parse(655, channel)))

            newIspCfg = self.api_version("newIspCfg", channel)
            if (newIspCfg >> 0) & 1 and self.http_api.daynight_state(channel) is not None:  # 1th bit (1), shift 0
                self._add_capability("dayNight", channel)
                if (newIspCfg >> 13) & 1 or (newIspCfg >> 16) & 1:  # 17th bit (65536), shift 16
                    coroutines.append(("day_night_state", channel, self.get_day_night_state(channel)))
            if (newIspCfg >> 1) & 1:  # bit 1
                self._add_capability("anti_flicker", channel)
            if (newIspCfg >> 2) & 1:  # 3th bit (4), shift 2
                self._add_capability("exposure", channel)
            if (newIspCfg >> 8) & 1 or (newIspCfg >> 14) & 1:  # 9th bit (256), shift 8
                self._add_capability("isp_bright", channel)  # 8 = brightness, 14 = brightness&shadows
            if (newIspCfg >> 9) & 1:
                self._add_capability("isp_contrast", channel)
            if (newIspCfg >> 10) & 1:
                self._add_capability("isp_satruation", channel)
            if (newIspCfg >> 11) & 1:
                self._add_capability("isp_hue", channel)
            if (newIspCfg >> 12) & 1:
                self._add_capability("isp_sharpen", channel)

        for scene_id in self._scenes:
            if scene_id < 0:
                continue
            coroutines.append(("scene", scene_id, self.get_scene_info(scene_id)))

        if coroutines:
            try:
                async with asyncio.timeout(3 * TIMEOUT):
                    results = await asyncio.gather(*[cor[2] for cor in coroutines], return_exceptions=True)
            except asyncio.TimeoutError:
                _LOGGER.warning("Baichuan host %s: Timeout of 3*%s sec getting channel capabilities", self._host, TIMEOUT)
                results = []
            for i, result in enumerate(results):
                cmd_id, ch, _ = coroutines[i]
                channel, sub_ch = ch if isinstance(ch, tuple) else (ch, None)
                if isinstance(result, ReolinkError):
                    _LOGGER.debug("%s, during getting of channel capabilities cmd_id %s", result, cmd_id)
                    continue
                if isinstance(result, BaseException):
                    raise result

                if cmd_id == 10:  # two way audio
                    root = XML.fromstring(result)
                    for audio in root.findall(".//audioStreamMode"):
                        if audio.text == "mixAudioStream":
                            self._add_capability("two_way_audio", channel)
                    if (talk_ability := self._parse_talk_ability(root)) is not None:
                        self._talk_ability[channel] = talk_ability
                        self._add_capability("talk", channel)
                if cmd_id == 483:  # hardwired chime
                    self._add_capability("hardwired_chime", channel)
                if cmd_id == 527:  # crossline detection
                    self._add_capability_smart_ai("ai_crossline", channel, 1)
                    self._parse_xml(cmd_id, result)
                elif cmd_id == 529:  # intrusion detection
                    self._add_capability_smart_ai("ai_intrusion", channel, 2)
                    self._parse_xml(cmd_id, result)
                elif cmd_id == 531:  # linger detection
                    self._add_capability_smart_ai("ai_linger", channel, 3)
                    self._parse_xml(cmd_id, result)
                elif cmd_id == 549:  # forgotten item
                    self._add_capability_smart_ai("ai_forgotten_item", channel, 4)
                    self._parse_xml(cmd_id, result)
                elif cmd_id == 551:  # taken item
                    self._add_capability_smart_ai("ai_taken_item", channel, 5)
                    self._parse_xml(cmd_id, result)
                elif cmd_id == 655:  # aiExtendRecord
                    self._add_capability("post_rec_ai", channel)
                elif cmd_id == "wifi":
                    self._add_capability("wifi", channel)
                elif cmd_id == "rules":
                    self._add_capability("rules", channel)
                elif cmd_id == "day_night_state":
                    newIspCfg = self.api_version("newIspCfg", channel)
                    if ((newIspCfg >> 13) & 1 or (newIspCfg >> 16) & 1) and self.http_api.daynight_threshold(channel) is not None:
                        self._add_capability("dayNightThreshold", channel)
                    if self.day_night_state(channel) is not None:
                        self._add_capability("day_night_state", channel)
                elif cmd_id == "GetAiCfg":
                    aiVersion = self.api_version("aitype", channel)
                    if (aiVersion >> 22) & 1 and result.get("cryDetectAbility") == "1":
                        self._add_capability("ai_cry", channel)
                    if (aiVersion >> 7) & 1:
                        self._add_capability("auto_track", channel)
                        if result.get("smartTrackModeAbility", 0).bit_count() > 1:
                            self._add_capability("auto_track_method", channel)
                elif cmd_id == "ptz_position":
                    if self.http_api.ptz_pan_position(channel, sub_ch) is not None:
                        self._add_capability("ptz_position", channel, sub_ch)
                        self._add_capability("ptz_pan_position", channel, sub_ch)
                    if self.http_api.ptz_tilt_position(channel, sub_ch) is not None:
                        self._add_capability("ptz_position", channel, sub_ch)
                        self._add_capability("ptz_tilt_position", channel, sub_ch)
                elif cmd_id == "privacy_mask":
                    if self.http_api._privacy_mask.get(channel, {}).get(sub_ch, {}).get("area"):
                        self._add_capability_sub("privacy_mask", channel, sub_ch)
                elif cmd_id == "ptz_preset":
                    if self.http_api.ptz_presets(channel, sub_ch):
                        self._add_capability_sub("ptz_presets", channel, sub_ch)
                elif cmd_id == "ptz_patrol":
                    if self.http_api.ptz_patrols(channel, sub_ch):
                        self._add_capability_sub("ptz_patrol", channel, sub_ch)
                elif cmd_id == "GetAudioCfg":
                    self._add_capability("volume", channel)
                    if self.api_version("doorbellVersion", channel) > 0 and "visitorLoudspeaker" in self.http_api._audio_settings.get(channel, {}):
                        self._add_capability("doorbell_button_sound", channel)
                    if self.http_api.volume_speak(channel) is not None:
                        self._add_capability("volume_speak", channel)
                    if self.http_api.volume_doorbell(channel) is not None:
                        self._add_capability("volume_doorbell", channel)
                    if (self.api_version("audioVersion", channel) >> 5) & 1 and "preAlarm" in self.http_api._audio_settings.get(channel, {}):
                        self._add_capability("pre_siren", channel)
                elif cmd_id == "GetAudioFileList":
                    self._add_capability("quick_reply", channel)
                    self._add_capability("play_quick_reply", channel)
                elif cmd_id == "GetAudioNoise":
                    self._add_capability("noise_reduction", channel)
                elif cmd_id == "GetPirInfo":
                    if self.http_api._pir.get(channel, {}).get("interval_max", 0) > 0:
                        self._add_capability("PIR_interval", channel)

    def _add_capability_sub(self, capability: str, channel: int, sub_channel: int | None = None, once: bool = False):
        """Add a capability flag that is either present on the sub_channels or on the channel as a whole (sub_channel None), not both.
        With once=True it only gets added to at most 1 channel for dual lens cameras."""
        ch_caps = self.capabilities[channel]
        if sub_channel is None:
            if any(capability in sub_caps for sub_caps in ch_caps.values()):
                return
        else:
            ch_caps[None].discard(capability)
        if once:
            self._add_capability_once(capability, channel, sub_channel)
            return
        ch_caps[sub_channel].add(capability)

    def _add_capability_smart_ai(self, capability: str, channel: int, bit: int):
        """Add a smart AI capability flag to the sub_channels that support it, or to the channel as a whole (sub_channel None)."""
        for sub_ch in self.http_api.sub_channels(channel):  # includes None for the channel as a whole
            if (self.api_version("smartAI", channel, sub_ch) >> bit) & 1:
                self._add_capability_sub(capability, channel, sub_ch)

    def _add_capability_once(self, capability: str, channel: int | None = None, sub_channel: int | None = None):
        """Add a capability flag, but make sure it only gets added to at most 1 channel for dual lens cameras."""
        if self.http_api._is_dual_lens and channel is not None:
            for ch in self.http_api._stream_channels:
                for sub_ch in self.http_api.sub_channels(ch):
                    if capability in self.capabilities[ch][sub_ch]:
                        return
        self.capabilities[channel][sub_channel].add(capability)

    def _add_capability(self, capability: str, channel: int | None = None, sub_channel: int | None = None):
        """Add a capability flag."""
        self.capabilities[channel][sub_channel].add(capability)

    def supported(self, channel: int | None, capability: str, sub_channel: int | None = None) -> bool:
        """Return if a capability is supported by a camera channel."""
        return capability in self.capabilities.get(channel, {}).get(sub_channel, set())

    def api_version(self, capability: str, channel: int | None = None, sub_channel: int | None = None, no_key_return: int = 0) -> int:
        """Return the api version of a capability, 0=not supported, >0 is supported"""
        ability_xml = self._abilities.get(channel, {}).get(sub_channel)
        if ability_xml is None:
            return no_key_return

        value = get_value_from_xml(ability_xml, capability, int)
        if value is None:
            return no_key_return

        return value

    @property
    def abilities(self) -> dict[int | str, Any]:
        """Return the abilities as a dictionary"""
        abilities_dict: dict[int | str, Any] = {}
        value: int | str
        for ch, sub_dict in self._abilities.items():
            for sub_ch, xml in sub_dict.items():
                pretty_key: str | int = ch if ch is not None else "Host"
                dict_to_add: dict[int | str, Any] = abilities_dict.setdefault(pretty_key, {})
                if sub_ch is not None:
                    pretty_sub_key = f"sub_channel_{sub_ch}"
                    dict_to_add = abilities_dict[pretty_key].setdefault(pretty_sub_key, {})
                for feature in xml:
                    if feature.text is not None:
                        try:
                            value = int(feature.text)
                        except ValueError:
                            value = feature.text
                        dict_to_add[feature.tag] = value
        return abilities_dict

    def _analyze_ability_info(self, ability_info: XML.Element, token: str, capability: dict[str, tuple[str, bool]]) -> None:
        """Analyze a ability info segment."""
        if (info := ability_info.find(token)) is not None:
            for info_ch in info.findall("subModule"):
                channel = self._get_channel_from_xml_element(info_ch)
                if channel is None:
                    continue
                ability = get_value_from_xml(info_ch, "abilityValue")
                if ability is None:
                    raise UnexpectedDataError(f"Baichuan host {self._host}: get_ability_info got unexpected data")
                for key, value in capability.items():
                    if key in ability:
                        cap, stream_channel = value
                        if stream_channel or channel in self.http_api._channels:
                            self._add_capability(cap, channel)

    async def _get_ability_info(self) -> None:
        """Get ability info as part of get_host_data."""
        xml = xmls.AbilityInfo.format(username=self._username)
        try:
            mess = await self.send(cmd_id=151, extension=xml)
            root = XML.fromstring(mess)
            if (ability_info := root.find("AbilityInfo")) is None:
                raise UnexpectedDataError(f"Baichuan host {self._host}: get_ability_info got unexpected data")
            self._analyze_ability_info(ability_info, "image", {"ledState_rw": ("ir_lights", False)})
        except ReolinkError:
            for channel in self.http_api._channels:
                self._add_capability("ir_lights", channel)
            raise

        self._analyze_ability_info(ability_info, "video", {"shelter_rw": ("privacy_mask_basic", True)})

    async def get_states(self, cmd_list: cmd_list_type = None, wake: dict[int, bool] | None = None) -> None:
        """Update the state information of polling data"""
        if cmd_list is None:
            cmd_list = {}
        if wake is None:
            wake = dict.fromkeys(self.http_api._channels, True)

        any_battery = any(self.http_api.supported(ch, "battery") for ch in self.http_api._channels)
        all_wake = all(wake.values())

        if self.http_api.is_battery and not all_wake:
            _LOGGER.debug("Reolink %s: is a battery camera and wake=False, skipping get_states", self.http_api.nvr_name)
            return

        def inc_host_cmd(cmd: str, no_wake_check=False) -> bool:
            return (cmd in cmd_list or not cmd_list) and (no_wake_check or (all_wake or not any_battery or cmd in NONE_WAKING_COMMANDS))

        def channel_wake(cmd: str, channel: int) -> bool:
            return wake[channel] or cmd in NONE_WAKING_COMMANDS or not self.http_api.supported(channel, "battery")

        def inc_cmd(cmd: str, channel: int) -> bool:
            return (channel in cmd_list.get(cmd, []) or not cmd_list or len(cmd_list.get(cmd, [])) == 1) and channel_wake(cmd, channel)

        def inc_ch_wake_cmd(cmd: str, channel: int | None = None):
            if channel is None:
                return inc_host_cmd(cmd, no_wake_check=True)
            return inc_cmd(cmd, channel)

        coroutines: list[Coroutine] = []
        # host
        if self.supported(None, "scenes") and inc_host_cmd("GetScene"):
            coroutines.append(self.get_scene())
        if self.http_api.supported(None, "wifi") and self.http_api.wifi_connection() and inc_host_cmd("115"):
            coroutines.append(self.get_wifi_signal())
        if self.supported(None, "chime"):  # always include to discover new chimes and update "online" status, not waking
            coroutines.append(self.GetDingDongList())
        if self.supported(None, "chime") and inc_host_cmd("GetDingDongCfg", no_wake_check=True):
            # None waking for Hub connected
            coroutines.append(self.GetDingDongCfg())

        # channels
        for channel in self.http_api._channels:
            if not self.http_api.camera_online(channel):
                continue

            if self.http_api.supported(channel, "wifi") and inc_cmd("115", channel):
                coroutines.append(self.get_wifi_signal(channel))

            if self.supported(channel, "rules"):
                if channel_wake("rules", channel):
                    coroutines.append(self.get_rule_ids(channel))
                if inc_cmd("rules", channel):
                    for rule_id in self.rule_ids(channel):
                        coroutines.append(self.get_rule(rule_id, channel))

            if self.supported(channel, "day_night_state") and inc_cmd("296", channel):
                coroutines.append(self.get_day_night_state(channel))

            if self.http_api.supported(channel, "chime") and inc_cmd("GetDingDongCfg", channel):
                coroutines.append(self.GetDingDongCfg(channel))

            if (
                self.supported(channel, "hardwired_chime")
                and channel in cmd_list.get("483", [])
                and (channel not in self._hardwired_chime_settings or (channel_wake("483", channel) and not self._hardwired_chime_settings.get(channel)))
            ):
                # only get the state if not known yet, cmd_id 483 can make the hardwired chime rattle a bit
                # Do not check for waking, this command will not be included in the first get_states when cmd_list is still empty (otherwise there always is a rattle there).
                # It will be retrieved once on the second get_states when the cmd_list is set, after the initial retrieval it will not be set anymore.
                self._hardwired_chime_settings.setdefault(channel, {})
                coroutines.append(self.get_ding_dong_ctrl(channel))

            if self.supported(channel, "ir_brightness") and inc_cmd("208", channel):
                coroutines.append(self.get_status_led(channel))

            if self.supported(channel, "color_temp") and inc_cmd("GetWhiteLed", channel):
                coroutines.append(self.get_floodlight(channel))

            if self.supported(channel, "ai_cry") and inc_cmd("299", channel):
                coroutines.append(self.GetAiCfg(channel))

            if self.supported(channel, "ai_yolo") and self.http_api.supported(channel, "ai_sensitivity") and inc_cmd("GetAiAlarm", channel):
                coroutines.append(self.get_yolo_settings(channel))

            if self.http_api.supported(channel, "PIR") and inc_cmd("GetPirInfo", channel):
                coroutines.append(self.GetPirInfo(channel))

            if self.supported(channel, "tamper") and inc_cmd("763", channel):
                coroutines.append(self._send_and_parse(763, channel))

            if self.supported(channel, "work_mode_battery") and inc_cmd("626", channel):
                coroutines.append(self._send_and_parse(626, channel))

            if self.supported(channel, "work_mode_powered") and inc_cmd("771", channel):
                coroutines.append(self._send_and_parse(771, channel))

            for sub_ch in self.http_api.sub_channels(channel):
                if self.supported(channel, "ptz_position", sub_ch) and inc_cmd("GetPtzCurPos", channel):
                    coroutines.append(self.get_ptz_position(channel, sub_ch))
                if self.http_api.supported(channel, "ptz_patrol", sub_ch) and inc_cmd("64", channel):
                    coroutines.append(self.get_ptz_patrol(channel, sub_ch))
                if sub_ch is not None:
                    # without sub_ch these settings are retrieved using the HTTP API
                    if self.supported(channel, "ptz_guard", sub_ch) and inc_cmd("GetPtzGuard", channel):
                        coroutines.append(self.get_ptz_guard(channel, sub_ch))
                    if self.supported(channel, "privacy_mask", sub_ch) and inc_cmd("GetMask", channel):
                        coroutines.append(self.GetMask(channel, sub_ch))

            if self.supported(channel, "pre_record") and inc_cmd("594", channel):
                coroutines.append(self.get_pre_recording(channel))

            if self.supported(channel, "volume") and inc_cmd("GetAudioCfg", channel):
                coroutines.append(self.GetAudioCfg(channel))

            if self.supported(channel, "noise_reduction") and inc_cmd("439", channel):
                coroutines.append(self.GetAudioNoise(channel))

            if self.http_api.is_battery:
                if self.http_api.supported(channel, "ai_crossline", any_sub=True) and inc_cmd("527", channel):
                    coroutines.append(self._send_and_parse(527, channel))
                if self.http_api.supported(channel, "ai_intrusion", any_sub=True) and inc_cmd("529", channel):
                    coroutines.append(self._send_and_parse(529, channel))
                if self.http_api.supported(channel, "ai_linger", any_sub=True) and inc_cmd("531", channel):
                    coroutines.append(self._send_and_parse(531, channel))
                if self.http_api.supported(channel, "ai_forgotten_item", any_sub=True) and inc_cmd("549", channel):
                    coroutines.append(self._send_and_parse(549, channel))
                if self.http_api.supported(channel, "ai_taken_item", any_sub=True) and inc_cmd("551", channel):
                    coroutines.append(self._send_and_parse(551, channel))

        # chimes
        for chime_id, chime in self.http_api._chime_list.items():
            if not chime.online:
                continue

            if inc_ch_wake_cmd("609", chime.channel):
                coroutines.append(self.get_ding_dong_silent(channel=chime.channel, chime_id=chime_id))

            if inc_host_cmd("DingDongOpt", no_wake_check=True) and chime.channel is None:
                # None waking for Hub connected, only update hub connected chimes, others are updated in api.py
                coroutines.append(self.get_DingDongOpt(chime_id=chime_id))

        if coroutines:
            try:
                async with asyncio.timeout(3 * TIMEOUT):
                    results = await asyncio.gather(*coroutines, return_exceptions=True)
            except asyncio.TimeoutError:
                if self._log_error:
                    _LOGGER.warning("Baichuan host %s: Timeout of 3*%s sec getting states", self._host, TIMEOUT)
                    self._log_error = False
                return
            self._log_error = True
            for result in results:
                if isinstance(result, ReolinkError):
                    _LOGGER.debug(result)
                    continue
                if isinstance(result, BaseException):
                    raise result

    @http_cmd("GetNetPort")
    async def get_ports(self, **_kwargs) -> dict[str, dict[str, str | int | bool]]:
        """Get the HTTP(S)/RTSP/RTMP/ONVIF port state"""
        mess = await self.send(cmd_id=37)

        root = XML.fromstring(mess)
        for protocol in root:
            for key in protocol:
                proto_key = protocol.tag.replace("Port", "").lower()
                sub_key = key.tag.replace(proto_key, "").lower()
                if key.text is None:
                    continue
                value: str | int | bool = key.text
                if sub_key == "port":
                    value = int(value)
                if sub_key == "enable":
                    value = int(value) == 1
                self._ports.setdefault(proto_key, {})[sub_key] = value

        if (bc_port := self._ports.get("server", {}).get("port")) is not None and bc_port != self.port:
            _LOGGER.warning("Baichuan host %s: baichuan port changed from %s to %s", self._host, self.port, bc_port)
            if TYPE_CHECKING:
                assert isinstance(bc_port, int)
            self.port = bc_port

        if self.rtsp_port is not None:
            self.http_api._rtsp_port = self.rtsp_port
        if self.rtmp_port is not None:
            self.http_api._rtmp_port = self.rtmp_port
        if self.onvif_port is not None:
            self.http_api._onvif_port = self.onvif_port
            self.http_api._subscribe_url = f"http://{self.http_api._host}:{self.onvif_port}/onvif/event_service"
        if self.rtsp_enabled is not None:
            self.http_api._rtsp_enabled = self.rtsp_enabled
        if self.rtmp_enabled is not None:
            self.http_api._rtmp_enabled = self.rtmp_enabled
        if self.onvif_enabled is not None:
            self.http_api._onvif_enabled = self.onvif_enabled

        return self._ports

    @http_cmd("SetNetPort")
    async def set_port_enabled(self, port: PortType | None = None, enable: bool | None = None, **kwargs) -> None:
        """set the HTTP(S)/RTSP/RTMP/ONVIF port"""
        if port is None or enable is None:
            net = kwargs.get("NetPort", {})
            if (val := net.get("onvifEnable")) is not None:
                await self.set_port_enabled(PortType.onvif, val == 1)
            if (val := net.get("rtmpEnable")) is not None:
                await self.set_port_enabled(PortType.rtmp, val == 1)
            if (val := net.get("rtspEnable")) is not None:
                await self.set_port_enabled(PortType.rtsp, val == 1)
            return

        xml_body = XML.Element("body")
        main = XML.SubElement(xml_body, port.value.capitalize() + "Port", version="1.1")
        sub = XML.SubElement(main, "enable")
        sub.text = "1" if enable else "0"

        await self.send(cmd_id=36, body=xml_body)

    @http_cmd(["GetDevInfo", "GetChnTypeInfo"])
    async def get_info(self, channel: int | None = None) -> dict[str, str]:
        """Get the device info of the host or a channel"""
        if channel is None:
            mess = await self.send(cmd_id=80)
        else:
            try:
                mess = await self.send(cmd_id=318, channel=channel)
            except ReolinkError:
                if not self.http_api._GetChnTypeInfo_present:
                    raise
                if self.http_api.is_nvr and self.http_api._channel_online_check.get(channel, True):
                    _LOGGER.warning("Baichuan host %s: GetChnTypeInfo failed, camera %s, channel %s is offline", self._host, self.http_api.camera_name(channel), channel)
                self.http_api._channel_online_check[channel] = False
                raise
            self.http_api._GetChnTypeInfo_present = True
            self.http_api._channel_online_check[channel] = True
        self._dev_info[channel] = get_keys_from_xml(mess, ["type", "hardwareVersion", "firmwareVersion", "itemNo", "serialNumber", "name"])
        dev_info = self._dev_info[channel]

        # see login for is_nvr/is_hub
        if "name" in dev_info:
            self.http_api._name[channel] = dev_info["name"]
        if "type" in dev_info:
            self.http_api._model[channel] = dev_info["type"]
        if "hardwareVersion" in dev_info:
            self.http_api._hw_version[channel] = dev_info["hardwareVersion"]
        if "itemNo" in dev_info:
            self.http_api._item_number[channel] = dev_info["itemNo"]
        if "serialNumber" in dev_info:
            self.http_api._serial[channel] = dev_info["serialNumber"]
        if dev_info.get("firmwareVersion") not in ["", None]:
            self.http_api._sw_version[channel] = dev_info["firmwareVersion"]
            try:
                self.http_api._sw_version_object[channel] = SoftwareVersion(self.http_api._sw_version[channel])
            except UnexpectedDataError as err:
                _LOGGER.debug("Reolink %s: %s", self.http_api.camera_name(channel), err)

        return self._dev_info[channel]

    @http_cmd("GetOsd")
    async def GetOsd(self, channel: int) -> None:
        """Get the On Screen Display settings"""
        mess = await self.send(cmd_id=44, channel=channel)
        if not self.http_api._GetChannelStatus_present or not self.http_api._GetChannelStatus_has_name:
            root = XML.fromstring(mess)
            for ch_name in root.findall(".//OsdChannelName"):
                ch = self._get_channel_from_xml_element(ch_name)
                value = get_value_from_xml(ch_name, "name")
                if ch is None or value is None:
                    continue
                self.http_api._name[ch] = value

    @http_cmd("GetHddInfo")
    async def GetHddInfo(self) -> None:
        """Get the storage device info"""
        mess = await self.send(cmd_id=102)
        root = XML.fromstring(mess)
        hdd_list = []
        for hdd in root.findall(".//HddInfo"):
            data = get_keys_from_xml(
                hdd,
                {
                    "capacity": ("capacityG", int),
                    "capacityM": ("capacityM", int),
                    "remainSize": ("remainSizeG", int),
                    "remainSizeM": ("remainSizeM", int),
                    "format": ("format", int),
                    "mount": ("mount", int),
                    "number": ("number", int),
                    "storageType": ("storageType", int),
                },
            )
            data["capacity"] = data.get("capacityG", 0) * 1000 + data.get("capacityM", 0)
            data["size"] = data.get("remainSizeG", 0) * 1000 + data.get("remainSizeM", 0)
            hdd_list.append(data)
        self.http_api._hdd_info = hdd_list

    @http_cmd("GetEnc")
    async def GetEnc(self, channel: int) -> None:
        """Get the encoding info of a channel"""
        await self._send_and_parse(56, channel)

    @http_cmd("SetEnc")
    async def SetEnc(self, channel: int | None = None, stream: str | None = None, encoding: str | None = None, **kwargs) -> None:
        """Set the encoding info of a stream"""
        param = kwargs.get("Enc", {})
        param_sub = param.get("subStream", {})
        param_main = param.get("mainStream", {})
        audio = param.get("audio")
        sub_bitrate = param_sub.get("bitRate")
        sub_frameRate = param_sub.get("frameRate")
        main_bitrate = param_main.get("bitRate")
        main_frameRate = param_main.get("frameRate")
        if channel is None:
            channel = param.get("channel")
        if channel is None:
            raise InvalidParameterError(f"Baichuan host {self._host}: SetEnc channel not defined")

        mess = await self.send(cmd_id=56, channel=channel)
        xml_body = XML.fromstring(mess)

        if stream is not None and encoding is not None:
            xml_stream = xml_body.find(f".//{stream}Stream")
            if xml_stream is None:
                raise InvalidParameterError(f"Baichuan host {self._host}: SetEnc could not find stream {stream} in XML")
            if (xml_encoding := xml_stream.find(".//videoEncType")) is not None:
                encoding_int = 1 if encoding == "h265" else 0
                xml_encoding.text = str(encoding_int)

        if audio is not None:
            for xml_audio in xml_body.findall(".//audio"):
                xml_audio.text = str(audio)
        xml_sub = xml_body.find(".//subStream")
        if xml_sub is not None:
            if sub_bitrate is not None and (xml_sub_bitrate := xml_sub.find(".//bitRate")) is not None:
                xml_sub_bitrate.text = str(sub_bitrate)
            if sub_frameRate is not None and (xml_sub_framerate := xml_sub.find(".//frame")) is not None:
                xml_sub_framerate.text = str(sub_frameRate)
        xml_main = xml_body.find(".//mainStream")
        if xml_main is not None:
            if main_bitrate is not None and (xml_main_bitrate := xml_main.find(".//bitRate")) is not None:
                xml_main_bitrate.text = str(main_bitrate)
            if main_frameRate is not None and (xml_main_framerate := xml_main.find(".//frame")) is not None:
                xml_main_framerate.text = str(main_frameRate)

        await self.send(cmd_id=57, channel=channel, body=xml_body)

    @http_cmd(["GetImage", "GetIsp"])
    async def GetImage(self, channel: int, **_kwargs) -> None:
        """Get the image settings"""
        await self._send_and_parse(26, channel)
        if self.supported(channel, "day_night_state"):
            try:
                await self._send_and_parse(296, channel)
            except ReolinkError as err:
                _LOGGER.debug(err)

    @http_cmd("SetImage")
    async def SetImage(self, **kwargs) -> None:
        """Set the image settings"""
        param = kwargs["Image"]
        channel = param.get("channel")
        mess = await self.send(cmd_id=26, channel=channel)
        xml_body = XML.fromstring(mess)

        if (bright := param.get("bright")) is not None and (xml_bright := xml_body.find("VideoInput/bright")) is not None:
            xml_bright.text = str(bright)
        if (contrast := param.get("contrast")) is not None and (xml_contrast := xml_body.find("VideoInput/contrast")) is not None:
            xml_contrast.text = str(contrast)
        if (saturation := param.get("saturation")) is not None and (xml_saturation := xml_body.find("VideoInput/saturation")) is not None:
            xml_saturation.text = str(saturation)
        if (hue := param.get("hue")) is not None and (xml_hue := xml_body.find("VideoInput/hue")) is not None:
            xml_hue.text = str(hue)
        if (sharpen := param.get("sharpen")) is not None and (xml_sharpen := xml_body.find("VideoInput/sharpen")) is not None:
            xml_sharpen.text = str(sharpen)

        await self.send(cmd_id=25, channel=channel, body=xml_body)

    @http_cmd("SetIsp")
    async def SetIsp(self, **kwargs) -> None:
        """Set the ISP settings"""
        param = kwargs["Isp"]
        channel = param.get("channel")
        mess = await self.send(cmd_id=26, channel=channel)
        xml_body = XML.fromstring(mess)

        val: int | str | None = None
        if (val := param.get("dayNight")) is not None and (xml_val := xml_body.find("InputAdvanceCfg/DayNight/mode")) is not None:
            val = str(val).replace("&", "And")
            val = val[0].lower() + val[1:]
            xml_val.text = val
        if (val := param.get("binningMode")) is not None and (xml_val := xml_body.find(".//binning_mode")) is not None:
            xml_val.text = str(val)
        if (val := param.get("hdr")) is not None and (xml_val := xml_body.find(".//hdrSwitch")) is not None:
            xml_val.text = str(val)
        if (val := param.get("exposure")) is not None and (xml_val := xml_body.find("InputAdvanceCfg/Exposure/mode")) is not None:
            xml_val.text = val.lower()
        if (
            (val := param.get("antiFlicker")) is not None
            and (xml_val := xml_body.find("InputAdvanceCfg/PowerLineFrequency/mode")) is not None
            and (xml_val2 := xml_body.find("InputAdvanceCfg/PowerLineFrequency/enable")) is not None
        ):
            inv_ANTI_FLICKER_MAP = {v: k for k, v in ANTI_FLICKER_MAP.items()}
            val = inv_ANTI_FLICKER_MAP[val]
            if val == "off":
                xml_val2.text = "0"
            else:
                xml_val.text = val
                xml_val2.text = "1"

        if val is not None:
            await self.send(cmd_id=25, channel=channel, body=xml_body)

        if (val := param.get("dayNightThreshold")) is not None:
            mess = await self.send(cmd_id=296, channel=channel)
            xml_body = XML.fromstring(mess)

            if (xml_val := xml_body.find(".//cur")) is not None:
                xml_val.text = str(val)

            await self.send(cmd_id=297, channel=channel, body=xml_body)

    async def snapshot(self, channel: int, iLogicChannel: int = 0, snapType: str = "sub", **_kwargs) -> bytes:
        """Get a JPEG snapshot image"""
        xml = xmls.Snap.format(channel=channel, logicChannel=iLogicChannel, stream=snapType)
        mess, image = await self.send_payload(cmd_id=109, channel=channel, body=xml)

        image_size = get_value_from_xml(mess, "pictureSize", int)
        if image_size is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: Did not receive image size for snapshot channel {channel}")

        if image_size != len(image):
            raise UnexpectedDataError(f"Baichuan host {self._host}: received snapshot image size {len(image)} does not match expected size {image_size} for channel {channel}")

        return image

    async def snapshot_past(self, channel: int, time: datetime, snapType: str = "sub", ffmpeg: str = "ffmpeg", sub_channel: int | None = None) -> bytes:
        """Get a JPEG image from a past recording (thumbnail)"""
        end = time + timedelta(seconds=10)
        telephoto = sub_channel == 1
        if snapType in {"autotrack_main", "telephoto_main", "ext"} or (telephoto and "main" in snapType):
            stream_type = "externStream"
        elif snapType in {"autotrack_sub", "telephoto_sub", "mobile"} or telephoto:
            stream_type = "mobileStream"
        elif "main" in snapType:
            stream_type = "mainStream"
        else:
            stream_type = "subStream"
        uid = self._uid_xml(channel, "snapshot_past")
        xml = xmls.CoverPreview.format(channel=channel, uid=uid, stream_type=stream_type, time_range=xml_time_range(time, end))
        _mess, payload = await self.send_payload(cmd_id=298, body=xml)

        media = MediaStream(first_i_frame_only=True)
        media.decode_chunk(payload)
        return await media.to_jpeg(ffmpeg)

    @http_cmd("GetP2p")
    async def get_uid(self) -> None:
        """Get the UID of the host"""
        mess = await self.send(cmd_id=114)
        value = get_value_from_xml(mess, "uid")
        if value is not None:
            self.http_api._uid[None] = value

    async def get_channel_uids(self) -> None:
        """Get a channel list containing the UIDs"""
        # the NVR sends a message with cmd_id 145 when connecting, but it seems to not allow requesting that id.
        await self.send(cmd_id=145)

    @http_cmd("GetLocalLink")
    async def get_network_info(self, channel: int | None = None, **_kwargs) -> dict[str, str]:
        """Get the network info including MAC of the host or a channel"""
        if channel is None:
            mess = await self.send(cmd_id=76)
            mess_link = await self.send(cmd_id=93)
        else:
            mess = await self.send(cmd_id=76, channel=channel)
            if self.http_api.api_version("supportWiFi", channel) > 0 or self.http_api._is_hub:
                try:
                    await self.get_wifi_signal(channel)
                except ReolinkError as err:
                    _LOGGER.debug(err)
        self._network_info[channel] = get_keys_from_xml(mess, ["ip", "mac"])

        if channel is None:
            link_dict = get_keys_from_xml(mess_link, ["type"])
            if (link := link_dict.get("type")) is not None:
                self.http_api._local_link.setdefault("LocalLink", {})["activeLink"] = link
            if (mac := self.mac_address()) is not None:
                self.http_api._mac_address = mac
        else:
            signal = self.http_api.wifi_signal(channel)
            if signal is not None:
                if signal == 100:
                    self._wifi_connection[channel] = False
                else:
                    self._wifi_connection[channel] = True

        return self._network_info[channel]

    @http_cmd("GetUser")
    async def GetUser(self) -> None:
        """Get the user list"""
        xml = xmls.UserList.format(username=self._username)
        try:
            mess = await self.send(cmd_id=58, extension=xml)
        except ApiError as err:
            if err.rspCode != 400:
                raise
            _LOGGER.debug("Baichuan host %s: user list not supported, assuming admin user", self._host)
            self.http_api._users = [{"userName": self._username, "userLevel": "1", "level": "admin"}]
            return
        root = XML.fromstring(mess)
        self.http_api._users = []
        for user in root.findall(".//User"):
            values = get_keys_from_xml(user, ["userName", "userLevel"])

            if values.get("userLevel") == "1":
                values["level"] = "admin"
            else:
                values["level"] = "guest"
            self.http_api._users.append(values)

    async def get_wifi_ssid(self, channel: int) -> None:
        """Get the wifi ssid and link type"""
        mess = await self.send(cmd_id=116, channel=channel, body=xmls.WifiSSID)
        get_value_from_xml(mess, "ssid", str)

    async def get_wifi_signal(self, channel: int | None = None) -> None:
        """Get the wifi signal of the host"""
        mess = await self.send(cmd_id=115, channel=channel)
        value = get_value_from_xml(mess, "signal")
        if value is not None:
            self.http_api._wifi_signal[channel] = int(value)

    @http_cmd("GetPtzCurPos")
    async def get_ptz_position(self, channel: int, sub_channel: int | None = None) -> None:
        """Get the current PTZ position"""
        await self._send_and_parse(433, channel, sub_channel)

    @http_cmd("GetZoomFocus")
    async def get_zoom_focus(self, channel: int) -> None:
        """Get the current Zoom/Focus"""
        await self._send_and_parse(294, channel)

    @http_cmd("StartZoomFocus")
    async def StartZoomFocus(self, channel: int | None = None, command: str | None = None, pos: int | None = None, **kwargs) -> None:
        """Set the Zoom/Focus"""
        if channel is None or command is None or pos is None:
            param = kwargs["ZoomFocus"]
            channel = param["channel"]
            command = param["op"]
            pos = param["pos"]

        xml = xmls.StartZoomFocus.format(channel=channel, command=command, pos=pos)
        await self.send(cmd_id=295, channel=channel, body=xml)

    @http_cmd("GetPtzPreset")
    async def get_ptz_preset(self, channel: int, sub_channel: int | None = None) -> None:
        """Get the PTZ preset list"""
        mess = await self.send(cmd_id=190, channel=channel, sub_channel=sub_channel)
        root = XML.fromstring(mess)
        presets: dict[str, int] = {}
        for preset in root.findall(".//preset"):
            data = get_keys_from_xml(preset, {"id": ("id", int), "name": ("name", str)})
            if "name" in data and "id" in data:
                presets[data["name"]] = data["id"]

        self.http_api._ptz_presets.setdefault(channel, {})[sub_channel] = presets

    async def get_lens_type(self, channel: int, sub_channel: int | None = None) -> None:
        """Get the lens type of a (sub) channel"""
        mess = await self.send(cmd_id=738, channel=channel, sub_channel=sub_channel)
        lens_type = get_value_from_xml(mess, "lensType")
        if lens_type:
            self._lens_type.setdefault(channel, {})[sub_channel] = lens_type

    @http_cmd("GetPtzGuard")
    async def get_ptz_guard(self, channel: int, sub_channel: int | None = None) -> None:
        """Get the PTZ Guard settings"""
        mess = await self.send(cmd_id=332, channel=channel, sub_channel=sub_channel)
        data = get_keys_from_xml(mess, {"timeout": ("timeout", int), "benable": ("benable", int), "bvalid": ("bexistPos", int)})
        self.http_api._ptz_guard_settings.setdefault(channel, {}).setdefault(sub_channel, {}).update(data)

    @http_cmd("SetPtzGuard")
    async def set_ptz_guard(self, sub_channel: int | None = None, **kwargs) -> None:
        """Set the PTZ Guard settings"""
        param = kwargs["PtzGuard"]
        channel = param["channel"]
        if param.get("cmdStr") == "toPos":
            cmd_str = "toGrd"
        else:
            cmd_str = "setGrd"

        await self.get_ptz_guard(channel, sub_channel)
        val = self.http_api._ptz_guard_settings.get(channel, {}).get(sub_channel, {})

        enable = param.get("benable", val.get("benable", 1))
        timeout = param.get("timeout", val.get("timeout", 60))
        set_pos = param.get("bSaveCurrentPos", 0)

        xml = xmls.PtzGuard.format(channel=channel, enable=enable, cmd_str=cmd_str, timeout=timeout, set_pos=set_pos)
        await self.send(cmd_id=331, channel=channel, sub_channel=sub_channel, body=xml)
        if cmd_str == "setGrd":
            await self.get_ptz_guard(channel, sub_channel)

    async def get_ptz_patrol(self, channel: int, sub_channel: int | None = None) -> None:
        """Get the PTZ patrol info"""
        mess = await self.send(cmd_id=64, channel=channel, sub_channel=sub_channel)
        root = XML.fromstring(mess)
        cruising = None
        patrols: dict[str, int] = {}
        for cruise in root.findall(".//cruiseList/cruise"):
            data = get_keys_from_xml(cruise, {"patrolId": ("id", int), "enable": ("enable", int), "cruising": ("cruising", int), "name": ("name", str)})
            cruising = cruising or data.get("cruising") == 1
            if "id" in data and data.get("enable") == 1:
                patrols[data.get("name") or f"patrol {data['id']}"] = data["id"]
        self._ptz_patrol_cruising.setdefault(channel, {})[sub_channel] = cruising
        self.http_api._ptz_patrols.setdefault(channel, {})[sub_channel] = patrols

    @http_cmd("Set3DPos")
    async def set_ptz_3d_zoom(self, **kwargs) -> None:
        params = kwargs.get("3DPos", kwargs)
        channel = params.get("channel", 0)
        xml = xmls.Ptz3DLocation.format(
            channel=channel,
            pos_x=params["posX"],
            pos_y=params["posY"],
            pos_width=params["posWidth"],
            pos_height=params["posHeight"],
            speed=params.get("speed", 20),
            width=params["width"],
            height=params["height"],
        )
        await self.send(cmd_id=445, channel=channel, body=xml)

    @http_cmd("PtzCheck")
    async def ptz_callibrate(self, channel: int, sub_channel: int | None = None) -> None:
        await self.send(cmd_id=341, channel=channel, sub_channel=sub_channel)

    @http_cmd("PtzCtrl")
    async def set_ptz_command(self, channel: int, op: str, speed: int | None = None, sub_channel: int | None = None, **kwargs) -> None:
        xml_base = xmls.PtzControl.format(channel=channel, command=op)
        xml_body = XML.fromstring(xml_base.lstrip("\n"))

        if speed is not None and (xml_speed := xml_body.find(".//PtzControl")) is not None:
            XML.SubElement(xml_speed, "speed").text = str(speed)
        if (id_val := kwargs.get("id")) is not None:
            if op == "ToPos":  # preset
                xml = xmls.PtzPreset.format(channel=channel, preset_id=id_val)
                await self.send(cmd_id=19, channel=channel, sub_channel=sub_channel, body=xml)
                return
            if op not in {"StartPatrol", "StopPatrol"} or (xml_control := xml_body.find(".//PtzControl")) is None:
                raise NotSupportedError(f"PTZ command '{op}' with id not supported")
            XML.SubElement(xml_control, "patrolId").text = str(id_val)

        await self.send(cmd_id=18, channel=channel, sub_channel=sub_channel, body=xml_body)

    @http_cmd(["GetAlarm", "GetMdAlarm"])
    async def GetMdAlarm(self, channel: int | None = None, **kwargs) -> None:
        """Get the motion sensitivity"""
        channel = kwargs.get("Alarm", {}).get("channel", channel)
        mess = await self.send(cmd_id=46, channel=channel)
        root = XML.fromstring(mess)

        info = root.find(".//sensInfoNew")
        if info is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: GetMdAlarm fallback channel {channel} got unexpected data")
        sens = get_value_from_xml(info, "sensitivityDefault", int)
        if sens is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: GetMdAlarm fallback channel {channel} got unexpected data")
        if self.http_api.baichuan_only:
            self.http_api._api_version["GetMdAlarm"] = 1
        self.http_api._md_alarm_settings.setdefault(channel, {})["useNewSens"] = 1
        self.http_api._md_alarm_settings[channel].setdefault("newSens", {})["sensDef"] = sens

    @http_cmd(["SetAlarm", "SetMdAlarm"])
    async def SetMdAlarm(self, **kwargs) -> None:
        """Set the motion sensitivity"""
        channel = kwargs.get("MdAlarm", {}).get("channel")
        if channel is None:
            channel = kwargs.get("Alarm", {}).get("channel")
        sensitivity = kwargs.get("MdAlarm", {}).get("newSens", {}).get("sensDef")
        if sensitivity is None:
            sensitivity = kwargs.get("Alarm", {}).get("sens", [{}])[0].get("sensitivity")
        if channel is None or sensitivity is None:
            raise InvalidParameterError(f"Baichuan host {self._host}: invalid param for SetMdAlarm channel {channel}")

        mess = await self.send(cmd_id=46, channel=channel)
        xml_body = XML.fromstring(mess)

        info = xml_body.find(".//sensInfoNew")
        if info is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: SetMdAlarm fallback channel {channel} got unexpected data")
        xml_sensitivity = info.find(".//sensitivityDefault")
        if xml_sensitivity is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: SetMdAlarm fallback channel {channel} got unexpected data")
        xml_sensitivity.text = str(sensitivity)

        await self.send(cmd_id=47, channel=channel, body=xml_body)

    @http_cmd("GetAiAlarm")
    async def GetAiAlarm(self, channel: int, ai_type: str) -> None:
        """Get the AI detection sensitivity/delay"""
        xml = xmls.GetAiAlarm.format(channel=channel, ai_type=ai_type)
        mess = await self.send(cmd_id=342, channel=channel, body=xml)
        self._parse_xml(342, mess)

    async def GetAllAiAlarm(self, channel: int) -> None:
        """Get all the AI detection sensitivities/delays"""
        coroutines: list[Coroutine] = []
        for ai_type in self.http_api.ai_supported_types(channel):
            if ai_type == "cry":
                continue
            coroutines.append(self.GetAiAlarm(channel, ai_type))
        if coroutines:
            await asyncio.gather(*coroutines)

    @http_cmd("SetAiAlarm")
    async def SetAiAlarm(self, **kwargs) -> None:
        """Set the AI detection sensitivity/delay"""
        param = kwargs.get("AiAlarm", {})
        channel = param.get("channel")
        ai_type = param.get("ai_type")
        sensitivity = param.get("sensitivity")
        stay_time = param.get("stay_time")
        if channel is None or ai_type is None:
            raise InvalidParameterError(f"Baichuan host {self._host}: invalid param for SetAiAlarm channel {channel}")

        xml = xmls.GetAiAlarm.format(channel=channel, ai_type=ai_type)
        mess = await self.send(cmd_id=342, channel=channel, body=xml)
        xml_body = XML.fromstring(mess)

        if sensitivity is not None and (xml_sensitivity := xml_body.find(".//sensitivity")) is not None:
            xml_sensitivity.text = str(sensitivity)
        if stay_time is not None and (xml_stay_time := xml_body.find(".//stayTime")) is not None:
            xml_stay_time.text = str(stay_time)

        await self.send(cmd_id=343, channel=channel, body=xml_body)

    @http_cmd("GetAiCfg")
    async def GetAiCfg(self, channel: int) -> dict:
        """Get the AiCfg containing the cry detection and auto tracking"""
        mess = await self.send(cmd_id=299, channel=channel)
        data = get_keys_from_xml(
            mess,
            {
                "cryDetectAbility": ("cryDetectAbility", str),
                "cryDetectLevel": ("cryDetectLevel", int),
                "smartTrack": ("bSmartTrack", int),
                "smartTrackMode": ("aiTrack", int),
                "smartTrackModeAbility": ("smartTrackModeAbility", int),
                "smartTrackObjectDisappearDelay": ("aiDisappearBackTime", int),
                "smartTrackObjectStopDelay": ("aiStopBackTime", int),
            },
        )
        self.http_api._auto_track_settings.setdefault(channel, {}).update(data)
        if (cry_sensitivity := data.get("cryDetectLevel")) is not None:
            self._cry_sensitivity[channel] = cry_sensitivity
        return data  # used in capability detection

    @http_cmd("SetAiCfg")
    async def SetAiCfg(self, channel: int, cry_sensitivity: int | None = None, **kwargs) -> None:
        """Set the AiCfg containing the cry detection and auto tracking"""
        mess = await self.send(cmd_id=299, channel=channel)
        xml_body = XML.fromstring(mess)

        if cry_sensitivity is not None and (xml_cry_sensitivity := xml_body.find(".//cryDetectLevel")) is not None:
            xml_cry_sensitivity.text = str(cry_sensitivity)
        if (smartTrack := kwargs.get("bSmartTrack")) is not None and (xml_smart_track := xml_body.find(".//smartTrack")) is not None:
            xml_smart_track.text = str(smartTrack)
        if (smartTrackMode := kwargs.get("aiTrack")) is not None and (xml_smartTrackMode := xml_body.find(".//smartTrackMode")) is not None:
            xml_smartTrackMode.text = str(smartTrackMode)
        if (DisappearDelay := kwargs.get("aiDisappearBackTime")) is not None and (xml_DisappearDelay := xml_body.find(".//smartTrackObjectDisappearDelay")) is not None:
            xml_DisappearDelay.text = str(DisappearDelay)
        if (StopDelay := kwargs.get("aiStopBackTime")) is not None and (xml_StopDelay := xml_body.find(".//smartTrackObjectStopDelay")) is not None:
            xml_StopDelay.text = str(StopDelay)

        await self.send(cmd_id=300, channel=channel, body=xml_body)
        if cry_sensitivity is not None:
            await self.GetAiCfg(channel)

    async def set_cry_detection(self, channel: int, sensitivity: int) -> None:
        return await self.SetAiCfg(channel=channel, cry_sensitivity=sensitivity)

    @http_cmd("GetPtzTraceSection")
    async def get_track_limit(self, channel: int | None = None, **kwargs) -> None:
        """Get the auto tracking limits"""
        if channel is None:
            channel = kwargs.get("PtzTraceSection", {}).get("channel")
        mess = await self.send(cmd_id=434, channel=channel)
        data = get_keys_from_xml(
            mess,
            {
                "leftLimit": ("LimitLeft", int),
                "rightLimit": ("LimitRight", int),
            },
        )
        self.http_api._auto_track_limits.setdefault(channel, {}).update(data)

    @http_cmd("SetPtzTraceSection")
    async def set_track_limit(self, **kwargs) -> None:
        """Set the auto tracking limits"""
        param = kwargs.get("PtzTraceSection", {})
        channel = param["channel"]

        mess = await self.send(cmd_id=434, channel=channel)
        xml_body = XML.fromstring(mess)

        if (leftLimit := param.get("LimitLeft")) is not None and (xml_leftLimit := xml_body.find(".//leftLimit")) is not None:
            xml_leftLimit.text = str(leftLimit)
        if (rightLimit := param.get("LimitRight")) is not None and (xml_rightLimit := xml_body.find(".//rightLimit")) is not None:
            xml_rightLimit.text = str(rightLimit)

        await self.send(cmd_id=435, channel=channel, body=xml_body)

    async def get_yolo_settings(self, channel: int) -> None:
        """Get the yoloworld AI settings"""
        mess = await self.send(cmd_id=628, channel=channel)
        root = XML.fromstring(mess)
        self.http_api._ai_alarm_settings.setdefault(channel, {})
        for conf in root.findall(".//YoloWorldCfg"):
            data = get_keys_from_xml(conf, {"type": ("type", str), "sensitivity": ("sensitivity", int), "stayTime": ("stay_time", int)})
            if (ai_type := data.get("type")) is not None:
                data.pop("type")
                ai_type = YOLO_CONVERSION.get(ai_type, ai_type)
                self.http_api._ai_alarm_settings[channel][ai_type] = data

    async def set_yolo_settings(self, channel: int, ai_type: str, sensitivity: int | None = None, delay: int | None = None) -> None:
        mess = await self.send(cmd_id=628, channel=channel)
        xml_body = XML.fromstring(mess)

        for conf in xml_body.findall(".//YoloWorldCfg"):
            conf_ai_type = get_value_from_xml(conf, "type")
            if conf_ai_type is None:
                continue
            conf_ai_type = YOLO_CONVERSION.get(conf_ai_type, conf_ai_type)
            if conf_ai_type == ai_type:
                if sensitivity is not None and (xml_sensitivity := conf.find(".//sensitivity")) is not None:
                    xml_sensitivity.text = str(sensitivity)
                if delay is not None and (xml_delay := conf.find(".//stayTime")) is not None:
                    xml_delay.text = str(delay)
                break

        await self.send(cmd_id=629, channel=channel, body=xml_body)
        await self.get_yolo_settings(channel)

    @http_cmd("GetBatteryInfo")
    async def get_battery_info(self, channel: int) -> None:
        """Get the BatteryInfo"""
        await self._send_and_parse(253, channel)

    async def set_work_mode_battery(self, channel: int, mode: str) -> None:
        """Set the battery mode"""
        mess = await self.send(cmd_id=626, channel=channel)
        xml_body = XML.fromstring(mess)

        if (xml_mode := xml_body.find("BatteryMode/batteryMode")) is not None:
            mode_list = [val.name for val in BatteryModeIntEnum]
            if mode not in mode_list:
                raise InvalidParameterError(f"Baichuan host {self._host}: set_work_mode_battery mode {mode} not in {mode_list}")
            mode_int = BatteryModeIntEnum[mode].value
            xml_mode.text = str(mode_int)
        if (xml_mode_str := xml_body.find("BatteryMode/batteryModeStr")) is not None:
            mode_list = [val.name for val in BatteryModeStrEnum]
            if mode not in mode_list:
                raise InvalidParameterError(f"Baichuan host {self._host}: set_work_mode_battery mode {mode} not in {mode_list}")
            mode_str = BatteryModeStrEnum[mode].value
            mode_list = self._work_mode_battery_list.get(channel, [])
            mode_str = next((item for item in mode_list if item.startswith(mode_str)), mode_str)  # Add back the V2 if needed
            xml_mode_str.text = str(mode_str)

        await self.send(cmd_id=627, channel=channel, body=xml_body)
        await self._send_and_parse(cmd_id=626, channel=channel)

    async def set_work_mode_powered(self, channel: int, mode: str) -> None:
        """Set the powered work mode"""
        mess = await self.send(cmd_id=771, channel=channel)
        xml_body = XML.fromstring(mess)

        if (xml_mode := xml_body.find(".//adapterWorkMode")) is not None:
            mode_list = self._work_mode_powered_list.get(channel, [mode])
            if mode not in mode_list:
                raise InvalidParameterError(f"Baichuan host {self._host}: set_work_mode_powered mode {mode} not in {mode_list}")
            xml_mode.text = mode

        await self.send(cmd_id=772, channel=channel, body=xml_body)
        await self._send_and_parse(cmd_id=771, channel=channel)

    async def get_day_night_state(self, channel: int) -> None:
        """Get the day night state"""
        await self._send_and_parse(296, channel)

    async def get_pre_recording(self, channel: int) -> None:
        """Get the pre recording settings"""
        mess = await self.send(cmd_id=594, channel=channel)
        root = XML.fromstring(mess)
        self._pre_record_state[channel] = get_keys_from_xml(
            root,
            {"enable": ("enabled", int), "value": ("batteryStop", int), "preTime": ("preTime", int), "fps": ("fps", int), "usePlanList": ("schedule", int)},
        )
        fps_list = []
        listOfFps_xml = root.find(".//listOfFps")
        if listOfFps_xml is not None:
            for item in listOfFps_xml:
                if item.text is not None:
                    fps_list.append(item.text)
        if not fps_list:
            fps_list = ["1", "2", "5"]
        self._pre_record_state[channel]["fps_list"] = fps_list

    async def set_pre_recording(self, channel: int, enabled: bool | None = None, time: int | None = None, fps: int | None = None, battery_stop: int | None = None) -> None:
        """Set the pre recording settings"""
        await self.get_pre_recording(channel)
        data = self._pre_record_state[channel]

        enable_str = data["enabled"]
        if enabled is not None:
            enable_str = "1" if enabled else "0"
        if time is None:
            time = data["preTime"]
        if fps is None:
            fps = data["fps"]
        if battery_stop is None:
            battery_stop = data["batteryStop"]

        xml = xmls.PreRecord.format(
            enable=enable_str,
            batteryStop=battery_stop,
            preTime=time,
            fps=fps,
            schedule=data["schedule"],
        )
        await self.send(cmd_id=595, channel=channel, body=xml)
        await self.get_pre_recording(channel)

    async def get_privacy_mode(self, channel: int = 0) -> None:
        """Get the privacy mode state"""
        await self._send_and_parse(574, channel)

    async def set_privacy_mode(self, channel: int = 0, enable: bool = False) -> None:
        """Set the privacy mode"""
        enable_str = "1" if enable else "0"
        xml = xmls.SetPrivacyMode.format(enable=enable_str)
        await self.send(cmd_id=575, channel=channel, body=xml)
        # get the new privacy mode status
        await self.get_privacy_mode(channel)

    @http_cmd("GetMask")
    async def GetMask(self, channel: int, sub_channel: int | None = None, **_kwargs) -> None:
        """Get the privacy mask"""
        mess = await self.send(cmd_id=52, channel=channel, sub_channel=sub_channel)
        data = get_keys_from_xml(mess, {"Shelter/enable": ("enable", int)}, recursive=False)
        root = XML.fromstring(mess)
        if root.find("Shelter/shelterList/Shelter") is not None:
            data["area"] = True
        self.http_api._privacy_mask.setdefault(channel, {}).setdefault(sub_channel, {}).update(data)

    @http_cmd("SetMask")
    async def SetMask(self, sub_channel: int | None = None, **kwargs) -> None:
        """Set the privacy mask"""
        param = kwargs["Mask"]
        channel = param["channel"]
        mess = await self.send(cmd_id=52, channel=channel, sub_channel=sub_channel)
        xml_body = XML.fromstring(mess)

        if (enable := param.get("enable")) is not None and (xml_enable := xml_body.find("Shelter/enable")) is not None:
            xml_enable.text = str(enable)

        # the logicChannel in the body selects the sub_channel, cmd_id 53 with a sub_channel extension gives a 400 error for sub_channel 1
        await self.send(cmd_id=53, channel=channel, body=xml_body)
        if sub_channel is not None:
            # without sub_channel the privacy mask is refreshed using the HTTP API
            await self.GetMask(channel, sub_channel)

    @http_cmd("CheckFirmware")
    async def CheckFirmware(self, **_kwargs) -> None:
        """Let the host check online if new firmware is available"""
        mess = await self.send(cmd_id=197)
        self._new_firmware = get_value_from_xml(mess, "hasNewFirmware", int) or 0

    @http_cmd("UpgradeStatus")
    async def UpgradeStatus(self, **_kwargs) -> None:
        """Get the status of a running online firmware upgrade of the host"""
        mess = await self.send(cmd_id=227)
        data = get_keys_from_xml(mess, {"state": ("state", str), "downloadSize": ("downloadSize", int), "packetSize": ("packetSize", int)})
        # possible states: none, downloading, updating, stopped, timeout, finish, imgerror
        if data.get("state") not in ["downloading", "updating"]:
            self._upgrade_state = False
            return
        packet_size = data.get("packetSize", 0)
        if packet_size <= 0:
            self._upgrade_state = 0
            return
        self._upgrade_state = min(round(100 * data.get("downloadSize", 0) / packet_size), 100)

    @http_cmd("UpgradeOnline")
    async def UpgradeOnline(self, **_kwargs) -> None:
        """Start an online firmware upgrade of the host"""
        await self.send(cmd_id=191, body=xmls.OnlineUpdate)

    async def upload_firmware(self, firmware: bytes, file_name: str, channel: int | None = None) -> None:
        """Upload a firmware file (.pak) to the host or to a channel of a NVR and start the upgrade"""
        stage = "preparing the upgrade"
        errors: dict[int | None, str] = {  # cmd_id 67 status codes
            401: "same firmware version already installed",
            402: "firmware package/version validation failed",
            403: "another upgrade is already in progress",
            404: "insufficient memory",
            406: "aging test missing or failed",
            407: "focus test failed",
            408: "battery level too low",
        }
        try:
            # Send the file info to prepare the upgrade
            mess_id = (self._mess_id + 1) % 16777216
            channel_bits = 0 if channel is None else 1 << channel
            xml = xmls.UpgradeFileInfo.format(file_name=file_name, file_size=len(firmware), update_parameter=0, channel_bits=channel_bits)
            await self.send(cmd_id=67, body=xml, mess_id=mess_id, retry=1)

            # Send the firmware in chunks, all using the same mess_id
            chunk_size = MAX_MESS_SIZE - 24 - len(xmls.BINARY_DATA_EXTENSION_XML.encode("utf8"))
            n_chunks = ceil(len(firmware) / chunk_size)
            for chunk in range(n_chunks):
                stage = f"uploading chunk {chunk + 1} of {n_chunks}"
                chunk_start = chunk * chunk_size
                chunk_end = (chunk + 1) * chunk_size
                firm_chunk = firmware[chunk_start:chunk_end]
                _LOGGER.debug("Sending Reolink firmware chunk %i of total %i chunks to %s", chunk + 1, n_chunks, self.http_api.camera_name(channel))
                await self.send(cmd_id=67, extension=xmls.BINARY_DATA_EXTENSION_XML, payload=firm_chunk, mess_id=mess_id, retry=1)
                self.http_api._sw_upload_progress[channel] = 5 + round(((chunk + 1) / n_chunks) * 55)
        except ApiError as err:
            reason = errors.get(err.rspCode, f"status code {err.rspCode}")
            raise ApiError(f"Firmware upgrade of {self.http_api.camera_name(channel)} failed while {stage}: {reason}", rspCode=err.rspCode) from err

    async def reboot(self, channel: int | None = None) -> None:
        """Reboot the host device"""
        if not self.http_api.supported(channel, "reboot"):
            raise NotSupportedError(f"Baichuan host {self._host}: Reboot not supported by channel {channel}")

        await self.send(cmd_id=23, channel=channel)

    @http_cmd("GetWhiteLed")
    async def get_floodlight(self, channel: int, **_kwargs) -> None:
        """Get the floodlight state"""
        await self._send_and_parse(289, channel)

    @http_cmd("SetWhiteLed")
    async def set_floodlight(
        self,
        channel: int = 0,
        state: bool | None = None,
        brightness: int | None = None,
        mode: int | None = None,
        color_temp: int | None = None,
        event_mode: str | None = None,
        event_brightness: int | None = None,
        event_on_time: int | None = None,
        event_flash_time: int | None = None,
        **kwargs,
    ) -> None:
        """Control the floodlight"""
        if data := kwargs.get("WhiteLed"):
            channel = data["channel"]
            state = data.get("state", state)
            brightness = data.get("bright", brightness)
            mode = data.get("mode", mode)

        if (
            state is None
            and brightness is None
            and mode is None
            and color_temp is None
            and event_mode is None
            and event_brightness is None
            and event_on_time is None
            and event_flash_time is None
        ):
            raise InvalidParameterError(f"Baichuan host {self._host}: invalid param for SetWhiteLed")

        if mode is not None:
            # Baichuan uses different mode numbers then HTTP, translate:
            mode = WHITELED_MODE_HTTP_TO_BC.get(mode, mode)

        if state is not None:
            xml = xmls.SetWhiteLed.format(channel=channel, state=state)
            await self.send(cmd_id=288, channel=channel, body=xml)
        if (
            brightness is not None
            or mode is not None
            or color_temp is not None
            or event_mode is not None
            or event_brightness is not None
            or event_on_time is not None
            or event_flash_time is not None
        ):
            get_state = False
            mess = await self.send(cmd_id=289, channel=channel)
            xml_body = XML.fromstring(mess)
            xml_element = xml_body.find(".//FloodlightTask")
            if xml_element is None:
                raise UnexpectedDataError(f"Baichuan host {self._host}: set_floodlight: could not find FloodlightTask")
            if brightness is not None and (xml_brightness := xml_element.find("brightness_cur")) is not None:
                xml_brightness.text = str(brightness)
            if color_temp is not None and (xml_color_temp := xml_element.find("newColorTemperature")) is not None:
                get_state = True
                if color_temp < MIN_COLOR_TEMP or color_temp > MAX_COLOR_TEMP:
                    raise InvalidParameterError(f"Baichuan host {self._host}: set_floodlight: color_temp {color_temp} not in range {MIN_COLOR_TEMP}...{MAX_COLOR_TEMP}")
                xml_color_temp.text = str(round(100 * (MAX_COLOR_TEMP - color_temp) / (MAX_COLOR_TEMP - MIN_COLOR_TEMP)))
            if mode is not None:
                xml_mode = xml_element.find("alarmMode")
                if xml_mode is not None:
                    xml_mode.text = str(mode)
                xml_enable = xml_element.find("enable")
                if xml_enable is not None:
                    xml_enable.text = str(mode)
            if (
                event_mode is not None
                and (xml_event_mode := xml_element.find("alarmLightModeSL")) is not None
                and (xml_event_enable := xml_element.find("alarmLightEnabledSL")) is not None
            ):
                get_state = True
                if event_mode == SpotlightEventModeEnum.off.value:
                    xml_event_enable.text = "0"
                else:
                    xml_event_enable.text = "1"
                    xml_event_mode.text = event_mode
            if event_brightness is not None and (xml_event_brightness := xml_element.find("brightnessAlarmSL")) is not None:
                get_state = True
                xml_event_brightness.text = str(event_brightness)
            if event_on_time is not None and (xml_on_time := xml_element.find("duration")) is not None:
                get_state = True
                xml_on_time.text = str(event_on_time)
            if event_flash_time is not None and (xml_flash_time := xml_element.find("flickerDurationSL")) is not None:
                get_state = True
                xml_flash_time.text = str(event_flash_time)
            await self.send(cmd_id=290, channel=channel, body=xml_body)

            if get_state:
                await self.get_floodlight(channel)

    @http_cmd(["GetPowerLed", "GetIrLights"])
    async def get_status_led(self, channel: int, **_kwargs) -> None:
        """Get the status led and IR light status"""
        await self._send_and_parse(208, channel)

    @http_cmd(["SetPowerLed", "SetIrLights"])
    async def set_status_led(self, channel: int | None = None, ir_brightness: int | None = None, **kwargs) -> None:
        """Get the status led and IR light status"""
        power_led = kwargs.get("PowerLed", {})
        ir_lights = kwargs.get("IrLights", {})
        if channel is None:
            channel = power_led.get("channel", ir_lights.get("channel"))
        if channel is None:
            raise InvalidParameterError(f"Baichuan host {self._host}: invalid param for set_status_led")
        status_led = power_led.get("state")
        doorbell_led = power_led.get("eDoorbellLightState")
        ir_led = ir_lights.get("state")

        mess = await self.send(cmd_id=208, channel=channel)
        xml_body = XML.fromstring(mess)

        if status_led is not None and (xml_status_led := xml_body.find(".//lightState")) is not None:
            xml_status_led.text = "open" if status_led == "On" else "close"
        if doorbell_led is not None and (xml_doorbell_led := xml_body.find(".//doorbellLightState")) is not None:
            doorbell_led = doorbell_led[0].lower() + doorbell_led[1:]
            if doorbell_led == "on":
                doorbell_led = "open"
            if doorbell_led == "off":
                doorbell_led = "close"
            xml_doorbell_led.text = doorbell_led
        if ir_led is not None and (xml_ir_led := xml_body.find(".//state")) is not None:
            if ir_led == "Off":
                ir_led = "close"
            xml_ir_led.text = ir_led.lower()
        if ir_brightness is not None and (xml_ir_bright := xml_body.find(".//IRLedBrightness")) is not None:
            xml_ir_bright.text = str(ir_brightness)

        await self.send(cmd_id=209, channel=channel, body=xml_body)

        if ir_brightness is not None:
            # Request the new value
            await self.get_status_led(channel)

    @http_cmd("AudioAlarmPlay")
    async def AudioAlarmPlay(self, channel: int | None = None, alarm_mode: str = "times", **kwargs) -> None:
        """Sound the siren"""
        enable = kwargs.get("manual_switch", 1)
        times = kwargs.get("times", 1)
        now = time_now()

        if channel is not None and alarm_mode == "times":
            xml = xmls.SirenTimes.format(channel=channel, times=times)
        elif channel is not None:  # "manul"
            xml = xmls.SirenManual.format(channel=channel, enable=enable)
        elif alarm_mode == "times":
            xml = xmls.SirenHubTimes.format(times=times)
        else:  # "manul"
            xml = xmls.SirenHubManual.format(enable=enable)

        if alarm_mode == "times":
            self._siren_play_time[channel] = now + times * 5
        elif enable == 1:
            self._siren_play_time[channel] = now
        elif enable == 0 and now < self._siren_play_time.get(channel, 0):
            _LOGGER.debug("Baichuan host %s: circumventing reolink firmware limitation stopping siren_play by issuing a manual play first", self._host)
            if channel is None:
                xml_man = xmls.SirenHubManual.format(enable=1)
            else:
                xml_man = xmls.SirenManual.format(channel=channel, enable=1)
            try:
                await self.send(cmd_id=263, channel=channel, body=xml_man)
            except ReolinkError as err:
                _LOGGER.debug("Baichuan host %s: AudioAlarmPlay failed to play manual, before trying to stop a siren times play: %s", self._host, err)

        try:
            await self.send(cmd_id=263, channel=channel, body=xml)
        except ReolinkError:
            if alarm_mode != "manul" or enable != 1:
                raise
            _LOGGER.debug("Baichuan host %s: AudioAlarmPlay failed to play manual, using times 2 instead", self._host)
            if channel is None:
                xml = xmls.SirenHubTimes.format(times=2)
            else:
                xml = xmls.SirenTimes.format(channel=channel, times=2)
            self._siren_play_time[channel] = now + 2 * 5
            await self.send(cmd_id=263, channel=channel, body=xml)

    async def PreAlarm(self, channel: int) -> None:
        """Sound the pre-alarm"""
        xml = xmls.PRE_ALARM.format(channel=channel)
        await self.send(cmd_id=263, channel=channel, body=xml)

    @http_cmd("GetAudioCfg")
    async def GetAudioCfg(self, channel: int, **_kwargs) -> None:
        """Get the audio settings"""
        await self._send_and_parse(264, channel)

    @http_cmd("SetAudioCfg")
    async def SetAudioCfg(self, **kwargs) -> None:
        """Set the audio settings"""
        param = kwargs["AudioCfg"]
        channel = param["channel"]

        mess = await self.send(cmd_id=264, channel=channel)
        xml_body = XML.fromstring(mess)

        if (volume := param.get("volume")) is not None and (xml_volume := xml_body.find(".//volume")) is not None:
            xml_volume.text = str(volume)
        if (visitorLoudspeaker := param.get("visitorLoudspeaker")) is not None and (xml_visitorLoudspeaker := xml_body.find(".//visitorLoudspeaker")) is not None:
            xml_visitorLoudspeaker.text = str(visitorLoudspeaker)
        if (talkAndReplyVolume := param.get("talkAndReplyVolume")) is not None and (xml_talkAndReplyVolume := xml_body.find(".//talkAndReplyVolume")) is not None:
            xml_talkAndReplyVolume.text = str(talkAndReplyVolume)
        if (visitorVolume := param.get("visitorVolume")) is not None and (xml_visitorVolume := xml_body.find(".//visitorVolume")) is not None:
            xml_visitorVolume.text = str(visitorVolume)
        if (preAlarm := param.get("preAlarm")) is not None and (xml_preAlarm := xml_body.find(".//preAlarm")) is not None:
            xml_preAlarm.text = str(preAlarm)

        await self.send(cmd_id=265, channel=channel, body=xml_body)

    async def GetAudioNoise(self, channel: int) -> None:
        """Get the audio noise reduction settings"""
        mess = await self.send(cmd_id=439, channel=channel)
        data = get_keys_from_xml(
            mess,
            {
                "enable": ("enable", bool),
                "level": ("level", int),
            },
        )

        if data.get("enable"):
            self._noise_reduction[channel] = data.get("level", 0)
        else:
            self._noise_reduction[channel] = 0

    async def SetAudioNoise(self, channel: int, level: int) -> None:
        """Set the audio noise reduction settings"""
        mess = await self.send(cmd_id=439, channel=channel)
        xml_body = XML.fromstring(mess)

        if (xml_enable := xml_body.find(".//enable")) is not None:
            if level <= 0:
                xml_enable.text = "0"
            else:
                xml_enable.text = "1"
        if level > 0 and (xml_level := xml_body.find(".//level")) is not None:
            xml_level.text = str(level)

        await self.send(cmd_id=440, channel=channel, body=xml_body)
        await self.GetAudioNoise(channel)

    def _parse_talk_ability(self, root: XML.Element) -> dict[str, Any] | None:
        """Parse a TalkAbility (cmd_id 10) response, None if it has no usable audio config."""
        for audio_cfg in root.findall(".//audioConfig"):
            if audio_cfg.findtext("audioType") != "adpcm":
                continue
            modes = [mode.text for mode in root.findall(".//audioStreamMode") if mode.text]
            return {
                "duplex": root.findtext(".//duplex", "FDX"),
                "audio_stream_mode": "followVideoStream" if "followVideoStream" in modes or not modes else modes[0],
                "sample_rate": int(audio_cfg.findtext("sampleRate", "16000")),
                "length_per_encoder": int(audio_cfg.findtext("lengthPerEncoder", "1024")),
            }
        return None

    def talk_sample_rate(self, channel: int) -> int | None:
        """Sample rate of the PCM audio to send to the camera speaker, None if unknown."""
        if (ability := self._talk_ability.get(channel)) is None:
            return None
        return ability["sample_rate"]

    async def get_talk_ability(self, channel: int) -> dict[str, Any]:
        """Get the two-way audio format the camera speaker expects (cmd_id 10)."""
        mess = await self.send(cmd_id=10, channel=channel)
        ability = self._parse_talk_ability(XML.fromstring(mess))
        if ability is None:
            raise NotSupportedError(f"Baichuan host {self._host}: two-way audio not supported on channel {channel}")
        self._talk_ability[channel] = ability
        return ability

    async def start_talk(self, channel: int) -> dict[str, Any]:
        """Start a two-way audio (talk) session on the camera speaker (cmd_id 201).

        Returns the audio format the camera expects. Stream 16 bit signed little
        endian mono PCM at the returned sample_rate with send_talk_audio and end
        the session with stop_talk.
        """
        if channel in self._talk_sessions:
            raise ReolinkError(f"Baichuan host {self._host}: talk session already active on channel {channel}")
        ability = self._talk_ability.get(channel) or await self.get_talk_ability(channel)
        body = xmls.TALK_CONFIG_XML.format(channel=channel, **ability)
        try:
            await self.send(cmd_id=201, channel=channel, body=body)
        except ApiError as err:
            if err.rspCode not in [421, 422]:
                raise
            # a talk session is still open, reset it in case it is a leftover of this connection and try again
            _LOGGER.debug("Baichuan host %s: talk busy (%s) on channel %s, resetting the talk session", self._host, err.rspCode, channel)
            await self.send(cmd_id=11, channel=channel)
            try:
                await self.send(cmd_id=201, channel=channel, body=body)
            except ApiError as retry_err:
                if retry_err.rspCode in [421, 422]:
                    raise ReolinkError(f"Baichuan host {self._host}: two-way audio on channel {channel} is in use by another client") from retry_err
                raise

        # all audio frames of the session use the same message id, the camera acknowledges each frame with it
        self._mess_id = (self._mess_id + 1) % 16777216
        full_mess_id = (self._mess_id << 8) + channel + 1
        self._talk_sessions[channel] = TalkSession(full_mess_id, ability["sample_rate"], ability["length_per_encoder"])
        return dict(ability)

    async def send_talk_audio(self, channel: int, pcm: bytes) -> None:
        """Send 16 bit signed little endian mono PCM audio to the active talk session.

        The audio is ADPCM encoded and paced to real time, keeping a small buffer
        in the camera, so this returns about when the audio has been handed over.
        PCM that does not fill a whole ADPCM block is kept for the next call.
        """
        session = self._talk_sessions.get(channel)
        if session is None:
            raise ReolinkError(f"Baichuan host {self._host}: no talk session active on channel {channel}, call start_talk first")
        async with session.lock:
            for block in session.encoder.encode(pcm):
                await self._send_talk_block(channel, session, block)

    async def _send_talk_block(self, channel: int, session: TalkSession, block: bytes) -> None:
        """Send one ADPCM block paced to real time (cmd_id 202)."""
        now = monotonic()
        if session.start is None or now > session.start + session.blocks_sent * session.block_time:
            # first block, or the camera already played everything: (re)start the clock
            session.start = now - session.blocks_sent * session.block_time
        delay = session.start + session.blocks_sent * session.block_time - TALK_LEAD - now
        if delay > 0:
            await asyncio.sleep(delay)

        if session.blocks_sent - session.blocks_acked >= TALK_MAX_IN_FLIGHT:
            try:
                async with asyncio.timeout(TALK_ACK_TIMEOUT):
                    while session.blocks_sent - session.blocks_acked >= TALK_MAX_IN_FLIGHT:
                        session.ack_event.clear()
                        await session.ack_event.wait()
            except asyncio.TimeoutError as err:
                raise ReolinkTimeoutError(f"Baichuan host {self._host}: camera stopped acknowledging talk audio on channel {channel}") from err

        await self.send_binary(cmd_id=202, channel=channel, payload=bcmedia_adpcm_frame(block), full_mess_id=session.full_mess_id)
        session.blocks_sent += 1

    async def stop_talk(self, channel: int, wait: bool = True) -> None:
        """Stop the two-way audio session (cmd_id 11).

        The camera drops whatever audio is still buffered when the session is
        reset, so by default the remaining audio is sent and played out first.
        """
        session = self._talk_sessions.get(channel)
        try:
            if session is not None and wait:
                async with session.lock:
                    for block in session.encoder.flush():
                        await self._send_talk_block(channel, session, block)
                if session.start is not None:
                    playout = session.start + session.blocks_sent * session.block_time + TALK_PLAYOUT_MARGIN - monotonic()
                    if playout > 0:
                        await asyncio.sleep(playout)
        finally:
            self._talk_sessions.pop(channel, None)
            await self.send(cmd_id=11, channel=channel)

    async def talk(self, channel: int, pcm: bytes) -> None:
        """Play 16 bit signed little endian mono PCM on the camera speaker.

        The PCM must be at the talk sample rate, see talk_sample_rate or start_talk.
        """
        await self.start_talk(channel)
        try:
            await self.send_talk_audio(channel, pcm)
        except BaseException:
            await self.stop_talk(channel, wait=False)
            raise
        await self.stop_talk(channel)

    async def play_audio_file(self, channel: int, source: str, ffmpeg: str = "ffmpeg") -> None:
        """Play an audio file or url on the camera speaker, decoded with ffmpeg.

        Anything ffmpeg can read works, e.g. a TTS mp3 url or a local wav file.
        The audio is streamed to the camera while it is being decoded.
        """
        sample_rate = self.talk_sample_rate(channel) or (await self.get_talk_ability(channel))["sample_rate"]
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", source, "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "pipe:1"]
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdout and process.stderr
        talking = False
        try:
            chunk = await process.stdout.read(8192)
            if chunk:
                await self.start_talk(channel)
                talking = True
            while chunk:
                await self.send_talk_audio(channel, chunk)
                chunk = await process.stdout.read(8192)
            if await process.wait() != 0:
                stderr_data = await process.stderr.read()
                raise UnexpectedDataError(f"Baichuan host {self._host}: ffmpeg could not decode audio '{source}': {stderr_data.decode()}")
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            if talking:
                await self.stop_talk(channel, wait=False)
            raise
        if talking:
            await self.stop_talk(channel)

    @http_cmd("GetDingDongList")
    async def GetDingDongList(self, channel: int | None = None, retry: int = 3, **_kwargs) -> None:
        """Get the DingDongList info"""
        retry = retry - 1

        mess = await self.send(cmd_id=484, channel=channel)
        root = XML.fromstring(mess)

        # check channel
        rec_channel = self._get_channel_from_xml_element(root, "channel")
        if rec_channel is not None and rec_channel != channel:
            # got a push command not belonging to the intended channel, retry
            if retry < 0:
                raise UnexpectedDataError(f"Baichuan host {self._host}: GetDingDongList received channel {rec_channel} while requesting channel {channel}")
            _LOGGER.debug("Baichuan host %s: GetDingDongList received channel %s from a push while requesting channel %s, retrying...", self._host, rec_channel, channel)
            await self.GetDingDongList(channel=channel, retry=retry)
            return

        chime_list = []
        for chime in root.findall(".//dingdongDeviceInfo"):
            data = get_keys_from_xml(
                chime, {"id": ("deviceId", int), "name": ("deviceName", str), "netstate": ("netState", int), "netState": ("netState", int), "deviceType": ("deviceType", str)}
            )
            if data.get("deviceType", "chine") == "BatteryDB":  # Reolink made a spelling mistake: chine instead of chime
                # Skip the battery doorbell
                continue
            chime_list.append(data)
        json_data = {"cmd": "GetDingDongList", "code": 0, "value": {"DingDongList": {"pairedlist": chime_list}}}
        self.http_api.map_chime_json_response(json_data, channel)

    @http_cmd("DingDongOpt")
    async def get_DingDongOpt(self, channel: int | None = None, chime_id: int = -1, **kwargs) -> None:
        """Get the DingDongOpt info"""
        dingdong = kwargs.get("DingDong", {})
        if (ch := dingdong.get("channel")) is not None:
            channel = ch
        if (ring_id := dingdong.get("id")) is not None:
            chime_id = ring_id
        option = dingdong.get("option", 2)

        xml = ""
        if option == 1:
            xml = xmls.DingDongOpt_1_XML.format(chime_id=chime_id)
        if option == 2:
            xml = xmls.DingDongOpt_2_XML.format(chime_id=chime_id)
        if option == 3:
            name = dingdong.get("name", "Reolink Chime")
            vol = dingdong.get("volLevel", 4)
            led = dingdong.get("ledState", 1)
            xml = xmls.DingDongOpt_3_XML.format(chime_id=chime_id, vol=vol, led=led, name=name)
        if option == 4:
            tone_id = dingdong.get("musicId", 0)
            xml = xmls.DingDongOpt_4_XML.format(chime_id=chime_id, tone_id=tone_id)

        mess = await self.send(cmd_id=485, channel=channel, body=xml)

        if option == 2:
            data = get_keys_from_xml(mess, {"name": ("name", str), "volLevel": ("volLevel", int), "ledState": ("ledState", int)})
            json_data = {"cmd": "DingDongOpt", "code": 0, "value": {"DingDong": data}}
            self.http_api.map_chime_json_response(json_data, channel, chime_id)

    @http_cmd("GetDingDongCfg")
    async def GetDingDongCfg(self, channel: int | None = None, **_kwargs) -> None:
        """Get the GetDingDongCfg info"""
        mess = await self.send(cmd_id=486, channel=channel)
        root = XML.fromstring(mess)

        chime_list = []
        for chime in root.findall(".//deviceCfg"):
            data: dict[str, Any] = get_keys_from_xml(chime, {"id": ("ringId", int), "version": ("version", str)})
            if channel is None and data.get("ringId") not in self.http_api._chime_list:
                # do not process Battery Doorbell, use GetDingDongList to get the list of chimes
                continue
            data["type"] = {}
            for ringtone in chime.findall(".//alarminCfg"):
                tone_type = get_value_from_xml(ringtone, "type")
                if tone_type is None:
                    continue
                tone_type = tone_type.lower()
                data["type"][tone_type] = get_keys_from_xml(ringtone, {"valid": ("switch", int), "musicId": ("musicId", int)})
                if tone_type == "other":
                    data["type"]["md"] = data["type"][tone_type]
            chime_list.append(data)
        json_data = {"cmd": "GetDingDongCfg", "code": 0, "value": {"DingDongCfg": {"pairedlist": chime_list}}}
        self.http_api.map_chime_json_response(json_data, channel)

    @http_cmd("SetDingDongCfg")
    async def SetDingDongCfg(self, **kwargs) -> None:
        """Get the GetDingDongCfg info"""
        dingdong_cfg = kwargs.get("DingDongCfg", {})
        channel = dingdong_cfg.get("channel", -1)
        chime_id = dingdong_cfg.get("ringId", -1)
        event_type_dict = dingdong_cfg.get("type", {"event": {}})
        event_type = list(event_type_dict.keys())[0]
        state = event_type_dict.get(event_type, {}).get("switch", 0)
        tone_id = event_type_dict.get(event_type, {}).get("musicId", -1)

        xml = xmls.SetDingDongCfg_XML.format(chime_id=chime_id, event_type=event_type, state=state, tone_id=tone_id)
        await self.send(cmd_id=487, channel=channel, body=xml)

    async def get_ding_dong_silent(self, chime_id: int, channel: int | None = None) -> None:
        """Get the Silent mode state for a Reolink chime"""
        if chime_id not in self.http_api._chime_list:
            raise InvalidParameterError(
                f"Baichuan host {self._host}: get_ding_dong_silent chime_id {chime_id} not in connected chimes {list(self.http_api._chime_list.values())}"
            )

        xml = xmls.DingDongSilent.format(chime_id=chime_id)
        mess = await self.send(cmd_id=609, channel=channel, body=xml)

        data: dict[str, Any] = get_keys_from_xml(mess, {"id": ("ringId", int), "time": ("silent", int)})
        if data.get("ringId") != chime_id:
            raise UnexpectedDataError(f"Baichuan host {self._host}: get_ding_dong_silent requested chime_id {chime_id} but received {data.get('ringId')}")

        chime = self.http_api._chime_list[chime_id]
        chime.silent_time = data.get("silent", 0)

    async def set_ding_dong_silent(self, chime_id: int, time: int, channel: int | None = None) -> None:
        """Get the Silent mode state for a Reolink chime"""
        if chime_id not in self.http_api._chime_list:
            raise InvalidParameterError(
                f"Baichuan host {self._host}: set_ding_dong_silent chime_id {chime_id} not in connected chimes {list(self.http_api._chime_list.values())}"
            )

        xml = xmls.SetDingDongSilent.format(chime_id=chime_id, time=time)
        await self.send(cmd_id=610, channel=channel, body=xml)

        await self.get_ding_dong_silent(chime_id, channel)

    async def get_ding_dong_ctrl(self, channel: int) -> None:
        """Get the DingDongCtrl info, this can make the hardwired chime rattle a bit"""
        xml = xmls.GetDingDongCtrl_XML
        mess = await self.send(cmd_id=483, channel=channel, body=xml)
        self._parse_hardwired_chime(mess, channel)

    async def set_ding_dong_ctrl(self, channel: int, chime_type: str | None = None, enable: bool | None = None) -> None:
        """Set the DingDongCtrl info"""
        await self.get_ding_dong_ctrl(channel)

        enabled = int(enable) if enable is not None else int(self.hardwired_chime_enabled(channel))
        chime_type = chime_type if chime_type is not None else self.hardwired_chime_type(channel)
        time = self._hardwired_chime_settings.get(channel, {}).get("time", 0)

        if chime_type == "unknow":
            chime_type = HardwiredChimeTypeEnum.none.value

        hardwired_chime_type_list = [val.value for val in HardwiredChimeTypeEnum]
        if chime_type not in hardwired_chime_type_list:
            raise InvalidParameterError(f"Baichuan host {self._host}: set_ding_dong_ctrl type {chime_type} not in {hardwired_chime_type_list}")

        xml = xmls.SetDingDongCtrl_XML.format(chime_type=chime_type, enabled=enabled, time=time)
        mess = await self.send(cmd_id=483, channel=channel, body=xml)
        self._parse_hardwired_chime(mess, channel)

    def _parse_hardwired_chime(self, mess: str, channel: int) -> None:
        """Parse hardwired chime response"""
        self._hardwired_chime_settings[channel] = get_keys_from_xml(mess, {"type": ("type", str), "bopen": ("enable", int), "time": ("time", int)})

    @http_cmd("GetAudioFileList")
    async def GetAudioFileList(self, channel: int, **_kwargs) -> None:
        """Get the audio file list"""
        mess = await self.send(cmd_id=347, channel=channel)
        root = XML.fromstring(mess)
        file_list = []
        for file in root.findall(".//audioFileInfo"):
            data = get_keys_from_xml(file, {"id": ("id", int), "fileName": ("fileName", str)})
            file_list.append(data)
        self.http_api._audio_file_list[channel] = file_list

    @http_cmd("GetAutoReply")
    async def GetAutoReply(self, channel: int, **_kwargs) -> None:
        """Get the auto reply info"""
        mess = await self.send(cmd_id=427, channel=channel)
        data = get_keys_from_xml(mess, {"enable": ("enable", int), "audioId": ("fileId", int), "timeout": ("timeout", int)})
        self.http_api._auto_reply_settings.setdefault(channel, {}).update(data)

    @http_cmd("SetAutoReply")
    async def SetAutoReply(self, **kwargs) -> None:
        """Set the auto reply settings"""
        info = kwargs.get("AutoReply", {})
        channel = info.get("channel")
        enable = info.get("enable")
        fileId = info.get("fileId")
        timeout = info.get("timeout")

        mess = await self.send(cmd_id=427, channel=channel)
        xml_body = XML.fromstring(mess)

        if enable is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)
        if fileId is not None and (xml_fileId := xml_body.find(".//audioId")) is not None:
            xml_fileId.text = str(fileId)
        if timeout is not None and (xml_timeout := xml_body.find(".//timeout")) is not None:
            xml_timeout.text = str(timeout)

        await self.send(cmd_id=428, channel=channel, body=xml_body)
        await self.GetAutoReply(channel)

    @http_cmd("QuickReplyPlay")
    async def QuickReplyPlay(self, **kwargs) -> None:
        """Get the GetDingDongCfg info"""
        channel = kwargs.get("channel", -1)
        file_id = kwargs.get("id", -1)

        xml = xmls.QuickReplyPlay_XML.format(channel=channel, file_id=file_id)
        await self.send(cmd_id=349, channel=channel, body=xml)

    @http_cmd(["GetRecV20", "GetRec"])
    async def GetRec(self, channel: int, **_kwargs) -> None:
        """Get the recording info"""
        coroutines: list[Coroutine] = [
            self._send_and_parse(81, channel),
            self._send_and_parse(54, channel),
        ]
        if self.supported(channel, "post_rec_ai"):
            coroutines.append(self._send_and_parse(655, channel))
        await asyncio.gather(*coroutines)

    @http_cmd(["SetRecV20", "SetRec"])
    async def SetRecV20(self, **kwargs) -> None:
        """Set the recoding info"""
        rec = kwargs.get("Rec", {})
        channel = rec.get("schedule", {}).get("channel")
        enable = rec.get("scheduleEnable")
        if enable is None:
            enable = rec.get("schedule", {}).get("enable")
        if enable is None:
            enable = rec.get("enable")
        packTime = rec.get("packTime")
        postRec = rec.get("postRec")
        if channel is None or (enable is None and packTime is None and postRec is None):
            raise InvalidParameterError(f"Baichuan host {self._host}: SetRecV20 invalid input params")

        if enable is not None:
            xml = xmls.SetRecEnable.format(channel=channel, enable=enable)
            await self.send(cmd_id=82, channel=channel, body=xml)
        if packTime is not None or postRec is not None:
            mess = await self.send(cmd_id=54, channel=channel)
            xml_body = XML.fromstring(mess)
            if (packTime_int := TIME_STR_TO_INT_SEC.get(packTime)) is not None and (xml_packTime := xml_body.find(".//packageTime")) is not None:
                xml_packTime.text = str(round(packTime_int / 60))
            if (postRec_int := TIME_STR_TO_INT_SEC.get(postRec)) is not None and (xml_postRec := xml_body.find(".//recordDelayTime")) is not None:
                xml_postRec.text = str(postRec_int)
            await self.send(cmd_id=55, channel=channel, body=xml_body)
            if postRec is not None and self.supported(channel, "post_rec_ai"):
                enable_ai = 1 if postRec == "Auto" else 0
                xml = xmls.SetPostRecAi.format(enable=enable_ai)
                await self.send(cmd_id=656, channel=channel, body=xml)

    @http_cmd("SetNetPort")
    async def SetNetPort(self, **kwargs) -> None:
        """Backup for enabeling ONVIF/RTSP/RTMP"""
        net_port = kwargs.get("NetPort", {})
        enable_onvif = net_port.get("onvifEnable")
        enable_rtmp = net_port.get("rtmpEnable")
        enable_rtsp = net_port.get("rtspEnable")

        if enable_onvif is not None:
            await self.set_port_enabled(PortType.onvif, enable_onvif == 1)
        if enable_rtmp is not None:
            await self.set_port_enabled(PortType.rtmp, enable_rtmp == 1)
        if enable_rtsp is not None:
            await self.set_port_enabled(PortType.rtsp, enable_rtsp == 1)

    @http_cmd("GetPirInfo")
    async def GetPirInfo(self, channel: int, **_kwargs) -> None:
        """Get the Pir settings"""
        await self._send_and_parse(212, channel)

    @http_cmd("SetPirInfo")
    async def SetPirInfo(self, **kwargs) -> None:
        """Set the Pir settings"""
        param = kwargs["pirInfo"]
        channel = param["channel"]

        mess = await self.send(cmd_id=212, channel=channel)
        xml_body = XML.fromstring(mess)

        get_state = False
        if (enable := param.get("enable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)
        if (sens := param.get("sensitive")) is not None and (xml_sens := xml_body.find(".//sensiValue")) is not None:
            xml_sens.text = str(sens)
        if (reduce_alarm := param.get("reduceAlarm")) is not None and (xml_reduce_alarm := xml_body.find(".//reduceFalseAlarm")) is not None:
            xml_reduce_alarm.text = str(reduce_alarm)
        if (interval := param.get("interval")) is not None and (xml_inter := xml_body.find(".//interval")) is not None:
            xml_inter.text = str(interval)
            get_state = True

        await self.send(cmd_id=213, channel=channel, body=xml_body)
        if get_state:
            await self.GetPirInfo(channel)

    @http_cmd(["GetEmail", "GetEmailV20"])
    async def GetEmail(self, channel: int, **_kwargs) -> None:
        """Get the email settings"""
        await self._send_and_parse(217, channel)

    @http_cmd(["SetEmail", "SetEmailV20"])
    async def SetEmail(self, **kwargs) -> None:
        """Set the email settings"""
        param = kwargs["Email"]
        channel = param.get("schedule", {}).get("channel")

        mess = await self.send(cmd_id=217, channel=channel)
        xml_body = XML.fromstring(mess)

        if (enable := param.get("enable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)
        if (enable := param.get("schedule", {}).get("enable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)
        if (enable := param.get("scheduleEnable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)

        await self.send(cmd_id=216, channel=channel, body=xml_body)

    @http_cmd(["GetFtp", "GetFtpV20"])
    async def GetFtp(self, channel: int, **_kwargs) -> None:
        """Get the Ftp settings"""
        await self._send_and_parse(70, channel)

    @http_cmd(["SetFtp", "SetFtpV20"])
    async def SetFtp(self, **kwargs) -> None:
        """Set the Ftp settings"""
        param = kwargs["Ftp"]
        channel = param.get("schedule", {}).get("channel")

        mess = await self.send(cmd_id=70, channel=channel)
        xml_body = XML.fromstring(mess)

        if (enable := param.get("enable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)
        if (enable := param.get("schedule", {}).get("enable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)
        if (enable := param.get("scheduleEnable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)

        await self.send(cmd_id=71, channel=channel, body=xml_body)

    @http_cmd(["GetPush", "GetPushV20"])
    async def GetPush(self, channel: int, **_kwargs) -> None:
        """Get the push settings"""
        mess = await self.send(cmd_id=219, channel=channel)
        data = get_keys_from_xml(mess, {"enable": ("enable", int)})
        data["scheduleEnable"] = data["enable"]
        data["schedule"] = {"enable": data["enable"]}
        self.http_api._push_settings.setdefault(channel, {}).update(data)

    @http_cmd(["SetPush", "SetPushV20"])
    async def SetPush(self, **kwargs) -> None:
        """Set the push settings"""
        param = kwargs["Push"]
        channel = param.get("schedule", {}).get("channel")

        mess = await self.send(cmd_id=219, channel=channel)
        xml_body = XML.fromstring(mess)

        if (enable := param.get("enable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)
        if (enable := param.get("schedule", {}).get("enable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)
        if (enable := param.get("scheduleEnable")) is not None and (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)

        await self.send(cmd_id=218, channel=channel, body=xml_body)

    @http_cmd(["GetAudioAlarm", "GetAudioAlarmV20"])
    async def GetAudioAlarm(self, channel: int, **_kwargs) -> None:
        """Get the siren on event settings"""
        await self._send_and_parse(232, channel)

    @http_cmd(["SetAudioAlarm", "SetAudioAlarmV20"])
    async def SetAudioAlarm(self, **kwargs) -> None:
        """Set the siren on event settings"""
        param = kwargs["Audio"]
        channel = param.get("schedule", {}).get("channel")
        enable = param.get("enable")
        if enable is None:
            enable = param.get("schedule", {}).get("enable")
        if channel is None or enable is None:
            raise InvalidParameterError(f"Baichuan host {self._host}: SetAudioAlarm invalid input params")

        mess = await self.send(cmd_id=232, channel=channel)
        xml_body = XML.fromstring(mess)

        if (xml_enable := xml_body.find(".//enable")) is not None:
            xml_enable.text = str(enable)

        await self.send(cmd_id=231, channel=channel, body=xml_body)

    async def set_tamper(self, channel: int, enable: bool) -> None:
        """Set the tamper alarm"""
        enable_int = 1 if enable else 0
        xml = xmls.SetTamper.format(enable=enable_int)
        await self.send(cmd_id=764, channel=channel, body=xml)
        await self._send_and_parse(763, channel)

    @http_cmd("GetAutoFocus")
    async def GetAutoFocus(self, **kwargs) -> None:
        """Get the auto focus settings"""
        channel = kwargs.get("channel")
        if channel is None:
            raise InvalidParameterError(f"Baichuan host {self._host}: GetAutoFocus invalid input params")

        mess = await self.send(cmd_id=224, channel=channel)
        data = get_keys_from_xml(mess, {"disable": ("disable", int)})

        self.http_api._auto_focus_settings.setdefault(channel, {}).update(data)

    @http_cmd("SetAutoFocus")
    async def SetAutoFocus(self, **kwargs) -> None:
        """Set the auto focus settings"""
        param = kwargs.get("AutoFocus", {})
        channel = param.get("channel")
        disable = param.get("disable")
        if channel is None or disable is None:
            raise InvalidParameterError(f"Baichuan host {self._host}: SetAutoFocus invalid input params")

        xml = xmls.SetAutoFocus.format(channel=channel, disable=disable)
        await self.send(cmd_id=225, channel=channel, body=xml)

    async def get_scene_info(self, scene_id: int) -> None:
        """Get the name of a scene"""
        xml = xmls.GetSceneInfo.format(scene_id=scene_id)
        mess = await self.send(cmd_id=604, body=xml)

        data = get_keys_from_xml(mess, {"id": ("scene_id", int), "valid": ("valid", int), "name": ("name", str)})
        if data.get("scene_id") != scene_id:
            raise UnexpectedDataError(f"Baichuan host {self._host}: get_scene_info requested scene_id {scene_id} but received {data.get('scene_id')}")
        if data.get("valid") != 1:
            raise UnexpectedDataError(f"Baichuan host {self._host}: get_scene_info got invalid scene for scene_id {scene_id}")

        self._scenes[scene_id] = data["name"]

    async def get_scene(self) -> int:
        """Get the currently active scene"""
        mess = await self.send(cmd_id=601)
        root = XML.fromstring(mess)

        if get_value_from_xml(root, "enable", int) != 1:
            self._active_scene = -1
            return -1  # scene mode off

        cur_scene = get_value_from_xml(root, "curSceneId", int)
        if cur_scene is None:
            self._active_scene = -1
        else:
            self._active_scene = cur_scene
        return self._active_scene

    async def set_scene(self, scene_id: int | None = None, scene_name: str | None = None) -> None:
        """Set the active scene"""
        if scene_name is not None:
            ids = [key for key, val in self._scenes.items() if val == scene_name]
            if ids:
                scene_id = ids[0]
        if scene_id not in self._scenes:
            raise InvalidParameterError(f"Baichuan host {self._host}: set_scene scene_id {scene_id} not in {list(self._scenes.keys())}")

        if scene_id < 0:
            xml = xmls.DisableScene
        else:
            xml = xmls.SetScene.format(scene_id=scene_id)

        await self.send(cmd_id=602, body=xml)
        await self.get_scene()

    async def set_smart_ai(self, channel: int, smart_type: str, location: int, sensitivity: int | None = None, delay: int | None = None) -> None:
        """Change smart AI settings"""
        mess = await self.send(cmd_id=SMART_AI[smart_type][0], channel=channel)
        xml_body = XML.fromstring(mess)

        location_found = False
        main_key = f"{smart_type[0].upper() + smart_type[1:]}Detect"
        main = xml_body.find(main_key)
        if main is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: set_smart_ai cannot find {main_key} in {smart_type} smart AI")
        if (main_ob := main.find("op")) is not None:
            main_ob.text = "modify"  # add/delete/modify
        for item in main.findall(f"{smart_type}DetectItem"):
            loc = get_value_from_xml(item, "location", int)
            if loc != location:
                main.remove(item)
                continue
            location_found = True
            if sensitivity is not None and (sens_ob := item.find("sesensitivity")) is not None:
                sens_ob.text = str(sensitivity)
            if delay is not None and (delay_ob := item.find("stayTime")) is not None:
                delay_ob.text = str(delay)
            if delay is not None and (delay_ob := item.find("timeThresh")) is not None:
                delay_ob.text = str(delay)

        if not location_found:
            raise InvalidParameterError(f"Baichuan host {self._host}: cannot find location {location} in {smart_type} smart AI")

        await self.send(cmd_id=SMART_AI[smart_type][1], channel=channel, body=xml_body)

    def _parse_rule(self, mess: str) -> None:
        root = XML.fromstring(mess)
        for IFTTT_list in root:
            for rule in IFTTT_list:
                data = get_keys_from_xml(rule, {"channel": ("channel", int), "id": ("id", int), "enable": ("enable", bool), "name": ("name", str)})
                channel = data.pop("channel", None)
                rule_id = data.pop("id", None)
                if channel is None or rule_id is None:
                    continue
                ch_rule = self._rules.setdefault(channel, {})
                if not self.http_api._startup and rule_id not in ch_rule:
                    _LOGGER.info(
                        "New Reolink survaillance rule '%s' discovered for %s",
                        data.get("name", ""),
                        self.http_api.camera_name(channel),
                    )
                    self.http_api._new_devices = True
                ch_rule[rule_id] = data

    async def get_rule_ids(self, channel: int) -> None:
        """Get the list of survaillance rule ids"""
        mess = await self.send(cmd_id=685, channel=channel)
        root = XML.fromstring(mess)

        for rule_item in root.findall(".//id"):
            if rule_item.text is None:
                continue
            rule_id = int(rule_item.text)
            if rule_id not in self._rule_ids:
                self._rule_ids.add(rule_id)
                # get the corresponding channel of this unknown rule
                await self.get_rule(rule_id, channel)
                if not self.http_api._startup:
                    _LOGGER.info(
                        "New Reolink survaillance rule id '%s' discovered for %s",
                        rule_id,
                        self.http_api.nvr_name,
                    )
                    self.http_api._new_devices = True

    async def get_rule(self, rule_id: int, channel: int) -> None:
        """Get the state of a survaillance rule"""
        xml = xmls.GetRule.format(rule_id=rule_id)
        mess = await self.send(cmd_id=668, channel=channel, body=xml)
        root = XML.fromstring(mess)

        for IFTTT_list in root:
            for rule in IFTTT_list:
                data = get_keys_from_xml(rule, {"id": ("id", int), "enable": ("enable", bool), "name": ("name", str)})
                rule_id = data.pop("id", None)
                if rule_id is None:
                    continue
                self._rules.setdefault(channel, {})[rule_id] = data

    async def set_rule_enabled(self, channel: int, rule_id: int, enabled: bool) -> None:
        """Enable/disable a survaillance rule"""
        xml = xmls.GetRule.format(rule_id=rule_id)
        mess = await self.send(cmd_id=668, channel=channel, body=xml)
        xml_body = XML.fromstring(mess)

        enabled_str = "1" if enabled else "0"

        if (xml_list := xml_body.find("IFTTTList")) is not None:
            xml_list.tag = "IFTTTUpdate"
            if (xml_rule := xml_list.find("linkage")) is not None:
                if (xml_enable := xml_rule.find("enable")) is not None:
                    xml_enable.text = enabled_str

        await self.send(cmd_id=667, channel=channel, body=xml_body)
        await self.get_rule(rule_id, channel)

    def rule_ids(self, channel: int) -> list[int]:
        """Return the list of survaillance rule ids"""
        return list(self._rules.get(channel, {}))

    def rule_name(self, channel: int, rule_id: int) -> str:
        """Return the survaillance rule name"""
        return self._rules.get(channel, {}).get(rule_id, {}).get("name", UNKNOWN)

    def rule_enabled(self, channel: int, rule_id: int) -> bool:
        """Return if the survaillance rule is enabled or not"""
        return self._rules.get(channel, {}).get(rule_id, {}).get("enable", False)

    @http_cmd("GetTime")
    async def GetTime(self) -> None:
        """Get the time, timezone and DST settings of the host in the same format as the HTTP GetTime"""

        async def get_time() -> tuple[str, datetime]:
            # take the local time directly when the time is received, not when the DST settings are also received
            return await self.send(cmd_id=104), datetime.now()

        time_result, dst_mess = await asyncio.gather(get_time(), self.send(cmd_id=106), return_exceptions=True)
        if isinstance(time_result, BaseException):
            raise time_result
        mess, now = time_result
        root = XML.fromstring(mess)
        time = self._xml_time_to_datetime(root)
        time_zone = get_value_from_xml(root, "timeZone", int)
        if time is None or time_zone is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: GetTime: could not find the time or timeZone in response:\n{mess}")

        time_diffrence = (now - time).total_seconds()
        if abs(time_diffrence) < 10:
            time_diffrence = 0
        self.http_api._host_time_difference = time_diffrence

        # construct the conversion for get_keys_from_xml; dst_keys
        weekdays = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
        dst_keys: dict[str, tuple[str, Callable]] = {"enable": ("enable", int), "offset": ("offset", int)}
        for prefix in ("start", "end"):
            for bc_key, http_key in (("Month", "Mon"), ("WeekIndex", "Week"), ("Hour", "Hour"), ("Minute", "Min"), ("Second", "Sec")):
                dst_keys[f"{prefix}{bc_key}"] = (f"{prefix}{http_key}", int)
            dst_keys[f"{prefix}Weekday"] = (f"{prefix}Weekday", lambda day: weekdays.index(day) if day in weekdays else int(day))

        # Make a valid default for DST disabled
        dst = {key: 1 for key, _ in dst_keys.values()} | {"enable": 0}
        try:
            if isinstance(dst_mess, BaseException):
                raise dst_mess
            dst_device = get_keys_from_xml(dst_mess, dst_keys)
        except (ReolinkError, ValueError) as err:
            _LOGGER.debug("Baichuan host %s: GetTime: could not get the DST settings: %s", self._host, err)
        else:
            if len(dst_device) == len(dst_keys):
                dst = dst_device
            else:
                _LOGGER.debug("Baichuan host %s: GetTime: incomplete DST settings: %s", self._host, dst_device)

        self.http_api._time_settings = {"Dst": dst, "Time": datetime_to_reolink_time(time) | {"timeZone": time_zone}}

    async def synchronize_time(self) -> None:
        """Synchronize the camera time to the time of the device running this code"""
        mess = await self.send(cmd_id=104)
        data = get_keys_from_xml(mess, {"timeZone": ("timeZone", str), "osdFormat": ("osdFormat", str), "timeFormat": ("timeFormat", int)})

        timeZone = data.get("timeZone")
        osdFormat = data.get("osdFormat")
        timeFormat = data.get("timeFormat")
        if timeZone is None or osdFormat is None or timeFormat is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: synchronize_time: could not find timeZone, osdFormat or timeFormat in response:\n{mess}")

        now = datetime.now()
        second = round(now.second + now.microsecond / 1e6)
        xml = xmls.SynchronizeTime.format(
            timeZone=timeZone,
            osdFormat=osdFormat,
            timeFormat=timeFormat,
            year=now.year,
            month=now.month,
            day=now.day,
            hour=now.hour,
            minute=now.minute,
            second=second,
        )
        await self.send(cmd_id=105, body=xml)

        mess = await self.send(cmd_id=104)
        root = XML.fromstring(mess)
        new_time = self._xml_time_to_datetime(root)
        if new_time is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: synchronize_time: failed to obtain new time from response:\n{mess}")
        t_diff = abs((new_time - now).total_seconds())
        if t_diff > 5:
            raise ReolinkError(
                f"Baichuan host {self._host}: failed to synchronize time, "
                f"local time {now.strftime('%d-%m-%Y %H:%M:%S.%f')}, "
                f"camera time {new_time.strftime('%d-%m-%Y %H:%M:%S')}"
            )

    def _xml_time_to_datetime(self, xml_time: XML.Element | None) -> datetime | None:
        if xml_time is None:
            return None
        year = get_value_from_xml(xml_time, "year", int)
        month = get_value_from_xml(xml_time, "month", int)
        day = get_value_from_xml(xml_time, "day", int)
        hour = get_value_from_xml(xml_time, "hour", int)
        minute = get_value_from_xml(xml_time, "minute", int)
        second = get_value_from_xml(xml_time, "second", int)
        if year is None or month is None or day is None or hour is None or minute is None or second is None:
            return None
        return datetime(year=year, month=month, day=day, hour=hour, minute=minute, second=second)

    async def search_vod_days(self, channel: int, start: datetime, end: datetime) -> list[VOD_search_status]:
        """Search on which days recordings are available, returns the same format as the HTTP Search with onlyStatus"""
        uid = self._uid_xml(channel, "search_vod_days")

        # Split the requests per month, requests spanning more then 1 month will timeout
        coroutines: list[tuple[int, int, Coroutine]] = []
        end_month = end.month + (end.year - start.year) * 12
        for month_year in range(start.month, end_month + 1):
            month = int((month_year - 0.5) % 12 + 0.5)
            year = start.year + int((month_year - 0.5) / 12)
            start_day = 1
            end_day = monthrange(year, month)[1]
            if month_year == start.month:
                start_day = start.day
            if month_year == end_month:
                end_day = end.day

            time_range = xml_time_range(datetime(year, month, start_day, 0, 0, 0), datetime(year, month, end_day, 23, 59, 59))
            xml = xmls.DayRecords.format(channel=channel, uid=uid, time_range=time_range)
            coroutines.append((year, month, self.send(cmd_id=142, body=xml)))

        result: list[VOD_search_status] = []
        responses = await asyncio.gather(*[cor[2] for cor in coroutines], return_exceptions=True)
        for i, mess in enumerate(responses):
            year, month, _ = coroutines[i]
            if isinstance(mess, ReolinkError):
                _LOGGER.warning(str(mess))
                continue
            if isinstance(mess, BaseException):
                raise mess

            root = XML.fromstring(mess)
            table = ["0"] * 31
            for day_type in root.findall(".//dayType"):
                index = get_value_from_xml(day_type, "index", int)
                if index is None:
                    continue
                table[index] = "1"
            result.append(VOD_search_status({"year": year, "mon": month, "table": table}))
        return result

    async def search_vod_type(
        self, channel: int, start: datetime, end: datetime, stream: str | None = None, split_time: timedelta | None = None
    ) -> tuple[dict[str, VOD_trigger], dict[VOD_trigger, list[VOD_file]]]:
        vod_type_dict: dict[str, VOD_trigger] = {}
        vod_dict: dict[VOD_trigger, list[VOD_file]] = {}
        for trig in VOD_trigger:
            vod_dict[trig] = []
        uid = self._uid_xml(channel, "search_vod_type")

        if stream == "sub":
            stream_type = 1
        elif stream in {"autotrack_sub", "telephoto_sub"}:
            stream_type = 3
        elif stream in {"autotrack_main", "telephoto_main"}:
            stream_type = 2
        else:
            stream_type = 0

        # open the search once, the fileHandle is then used to retrieve all pages
        xml = xmls.FindRecVideoOpen.format(channel=channel, uid=uid, stream_type=stream_type, time_range=xml_time_range(start, end))
        mess = await self.send(cmd_id=272, channel=channel, body=xml)
        fileHandle = get_value_from_xml(mess, "fileHandle")
        if fileHandle is None:
            raise UnexpectedDataError(f"Baichuan host {self._host}: search_vod_type: no fileHandle received for channel {channel}")

        xml = xmls.FindRecVideo.format(channel=channel, fileHandle=fileHandle)
        finished: int | None = 0
        request_i = 0
        try:
            # repeat cmd_id 273 with the same fileHandle to get the next page until bFinished = 1
            while finished == 0:
                request_i += 1
                if request_i > 100:
                    _LOGGER.warning("Baichuan host %s: search_vod_type took more then 100 itterations, quitting", self._host)
                    break
                mess = await self.send(cmd_id=273, channel=channel, body=xml)
                root = XML.fromstring(mess)
                main = root.find("alarmVideoInfo")
                if main is None:
                    break
                finished = get_value_from_xml(main, "bFinished", int)
                vod_list = main.find("alarmVideoList")
                if vod_list is None:
                    break

                time_event: datetime | None = None
                for item in vod_list.findall(".//alarmVideo"):
                    file_name = get_value_from_xml(item, "fileName")
                    trigger = get_value_from_xml(item, "alarmType")
                    if file_name is None or trigger is None:
                        continue
                    start_time_file = file_name[2:]
                    time_event = self._xml_time_to_datetime(item.find("startTime"))
                    end_time_event = self._xml_time_to_datetime(item.find("endTime"))
                    time_file = reolink_time_to_datetime(start_time_file)
                    if time_event is None or end_time_event is None:
                        continue
                    data = {
                        "type": stream,
                        "StartTime": datetime_to_reolink_time(time_event),
                        "EndTime": datetime_to_reolink_time(end_time_event),
                        "PlaybackTime": datetime_to_reolink_time(time_file),
                        "name": start_time_file,
                        "size": 1,
                    }
                    vod_file = VOD_file(data)
                    vod_file.bc_triggers = VOD_trigger.NONE

                    if split_time:
                        if time_event is not None:
                            start_time_file = to_reolink_time_id(time_file + int((time_event - time_file) / split_time) * split_time)

                    vod_type_dict.setdefault(start_time_file, VOD_trigger.NONE)
                    if "md" in trigger or "pir" in trigger or "other" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.MOTION
                        vod_file.bc_triggers |= VOD_trigger.MOTION
                        vod_dict[VOD_trigger.MOTION].append(vod_file)
                    if "io" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.IO
                        vod_file.bc_triggers |= VOD_trigger.IO
                        vod_dict[VOD_trigger.IO].append(vod_file)
                    if "people" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.PERSON
                        vod_file.bc_triggers |= VOD_trigger.PERSON
                        vod_dict[VOD_trigger.PERSON].append(vod_file)
                    if "face" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.FACE
                        vod_file.bc_triggers |= VOD_trigger.FACE
                        vod_dict[VOD_trigger.FACE].append(vod_file)
                    if "vehicle" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.VEHICLE
                        vod_file.bc_triggers |= VOD_trigger.VEHICLE
                        vod_dict[VOD_trigger.VEHICLE].append(vod_file)
                    if "dog_cat" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.ANIMAL
                        vod_file.bc_triggers |= VOD_trigger.ANIMAL
                        vod_dict[VOD_trigger.ANIMAL].append(vod_file)
                    if "visitor" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.DOORBELL
                        vod_file.bc_triggers |= VOD_trigger.DOORBELL
                        vod_dict[VOD_trigger.DOORBELL].append(vod_file)
                    if "package" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.PACKAGE
                        vod_file.bc_triggers |= VOD_trigger.PACKAGE
                        vod_dict[VOD_trigger.PACKAGE].append(vod_file)
                    if "cry" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.CRYING
                        vod_file.bc_triggers |= VOD_trigger.CRYING
                        vod_dict[VOD_trigger.CRYING].append(vod_file)
                    if "crossline" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.CROSSLINE
                        vod_file.bc_triggers |= VOD_trigger.CROSSLINE
                        vod_dict[VOD_trigger.CROSSLINE].append(vod_file)
                    if "intrusion" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.INTRUSION
                        vod_file.bc_triggers |= VOD_trigger.INTRUSION
                        vod_dict[VOD_trigger.INTRUSION].append(vod_file)
                    if "loitering" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.LINGER
                        vod_file.bc_triggers |= VOD_trigger.LINGER
                        vod_dict[VOD_trigger.LINGER].append(vod_file)
                    if "legacy" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.FORGOTTEN_ITEM
                        vod_file.bc_triggers |= VOD_trigger.FORGOTTEN_ITEM
                        vod_dict[VOD_trigger.FORGOTTEN_ITEM].append(vod_file)
                    if "loss" in trigger:
                        vod_type_dict[start_time_file] |= VOD_trigger.TAKEN_ITEM
                        vod_file.bc_triggers |= VOD_trigger.TAKEN_ITEM
                        vod_dict[VOD_trigger.TAKEN_ITEM].append(vod_file)

                if time_event is None:
                    break
        finally:
            try:
                await self.send(cmd_id=274, channel=channel, body=xml)
            except ReolinkError as err:
                _LOGGER.debug("Baichuan host %s: search_vod_type: error closing the search of channel %s: %s", self._host, channel, err)

        return vod_type_dict, vod_dict

    async def search_vod_files(self, channel: int, start: datetime, end: datetime, stream: str = "main") -> list[VOD_file]:
        """Search the recording files between start and end, returns the same format as the HTTP Search"""
        vod_dict: dict[str, VOD_file] = {}
        uid = self._uid_xml(channel, "search_vod_files")

        if stream in {"autotrack_main", "telephoto_main"}:
            stream_type = "externStream"
        elif stream in {"autotrack_sub", "telephoto_sub"}:
            stream_type = "mobileStream"
        elif "main" in stream:
            stream_type = "mainStream"
        else:
            stream_type = "subStream"

        tzinfo = self.http_api.timezone()

        # Split the requests per day, requests crossing midnight return no files (seen on a E1)
        while start < end:
            end_day = min(end, start.replace(hour=23, minute=59, second=59))
            xml = xmls.FileInfoListOpen.format(channel=channel, uid=uid, stream_type=stream_type, time_range=xml_time_range(start, end_day))
            mess = await self.send(cmd_id=14, body=xml)
            handle = get_value_from_xml(mess, "handle")
            if handle is None:
                raise UnexpectedDataError(f"Baichuan host {self._host}: search_vod_files: no handle received for channel {channel}")

            # each response contains the next page of files, a response without files marks the end
            xml = xmls.FileInfoList.format(channel=channel, uid=uid, handle=handle)
            try:
                for _ in range(100):
                    mess = await self.send(cmd_id=15, body=xml)
                    items = XML.fromstring(mess).findall(".//FileInfo")
                    if not items:
                        break

                    for item in items:
                        file_name = get_value_from_xml(item, "Id") or get_value_from_xml(item, "name")
                        start_time = self._xml_time_to_datetime(item.find("startTime"))
                        end_time = self._xml_time_to_datetime(item.find("endTime"))
                        if not file_name or start_time is None or end_time is None:
                            continue
                        if get_value_from_xml(item, "streamType") not in {None, stream_type}:
                            continue  # a mainStream search also returns the subStream files

                        size = get_value_from_xml(item, "fileSize", int)
                        if not size:
                            size = (get_value_from_xml(item, "sizeH", int) or 0) * 2**32 + (get_value_from_xml(item, "sizeL", int) or 0)

                        # start and end time are in the local time of the camera, the PlaybackTime of the HTTP Search is in UTC
                        playback_time = start_time
                        if tzinfo is not None:
                            playback_time = start_time.replace(tzinfo=tzinfo).astimezone(timezone.utc)
                        data = {
                            "type": stream,
                            "StartTime": datetime_to_reolink_time(start_time),
                            "EndTime": datetime_to_reolink_time(end_time),
                            "PlaybackTime": datetime_to_reolink_time(playback_time),
                            "name": file_name,
                            "size": size,
                        }
                        # triggers of the whole file, used when search_vod_type gives no triggers for this file
                        if record_type := get_value_from_xml(item, "recordType"):
                            data["recordType"] = record_type
                        # a recording crossing midnight is found on both days, only keep it once
                        vod_dict.setdefault(file_name, VOD_file(data, tzinfo))
                else:
                    _LOGGER.warning("Baichuan host %s: search_vod_files took more then 100 itterations, quitting", self._host)
            finally:
                # always close the search, the device only allows a limited number of open searches
                try:
                    await self.send(cmd_id=16, body=xml)
                except ReolinkError as err:
                    _LOGGER.debug("Baichuan host %s: search_vod_files: error closing the search of channel %s: %s", self._host, channel, err)
            start = start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)

        return list(vod_dict.values())

    async def _download_recording(self, channel: int, start: datetime, end: datetime, stream: str, media: MediaStream) -> AsyncGenerator[bytes, None]:
        """Download the recording of a channel between start and end, yields the Baichuan media stream in chunks while it is being received."""
        uid = self._uid_xml(channel, "download recording")
        support_sub = 0
        if stream in {"autotrack_main", "telephoto_main"}:
            stream_type = "externStream"
        elif stream in {"autotrack_sub", "telephoto_sub"}:
            stream_type = "mobileStream"
            support_sub = 1
        elif "main" in stream:
            stream_type = "mainStream"
        else:
            stream_type = "subStream"
            support_sub = 1

        download_start = start
        while True:
            xml = xmls.FileInfoListDownload.format(channel=channel, uid=uid, stream_type=stream_type, support_sub=support_sub, time_range=xml_time_range(download_start, end))
            # NVRs do not support multiple downloads simultaneously, also not on different channels
            download = self.send_payload_stream(cmd_id=143, channel=channel, body=xml, stop_cmd_id=144, lock_per_device=True)
            async with aclosing(download):
                async for chunk in download:
                    yield chunk

            # Some devices (seen on a Home Hub) stop a download before the requested end, then a follow-up download is done for the remaining part.
            next_start = start + timedelta(seconds=round(media.video_duration))
            if end - next_start <= timedelta(seconds=5) or next_start <= download_start:
                return  # complete, or no new video received (prevents an endless loop)
            _LOGGER.debug(
                "Baichuan host %s: download of channel %s stopped %s before the requested end, doing a follow-up download from %s",
                self._host,
                channel,
                end - next_start,
                next_start,
            )
            download_start = next_start

    async def stream_mp4(self, channel: int, start: datetime, end: datetime, stream: str = "sub", ffmpeg: str = "ffmpeg") -> AsyncGenerator[bytes, None]:
        """Download the recording of a channel between start and end and yield it as fragmented mp4 data while it is being received"""
        media = MediaStream()
        download = self._download_recording(channel, start, end, stream, media)
        duration = (end - start).total_seconds()
        # aclosing: directly stop ffmpeg and the download when the consumer stops early, instead of when the generators are garbage collected
        async with aclosing(download) as chunks, aclosing(media.stream_mp4(chunks, ffmpeg, duration)) as mp4_stream:
            async for part in mp4_stream:
                yield part

    async def stream_hls(self, channel: int, start: datetime, end: datetime, stream: str = "sub", ffmpeg: str = "ffmpeg") -> AsyncGenerator[tuple[str, bytes], None]:
        """
        Download the recording of a channel between start and end and yield it as the files (name, content) of an HLS VOD playlist while it is being received.
        First the playlist (HLS_PLAYLIST) and init segment (HLS_INIT), then the media segments (HLS_SEGMENT) in order, the playlist refers to the files by name.
        """
        media = MediaStream()
        download = self._download_recording(channel, start, end, stream, media)
        duration = (end - start).total_seconds()
        async with aclosing(download) as chunks, aclosing(media.stream_hls(chunks, duration, ffmpeg)) as hls_files:
            async for file in hls_files:
                yield file

    async def download_mp4(self, channel: int, start: datetime, end: datetime, stream: str = "sub", ffmpeg: str = "ffmpeg") -> bytes:
        """Download the recording of a channel between start and end and return it as a fragmented mp4 file content"""
        mp4_parts: list[bytes] = []
        async for part in self.stream_mp4(channel, start, end, stream, ffmpeg):
            mp4_parts.append(part)
        return b"".join(mp4_parts)

    @property
    def events_active(self) -> bool:
        return self._events_active and time_now() - self._time_connection_lost > 120

    @property
    def webhook_subscribed(self) -> bool:
        return self._webhook_subscribed

    @property
    def session_active(self) -> bool:
        return self._logged_in or (self._connection is not None and time_now() - self._connection.time_recv < 60)

    @property
    def login_sucess(self) -> bool:
        """Indicates if the last login was succesfull, used to indicate if a battery camera is available"""
        return self._login_sucess

    @property
    def http_port(self) -> int | None:
        value = self._ports.get("http", {}).get("port")
        if TYPE_CHECKING:
            assert isinstance(value, int | None)
        return value

    @property
    def https_port(self) -> int | None:
        value = self._ports.get("https", {}).get("port")
        if TYPE_CHECKING:
            assert isinstance(value, int | None)
        return value

    @property
    def rtmp_port(self) -> int | None:
        value = self._ports.get("rtmp", {}).get("port")
        if TYPE_CHECKING:
            assert isinstance(value, int | None)
        return value

    @property
    def rtsp_port(self) -> int | None:
        value = self._ports.get("rtsp", {}).get("port")
        if TYPE_CHECKING:
            assert isinstance(value, int | None)
        return value

    @property
    def onvif_port(self) -> int | None:
        value = self._ports.get("onvif", {}).get("port")
        if TYPE_CHECKING:
            assert isinstance(value, int | None)
        return value

    @property
    def http_enabled(self) -> bool | None:
        value = self._ports.get("http", {}).get("enable")
        if TYPE_CHECKING:
            assert isinstance(value, bool | None)
        return value

    @property
    def https_enabled(self) -> bool | None:
        value = self._ports.get("https", {}).get("enable")
        if TYPE_CHECKING:
            assert isinstance(value, bool | None)
        return value

    @property
    def rtmp_enabled(self) -> bool | None:
        value = self._ports.get("rtmp", {}).get("enable")
        if TYPE_CHECKING:
            assert isinstance(value, bool | None)
        return value

    @property
    def rtsp_enabled(self) -> bool | None:
        value = self._ports.get("rtsp", {}).get("enable")
        if TYPE_CHECKING:
            assert isinstance(value, bool | None)
        return value

    @property
    def onvif_enabled(self) -> bool | None:
        value = self._ports.get("onvif", {}).get("enable")
        if TYPE_CHECKING:
            assert isinstance(value, bool | None)
        return value

    @property
    def active_scene_id(self) -> int:
        return self._active_scene

    @property
    def scene_names(self) -> list[str]:
        return list(self._scenes.values())

    @property
    def active_scene(self) -> str:
        return self._scenes.get(self._active_scene, UNKNOWN)

    def model(self, channel: int | None = None) -> str | None:
        return self._dev_info.get(channel, {}).get("type")

    def hardware_version(self, channel: int | None = None) -> str:
        return self._dev_info.get(channel, {}).get("hardwareVersion", UNKNOWN)

    def item_number(self, channel: int | None = None) -> str | None:
        return self._dev_info.get(channel, {}).get("itemNo")

    def mac_address(self, channel: int | None = None) -> str | None:
        mac = self._network_info.get(channel, {}).get("mac")
        if channel is not None and mac == self.mac_address():
            # MAC of channel equals MAC of host, host could not retrieve MAC of channel
            return None
        return mac

    def ip_address(self, channel: int | None = None) -> str:
        ip = self._network_info.get(channel, {}).get("ip", UNKNOWN)
        if channel is not None and ip == self.ip_address():
            # IP of channel equals IP of host, host could not retrieve IP of channel
            return UNKNOWN
        return ip

    def wifi_connection(self, channel: int) -> bool:
        return self._wifi_connection.get(channel, True)

    def sw_version(self, channel: int | None = None) -> str | None:
        return self._dev_info.get(channel, {}).get("firmwareVersion")

    @property
    def new_firmware(self) -> int:
        """Result of the last online firmware check of the host, 0 = no new firmware, 1 = new firmware available"""
        return self._new_firmware

    def privacy_mode(self, channel: int | None = None) -> bool | None:
        if channel is None:
            if self.http_api and self.http_api.is_nvr:
                return None
            channel = 0
        return self._privacy_mode.get(channel)

    def pre_record_enabled(self, channel: int) -> bool:
        return self._pre_record_state.get(channel, {}).get("enabled") == 1

    def pre_record_time(self, channel: int) -> int | None:
        return self._pre_record_state.get(channel, {}).get("preTime")

    def pre_record_fps(self, channel: int) -> int | None:
        return self._pre_record_state.get(channel, {}).get("fps")

    def pre_record_fps_list(self, channel: int) -> list[str]:
        return self._pre_record_state.get(channel, {}).get("fps_list", ["1", "2", "5"])

    def pre_record_battery_stop(self, channel: int) -> int | None:
        return self._pre_record_state.get(channel, {}).get("batteryStop")

    def day_night_state(self, channel: int) -> str | None:
        """known values: day, night, led_day"""
        return self._day_night_state.get(channel)

    def ir_brightness(self, channel: int) -> int | None:
        return self._ir_brightness.get(channel)

    def cry_sensitivity(self, channel: int) -> int | None:
        return self._cry_sensitivity.get(channel)

    def ptz_running(self, channel: int) -> bool | None:
        return self._ptz_running.get(channel)

    def lens_type(self, channel: int, sub_channel: int | None = None) -> str | None:
        """known values: wide, telephoto, track"""
        return self._lens_type.get(channel, {}).get(sub_channel)

    def ptz_patrol_cruising(self, channel: int, sub_channel: int | None = None) -> bool | None:
        return self._ptz_patrol_cruising.get(channel, {}).get(sub_channel)

    def tamper_state(self, channel: int) -> bool:
        return self._tamper_states.get(channel, False)

    def tamper_enabled(self, channel: int) -> bool:
        return self._tamper_enabled.get(channel, False)

    def smart_type_list(self, channel: int) -> list[str]:
        return list(self._ai_detect.get((channel, None), {}).keys())

    def smart_location_list(self, channel: int, smart_type: str) -> list[int]:
        return list(self._ai_detect.get((channel, None), {}).get(smart_type, {}).keys())

    def smart_ai_type_list(self, channel: int, smart_type: str, location: int) -> list[str]:
        smart_ai = self._ai_detect.get((channel, None), {}).get(smart_type, {}).get(location, {})
        return list(AI_DETECTS.intersection(smart_ai))

    def smart_ai_name(self, channel: int, smart_type: str, location: int) -> str:
        return self._ai_detect.get((channel, None), {}).get(smart_type, {}).get(location, {}).get("name", UNKNOWN)

    def smart_ai_index(self, channel: int, smart_type: str, location: int) -> int:
        return self._ai_detect.get((channel, None), {}).get(smart_type, {}).get(location, {}).get("index", 0)

    def smart_ai_sensitivity(self, channel: int, smart_type: str, location: int) -> int:
        return self._ai_detect.get((channel, None), {}).get(smart_type, {}).get(location, {}).get("sensitivity", 0)

    def smart_ai_delay(self, channel: int, smart_type: str, location: int) -> int:
        return self._ai_detect.get((channel, None), {}).get(smart_type, {}).get(location, {}).get("delay", 0)

    def smart_ai_state(self, channel: int, smart_type: str, location: int, ai_type: str = "state", sub_channel: int | None = None) -> bool:
        return self._ai_detect.get((channel, sub_channel), {}).get(smart_type, {}).get(location, {}).get(ai_type, False)

    def ai_detect_type(self, channel: int, object_type: str) -> str | None:
        val = self._ai_yolo_sub_type.get(channel, {}).get(object_type)
        if val is None:
            key = AI_DETECT_CONVERSION.get(object_type, object_type)
            val = self._ai_yolo_sub_type.get(channel, {}).get(key)
        return val

    def io_inputs(self, channel: int | None) -> list[int]:
        return self._io_inputs.get(channel, [])

    def io_outputs(self, channel: int | None) -> list[int]:
        return self._io_outputs.get(channel, [])

    def io_input_state(self, channel: int | None, index: int) -> bool | None:
        return self._io_input.get(channel, {}).get(index)

    def hardwired_chime_type(self, channel: int) -> str | None:
        return str(self._hardwired_chime_settings.get(channel, {}).get("type"))

    def hardwired_chime_enabled(self, channel: int) -> bool:
        return self._hardwired_chime_settings.get(channel, {}).get("enable") == 1

    def siren_state(self, channel: int) -> bool | None:
        return self._siren_state.get(channel)

    def audio_noise_reduction(self, channel: int) -> int | None:
        return self._noise_reduction.get(channel)
