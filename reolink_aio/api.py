"""Reolink NVR/camera network API"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import ssl
import traceback
from datetime import datetime, timedelta, tzinfo
from io import BytesIO
from math import ceil
from os.path import basename
from statistics import mean
from time import time as time_now
from typing import Any, Literal, Optional, overload
from urllib import parse
from uuid import uuid4
from xml.etree import ElementTree as XML
from zipfile import ZipFile

import aiohttp
from aiortsp.rtsp.connection import RTSPConnection  # type: ignore
from aiortsp.rtsp.errors import RTSPError, RTSPResponseError  # type: ignore
from meteorjson import JSONDecodeError  # pylint: disable=no-name-in-module
from meteorjson import dumps as json_dumps  # pylint: disable=no-name-in-module
from meteorjson import loads as json_loads  # pylint: disable=no-name-in-module

from . import templates, typings
from .baichuan import AI_DETECTS as AI_DETECTS_BC
from .baichuan import DEFAULT_BC_PORT, Baichuan, PortType
from .const import (
    AI_DETECT_CONVERSION,
    MAX_COLOR_TEMP,
    MIN_COLOR_TEMP,
    NONE_WAKING_COMMANDS,
    UNKNOWN,
)
from .enums import (
    AntiFlickerEnum,
    BatteryEnum,
    BatteryModeIntEnum,
    BatteryModeStrEnum,
    BinningModeEnum,
    ChimeToneEnum,
    ConnectionEnum,
    DayNightEnum,
    EncodingEnum,
    ExposureEnum,
    GuardEnum,
    HDREnum,
    HubToneEnum,
    PtzEnum,
    SpotlightEventModeEnum,
    SpotlightModeEnum,
    StatusLedEnum,
    SubType,
    TrackMethodEnum,
    VodRequestType,
)
from .exceptions import (
    ApiError,
    CredentialsInvalidError,
    InvalidContentTypeError,
    InvalidParameterError,
    LoginAccountDeviceError,
    LoginError,
    LoginFirmwareError,
    LoginPrivacyModeError,
    NoDataError,
    NotSupportedError,
    ReolinkConnectionError,
    ReolinkError,
    ReolinkTimeoutError,
    SubscriptionError,
    UnexpectedDataError,
)
from .software_version import MINIMUM_FIRMWARE, NewSoftwareVersion, SoftwareVersion
from .utils import (
    datetime_to_reolink_time,
    reolink_time_to_datetime,
    search_channel,
    strip_model_str,
)

MANUFACTURER = "Reolink"
DEFAULT_STREAM = "sub"
DEFAULT_PROTOCOL = "rtmp"
DEFAULT_TIMEOUT = 30  # seconds
SOCK_CONNECT_TIMEOUT = 10  # seconds, give up opening the TCP connection of a HTTP(s) request if it is not established within this time
RETRY_ATTEMPTS = 3
MAX_CHUNK_ITEMS = 35
DEFAULT_RTMP_AUTH_METHOD = "PASSWORD"
SUBSCRIPTION_TERMINATION_TIME = 15  # minutes
LONG_POLL_TIMEOUT = 5  # minutes

MOTION_DETECTION_TYPE = "motion"
FACE_DETECTION_TYPE = "face"
PERSON_DETECTION_TYPE = "people"
VEHICLE_DETECTION_TYPE = "vehicle"
PET_DETECTION_TYPE = "dog_cat"
VISITOR_DETECTION_TYPE = "visitor"
PACKAGE_DETECTION_TYPE = "package"

_LOGGER = logging.getLogger(__name__)
_LOGGER_DATA = logging.getLogger(__name__ + ".data")
_LOGGER_RTSP = logging.getLogger(__name__ + ".aiortsp")
_LOGGER_RTSP.setLevel(logging.WARNING)

AI_DETECT_MAP = {"people_state": "people", "vehicle_state": "vehicle", "dogcat_state": "dog_cat", "state": "state"}
if AI_DETECTS_BC.intersection(AI_DETECT_MAP.values()) != AI_DETECTS_BC:
    _LOGGER.error("Reolink AI DETECTS map needs updating")

SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.set_ciphers("DEFAULT")
SSL_CONTEXT.check_hostname = False
SSL_CONTEXT.verify_mode = ssl.CERT_NONE

# with 2 streaming channels
DUAL_LENS_DUAL_MOTION_MODELS: set[str] = {
    "Reolink Duo PoE",
    "Reolink Duo WiFi",
}
DUAL_LENS_MODELS: set[str] = DUAL_LENS_DUAL_MOTION_MODELS

# not all chars in a password can be used in the URLS of for instance the FLV stream
ALLOWED_SPECIAL_CHARS = r"@$*~_-+=!?.,:;'()[]"
ALLOWED_CHARS = set(r"abcdefghijklmnopqrstuvwxyz" "ABCDEFGHIJKLMNOPQRSTUVWXYZ" "0123456789" + ALLOWED_SPECIAL_CHARS)
FORBIDEN_CHARS = set(r"""#&% ^`"\/|{}<>""")


##########################################################################################################################################################
# API class
##########################################################################################################################################################
class Host:
    """Reolink network API class."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        port: Optional[int] = None,
        use_https: Optional[bool] = None,
        protocol: str = DEFAULT_PROTOCOL,
        stream: str = DEFAULT_STREAM,
        timeout: int = DEFAULT_TIMEOUT,
        rtmp_auth_method: str = DEFAULT_RTMP_AUTH_METHOD,
        aiohttp_get_session_callback=None,
        bc_port: int = DEFAULT_BC_PORT,
        bc_only: bool = False,
        bc_connection: ConnectionEnum = ConnectionEnum.unknown,
        uid: str = UNKNOWN,
    ) -> None:
        self._send_mutex = asyncio.Lock()
        self._login_mutex = asyncio.Lock()
        self._long_poll_mutex = asyncio.Lock()

        ##############################################################################
        # Host
        self._url: str = ""
        self._use_https: Optional[bool] = use_https
        self._host: str = host
        self._port: Optional[int] = port
        self._rtsp_port: Optional[int] = None
        self._rtmp_port: Optional[int] = None
        self._onvif_port: Optional[int] = None
        self._rtsp_enabled: Optional[bool] = None
        self._rtmp_enabled: Optional[bool] = None
        self._onvif_enabled: Optional[bool] = None
        self._mac_address: Optional[str] = None

        self.refresh_base_url()

        ##############################################################################
        # Login session
        self._username: str = username
        self._password: str = password
        self.valid_password()  # Check for special chars in password
        self._enc_password = parse.quote(self._password, safe="")
        self._token: Optional[str] = None
        self._lease_time: Optional[datetime] = None
        # Connection session
        self._timeout: aiohttp.ClientTimeout = aiohttp.ClientTimeout(total=timeout, connect=timeout, sock_connect=min(timeout, SOCK_CONNECT_TIMEOUT), sock_read=timeout)
        self._aiohttp_session_internall: bool = True
        if aiohttp_get_session_callback is not None:
            self._get_aiohttp_session = aiohttp_get_session_callback
            self._aiohttp_session_internall = False
        else:
            self._get_aiohttp_session = lambda: aiohttp.ClientSession(timeout=self._timeout, connector=aiohttp.TCPConnector(ssl=SSL_CONTEXT))
        self._aiohttp_session: aiohttp.ClientSession = self._get_aiohttp_session()

        ##############################################################################
        # Baichuan protocol (port 9000)
        self.baichuan = Baichuan(host=host, username=username, password=password, port=bc_port, connection_type=bc_connection, http_api=self)
        self.baichuan_only: bool = bc_only

        ##############################################################################
        # NVR (host-level) attributes
        self._is_nvr: bool = False
        self._is_hub: bool = False
        self._is_battery: bool = False
        self._is_dual_lens: bool = False
        self._num_channels: int = 0

        ##############################################################################
        # Combined attributes
        self._name: dict[int | None, str] = {}
        self._model: dict[int | None, str] = {}
        self._hw_version: dict[int | None, str] = {}
        self._item_number: dict[int | None, str] = {}
        self._uid: dict[int | None, str] = {None: uid}
        self._serial: dict[int | None, str] = {}
        self._sw_version: dict[int | None, str] = {}
        self._sw_version_object: dict[int | None, SoftwareVersion] = {}
        self._sw_hardware_id: dict[int | None, int] = {}
        self._sw_model_id: dict[int | None, int] = {}
        self._last_sw_id_check: float = 0
        self._latest_sw_model_version: dict[str, NewSoftwareVersion] = {}
        self._latest_sw_version: dict[int | None, NewSoftwareVersion | str | Literal[False]] = {}
        self._sw_upload_progress: dict[int | None, int] = {}
        self._new_online_firmware: int = 0
        self._updating: bool = False
        self._startup: bool = True
        self._new_devices: bool = False

        ##############################################################################
        # Channels of cameras, used in this NVR ([0] for a directly connected camera)
        self._GetChannelStatus_present: bool = False
        self._GetChannelStatus_has_name: bool = False
        self._GetChnTypeInfo_present: bool = False
        self._channels: list[int] = []
        self._other_brand_channels: list[int] = []
        self._stream_channels: list[int] = []
        self._sub_channels: dict[int, set[int | None]] = {}
        self._channel_online: dict[int, bool] = {}
        self._channel_online_check: dict[int, bool] = {}
        self._is_doorbell: dict[int, bool] = {}
        self._GetDingDong_present: dict[int | None, bool] = {}
        self.baichuan_cmds: set[str] = set()
        self.broken_cmds: set[str] = set()

        ##############################################################################
        # API-versions and capabilities
        self._api_version: dict[str, int | dict[int | None, int]] = {}
        self._abilities: dict[str, Any] = {}  # raw response from NVR/camera
        self._capabilities: dict[int | None, dict[int | None, set[str]]] = {None: {None: set()}}  # processed by construct_capabilities

        ##############################################################################
        # Video-stream formats
        self._stream: str = stream
        self._protocol: str = protocol
        self._rtmp_auth_method: str = rtmp_auth_method
        self._rtsp_mainStream: dict[int, str] = {}
        self._rtsp_subStream: dict[int, str] = {}
        self._rtsp_verified: dict[int, dict[str, str]] = {}
        self._rtsp_backchannel: dict[int, bool] = {}

        ##############################################################################
        # Presets
        self._ptz_presets: dict[int, dict[int | None, dict[str, int]]] = {}  # channel -> sub_channel (None if no sub_channel) -> name -> id
        self._ptz_patrols: dict[int, dict[int | None, dict[str, int]]] = {}  # channel -> sub_channel (None if no sub_channel) -> name -> id

        ##############################################################################
        # Saved info response-blocks
        self._hdd_info: list[dict] = []
        self._local_link: dict = {}
        self._wifi_signal: dict = {}
        self._performance: dict = {}
        self._state_light: dict = {}
        self._users: list[dict[str, str]] = []

        ##############################################################################
        # Saved settings response-blocks
        # Host data response
        self._host_data_raw: dict = {}
        # Host-level
        self._time_settings: Optional[dict] = None
        self._host_time_difference: float = 0
        self._ntp_settings: Optional[dict] = None
        self._netport_settings: Optional[dict] = None
        self._push_config: dict = {}
        # Chime-level
        self._chime_list: dict[int, Chime] = {}
        # Camera-level
        self._zoom_focus_settings: dict[int, dict] = {}
        self._auto_focus_settings: dict[int, dict] = {}
        self._isp_settings: dict[int, dict] = {}
        self._image_settings: dict[int, dict] = {}
        self._ftp_settings: dict[int, dict] = {}
        self._osd_settings: dict[int, dict] = {}
        self._push_settings: dict[int, dict] = {}
        self._webhook_settings: dict[int, dict] = {}
        self._enc_settings: dict[int, dict] = {}
        self._enc_range: dict[int, list[dict]] = {}
        self._ptz_patrol_settings: dict[int, dict] = {}
        self._ptz_guard_settings: dict[int, dict[int | None, dict]] = {}  # channel -> sub_channel (None if no sub_channel) -> settings
        self._ptz_position: dict[int, dict[int | None, dict]] = {}  # channel -> sub_channel (None if no sub_channel) -> position
        self._ptz_3d_zoom_range: dict[int, dict] = {}
        self._email_settings: dict[int, dict] = {}
        self._ir_settings: dict[int, dict] = {}
        self._status_led_settings: dict[int, dict] = {}
        self._status_led_range: dict[int, dict] = {}
        self._whiteled_settings: dict[int, dict] = {}
        self._sleep: dict[int, bool] = {}
        self._battery: dict[int, dict] = {}
        self._pir: dict[int, dict] = {}
        self._privacy_mask: dict[int, dict[int | None, dict]] = {}  # channel -> sub_channel (None if no sub_channel) -> settings
        self._recording_settings: dict[int, dict] = {}
        self._recording_range: dict[int, dict] = {}
        self._manual_record_settings: dict[int, dict] = {}
        self._md_alarm_settings: dict[int, dict] = {}
        self._ai_alarm_settings: dict[int, dict] = {}
        self._audio_settings: dict[int, dict] = {}
        self._hub_audio_settings: dict[int, dict] = {}
        self._audio_alarm_settings: dict[int, dict] = {}
        self._buzzer_settings: dict[int, dict] = {}
        self._auto_track_settings: dict[int, dict] = {}
        self._auto_track_range: dict[int, dict] = {}
        self._auto_track_limits: dict[int, dict] = {}
        self._audio_file_list: dict[int, list[dict]] = {}
        self._auto_reply_settings: dict[int, dict] = {}

        ##############################################################################
        # Camera-level states       (channel, sub_channel (None if no sub_channel)) -> state
        self._motion_detection_states: dict[tuple[int, int | None], bool] = {}
        self._ai_detection_states: dict[tuple[int, int | None], dict[str, bool]] = {}
        self._visitor_states: dict[int, bool] = {}

        ##############################################################################
        # SUBSCRIPTION managing
        self._subscribe_url: Optional[str] = None

        self._subscription_manager_url: dict[str, str] = {}
        self._subscription_termination_time: dict[str, datetime] = {}
        self._subscription_time_difference: dict[str, float] = {}
        self._onvif_only_motion = {SubType.push: True, SubType.long_poll: True}
        self._log_once: set[str] = set()

    ##############################################################################
    # Properties
    @property
    def host(self) -> str:
        return self._host

    @property
    def username(self) -> str:
        return self._username

    @property
    def use_https(self) -> Optional[bool]:
        return self._use_https

    @property
    def port(self) -> Optional[int]:
        return self._port

    @property
    def onvif_port(self) -> Optional[int]:
        return self._onvif_port

    @property
    def rtmp_port(self) -> Optional[int]:
        return self._rtmp_port

    @property
    def rtsp_port(self) -> Optional[int]:
        return self._rtsp_port

    @property
    def onvif_enabled(self) -> Optional[bool]:
        return self._onvif_enabled

    @property
    def rtmp_enabled(self) -> Optional[bool]:
        return self._rtmp_enabled

    @property
    def rtsp_enabled(self) -> Optional[bool]:
        return self._rtsp_enabled

    @property
    def mac_address(self) -> str:
        if self._mac_address is None:
            raise NoDataError("Mac address not yet retrieved")
        return self._mac_address

    def serial(self, channel: int | None = None) -> str | None:
        return self._serial.get(channel)

    @property
    def uid(self) -> str:
        return self._uid.get(None, UNKNOWN)

    def wifi_connection(self, channel: int | None = None) -> bool:
        """LAN or Wifi"""
        if channel is not None:
            return self.baichuan.wifi_connection(channel)
        return self._local_link.get("LocalLink", {}).get("activeLink", "LAN") != "LAN"

    def wifi_signal(self, channel: int | None = None) -> int | None:
        """wifi_signal in dBm"""
        return self._wifi_signal.get(channel)

    @property
    def cpu_usage(self) -> Optional[int]:
        """CPU usage in %"""
        return self._performance.get("cpuUsed")

    @property
    def state_light(self) -> bool:
        """State light enabled"""
        return self._state_light.get("enable", False)

    @property
    def alarm_volume(self) -> int:
        """Hub/NVR volume for alarm sounds 0-100"""
        for data in self._hub_audio_settings.values():
            return data["AudioCfg"]["alarmVolume"]
        return 100

    @property
    def message_volume(self) -> int:
        """Hub/NVR volume for alarm sounds 0-100"""
        for data in self._hub_audio_settings.values():
            return data["AudioCfg"]["cuesVolume"]
        return 100

    @property
    def is_nvr(self) -> bool:
        return self._is_nvr

    @property
    def is_hub(self) -> bool:
        return self._is_hub

    @property
    def is_battery(self) -> bool:
        return self._is_battery

    @property
    def is_dual_lens(self) -> bool:
        return self._is_dual_lens

    @property
    def nvr_name(self) -> str:
        return self.camera_name(None)

    @property
    def sw_version(self) -> str:
        return self.camera_sw_version(None)

    @property
    def sw_version_object(self) -> SoftwareVersion:
        return self.camera_sw_version_object(None)

    @property
    def sw_version_required(self) -> SoftwareVersion:
        """Return the minimum required firmware version for proper operation of this library"""
        if UNKNOWN in (self.model, self.hardware_version):
            return SoftwareVersion(None)

        return SoftwareVersion(MINIMUM_FIRMWARE.get(self.model, {}).get(self.hardware_version))

    @property
    def sw_version_update_required(self) -> bool:
        """Check if a firmware version update is required for proper operation of this library"""
        if self._sw_version_object.get(None) is None:
            return False

        return not self.sw_version_object >= self.sw_version_required  # pylint: disable=unneeded-not

    @property
    def model(self) -> str:
        return self.camera_model(None)

    def item_number(self, channel: int | None = None) -> str | None:
        return self._item_number.get(channel)

    @property
    def hardware_version(self) -> str:
        return self.camera_hardware_version(None)

    @property
    def manufacturer(self) -> str:
        return MANUFACTURER

    @property
    def num_channels(self) -> int:
        """Return the total number of channels in the NVR (should be 1 for a standalone camera, maybe 2 for DUO cameras)."""
        return self._num_channels

    @property
    def num_cameras(self) -> int:
        """Return the number of channels IN USE in that NVR (should be 1 for a standalone camera, maybe 2 for DUO cameras)."""
        return len(self._channels)

    @property
    def channels(self) -> list[int]:
        """Return the list of indices of channels in use."""
        return self._channels

    @property
    def stream_channels(self) -> list[int]:
        """Return the list of indices of stream channels available."""
        return self._stream_channels

    def sub_channels(self, channel: int) -> set[int | None]:
        """Return the list of indices of stream channels available."""
        return self._sub_channels.get(channel, {None})

    @property
    def new_devices(self) -> bool:
        """Return if new devices were discovered after initial initialization."""
        return self._new_devices

    @property
    def hdd_info(self) -> list[dict]:
        return self._hdd_info

    @property
    def hdd_list(self) -> list[int]:
        return list(range(0, len(self._hdd_info)))

    @property
    def chime_list(self) -> list[Chime]:
        return list(self._chime_list.values())

    @property
    def stream(self) -> str:
        return self._stream

    @property
    def protocol(self) -> str:
        return self._protocol

    @property
    def session_active(self) -> bool:
        if self.baichuan_only:
            return self.baichuan.session_active
        if self._token is not None and self._lease_time is not None and self._lease_time > (datetime.now() + timedelta(seconds=5)):
            return True
        return False

    @property
    def timeout(self) -> float:
        if self._timeout.total is None:
            return DEFAULT_TIMEOUT
        return self._timeout.total

    @property
    def user_level(self) -> str:
        """Check if the user has admin authorisation."""
        if len(self._users) < 1:
            return UNKNOWN

        for user in self._users:
            if user["userName"] == self._username:
                return user["level"]

        return UNKNOWN

    @property
    def is_admin(self) -> bool:
        """
        Check if the user has admin authorisation.
        Only admin users can change camera settings, not everything will work if account is not admin
        """
        return self.user_level == "admin"

    def valid_password(self) -> bool:
        """check if the password contains incompatible characters"""
        password_set = set(self._password)
        if len(self._password) >= 32:
            _LOGGER.warning("Reolink password can not be longer than 31 characters, please change the password to limit it to 31 characters")
            return False
        if len(password_set - ALLOWED_CHARS.union(FORBIDEN_CHARS)) != 0:
            # password contains chars not in ALLOWED_CHARS or FORBIDEN_CHARS
            unknown_chars = password_set - ALLOWED_CHARS.union(FORBIDEN_CHARS)
            _LOGGER.warning(
                "Reolink password contains untested special character: %s, this could cause problems, please make an issue at https://github.com/starkillerOG/reolink_aio",
                ", ".join(unknown_chars),
            )
            return False

        if len(password_set - ALLOWED_CHARS) != 0:
            _LOGGER.warning(
                "Reolink password contains incompatible special character, please change the password to only contain characters: a-z, A-Z, 0-9 or %s", ALLOWED_SPECIAL_CHARS
            )
            return False

        return True

    def chime(self, dev_id) -> Chime | None:
        return self._chime_list.get(dev_id)

    def hdd_storage(self, index) -> float:
        """Return the amount of storage used in %."""
        if index >= len(self._hdd_info):
            return 0

        return round(100 * (1 - self._hdd_info[index].get("size", 1) / self._hdd_info[index].get("capacity", 1)), 2)

    def hdd_type(self, index) -> str:
        """Return the storage type, 'SD', 'HDD' or 'unknown'."""
        if index >= len(self._hdd_info):
            return UNKNOWN

        hdd_type = self._hdd_info[index].get("storageType", 2)
        if hdd_type == 1:
            return "HDD"
        if hdd_type == 2:
            return "SD"

        return UNKNOWN

    def hdd_available(self, index) -> bool:
        if index >= len(self._hdd_info):
            return False

        return self._hdd_info[index].get("format") == 1 and self._hdd_info[index].get("mount") == 1

    def timezone(self) -> Optional[tzinfo]:
        """Get the timezone of the device

        Returns None if there is no current time information
        """
        if self._time_settings is None:
            return None
        return typings.Reolink_timezone(self._time_settings)

    def time(self) -> Optional[datetime]:
        """Get the approximate "current" time of the device using existing data.

        Returns None if there is no current time information.

        When None is returned async_get_time can be used to request the current camera time
        """
        if self._time_settings is None:
            return None
        # the _host_time_difference is basically the diff in "localtime" between the system and the device
        # so we will add that then set the tzinfo to our timezone rule so the resulting time
        # can be converted to other timezones correctly
        return (datetime.now() + timedelta(seconds=self._host_time_difference)).replace(tzinfo=self.timezone())

    async def async_get_time(self) -> datetime:
        """Get the current time of the device

        The preferred method is to check get_time first, and if it returns none; call this, to save
        an async round trip to the device.
        """
        await self.get_state("GetTime")
        if self._time_settings is None:
            raise NotSupportedError(f"get_time: failed to retrieve current time settings from {self._host}:{self._port}")
        return reolink_time_to_datetime(self._time_settings["Time"]).replace(tzinfo=self.timezone())

    def hide_password(self, content: str | bytes | dict | list) -> str:
        redacted = str(content)
        if self._password:
            redacted = redacted.replace(self._password, "<password>")
        if self._enc_password:
            redacted = redacted.replace(self._enc_password, "<password>")
        if self._token:
            redacted = redacted.replace(self._token, "<token>")
        for uid in self._uid.values():
            redacted = redacted.replace(uid.split("_")[0], "<uid>")
        return redacted

    ##############################################################################
    # Channel-level getters/setters

    def camera_name(self, channel: int | None) -> str:
        if not self.is_nvr and channel not in self._name and channel in self._stream_channels and channel != 0:
            return self.camera_name(0)  # Dual lens cameras
        if channel is None and not self._is_nvr and self._name.get(channel, "") == "" and len(self._channels) > 0:
            return self._name.get(self._channels[0], UNKNOWN)
        if channel is not None and not self.is_nvr and self._name.get(channel, "") == "":
            return self.camera_name(None)
        return self._name.get(channel, UNKNOWN)

    def camera_uid(self, channel: int | None) -> str:
        if channel not in [0, None] and not self.is_nvr and channel not in self._uid and self.camera_uid(0) != UNKNOWN and channel in self._stream_channels:
            return f"{self.camera_uid(0)}_{channel}"  # Dual lens cameras
        if channel == 0 and not self.is_nvr and channel not in self._uid:
            return self.uid
        return self._uid.get(channel, UNKNOWN)

    def channel_for_uid(self, uid: str) -> int:
        """Returns the channel belonging to a UID"""
        channel = -1
        for ch, ch_uid in self._uid.items():
            if ch is None:
                continue
            if ch_uid.startswith(uid):
                channel = ch
                break
        return channel

    def camera_online(self, channel: int) -> bool:
        if not self.is_nvr:
            return True
        if not self.baichuan._channel_online.get(channel, True):
            return False
        if not self._GetChannelStatus_present:
            return True
        return self._channel_online.get(channel, False) and self._channel_online_check.get(channel, True)

    def camera_model(self, channel: int | None) -> str:
        if channel not in [0, None] and not self.is_nvr and channel not in self._model and channel in self._stream_channels:
            return self.camera_model(0)  # Dual lens cameras
        if channel is not None and not self.is_nvr and channel not in self._model:
            return self._model.get(None, UNKNOWN)
        return self._model.get(channel, UNKNOWN)

    def camera_hardware_version(self, channel: int | None) -> str:
        if channel not in [0, None] and not self.is_nvr and channel not in self._hw_version and channel in self._stream_channels:
            return self.camera_hardware_version(0)  # Dual lens cameras
        if channel is not None and not self.is_nvr and channel not in self._hw_version:
            return self._hw_version.get(None, UNKNOWN)
        return self._hw_version.get(channel, UNKNOWN)

    def camera_sw_version(self, channel: int | None) -> str:
        if channel is not None and not self.is_nvr and channel not in self._sw_version:
            return self._sw_version.get(None, UNKNOWN)
        return self._sw_version.get(channel, UNKNOWN)

    def camera_sw_version_object(self, channel: int | None) -> SoftwareVersion:
        return self._sw_version_object.get(channel, SoftwareVersion(None))

    def camera_sw_version_required(self, channel: int | None) -> SoftwareVersion:
        """Return the minimum required firmware version for a connected IPC camera for proper operation of this library"""
        if self.camera_model(channel) == UNKNOWN or self.camera_hardware_version(channel) == UNKNOWN:
            return SoftwareVersion(None)

        return SoftwareVersion(MINIMUM_FIRMWARE.get(self.camera_model(channel), {}).get(self.camera_hardware_version(channel)))

    def camera_sw_version_update_required(self, channel: int | None) -> bool:
        """Check if a firmware version update is required for a connected IPC camera for proper operation of this library"""
        if self.camera_sw_version_object(channel) == SoftwareVersion(None):
            return False

        return self.camera_sw_version_object(channel) < self.camera_sw_version_required(channel)

    def is_doorbell(self, channel: int) -> bool:
        """Wether or not the camera is a doorbell"""
        return self._is_doorbell.get(channel, False)

    def motion_detected(self, channel: int, sub_channel: int | None = None) -> bool:
        """Return the motion detection state (polled)."""
        return self._motion_detection_states.get((channel, sub_channel), False)

    def ai_detected(self, object_type: str, channel: int, sub_channel: int | None = None) -> bool:
        """Return the AI object detection state (polled)."""
        ai_val = (
            self._ai_detection_states.get((channel, sub_channel), {}).get(object_type)
            or self.baichuan._ai_yolo_600.get(channel, {}).get(object_type)
            or self.baichuan._ai_yolo_696.get(channel, {}).get(object_type)
        )

        if ai_val is None:
            key = AI_DETECT_CONVERSION.get(object_type, object_type)
            ai_val = (
                self._ai_detection_states.get((channel, sub_channel), {}).get(key, False)
                or self.baichuan._ai_yolo_600.get(channel, {}).get(key, False)
                or self.baichuan._ai_yolo_696.get(channel, {}).get(key, False)
            )

        return ai_val

    def visitor_detected(self, channel: int) -> bool:
        """Return the visitor detection state (polled)."""
        return self._visitor_states.get(channel, False)

    def ai_supported_types(self, channel: int) -> list[str]:
        """Return a list of supported AI types."""
        return [key for key in self._ai_detection_states.get((channel, None), {}) if key != "other"]

    def audio_alarm_enabled(self, channel: int) -> bool:
        if channel not in self._audio_alarm_settings:
            return False

        if self.api_version("GetAudioAlarm") >= 1:
            return self._audio_alarm_settings[channel]["enable"] == 1

        return self._audio_alarm_settings[channel]["schedule"]["enable"] == 1

    def pre_alarm_enabled(self, channel: int) -> bool:
        return self._audio_settings.get(channel, {}).get("preAlarm", False)

    def ir_enabled(self, channel: int) -> bool:
        return self._ir_settings.get(channel, {}).get("state") == "Auto"

    def status_led_enabled(self, channel: int) -> bool:
        if channel not in self._status_led_settings:
            return False

        return self._status_led_settings[channel].get("state", "Off") == "On"

    def doorbell_led(self, channel: int) -> str:
        if channel not in self._status_led_settings:
            return "Off"

        return self._status_led_settings[channel].get("eDoorbellLightState", "Off")

    def doorbell_led_list(self, channel: int) -> list[str]:
        mode_values = []
        if self.api_version("supportDoorbellLightKeepOff", channel) > 0:
            mode_values.append(StatusLedEnum.stayoff)
        mode_values.extend([StatusLedEnum.auto, StatusLedEnum.alwaysonatnight])
        ledCtrl = self.baichuan.api_version("ledCtrl", channel)
        if self.api_version("supportDoorbellLightKeepOn", channel) > 0 or (ledCtrl >> 15) & 1:  # 16th bit (32768), shift 15:
            options = self._status_led_range.get(channel, {}).get("eDoorbellLightState", [])
            if "KeepOn" in options or (ledCtrl >> 15) & 1:
                mode_values.append(StatusLedEnum.alwayson)
            else:
                mode_values.append(StatusLedEnum.always)

        return [val.name for val in mode_values]

    def ftp_enabled(self, channel: int | None = None) -> bool:
        if channel is None:
            if self.api_version("GetFtp") >= 1:
                return all(self._ftp_settings[ch]["enable"] == 1 for ch in self._channels if ch in self._ftp_settings)

            return all(self._ftp_settings[ch]["schedule"]["enable"] == 1 for ch in self._channels if ch in self._ftp_settings)

        if channel not in self._ftp_settings:
            return False

        if self.api_version("GetFtp") >= 1:
            return self._ftp_settings[channel]["scheduleEnable"] == 1

        return self._ftp_settings[channel]["schedule"]["enable"] == 1

    def ftp_server(self, channel: int) -> str | None:
        return self._ftp_settings.get(channel, {}).get("server")

    def ftp_port(self, channel: int) -> int | None:
        return self._ftp_settings.get(channel, {}).get("port")

    def ftp_username(self, channel: int) -> str | None:
        return self._ftp_settings.get(channel, {}).get("userName")

    def ftp_anonymous(self, channel: int) -> bool | None:
        val = self._ftp_settings.get(channel, {}).get("anonymous")
        return None if val is None else bool(val)

    def ftp_remote_dir(self, channel: int) -> str | None:
        return self._ftp_settings.get(channel, {}).get("remoteDir")

    def ftp_auto_dir(self, channel: int) -> bool | None:
        val = self._ftp_settings.get(channel, {}).get("autoDir")
        return None if val is None else bool(val)

    def ftp_only_ftps(self, channel: int) -> bool | None:
        val = self._ftp_settings.get(channel, {}).get("onlyFtps")
        return None if val is None else bool(val)

    def ftp_mode(self, channel: int) -> int | None:
        return self._ftp_settings.get(channel, {}).get("mode")

    def ftp_stream_type(self, channel: int) -> int | None:
        return self._ftp_settings.get(channel, {}).get("streamType")

    def ftp_max_size(self, channel: int) -> int | None:
        return self._ftp_settings.get(channel, {}).get("maxSize")

    def ftp_interval(self, channel: int) -> int | None:
        return self._ftp_settings.get(channel, {}).get("interval")

    def ftp_schedule_table(self, channel: int) -> dict[str, str] | str | None:
        return self._ftp_settings.get(channel, {}).get("schedule", {}).get("table")

    def email_enabled(self, channel: int | None = None) -> bool:
        if channel is None:
            if self.api_version("GetEmail") >= 1:
                return all(self._email_settings[ch]["enable"] == 1 for ch in self._channels if ch in self._email_settings)

            return all(self._email_settings[ch]["schedule"]["enable"] == 1 for ch in self._channels if ch in self._email_settings)

        if channel not in self._email_settings:
            return False

        if self.api_version("GetEmail") >= 1:
            return self._email_settings[channel]["scheduleEnable"] == 1

        return self._email_settings[channel]["schedule"]["enable"] == 1

    def push_enabled(self, channel: int | None = None) -> bool:
        if channel is None:
            if self.supported(None, "push_config"):
                return self._push_config["PushCfg"]["enable"] == 1

            if self.api_version("GetPush") >= 1:
                return all(self._push_settings[ch]["enable"] == 1 for ch in self._channels if ch in self._push_settings)

            return all(self._push_settings[ch]["schedule"]["enable"] == 1 for ch in self._channels if ch in self._push_settings)

        if channel not in self._push_settings:
            return False

        if self.api_version("GetPush") >= 1:
            return self._push_settings[channel]["scheduleEnable"] == 1

        return self._push_settings[channel]["schedule"]["enable"] == 1

    def recording_enabled(self, channel: int | None = None) -> bool:
        if channel is None:
            if self.api_version("GetRec") >= 1:
                return all(self._recording_settings[ch]["enable"] == 1 for ch in self._channels if ch in self._recording_settings)

            return all(self._recording_settings[ch]["schedule"]["enable"] == 1 for ch in self._channels if ch in self._recording_settings)

        if channel not in self._recording_settings:
            return False

        if self.api_version("GetRec") >= 1:
            return self._recording_settings[channel]["scheduleEnable"] == 1

        return self._recording_settings[channel]["schedule"]["enable"] == 1

    @property
    def recording_packing_time(self) -> str:
        if not self._recording_settings:
            return ""
        channel = next(iter(self._recording_settings))
        return self._recording_settings[channel].get("packTime", "")

    @property
    def recording_packing_time_list(self) -> list[str]:
        if not self._recording_range:
            return []
        channel = next(iter(self._recording_range))
        return self._recording_range[channel].get("packTime", [])

    def post_recording_time(self, channel: int) -> str:
        if channel not in self._recording_settings:
            return ""
        if self._recording_settings[channel].get("postRecAi"):
            return "Auto"
        return self._recording_settings[channel].get("postRec", "")

    def post_recording_time_list(self, channel: int) -> list[str]:
        if channel not in self._recording_range:
            if self.baichuan_only:
                return ["15 Seconds", "30 Seconds", "1 Minute"]  # default for baichuan_only
            return []
        time_list = self._recording_range[channel].get("postRec", [])
        if self.supported(channel, "post_rec_ai"):
            time_list.append("Auto")
        return time_list

    def manual_record_enabled(self, channel: int) -> bool:
        if channel not in self._manual_record_settings:
            return False

        return self._manual_record_settings[channel]["enable"] > 0

    def buzzer_enabled(self, channel: int | None = None) -> bool:
        if channel is None:
            return all(self._buzzer_settings[ch]["Buzzer"]["enable"] == 1 for ch in self._channels if ch in self._buzzer_settings)

        if channel not in self._buzzer_settings:
            return False

        return self._buzzer_settings[channel]["Buzzer"]["scheduleEnable"] == 1

    def privacy_mask_enabled(self, channel: int, sub_channel: int | None = None) -> bool:
        return self._privacy_mask.get(channel, {}).get(sub_channel, {}).get("enable") == 1

    def whiteled_state(self, channel: int) -> bool:
        return self._whiteled_settings.get(channel, {}).get("state", 0) == 1

    def whiteled_mode(self, channel: int) -> Optional[int]:
        return self._whiteled_settings.get(channel, {}).get("mode")

    def whiteled_mode_list(self, channel: int) -> list[str]:
        mode_values = [SpotlightModeEnum.off]
        ledCtrl = self.baichuan.api_version("ledCtrl", channel)
        if (ledCtrl >> 8) & 1:  # schedule_plus, 9th bit (256), shift 8
            mode_values.extend([SpotlightModeEnum.scheduleplus])
        if not (ledCtrl >> 6) & 1 or (self.api_version("supportFLIntelligent", channel) > 0 and ledCtrl == 0):  # 7th bit (64), shift 6
            mode_values.extend([SpotlightModeEnum.auto])
        if self.api_version("supportFLSchedule", channel) > 0 or (ledCtrl >> 5) & 1:  # 6th bit (32), shift 5
            mode_values.extend([SpotlightModeEnum.schedule])
        if self.api_version("supportFLKeepOn", channel) > 0 or (ledCtrl >> 4) & 1:  # 5th bit (16), shift 4
            mode_values.extend([SpotlightModeEnum.onatnight])
        if self.api_version("supportLightAutoBrightness", channel) > 0 or (ledCtrl >> 14) & 1:  # 15th bit (16384), shift 14
            mode_values.extend([SpotlightModeEnum.adaptive])
            if not (ledCtrl >> 6) & 1 or (ledCtrl >> 13) & 1:  # 7th bit (64), shift 6
                mode_values.extend([SpotlightModeEnum.autoadaptive])
        if (ledCtrl >> 22) & 1:  # auto_pir, bit 22
            mode_values.extend([SpotlightModeEnum.auto_pir])
        return [val.name for val in mode_values]

    def whiteled_event_mode(self, channel: int) -> str | None:
        values = self._whiteled_settings.get(channel, {})
        enabled = values.get("event_mode_enabled")
        mode = values.get("event_mode")
        if enabled is None or mode is None:
            return None
        if enabled != 1:
            return SpotlightEventModeEnum.off.value
        return mode

    def whiteled_brightness(self, channel: int) -> Optional[int]:
        if channel not in self._whiteled_settings:
            return None

        return self._whiteled_settings[channel].get("bright")

    def whiteled_color_temperature(self, channel: int) -> Optional[int]:
        temp = self._whiteled_settings.get(channel, {}).get("ColorTemp")
        if temp is None:
            return None
        return round(MAX_COLOR_TEMP - (MAX_COLOR_TEMP - MIN_COLOR_TEMP) * temp / 100)

    def whiteled_event_brightness(self, channel: int) -> int | None:
        if self.whiteled_event_mode(channel) in {None, SpotlightEventModeEnum.off.value}:
            return None
        return self._whiteled_settings.get(channel, {}).get("event_brightness")

    def whiteled_event_on_time(self, channel: int) -> int | None:
        if self.whiteled_event_mode(channel) != SpotlightEventModeEnum.on.value:
            return None
        return self._whiteled_settings.get(channel, {}).get("event_on_time")

    def whiteled_event_on_time_range(self, channel: int) -> tuple[int, int]:
        return self._whiteled_settings.get(channel, {}).get("event_on_time_range", (30, 900))

    def whiteled_event_flash_time(self, channel: int) -> int | None:
        if self.whiteled_event_mode(channel) != SpotlightEventModeEnum.flash.value:
            return None
        return self._whiteled_settings.get(channel, {}).get("event_flash_time")

    def whiteled_event_flash_time_range(self, channel: int) -> tuple[int, int]:
        return self._whiteled_settings.get(channel, {}).get("event_flash_time_range", (10, 30))

    def whiteled_schedule(self, channel: int) -> dict | None:
        """Return the spotlight state."""
        return self._whiteled_settings.get(channel, {}).get("LightingSchedule")

    def whiteled_settings(self, channel: int) -> Optional[dict]:
        """Return the spotlight state."""
        if channel in self._whiteled_settings:
            return self._whiteled_settings[channel]

        return None

    def battery_percentage(self, channel: int) -> Optional[int]:
        if channel not in self._battery:
            return None

        return self._battery[channel]["batteryPercent"]

    def battery_temperature(self, channel: int) -> Optional[int]:
        if channel not in self._battery:
            return None

        return self._battery[channel]["temperature"]

    def battery_status(self, channel: int) -> int:
        if channel not in self._battery:
            return BatteryEnum.discharging.value

        return self._battery[channel]["chargeStatus"]

    def work_mode_battery(self, channel: int) -> str:
        return self.baichuan._work_mode_battery.get(channel, "")

    def work_mode_battery_list(self, channel: int) -> list[str]:
        if mode_list := self.baichuan._work_mode_battery_list.get(channel):
            modes = []
            for val in mode_list:
                val = val.removesuffix("V2")
                try:
                    modes.append(BatteryModeStrEnum(val).name)
                except ValueError:
                    modes.append(val)
            return modes
        return [val.name for val in BatteryModeIntEnum]

    def work_mode_powered(self, channel: int) -> str:
        return self.baichuan._work_mode_powered.get(channel, "")

    def work_mode_powered_list(self, channel: int) -> list[str]:
        return self.baichuan._work_mode_powered_list.get(channel, [])

    def sleeping(self, channel: int) -> bool:
        if channel not in self._sleep:
            return False

        return self._sleep[channel]

    def bit_rate(self, channel: int, stream: str | None = None) -> int | None:
        if channel not in self._enc_settings:
            return None
        if stream is None:
            stream = "main"

        return self._enc_settings[channel][f"{stream}Stream"]["bitRate"]

    def bit_rate_list(self, channel: int, stream: str | None = None) -> list[int]:
        if channel not in self._enc_range:
            return []
        if stream is None:
            stream = "main"
        stream_str = f"{stream}Stream"

        enc_range = self._enc_range[channel][0]
        height = self._enc_settings.get(channel, {}).get(stream_str, {}).get("height", 0)
        ch_bit = 1 << channel
        # search for the correct encoding range
        for enc_range_i in self._enc_range[channel]:
            if (enc_range_i.get("chnBit", ch_bit) >> channel) & 1 and height == enc_range_i.get(stream_str, {}).get("height", height):
                enc_range = enc_range_i
                break

        return sorted(enc_range.get(stream_str, {}).get("bitRate", []))

    def frame_rate(self, channel: int, stream: str | None = None) -> int | None:
        if channel not in self._enc_settings:
            return None
        if stream is None:
            stream = "main"

        return self._enc_settings[channel][f"{stream}Stream"]["frameRate"]

    def frame_rate_list(self, channel: int, stream: str | None = None) -> list[int]:
        if channel not in self._enc_range:
            return []
        if stream is None:
            stream = "main"
        stream_str = f"{stream}Stream"

        enc_range = self._enc_range[channel][0]
        height = self._enc_settings.get(channel, {}).get(stream_str, {}).get("height", 0)
        ch_bit = 1 << channel
        # search for the correct encoding range
        for enc_range_i in self._enc_range[channel]:
            if (enc_range_i.get("chnBit", ch_bit) >> channel) & 1 and height == enc_range_i.get(stream_str, {}).get("height", height):
                enc_range = enc_range_i
                break

        return sorted(enc_range.get(stream_str, {}).get("frameRate", []))

    def daynight_state(self, channel: int) -> Optional[str]:
        return self._isp_settings.get(channel, {}).get("dayNight")

    def HDR_state(self, channel: int) -> int:
        return self._isp_settings.get(channel, {}).get("hdr", -1)

    def exposure(self, channel: int) -> str | None:
        return self._isp_settings.get(channel, {}).get("exposure")

    def binning_mode(self, channel: int) -> int:
        return self._isp_settings.get(channel, {}).get("binningMode", -1)

    def daynight_threshold(self, channel: int) -> int | None:
        return self._isp_settings.get(channel, {}).get("dayNightThreshold")

    def backlight_state(self, channel: int) -> Optional[str]:
        return self._isp_settings.get(channel, {}).get("backLight")

    def anti_flicker_mode(self, channel: int) -> str:
        return self._isp_settings.get(channel, {}).get("antiFlicker", "Off")

    def image_brightness(self, channel: int) -> int | None:
        if channel not in self._image_settings:
            return None

        return self._image_settings[channel]["Image"].get("bright")

    def image_contrast(self, channel: int) -> int | None:
        if channel not in self._image_settings:
            return None

        return self._image_settings[channel]["Image"].get("contrast")

    def image_saturation(self, channel: int) -> int | None:
        if channel not in self._image_settings:
            return None

        return self._image_settings[channel]["Image"].get("saturation")

    def image_sharpness(self, channel: int) -> int | None:
        if channel not in self._image_settings:
            return None

        return self._image_settings[channel]["Image"].get("sharpen")

    def image_hue(self, channel: int) -> int | None:
        if channel not in self._image_settings:
            return None

        return self._image_settings[channel]["Image"].get("hue")

    def audio_record(self, channel: int) -> bool:
        if channel not in self._enc_settings:
            return False

        return self._enc_settings[channel]["audio"] == 1

    def volume(self, channel: int) -> int:
        if channel not in self._audio_settings:
            return 100

        return self._audio_settings[channel]["volume"]

    def volume_speak(self, channel: int) -> int | None:
        if channel not in self._audio_settings:
            return None

        return self._audio_settings[channel].get("talkAndReplyVolume")

    def volume_doorbell(self, channel: int) -> int | None:
        if channel not in self._audio_settings:
            return None

        return self._audio_settings[channel].get("visitorVolume")

    def doorbell_button_sound(self, channel: int) -> bool:
        if channel not in self._audio_settings:
            return False

        return self._audio_settings[channel].get("visitorLoudspeaker") == 1

    def hub_alarm_tone_id(self, channel: int) -> int:
        """Ringtone id played by the hub for a alarm event"""
        if channel not in self._hub_audio_settings:
            return 0
        return self._hub_audio_settings[channel]["AudioCfg"]["alarmRingToneId"]

    def hub_visitor_tone_id(self, channel: int) -> int:
        """Ringtone id played by the hub for a visitor event"""
        if channel not in self._hub_audio_settings:
            return 0
        return self._hub_audio_settings[channel]["AudioCfg"]["ringToneId"]

    def quick_reply_dict(self, channel: int) -> dict[int, str]:
        audio_dict = {-1: "off"}
        if channel not in self._audio_file_list:
            return audio_dict

        if self._audio_file_list[channel] is None:
            return audio_dict

        for audio_file in self._audio_file_list[channel]:
            audio_dict[audio_file["id"]] = audio_file["fileName"]
        return audio_dict

    def quick_reply_enabled(self, channel: int) -> bool:
        if channel not in self._auto_reply_settings:
            return False

        return self._auto_reply_settings[channel]["enable"] == 1

    def quick_reply_file(self, channel: int) -> int:
        """Return the quick replay audio file id, -1 means quick replay is off."""
        if channel not in self._auto_reply_settings:
            return -1

        return self._auto_reply_settings[channel]["fileId"]

    def quick_reply_time(self, channel: int) -> int:
        if channel not in self._auto_reply_settings:
            return 0

        return self._auto_reply_settings[channel]["timeout"]

    def pir_enabled(self, channel: int) -> bool | None:
        if channel not in self._pir:
            return None

        return self._pir[channel]["enable"] > 0

    def pir_reduce_alarm(self, channel: int) -> bool | None:
        if channel not in self._pir:
            return None

        return self._pir[channel]["reduceAlarm"] > 0

    def pir_sensitivity(self, channel: int) -> int:
        if channel not in self._pir:
            return 0

        return 101 - self._pir[channel]["sensitive"]

    def pir_interval(self, channel: int) -> int | None:
        return self._pir.get(channel, {}).get("interval")

    def md_sensitivity(self, channel: int) -> int:
        if channel not in self._md_alarm_settings:
            return 0

        if self.api_version("GetMdAlarm") >= 1:
            if self._md_alarm_settings[channel].get("useNewSens", 0) == 1:
                return 51 - self._md_alarm_settings[channel]["newSens"]["sensDef"]

            sensitivities = [sens["sensitivity"] for sens in self._md_alarm_settings[channel]["sens"]]
            return 51 - mean(sensitivities)

        sensitivities = [sens["sensitivity"] for sens in self._md_alarm_settings[channel]["sens"]]
        return 51 - mean(sensitivities)

    def ai_sensitivity(self, channel: int, ai_type: str) -> int:
        if channel not in self._ai_alarm_settings or ai_type not in self._ai_alarm_settings[channel]:
            return 0

        return self._ai_alarm_settings[channel][ai_type]["sensitivity"]

    def ai_delay(self, channel: int, ai_type: str) -> int:
        """AI detection delay time in seconds"""
        if channel not in self._ai_alarm_settings or ai_type not in self._ai_alarm_settings[channel]:
            return 0

        return self._ai_alarm_settings[channel][ai_type]["stay_time"]

    def zoom_range(self, channel: int) -> dict:
        return self._zoom_focus_settings[channel]

    def enable_https(self, enable: bool) -> None:
        self._use_https = enable
        self.refresh_base_url()

    def refresh_base_url(self) -> None:
        if self._use_https:
            self._url = f"https://{self._host}:{self._port}/cgi-bin/api.cgi"
        else:
            self._url = f"http://{self._host}:{self._port}/cgi-bin/api.cgi"

    async def _check_privacy_mode(self) -> None:
        if self.baichuan.privacy_mode() is None:
            return

        if time_now() - self.baichuan.last_privacy_check > 2:
            _LOGGER.debug("Checking privacy mode before login into host %s", self._host)
            try:
                await self.baichuan.get_privacy_mode()
            except ReolinkError as exc:
                _LOGGER.debug("Failed to retrieve privacy mode during login of host %s: %s", self._host, exc)
                return

        if self.baichuan.privacy_mode():
            raise LoginPrivacyModeError(f"Could not login because privacy mode is turned on for host {self._host}, Baichuan login successfull, HTTP(s) login failed")

    async def login(self) -> None:
        if self.baichuan_only:
            return

        if self._port is None or self._use_https is None:
            await self._login_try_ports()
            return  # succes

        if self._token is not None and self._lease_time is not None and self._lease_time > (datetime.now() + timedelta(seconds=300)):
            return  # succes

        # check privacy mode
        if self.baichuan.privacy_mode():
            await self._check_privacy_mode()

        await self._login_mutex.acquire()
        try:
            if self._token is not None and self._lease_time is not None and self._lease_time > (datetime.now() + timedelta(seconds=300)):
                _LOGGER.debug(
                    "Host %s:%s, after login mutex aquired, login already completed by another coroutine",
                    self._host,
                    self._port,
                )
                return  # succes, in case multiple async coroutine are waiting on login_mutex.acquire

            await self._logout_http(login_mutex_owned=True)  # Ensure there would be no "max session" error

            _LOGGER.debug(
                "Host %s:%s, trying to login with user %s...",
                self._host,
                self._port,
                self._username,
            )

            body: typings.reolink_json = [
                {
                    "cmd": "Login",
                    "action": 0,
                    "param": {
                        "User": {
                            "userName": self._username,
                            "password": self._password,
                        }
                    },
                }
            ]
            param = {"cmd": "Login"}

            try:
                json_data = await self.send(body, param, expected_response_type="json")
            except ApiError as err:
                raise LoginError(f"API error during login of host {self._host}:{self._port}: {str(err)}") from err
            except ReolinkConnectionError as err:
                raise LoginError(f"Client connector error during login of host {self._host}:{self._port}: {str(err)}") from err
            except InvalidContentTypeError as err:
                raise LoginError(f"Invalid content error during login of host {self._host}:{self._port}: {str(err)}") from err
            except NoDataError as err:
                raise LoginError(f"Error receiving Reolink login response of host {self._host}:{self._port}") from err

            _LOGGER.debug("Got login response from %s:%s: %s", self._host, self._port, json_data)

            try:
                if json_data[0]["code"] != 0:
                    raise LoginError(f"API returned error code {json_data[0]['code']} during login of host {self._host}:{self._port}")

                self._lease_time = datetime.now() + timedelta(seconds=float(json_data[0]["value"]["Token"]["leaseTime"]))
                self._token = str(json_data[0]["value"]["Token"]["name"])
            except Exception as err:
                self.clear_token()
                raise LoginError(f"Login error, unknown response format from host {self._host}:{self._port}: {json_data}") from err

            _LOGGER.debug(
                "Logged in at host %s:%s. Leasetime %s, token %s",
                self._host,
                self._port,
                self._lease_time.strftime("%d-%m-%Y %H:%M"),
                self._token,
            )
            # Looks like some devices fail with not-logged-in if subsequent command sent with no delay, not sure 100% though...
            # I've seen RLC-520A failed with 0.5s, but did not try to set more. Need to gather some more logging data from users...
            # asyncio.sleep(0.5)
            return  # succes
        finally:
            self._login_mutex.release()

    async def _login_try_ports(self) -> None:
        if self.baichuan_only:
            return
        original_port = self._port
        original_https = self._use_https

        # check if HTTP(s) API is supported
        baichuan_available = True
        try:
            await self.baichuan.get_abilities()
        except (CredentialsInvalidError, LoginAccountDeviceError):
            raise
        except ReolinkError as exc:
            baichuan_available = False
            _LOGGER.debug("%s, can not check if HTTP api is supported", exc)
        if self.baichuan_only:
            self._port = None
            _LOGGER.debug("Reolink host %s: HTTP(s) API not supported, only using Baichuan", self._host)
            return

        # see which ports are enabled using baichuan protocol on port 9000
        if baichuan_available:
            try:
                await self.baichuan.get_ports()
            except (CredentialsInvalidError, LoginAccountDeviceError):
                raise
            except ReolinkError as exc:
                baichuan_available = False
                _LOGGER.debug(exc)

        # If there are HTTP(s) ports enabled, try them.
        ports_to_try: list[tuple[int, bool]] = []
        if baichuan_available:
            if self.baichuan.https_enabled:
                ports_to_try.append((self.baichuan.https_port or 443, True))
            if self.baichuan.http_enabled:
                ports_to_try.append((self.baichuan.http_port or 80, False))
        if not baichuan_available or (self.baichuan.https_enabled is None and self.baichuan.http_enabled is None):
            ports_to_try.extend([(443, True), (80, False)])

        first_exc: LoginError | None = None
        for port, https in ports_to_try:
            self._port = port
            self.enable_https(https)
            try:
                await self.login()
                return
            except LoginError as exc:
                if first_exc is None:
                    first_exc = exc

        if first_exc is None:
            first_exc = LoginError(f"HTTP(s) ports not enabled on host '{self._host}'")
        if not baichuan_available:
            # can not open ports without the baichuan protocol
            raise first_exc

        # check privacy mode
        try:
            await self._check_privacy_mode()
        except LoginPrivacyModeError:
            self._port = original_port
            self._use_https = original_https
            raise

        if self.baichuan.https_enabled is None and self.baichuan.http_enabled is None:
            raise LoginError(
                f"Reolink device '{self._host}' does not have a HTTPs API, "
                "a Reolink Home Hub or NVR is required to use this device with reolink_aio, "
                "connect this device to the Reolink Home Hub/NVR and connect to the Hub/NVR instead to access this device"
            )

        # open the HTTPs, RTSP and ONVIF ports if needed
        if (not self.baichuan.https_enabled and not self.baichuan.http_enabled) or not self.baichuan.rtsp_enabled or not self.baichuan.onvif_enabled:
            try:
                if not self.baichuan.https_enabled and not self.baichuan.http_enabled:
                    await self.baichuan.set_port_enabled(PortType.https, True)
                if not self.baichuan.rtsp_enabled:
                    await self.baichuan.set_port_enabled(PortType.rtsp, True)
                if not self.baichuan.onvif_enabled:
                    await self.baichuan.set_port_enabled(PortType.onvif, True)
                await self.baichuan.get_ports()
            except ReolinkError as exc:
                # Raise original exception instead of the retry fallback exception
                raise first_exc from exc

            # give the camera some time to startup the HTTP API server
            await asyncio.sleep(5)

        if self.baichuan.https_enabled:
            self._port = self.baichuan.https_port or 443
            self.enable_https(True)
        elif self.baichuan.http_enabled:
            self._port = self.baichuan.http_port or 80
            self.enable_https(False)
        else:
            raise LoginError(f"Failed to open HTTPs port on host '{self._host}' using baichuan, altough no errors returned by API") from first_exc

        # check the firmware version
        try:
            await self.baichuan.get_info()
        except ReolinkError:
            pass

        # retry login now that the port is open
        try:
            await self.login()
            return
        except LoginError as exc:
            if (self.baichuan.rtmp_enabled or self.baichuan.rtmp_enabled is None) and not self.sw_version_update_required:
                raise LoginError(f"Failed to login after opening HTTPs port on host '{self._host}' using baichuan protocol: {exc}") from exc

        # open the RTMP port
        if not self.baichuan.rtmp_enabled and self.baichuan.rtmp_enabled is not None:
            try:
                await self.baichuan.set_port_enabled(PortType.rtmp, True)
                await self.baichuan.get_ports()
            except ReolinkError as exc:
                # Raise original exception instead of the retry fallback exception
                raise first_exc from exc

            # give the camera some time to startup the HTTP API server
            await asyncio.sleep(5)

            # retry login now that the RTMP port is also open
            try:
                await self.login()
                return
            except LoginError as exc:
                if not self.sw_version_update_required:
                    raise LoginError(f"Failed to login after opening HTTPs and RTMP port on host '{self._host}' using baichuan protocol: {exc}") from exc

        raise LoginFirmwareError(
            f"Failed to login to host '{self._host}', "
            f"please update the firmware to version {self.sw_version_required.version_string} "
            "using the Reolink Download Center: https://reolink.com/download-center, "
            f"currently version {self.sw_version} is installed"
        )

    async def _login_open_port(self) -> None:
        if self._port is None or self._use_https is None:
            await self._login_try_ports()
            return

        first_exc = None
        try:
            await self.login()
            return
        except LoginPrivacyModeError:
            raise
        except LoginError as exc:
            first_exc = exc

        # see which ports are enabled using baichuan protocol on port 9000
        try:
            await self.baichuan.get_ports()
        except (CredentialsInvalidError, LoginAccountDeviceError):
            raise
        except ReolinkError as exc:
            _LOGGER.debug(exc)
            # Raise original exception instead of the retry fallback exception
            raise first_exc from exc

        # check privacy mode
        await self._check_privacy_mode()

        _LOGGER.warning("HTTP(s) login failed while Baichuan login succeeded, re-opening HTTP(s) port and looking up correct port on host %s", self._host)

        # open the HTTP(s) port
        if not self.baichuan.https_enabled and not self.baichuan.http_enabled:
            try:
                if self._use_https or self._use_https is None:
                    await self.baichuan.set_port_enabled(PortType.https, True)
                else:
                    await self.baichuan.set_port_enabled(PortType.http, True)
                await self.baichuan.get_ports()
            except ReolinkError as exc:
                # Raise original exception instead of the retry fallback exception
                raise first_exc from exc

            # give the camera some time to startup the HTTP API server
            await asyncio.sleep(5)

        # select preferred port
        if self._use_https and self.baichuan.https_enabled and self.baichuan.https_port is not None:
            self._port = self.baichuan.https_port
            self.enable_https(True)
        elif not self._use_https and self.baichuan.http_enabled and self.baichuan.http_port is not None:
            self._port = self.baichuan.http_port
            self.enable_https(False)
        elif self.baichuan.https_enabled and self.baichuan.https_port is not None:
            self._port = self.baichuan.https_port
            self.enable_https(True)
        elif self.baichuan.http_enabled and self.baichuan.http_port is not None:
            self._port = self.baichuan.http_port
            self.enable_https(False)
        else:
            raise LoginError(f"Failed to open HTTP(s) port on host '{self._host}' using baichuan, altough no errors returned by API") from first_exc

        # retry login now that the port is open
        try:
            await self.login()
            return
        except LoginError as exc:
            if self.baichuan.rtmp_enabled or self.baichuan.rtmp_enabled is None:
                raise LoginError(f"Failed to login after opening HTTPs port on host '{self._host}' using baichuan protocol: {exc}") from exc

        # open the RTMP port
        try:
            await self.baichuan.set_port_enabled(PortType.rtmp, True)
            await self.baichuan.get_ports()
            # give the camera some time to startup the HTTP API server
            await asyncio.sleep(5)
        except ReolinkError as exc:
            # Raise original exception instead of the retry fallback exception
            raise first_exc from exc

        # retry login now that the RTMP port is also open
        try:
            await self.login()
            return
        except LoginError as exc:
            raise LoginError(f"Failed to login after opening HTTPs and RTMP port on host '{self._host}' using baichuan protocol: {exc}") from exc

    async def logout(self, login_mutex_owned: bool = False) -> None:
        """Logout of both the HTTP(s) API and the Baichuan session"""
        await self._logout_http(login_mutex_owned)
        await self.baichuan.logout()

    async def _logout_http(self, login_mutex_owned: bool = False) -> None:
        """Logout of the HTTP(s) API only, keeping the Baichuan session"""
        body = [{"cmd": "Logout", "action": 0, "param": {}}]

        if not login_mutex_owned:
            await self._login_mutex.acquire()

        try:
            if self._token:
                param = {"cmd": "Logout"}
                try:
                    # logout sometimes responds with a string of seemingly random caracters, which are always the same for a given camera.
                    await self.send(body, param, expected_response_type="text/html")
                except ReolinkError as err:
                    if self._updating:
                        _LOGGER.debug("Error while logging out during firmware reboot: %s", str(err))
                    elif not self.baichuan.privacy_mode():
                        _LOGGER.warning("Error while logging out: %s", str(err))
            # Reolink has a bug in some cameras' firmware: the Logout command issued without a token breaks the subsequent commands:
            # even if Login command issued AFTER that successfully returns a token, any command with that token would return "Please login first" error.
            # Thus it is not available for now to exit the previous "stuck" sessions after sudden crash or power failure:
            # Reolink has restricted amount of sessions on a device, so in such case the component would not be able to login
            # into a device before some previos session expires an hour later...
            # If Reolink fixes this and makes Logout work with login/pass pair instead of a token - this can be uncommented...
            # else:
            #     body  = [{"cmd": "Logout", "action": 0, "param": {"User": {"userName": self._username, "password": self._password}}}]
            #     param = {"cmd": "Logout"}
            #     await self.send(body, param, expected_response_type = "text/html")

            self.clear_token()
            if not login_mutex_owned and self._aiohttp_session_internall:
                await self._aiohttp_session.close()
        finally:
            if not login_mutex_owned:
                self._login_mutex.release()

    async def expire_session(self, unsubscribe: bool = True) -> None:
        if self._lease_time is not None:
            self._lease_time = datetime.now() - timedelta(seconds=5)
        if unsubscribe:
            await self.unsubscribe()
        if self._aiohttp_session_internall:
            await self._aiohttp_session.close()

    def clear_token(self) -> None:
        self._token = None
        self._lease_time = None

    @property
    def capabilities(self) -> dict[int | None, dict[int | None, set[str]]]:
        return self._capabilities

    @property
    def checked_api_versions(self) -> dict[str, int | dict[int | None, int]]:
        return self._api_version

    @property
    def abilities(self) -> dict[str, Any]:
        return self._abilities

    def construct_capabilities(self, warnings=True) -> None:
        """Construct the capabilities list of the NVR/camera."""
        # Host capabilities
        self._capabilities.setdefault(None, {})[None] = set()

        if self.api_version("onvif") > 0 and self._onvif_port is not None:
            self._add_capability("ONVIF")
        if self.api_version("rtsp") > 0 and self._rtsp_port is not None:
            self._add_capability("RTSP")
        if self.api_version("rtmp") > 0 and self._rtmp_port is not None:
            self._add_capability("RTMP")
        if self.api_version("httpFlv") > 0 and self._rtmp_port is not None:
            self._add_capability("FLV")

        if self.uid != UNKNOWN:
            self._add_capability("UID")

        if self.sw_version_object.date > datetime(year=2021, month=6, day=1):
            # Check if this camera publishes its inital state upon ONVIF subscription
            self._add_capability("initial_ONVIF_state")

        if self._ftp_settings and self.api_version("supportIfttt", 0) <= 0 and not self._is_hub:
            self._add_capability("ftp")

        if self._push_settings and not self._is_hub:
            self._add_capability("push")

        if self._push_config.get("PushCfg", {}).get("enable") is not None:
            self._add_capability("push_config")

        if self._recording_settings and not self._is_hub:
            self._add_capability("recording")
            if self.api_version("supportIfttt", 0) <= 0:
                self._add_capability("rec_enable")

        if self.recording_packing_time_list and self.recording_packing_time:
            self._add_capability("pak_time")

        if self._email_settings and self.api_version("supportIfttt", 0) <= 0 and not self._is_hub:
            self._add_capability("email")

        if self.api_version("supportBuzzer") > 0 and not self._is_hub:
            self._add_capability("buzzer")

        self._add_capability("firmware")
        if self.api_version("upgrade") >= 2:
            self._add_capability("update")

        if self.api_version("wifi") > 0:
            self._add_capability("wifi")

        if self.api_version("performance") > 0 and self.cpu_usage is not None:
            self._add_capability("performance")

        if "enable" in self._state_light:
            self._add_capability("state_light")

        if self.api_version("GetDeviceAudioCfg") > 0:
            self._add_capability("hub_audio")
            self._add_capability("siren_play")

        if self.hdd_info:
            self._add_capability("hdd")

        if self.api_version("reboot") > 0:
            self._add_capability("reboot")

        # Baichuan capabilities
        for channel in self._stream_channels:
            self._capabilities[channel] = {sub_ch: set() for sub_ch in self.sub_channels(channel)}  # reset to empty set
        for ch, cap_dict in self.baichuan.capabilities.items():
            for sub_ch, bc_cap_set in cap_dict.items():
                cap_set = self._capabilities.setdefault(ch, {}).setdefault(sub_ch, set())
                self._capabilities[ch][sub_ch] = cap_set.union(bc_cap_set)

        # Stream capabilities
        for channel in self._stream_channels:
            if self.api_version("recReplay", channel) > 0:
                self._add_capability("replay", channel)

            if not self.baichuan_only:
                self._add_capability_sub("stream", channel)
                self._add_capability_sub("snapshot", channel)

            mask_area = self._privacy_mask.get(channel, {}).get(None, {}).get("area")
            if (self.api_version("mask", channel) > 0 or self.baichuan.supported(channel, "privacy_mask_basic")) and mask_area:
                self._add_capability_sub("privacy_mask", channel)

            ptz_ver = self.api_version("ptzType", channel)
            if ptz_ver != 0:
                self._add_capability_once("ptz", channel)
                if ptz_ver in [1, 2, 5]:
                    self._add_capability_once("zoom_basic", channel)
                    min_zoom = self._zoom_focus_settings.get(channel, {}).get("zoom", {}).get("min")
                    max_zoom = self._zoom_focus_settings.get(channel, {}).get("zoom", {}).get("max")
                    if min_zoom is None or max_zoom is None:
                        if warnings:
                            _LOGGER.warning("Camera %s reported to support zoom, but zoom range not available", self.camera_name(channel))
                    else:
                        self._add_capability_once("zoom", channel)
                        self._add_capability_once("focus", channel)
                        if self.api_version("disableAutoFocus", channel) > 0 and channel in self._auto_focus_settings:
                            self._add_capability_once("auto_focus", channel)
                    if self.api_version("supportPtz3DLocation", channel) > 0:
                        self._add_capability_once("ptz_3d_zoom", channel)
                if ptz_ver in [2, 3, 5, 6]:
                    self._add_capability_once("tilt", channel)
                if ptz_ver in [2, 3, 5, 6, 7]:
                    self._add_capability_once("pan_tilt", channel)
                    self._add_capability_once("pan", channel)
                    if self.api_version("ptzPreset", channel) > 0:
                        self._add_capability_once("ptz_preset_basic", channel)
                    if self.api_version("supportPtzCalibration", channel) > 0 or self.api_version("supportPtzCheck", channel) > 0:
                        self._add_capability_once("ptz_callibrate", channel)
                    if self.api_version("GetPtzGuard", channel) > 0:
                        self._add_capability_sub("ptz_guard", channel, once=True)
                if ptz_ver in [2, 3]:
                    if self.api_version("supportPtzSpeed", channel, no_key_return=1) > 0:
                        self._add_capability_once("ptz_speed", channel)

            if self.api_version("supportDigitalZoom", channel) > 0 and not self.supported(channel, "zoom"):
                min_zoom = self._zoom_focus_settings.get(channel, {}).get("zoom", {}).get("min")
                max_zoom = self._zoom_focus_settings.get(channel, {}).get("zoom", {}).get("max")
                if min_zoom is not None and max_zoom is not None:
                    self._add_capability_once("zoom", channel)
                else:
                    if warnings:
                        _LOGGER.debug("Camera %s reported to support zoom, but zoom range not available", self.camera_name(channel))

            if self.ptz_presets(channel):
                self._add_capability_sub("ptz_presets", channel, once=True)
            if self.ptz_patrols(channel):
                self._add_capability_sub("ptz_patrol", channel, once=True)

            if self.is_nvr and self.api_version("supportAutoTrackStream", channel) > 0:
                self._add_capability("autotrack_stream", channel)
                self._add_capability("autotrack_snapshot", channel)

            for sub_ch in self.sub_channels(channel):
                if self.supported(channel, "pan_tilt", sub_ch) or self.supported(channel, "zoom_basic", sub_ch):
                    self._add_capability("ptz_stop", channel, sub_ch)

            # DUAL LENS DUAL MOTION MODELS
            if channel not in self._channels and self.model not in DUAL_LENS_DUAL_MOTION_MODELS:
                continue

            if self.is_doorbell(channel):
                self._add_capability("visitor", channel)

            for key in self._ai_detection_states.get((channel, None), {}):
                self._add_capability("ai", channel)
                self._add_capability_sub(f"ai_{key}", channel)

            for sub_ch in self.sub_channels(channel):
                if (channel, sub_ch) in self._motion_detection_states:
                    self._add_capability_sub("motion_detection", channel, sub_ch)

                if self.api_version("supportAiAnimal", channel) and self.supported(channel, "ai_dog_cat", sub_ch):
                    self._add_capability_sub("ai_animal", channel, sub_ch)

        # Channel capabilities
        for channel in self._channels:
            self._capabilities.setdefault(channel, {}).setdefault(None, set())

            if self.camera_uid(channel) != UNKNOWN:
                self._add_capability("UID", channel)

            if self.baichuan.supported(channel, "ai_cry"):
                self._ai_detection_states.setdefault((channel, None), {})["cry"] = False
                self._add_capability("ai", channel)

            if self.is_nvr and self.camera_hardware_version(channel) != UNKNOWN and self.camera_model(channel) != UNKNOWN:
                self._add_capability("firmware", channel)
                if self.api_version("upgrade") >= 2:
                    self._add_capability("update", channel)

            if self.api_version("supportWebhook", channel) > 0:
                self._add_capability("webhook", channel)

            if (
                channel in self._ftp_settings
                and self.api_version("supportIfttt", channel) <= 0
                and (self.api_version("GetFtp") < 1 or "scheduleEnable" in self._ftp_settings[channel])
            ):
                self._add_capability("ftp", channel)

            if channel in self._push_settings and (self.api_version("GetPush") < 1 or "scheduleEnable" in self._push_settings[channel]):
                self._add_capability("push", channel)

            if channel in self._recording_settings and (self.api_version("GetRec") < 1 or "scheduleEnable" in self._recording_settings[channel]):
                self._add_capability("recording", channel)
                if self.api_version("supportIfttt", channel) <= 0:
                    self._add_capability("rec_enable", channel)

            if self.post_recording_time_list(channel) and self.post_recording_time(channel):
                self._add_capability("post_rec_time", channel)

            if "enable" in self._manual_record_settings.get(channel, {}):
                self._add_capability("manual_record", channel)

            if (
                channel in self._email_settings
                and self.api_version("supportIfttt", channel) <= 0
                and (self.api_version("GetEmail") < 1 or "scheduleEnable" in self._email_settings[channel])
            ):
                self._add_capability("email", channel)

            if channel in self._buzzer_settings and self.api_version("supportBuzzer") > 0 and "scheduleEnable" in self._buzzer_settings[channel]["Buzzer"]:
                self._add_capability("buzzer", channel)

            if self.api_version("ledControl", channel) > 0 and channel in self._ir_settings:
                self._add_capability("ir_lights", channel)

            if self.api_version("powerLed", channel) > 0 or self.api_version("indicatorLight", channel) > 0:
                # powerLed == statusLed = doorbell_led
                self._add_capability("status_led", channel)  # internal use only
                self._add_capability("power_led", channel)
            if self.api_version("supportDoorbellLight", channel) > 0 or self.is_doorbell(channel):
                # powerLed == statusLed = doorbell_led
                self._add_capability("status_led", channel)  # internal use only
                self._add_capability("doorbell_led", channel)

            if self.api_version("GetWhiteLed") > 0 and (self.api_version("floodLight", channel) > 0 or self.api_version("supportFLswitch", channel) > 0):
                # floodlight == spotlight == WhiteLed
                self._add_capability("floodLight", channel)

            if self.api_version("GetDeviceAudioCfg") > 0:
                self._add_capability("hub_audio", channel)

            if (self.api_version("supportAudioFileList", channel) > 0) or (not self.is_nvr and self.api_version("supportAudioFileList") > 0):
                if self.api_version("supportAutoReply", channel) > 0 or (not self.is_nvr and self.api_version("supportAutoReply") > 0):
                    self._add_capability("quick_reply", channel)
                    self._add_capability("play_quick_reply", channel)  # Baichuan fallback
                elif self.api_version("supportAudioPlay", channel) > 0 or self.api_version("supportQuickReplyPlay", channel) > 0:
                    self._add_capability("play_quick_reply", channel)

            if self.api_version("supportDingDongCtrl", channel) > 0 and self._GetDingDong_present.get(channel):
                self._add_capability("chime", channel)

            if (self.api_version("alarmAudio", channel) > 0 or self.api_version("supportAudioAlarm", channel) > 0) and channel in self._audio_alarm_settings:
                self._add_capability("siren_play", channel)  # if self.api_version("supportAoAdjust", channel) > 0
                if self.api_version("supportIfttt", channel) <= 0 and self.baichuan.api_version("linkages", channel) <= 0:
                    self._add_capability("siren", channel)

            if self.api_version("aiTrack", channel) > 0:
                self._add_capability("auto_track", channel)
                track_method = self._auto_track_range.get(channel, {}).get("aiTrack", False)
                if isinstance(track_method, list):
                    if len(track_method) > 1 and sorted(track_method) != [0, 1]:
                        self._add_capability("auto_track_method", channel)

            if self.supported(channel, "auto_track"):
                if self.auto_track_disappear_time(channel) > 0:
                    self._add_capability("auto_track_disappear_time", channel)
                if self.auto_track_stop_time(channel) > 0:
                    self._add_capability("auto_track_stop_time", channel)

            if self.api_version("supportAITrackLimit", channel) > 0:
                self._add_capability("auto_track_limit", channel)

            if self.api_version("battery", channel) > 0:
                self._add_capability("battery", channel)
                if channel in self._sleep:
                    self._add_capability("sleep", channel)
                    self._add_capability("sleep")
            if self.api_version("mdWithPir", channel) > 0:
                self._add_capability("PIR", channel)
                self._add_capability("PIR_sensitivity", channel)

            if channel in self._md_alarm_settings and not self.supported(channel, "PIR_sensitivity") and not self.baichuan.supported(channel, "PIR_sensitivity"):
                self._add_capability("md_sensitivity", channel)

            if self.api_version("supportAiSensitivity", channel) > 0:
                self._add_capability("ai_sensitivity", channel)

            if self.api_version("supportAiStayTime", channel) > 0:
                self._add_capability("ai_delay", channel)

            if self.api_version("supportEncoderSelect", channel) > 0:
                self._add_capability("encoding", channel)

            if self.api_version("supportIspBinningModeCfg", channel) > 0:
                self._add_capability("binning_mode", channel)

            if self.api_version("ispHue", channel) > 0:
                self._add_capability("isp_hue", channel)
            if self.api_version("ispSatruation", channel) > 0:
                self._add_capability("isp_satruation", channel)
            if self.api_version("ispSharpen", channel) > 0:
                self._add_capability("isp_sharpen", channel)
            if self.api_version("ispContrast", channel) > 0:
                self._add_capability("isp_contrast", channel)
            if self.api_version("ispBright", channel) > 0:
                self._add_capability("isp_bright", channel)
            if self.api_version("supportIspHdr", channel, no_key_return=1) > 0 and self.HDR_state(channel) >= 0:
                self._add_capability("HDR", channel)

            if (self.api_version("ispDayNight", channel, no_key_return=1) > 0 and not self.baichuan_only) and self.daynight_state(channel) is not None:
                self._add_capability("dayNight", channel)
                if self.daynight_threshold(channel) is not None:
                    self._add_capability("dayNightThreshold", channel)

            if self.backlight_state(channel) is not None:
                self._add_capability("backLight", channel)

    def _add_capability_sub(self, capability: str, channel: int, sub_channel: int | None = None, once: bool = False):
        """Add a capability flag that is either present on the sub_channels or on the channel as a whole (sub_channel None), not both.
        With once=True it only gets added to at most 1 channel for dual lens cameras."""
        ch_caps = self._capabilities[channel]
        if sub_channel is None:
            if any(capability in sub_caps for sub_caps in ch_caps.values()):
                return
        else:
            ch_caps[None].discard(capability)
        if once:
            self._add_capability_once(capability, channel, sub_channel)
            return
        ch_caps[sub_channel].add(capability)

    def _add_capability_once(self, capability: str, channel: int | None = None, sub_channel: int | None = None):
        """Add a capability flag, but make sure it only gets added to at most 1 channel for dual lens cameras."""
        if self._is_dual_lens and channel is not None:
            for ch in self._stream_channels:
                for sub_ch in self.sub_channels(ch):
                    if capability in self._capabilities[ch][sub_ch]:
                        return
        self._capabilities[channel][sub_channel].add(capability)

    def _add_capability(self, capability: str, channel: int | None = None, sub_channel: int | None = None):
        """Add a capability flag."""
        self._capabilities[channel][sub_channel].add(capability)

    def supported(self, channel: int | None, capability: str, sub_channel: int | None = None, any_sub: bool = False) -> bool:
        """Return if a capability is supported by a camera channel.
        With any_sub=True, return if it is supported by the channel as a whole or by any of its sub channels."""
        if any_sub:
            return any(capability in sub_caps for sub_caps in self._capabilities.get(channel, {}).values())
        return capability in self._capabilities.get(channel, {}).get(sub_channel, set())

    def api_version(self, capability: str, channel: int | None = None, no_key_return: int = 0) -> int:
        """Return the api version of a capability, 0=not supported, >0 is supported"""
        if capability in self._api_version:
            ver = self._api_version[capability]
            if isinstance(ver, dict):
                return ver.get(channel, no_key_return)
            return ver

        if channel is None:
            return self._abilities.get(capability, {}).get("ver", 0)

        if channel >= len(self._abilities.get("abilityChn", [])):
            if channel not in self._channels and channel in self._stream_channels and len(self._abilities.get("abilityChn", [])) >= 1:
                channel = 0  # Dual lens camera
            else:
                return no_key_return

        return self._abilities["abilityChn"][channel].get(capability, {}).get("ver", no_key_return)

    async def get_state(self, cmd: str, ch: int | None = None) -> None:
        stream_channels = [ch] if ch is not None else self._stream_channels
        request_channels = [ch] if ch is not None else self._channels
        map_res = True

        body = []
        channels = []
        chime_ids = []
        for channel in stream_channels:
            ch_body = []
            if cmd == "GetEnc":
                ch_body = [{"cmd": "GetEnc", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetRtspUrl":
                ch_body = [{"cmd": "GetRtspUrl", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetMask" and self.supported(channel, "privacy_mask"):
                ch_body = [{"cmd": "GetMask", "action": 0, "param": {"channel": channel}}]
            if channel in request_channels or self.model in DUAL_LENS_DUAL_MOTION_MODELS:
                if cmd == "GetIsp":
                    ch_body = [{"cmd": "GetIsp", "action": 0, "param": {"channel": channel}}]
            body.extend(ch_body)
            channels.extend([channel] * len(ch_body))
            chime_ids.extend([-1] * len(ch_body))

        for channel in request_channels:
            ch_body = []
            if cmd == "GetIrLights" and self.supported(channel, "ir_lights"):
                ch_body = [{"cmd": "GetIrLights", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetPowerLed" and self.supported(channel, "status_led"):
                ch_body = [{"cmd": "GetPowerLed", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetWhiteLed" and self.supported(channel, "floodLight"):
                ch_body = [{"cmd": "GetWhiteLed", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetChnTypeInfo":
                ch_body = [{"cmd": "GetChnTypeInfo", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetBatteryInfo" and self.supported(channel, "battery"):
                ch_body = [{"cmd": "GetBatteryInfo", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetPirInfo" and self.supported(channel, "PIR"):
                ch_body = [{"cmd": "GetPirInfo", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetWebHook" and self.supported(channel, "webhook"):
                ch_body = [{"cmd": "GetWebHook", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetPtzPreset" and self.supported(channel, "ptz_presets"):
                ch_body = [{"cmd": "GetPtzPreset", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetPtzPatrol" and self.supported(channel, "ptz_patrol"):
                ch_body = [{"cmd": "GetPtzPatrol", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetAutoFocus" and self.supported(channel, "auto_focus"):
                ch_body = [{"cmd": "GetAutoFocus", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetZoomFocus" and self.supported(channel, "zoom"):
                ch_body = [{"cmd": "GetZoomFocus", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetPtzGuard" and self.supported(channel, "ptz_guard"):
                ch_body = [{"cmd": "GetPtzGuard", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetPtzCurPos" and self.supported(channel, "ptz_position"):
                ch_body = [{"cmd": "GetPtzCurPos", "action": 0, "param": {"PtzCurPos": {"channel": channel}}}]
            elif cmd == "Get3DPos" and self.supported(channel, "ptz_3d_zoom"):
                ch_body = [{"cmd": "Get3DPos", "action": 1, "param": {"channel": channel}}]
            elif cmd == "GetAiCfg" and self.supported(channel, "auto_track"):
                ch_body = [{"cmd": "GetAiCfg", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetPtzTraceSection" and self.supported(channel, "auto_track_limit"):
                ch_body = [{"cmd": "GetPtzTraceSection", "action": 0, "param": {"PtzTraceSection": {"channel": channel}}}]
            elif cmd == "GetAudioCfg" and self.supported(channel, "volume"):
                await self.baichuan.GetAudioCfg(channel)
                continue
            elif cmd == "GetDeviceAudioCfg" and self.supported(channel, "hub_audio"):
                ch_body = [{"cmd": "GetDeviceAudioCfg", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetAudioFileList" and self.supported(channel, "quick_reply"):
                ch_body = [{"cmd": "GetAudioFileList", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetDingDongList" and self.supported(channel, "chime") and ch is not None:
                ch_body = [{"cmd": "GetDingDongList", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetDingDongCfg" and self.supported(channel, "chime") and ch is not None:
                await self.baichuan.GetDingDongCfg(channel)
                continue
            elif cmd == "GetAutoReply" and self.supported(channel, "quick_reply"):
                ch_body = [{"cmd": "GetAutoReply", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetManualRec" and self.supported(channel, "manual_record"):
                ch_body.append({"cmd": "GetManualRec", "action": 0, "param": {"channel": channel}})
            elif cmd == "GetOsd":
                ch_body = [{"cmd": "GetOsd", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetImage" and (
                self.supported(channel, "isp_hue")
                or self.supported(channel, "isp_satruation")
                or self.supported(channel, "isp_sharpen")
                or self.supported(channel, "isp_contrast")
                or self.supported(channel, "isp_bright")
            ):
                ch_body = [{"cmd": "GetImage", "action": 0, "param": {"channel": channel}}]
            elif cmd == "GetBuzzerAlarmV20" and (self.supported(channel, "buzzer") or (self.supported(None, "buzzer") and channel == 0)):
                ch_body = [{"cmd": "GetBuzzerAlarmV20", "action": 0, "param": {"channel": channel}}]
            elif cmd in ["GetAlarm", "GetMdAlarm"] and self.supported(channel, "md_sensitivity"):
                if self.api_version("GetMdAlarm") >= 1:
                    ch_body = [{"cmd": "GetMdAlarm", "action": 0, "param": {"channel": channel}}]
                else:
                    ch_body = [{"cmd": "GetAlarm", "action": 0, "param": {"Alarm": {"channel": channel, "type": "md"}}}]
            elif cmd == "GetAiAlarm" and self.supported(channel, "ai_sensitivity"):
                if self.supported(channel, "ai_yolo"):
                    await self.baichuan.get_yolo_settings(channel)
                else:
                    ch_body = []
                    for ai_type in self.ai_supported_types(channel):
                        if ai_type == "cry":
                            continue
                        ch_body.append({"cmd": "GetAiAlarm", "action": 0, "param": {"channel": channel, "ai_type": ai_type}})
            elif cmd in ["GetEmail", "GetEmailV20"] and (self.supported(channel, "email") or (self.supported(None, "email") and channel == 0)):
                if self.api_version("GetEmail") >= 1:
                    ch_body = [{"cmd": "GetEmailV20", "action": 0, "param": {"channel": channel}}]
                else:
                    ch_body = [{"cmd": "GetEmail", "action": 0, "param": {"channel": channel}}]
            elif cmd in ["GetPush", "GetPushV20"] and (self.supported(channel, "push") or (self.supported(None, "push") and channel == 0)):
                if self.api_version("GetPush") >= 1:
                    ch_body = [{"cmd": "GetPushV20", "action": 0, "param": {"channel": channel}}]
                else:
                    ch_body = [{"cmd": "GetPush", "action": 0, "param": {"channel": channel}}]
            elif cmd in ["GetFtp", "GetFtpV20"] and (self.supported(channel, "ftp") or (self.supported(None, "ftp") and channel == 0)):
                if self.api_version("GetFtp") >= 1:
                    ch_body = [{"cmd": "GetFtpV20", "action": 0, "param": {"channel": channel}}]
                else:
                    ch_body = [{"cmd": "GetFtp", "action": 0, "param": {"channel": channel}}]
            elif cmd in ["GetRec", "GetRecV20"] and (self.supported(channel, "recording") or (self.supported(None, "recording") and channel == 0)):
                if self.api_version("GetRec") >= 1:
                    ch_body = [{"cmd": "GetRecV20", "action": 0, "param": {"channel": channel}}]
                else:
                    ch_body = [{"cmd": "GetRec", "action": 0, "param": {"channel": channel}}]
            elif cmd in ["GetAudioAlarm", "GetAudioAlarmV20"] and self.supported(channel, "siren"):
                if self.api_version("GetAudioAlarm") >= 1:
                    ch_body = [{"cmd": "GetAudioAlarmV20", "action": 0, "param": {"channel": channel}}]
                else:
                    ch_body = [{"cmd": "GetAudioAlarm", "action": 0, "param": {"channel": channel}}]
            body.extend(ch_body)
            channels.extend([channel] * len(ch_body))
            chime_ids.extend([-1] * len(ch_body))

        # chime states
        if not channels and cmd == "DingDongOpt":
            for chime_id, chime in self._chime_list.items():
                if not chime.online:
                    continue
                chime_ch = chime.channel
                if chime_ch != ch:
                    continue
                param = {"option": 2, "id": chime_id}
                if chime_ch is None:
                    map_res = False
                else:
                    param["channel"] = chime_ch
                    channels.append(chime_ch)
                body.append({"cmd": "DingDongOpt", "action": 0, "param": {"DingDong": param}})
                chime_ids.append(chime_id)

        if not channels:
            if cmd == "GetChannelstatus":
                body = [{"cmd": "GetChannelstatus"}]
            elif cmd == "GetDevInfo":
                body = [{"cmd": "GetDevInfo", "action": 0, "param": {}}]
            elif cmd == "GetLocalLink":
                body = [{"cmd": "GetLocalLink", "action": 0, "param": {}}]
            elif cmd == "GetWifiSignal":
                body = [{"cmd": "GetWifiSignal", "action": 0, "param": {}}]
            elif cmd == "GetPerformance" and self.supported(None, "performance"):
                body = [{"cmd": "GetPerformance", "action": 0, "param": {}}]
            elif cmd == "GetStateLight" and self.supported(None, "state_light"):
                body = [{"cmd": "GetStateLight", "action": 0, "param": {}}]
            elif cmd == "GetNetPort":
                body = [{"cmd": "GetNetPort", "action": 0, "param": {}}]
            elif cmd == "GetHddInfo":
                body = [{"cmd": "GetHddInfo", "action": 0, "param": {}}]
            elif cmd == "GetUser":
                body = [{"cmd": "GetUser", "action": 0, "param": {}}]
            elif cmd == "GetNtp":
                body = [{"cmd": "GetNtp", "action": 0, "param": {}}]
            elif cmd == "GetTime":
                body = [{"cmd": "GetTime", "action": 0, "param": {}}]
            elif cmd == "GetPushCfg":
                body = [{"cmd": "GetPushCfg", "action": 0, "param": {}}]
            elif cmd == "GetAbility":
                body = [{"cmd": "GetAbility", "action": 0, "param": {"User": {"userName": self._username}}}]
            elif cmd == "GetDingDongList" and self.supported(None, "chime"):
                body = [{"cmd": "GetDingDongList", "action": 0, "param": {}}]
                map_res = False
            elif cmd == "GetDingDongCfg" and self.supported(None, "chime"):
                await self.baichuan.GetDingDongCfg()

        if body:
            try:
                json_data = await self.send(body, expected_response_type="json")
            except InvalidContentTypeError as err:
                raise InvalidContentTypeError(f"get_state cmd '{body[0]['cmd']}': {str(err)}") from err
            except NoDataError as err:
                raise NoDataError(f"Host: {self._host}:{self._port}: error obtaining get_state response for cmd '{body[0]['cmd']}'") from err

            if channels and map_res:
                self.map_channels_json_response(json_data, channels, chime_ids)
            elif map_res:
                self.map_host_json_response(json_data)

    async def get_states(self, cmd_list: typings.cmd_list_type = None, wake: bool | dict = True) -> None:
        body = []
        channels = []
        chime_ids = []
        if cmd_list is None:
            # cmd_list example: {"GetZoomFocus": {None: 6, 1: 3, 3: 3}, "GetHddInfo": {None: 1}}
            #                       command       host  #  ch #  ch #
            cmd_list = {}

        if isinstance(wake, bool):
            wake = dict.fromkeys(self._stream_channels, wake)

        any_battery = any(self.supported(ch, "battery") for ch in self._channels)
        all_wake = all(wake.values())
        if self.is_battery and not all_wake:
            _LOGGER.debug("Host %s: is a battery camera and wake=False, skipping get_states", self._host)
            return
        if any_battery and any(wake.values()):
            wake_ch = [ch for ch in wake if wake[ch] and self.supported(ch, "battery")]
            _LOGGER.debug("Host %s:%s: Waking battery camera channels %s for the get_states update", self._host, self._port, wake_ch)

        def inc_wake(cmd: str, channel: int) -> bool:
            return wake[channel] or cmd in NONE_WAKING_COMMANDS or not self.supported(channel, "battery")

        def inc_host_wake(cmd: str) -> bool:
            return all_wake or not any_battery or cmd in NONE_WAKING_COMMANDS

        def inc_host_cmd(cmd: str) -> bool:
            return (cmd in cmd_list or not cmd_list) and inc_host_wake(cmd)

        def inc_cmd(cmd: str, channel: int) -> bool:
            return (channel in cmd_list.get(cmd, []) or not cmd_list or len(cmd_list.get(cmd, [])) == 1) and inc_wake(cmd, channel)

        for channel in self._stream_channels:
            if not self.camera_online(channel):
                continue
            ch_body = []
            if inc_cmd("GetEnc", channel):
                ch_body.append({"cmd": "GetEnc", "action": 0, "param": {"channel": channel}})
            if self.supported(channel, "privacy_mask") and inc_cmd("GetMask", channel):
                ch_body.append({"cmd": "GetMask", "action": 0, "param": {"channel": channel}})
            body.extend(ch_body)
            channels.extend([channel] * len(ch_body))
            chime_ids.extend([-1] * len(ch_body))

        for channel in self._channels:
            if not self.camera_online(channel):
                _LOGGER.debug("Host %s:%s: skipping update of channel %s because it is not online", self._host, self._port, channel)
                continue
            ch_body = []
            if inc_cmd("GetIsp", channel):
                ch_body.append({"cmd": "GetIsp", "action": 0, "param": {"channel": channel}})

            if self.api_version("GetEvents") >= 1:
                ch_body.append({"cmd": "GetEvents", "action": 0, "param": {"channel": channel}})
            else:
                if self.supported(channel, "motion_detection"):
                    ch_body.append({"cmd": "GetMdState", "action": 0, "param": {"channel": channel}})
                if self.supported(channel, "ai"):
                    ch_body.append({"cmd": "GetAiState", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "ir_lights") and inc_cmd("GetIrLights", channel) and not inc_cmd("208", channel):
                ch_body.append({"cmd": "GetIrLights", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "floodLight") and not self.supported(channel, "color_temp") and inc_cmd("GetWhiteLed", channel):
                ch_body.append({"cmd": "GetWhiteLed", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "battery") and inc_cmd("GetBatteryInfo", channel):
                ch_body.append({"cmd": "GetBatteryInfo", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "status_led") and inc_cmd("GetPowerLed", channel) and not inc_cmd("208", channel):
                ch_body.append({"cmd": "GetPowerLed", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "zoom") and inc_cmd("GetZoomFocus", channel):
                ch_body.append({"cmd": "GetZoomFocus", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "auto_focus") and inc_cmd("GetAutoFocus", channel):
                ch_body.append({"cmd": "GetAutoFocus", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "ptz_guard") and inc_cmd("GetPtzGuard", channel):
                ch_body.append({"cmd": "GetPtzGuard", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "auto_track") and inc_cmd("GetAiCfg", channel):
                ch_body.append({"cmd": "GetAiCfg", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "auto_track_limit") and inc_cmd("GetPtzTraceSection", channel):
                ch_body.append({"cmd": "GetPtzTraceSection", "action": 0, "param": {"PtzTraceSection": {"channel": channel}}})

            if self.supported(channel, "hub_audio") and inc_cmd("GetDeviceAudioCfg", channel):
                ch_body.append({"cmd": "GetDeviceAudioCfg", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "quick_reply") and inc_cmd("GetAutoReply", channel):
                ch_body.append({"cmd": "GetAutoReply", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "chime") and inc_wake("GetDingDongList", channel):  # always include to discover new chimes and update "online" status
                ch_body.append({"cmd": "GetDingDongList", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "manual_record") and inc_cmd("GetManualRec", channel):
                ch_body.append({"cmd": "GetManualRec", "action": 0, "param": {"channel": channel}})

            if (
                self.supported(channel, "isp_hue")
                or self.supported(channel, "isp_satruation")
                or self.supported(channel, "isp_sharpen")
                or self.supported(channel, "isp_contrast")
                or self.supported(channel, "isp_bright")
            ) and inc_cmd("GetImage", channel):
                ch_body.append({"cmd": "GetImage", "action": 0, "param": {"channel": channel}})

            if (self.supported(channel, "buzzer") or (self.supported(None, "buzzer") and channel == 0)) and inc_cmd("GetBuzzerAlarmV20", channel):
                ch_body.append({"cmd": "GetBuzzerAlarmV20", "action": 0, "param": {"channel": channel}})

            if (self.supported(channel, "email") or (self.supported(None, "email") and channel == 0)) and inc_cmd("GetEmail", channel):
                if self.api_version("GetEmail") >= 1:
                    ch_body.append({"cmd": "GetEmailV20", "action": 0, "param": {"channel": channel}})
                else:
                    ch_body.append({"cmd": "GetEmail", "action": 0, "param": {"channel": channel}})

            if (self.supported(channel, "push") or (self.supported(None, "push") and channel == 0)) and inc_cmd("GetPush", channel):
                if self.api_version("GetPush") >= 1:
                    ch_body.append({"cmd": "GetPushV20", "action": 0, "param": {"channel": channel}})
                else:
                    ch_body.append({"cmd": "GetPush", "action": 0, "param": {"channel": channel}})

            if (self.supported(channel, "ftp") or (self.supported(None, "ftp") and channel == 0)) and inc_cmd("GetFtp", channel):
                if self.api_version("GetFtp") >= 1:
                    ch_body.append({"cmd": "GetFtpV20", "action": 0, "param": {"channel": channel}})
                else:
                    ch_body.append({"cmd": "GetFtp", "action": 0, "param": {"channel": channel}})

            if (self.supported(channel, "recording") or (self.supported(None, "recording") and channel == 0)) and inc_cmd("GetRec", channel):
                if self.api_version("GetRec") >= 1:
                    ch_body.append({"cmd": "GetRecV20", "action": 0, "param": {"channel": channel}})
                else:
                    ch_body.append({"cmd": "GetRec", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "siren") and inc_cmd("GetAudioAlarm", channel):
                if self.api_version("GetAudioAlarm") >= 1:
                    ch_body.append({"cmd": "GetAudioAlarmV20", "action": 0, "param": {"channel": channel}})
                else:
                    ch_body.append({"cmd": "GetAudioAlarm", "action": 0, "param": {"channel": channel}})

            if self.supported(channel, "md_sensitivity") and inc_cmd("GetMdAlarm", channel):
                if self.api_version("GetMdAlarm") >= 1:
                    ch_body.append({"cmd": "GetMdAlarm", "action": 0, "param": {"channel": channel}})
                else:
                    ch_body.append({"cmd": "GetAlarm", "action": 0, "param": {"Alarm": {"channel": channel, "type": "md"}}})

            if not self.supported(channel, "ai_yolo") and self.supported(channel, "ai_sensitivity") and inc_cmd("GetAiAlarm", channel):
                for ai_type in self.ai_supported_types(channel):
                    if ai_type == "cry":
                        continue
                    ch_body.append({"cmd": "GetAiAlarm", "action": 0, "param": {"channel": channel, "ai_type": ai_type}})

            body.extend(ch_body)
            channels.extend([channel] * len(ch_body))
            chime_ids.extend([-1] * len(ch_body))

        # chime states
        for chime_id, chime in self._chime_list.items():
            chime_ch = chime.channel
            if chime_ch is not None and inc_cmd("DingDongOpt", chime_ch) and chime.online:
                body.append({"cmd": "DingDongOpt", "action": 0, "param": {"DingDong": {"channel": chime_ch, "option": 2, "id": chime_id}}})
                channels.append(chime_ch)
                chime_ids.append(chime_id)

        # host states
        host_body = []
        if self.supported(None, "state_light") and inc_host_cmd("GetStateLight"):
            host_body.append({"cmd": "GetStateLight", "action": 0, "param": {}})
        if self.supported(None, "hdd") and inc_host_cmd("GetHddInfo"):
            host_body.append({"cmd": "GetHddInfo", "action": 0, "param": {}})
        if (self.supported(None, "sleep") and inc_host_cmd("GetChannelstatus")) or (self.is_nvr and self._GetChannelStatus_present and inc_host_wake("GetChannelstatus")):
            host_body.append({"cmd": "GetChannelstatus", "action": 0, "param": {}})  # always include to discover new cameras
        if self.supported(None, "push_config") and (inc_host_cmd("GetPush") or inc_host_cmd("GetPushCfg")):
            host_body.append({"cmd": "GetPushCfg", "action": 0, "param": {}})

        body.extend(host_body)
        channels.extend([-1] * len(host_body))
        chime_ids.extend([-1] * len(host_body))

        # send GetPerformace seperately and first, since the polling will influence the read CPU usage
        if self.supported(None, "performance") and inc_host_cmd("GetPerformance"):
            json_data = await self.send([{"cmd": "GetPerformance", "action": 0, "param": {}}], expected_response_type="json")
            self.map_host_json_response(json_data)

        if not body:
            _LOGGER.debug(
                "Host %s:%s: get_states, no channels connected so skipping request.",
                self._host,
                self._port,
            )
            return
        if _LOGGER.isEnabledFor(logging.DEBUG):
            cmd_list_log = dict(cmd_list)
            for key in cmd_list_log:
                cmd_list_item = list(cmd_list_log[key])
                if None in cmd_list_item:
                    cmd_list_item.remove(None)
                cmd_list_log[key] = cmd_list_item
            _LOGGER.debug("Host %s:%s: get_states update cmd list: %s", self._host, self._port, cmd_list_log)

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError as err:
            raise InvalidContentTypeError(f"channel-state: {str(err)}") from err
        except NoDataError as err:
            raise NoDataError(f"Host: {self._host}:{self._port}: error obtaining channel-state response") from err

        self.map_channels_json_response(json_data, channels, chime_ids)

        await self.baichuan.get_states(cmd_list, wake)

    def get_raw_host_data(self) -> str:
        """Get the cache of the host data as a string."""
        return json_dumps(self._host_data_raw).decode("utf8")

    def set_raw_host_data(self, data: str) -> None:
        """Set the cache of the host data using a string."""
        self._host_data_raw = json_loads(data)

    async def get_host_data(self) -> None:
        """Fetch the host settings/capabilities."""
        body: typings.reolink_json = [
            {"cmd": "GetChannelstatus"},
            {"cmd": "GetDevInfo", "action": 0, "param": {}},
            {"cmd": "GetLocalLink", "action": 0, "param": {}},
            {"cmd": "GetNetPort", "action": 0, "param": {}},
            {"cmd": "GetP2p", "action": 0, "param": {}},
            {"cmd": "GetHddInfo", "action": 0, "param": {}},
            {"cmd": "GetUser", "action": 0, "param": {}},
            {"cmd": "GetNtp", "action": 0, "param": {}},
            {"cmd": "GetTime", "action": 0, "param": {}},
            {"cmd": "GetPushCfg", "action": 0, "param": {}},
            {"cmd": "GetAbility", "action": 0, "param": {"User": {"userName": self._username}}},
        ]

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError as err:
            raise InvalidContentTypeError(f"Get host-settings error: {str(err)}") from err
        except NoDataError as err:
            raise NoDataError(f"Host: {self._host}:{self._port}: returned no data when obtaining host-settings") from err
        except LoginPrivacyModeError:
            if "host" not in self._host_data_raw:
                raise
            _LOGGER.debug("Using old host data for %s because privacy mode is enabled", self._host)
            json_data = self._host_data_raw["host"]
        else:
            self._host_data_raw["host"] = json_data

        self.map_host_json_response(json_data)

        if not self._stream_channels:
            self._stream_channels = self._channels.copy()

        was_baichuan_only = self.baichuan_only

        # Baichuan capabilities
        await self.baichuan.get_host_data()

        if was_baichuan_only and not self.baichuan_only:
            # Baichuan reported HTTP(s) API support, re-read the host data (including the abilities) over HTTP(s)
            _LOGGER.debug("Host %s: Baichuan reported HTTP(s) API support, re-reading host data over HTTP(s)", self._host)
            return await self.get_host_data()

        self.construct_capabilities(warnings=False)

        # Check for invalid NVT-IPC cameras
        for channel in self._channels:
            if self.camera_name(channel) in {"NVT", "IPCAM"}:
                body = [{"cmd": "GetChnTypeInfo", "action": 0, "param": {"channel": channel}}]
                try:
                    json_data = await self.send(body, expected_response_type="json")
                except ReolinkError as err:
                    self._other_brand_channels.append(channel)
                    self._channels.remove(channel)
                    _LOGGER.debug("Reolink camera on channel %s, called 'NVT' with error received getting its model, removing this channel, err: %s", channel, str(err))
                else:
                    self.map_channel_json_response(json_data, channel)
                    if self.camera_model(channel) == "IPC":
                        self._other_brand_channels.append(channel)
                        self._channels.remove(channel)
                        _LOGGER.debug("Reolink camera on channel %s, called 'NVT' or 'IPCAM' with model 'IPC', removing this invalid channel", channel)

        if not self.is_nvr and self.api_version("supportAutoTrackStream", 0) > 0:
            self._stream_channels = [0, 1]
            self._num_channels = 1
            self._channels = [0]
        self._is_dual_lens = not self.is_nvr and len(self._stream_channels) > self._num_channels

        body = []
        channels = []
        for channel in self._channels:
            # Put the GetChnTypeInfo check in the first chunck to check camera online
            ch_body = [{"cmd": "GetChnTypeInfo", "action": 0, "param": {"channel": channel}}]
            body.extend(ch_body)
            channels.extend([channel] * len(ch_body))

        for channel in self._stream_channels:
            ch_body = [
                {"cmd": "GetEnc", "action": 0, "param": {"channel": channel}},
                {"cmd": "GetRtspUrl", "action": 0, "param": {"channel": channel}},
            ]
            if self.api_version("mask", channel) > 0 or self.supported(channel, "privacy_mask_basic"):
                ch_body.append({"cmd": "GetMask", "action": 0, "param": {"channel": channel}})
            if self.supported(channel, "zoom_basic") or self.api_version("supportDigitalZoom", channel) > 0:
                ch_body.append({"cmd": "GetZoomFocus", "action": 1, "param": {"channel": channel}})
            if self.supported(channel, "ptz_preset_basic"):
                ch_body.append({"cmd": "GetPtzPreset", "action": 0, "param": {"channel": channel}})
                ch_body.append({"cmd": "GetPtzPatrol", "action": 0, "param": {"channel": channel}})
                ch_body.append({"cmd": "GetPtzGuard", "action": 0, "param": {"channel": channel}})
            if channel in self._channels or self.model in DUAL_LENS_DUAL_MOTION_MODELS:
                ch_body.extend(
                    [
                        {"cmd": "GetMdState", "action": 0, "param": {"channel": channel}},
                        {"cmd": "GetAiState", "action": 0, "param": {"channel": channel}},  # to capture AI capabilities
                        {"cmd": "GetEvents", "action": 0, "param": {"channel": channel}},
                        {"cmd": "GetIsp", "action": 0, "param": {"channel": channel}},
                    ]
                )
            body.extend(ch_body)
            channels.extend([channel] * len(ch_body))

        for channel in self._channels:
            ch_body = [
                {"cmd": "GetWhiteLed", "action": 0, "param": {"channel": channel}},
                {"cmd": "GetIrLights", "action": 0, "param": {"channel": channel}},
                {"cmd": "GetManualRec", "action": 0, "param": {"channel": channel}},
            ]
            if self.is_nvr:
                ch_body.append({"cmd": "GetDeviceAudioCfg", "action": 0, "param": {"channel": channel}})
            # one time values
            ch_body.append({"cmd": "GetOsd", "action": 0, "param": {"channel": channel}})
            if self.supported(channel, "quick_reply"):
                ch_body.append({"cmd": "GetAudioFileList", "action": 0, "param": {"channel": channel}})
            if self.api_version("supportDingDongCtrl", channel) > 0 and not (self._is_hub and self.supported(channel, "battery")):
                ch_body.append({"cmd": "GetDingDongList", "action": 0, "param": {"channel": channel}})
            if self.supported(channel, "webhook"):
                ch_body.append({"cmd": "GetWebHook", "action": 0, "param": {"channel": channel}})
            # checking range
            if self.supported(channel, "doorbell_led"):
                ch_body.append({"cmd": "GetPowerLed", "action": 1, "param": {"channel": channel}})
            if self.supported(channel, "zoom_basic") or self.api_version("supportDigitalZoom", channel) > 0:
                if self.api_version("disableAutoFocus", channel) > 0:
                    ch_body.append({"cmd": "GetAutoFocus", "action": 1, "param": {"channel": channel}})
            if self.supported(channel, "ptz_3d_zoom"):
                ch_body.append({"cmd": "Get3DPos", "action": 1, "param": {"channel": channel}})
            if self.supported(channel, "auto_track"):
                ch_body.append({"cmd": "GetAiCfg", "action": 1, "param": {"channel": channel}})
            # checking API versions
            if self.api_version("supportBuzzer") > 0:
                ch_body.append({"cmd": "GetBuzzerAlarmV20", "action": 0, "param": {"channel": channel}})
            if self.api_version("scheduleVersion") >= 1:
                if self.baichuan.api_version("ftp", no_key_return=1) > 0:
                    ch_body.append({"cmd": "GetFtpV20", "action": 0, "param": {"channel": channel}})
                ch_body.extend(
                    [
                        {"cmd": "GetEmailV20", "action": 0, "param": {"channel": channel}},
                        {"cmd": "GetPushV20", "action": 0, "param": {"channel": channel}},
                        {"cmd": "GetRecV20", "action": 1, "param": {"channel": channel}},
                        {"cmd": "GetAudioAlarmV20", "action": 0, "param": {"channel": channel}},
                        {"cmd": "GetMdAlarm", "action": 0, "param": {"channel": channel}},
                    ]
                )
            else:
                if self.baichuan.api_version("ftp", no_key_return=1) > 0:
                    ch_body.append({"cmd": "GetFtp", "action": 0, "param": {"channel": channel}})
                ch_body.extend(
                    [
                        {"cmd": "GetEmail", "action": 0, "param": {"channel": channel}},
                        {"cmd": "GetPush", "action": 0, "param": {"channel": channel}},
                        {"cmd": "GetRec", "action": 1, "param": {"channel": channel}},
                        {"cmd": "GetAudioAlarm", "action": 0, "param": {"channel": channel}},
                        {"cmd": "GetAlarm", "action": 0, "param": {"Alarm": {"channel": channel, "type": "md"}}},
                        {"cmd": "GetMdAlarm", "action": 0, "param": {"channel": channel}},
                    ]
                )

            body.extend(ch_body)
            channels.extend([channel] * len(ch_body))

        # checking host command support
        host_body = []
        if self.api_version("performance") > 0:
            host_body.append({"cmd": "GetPerformance", "action": 0, "param": {}})
        if self.is_nvr:
            host_body.append({"cmd": "GetStateLight", "action": 0, "param": {}})

        body.extend(host_body)
        channels.extend([-1] * len(host_body))

        if body:
            try:
                json_data = await self.send(body, expected_response_type="json")
            except InvalidContentTypeError as err:
                raise InvalidContentTypeError(f"Channel-settings: {str(err)}") from err
            except NoDataError as err:
                raise NoDataError(f"Host: {self._host}:{self._port}: returned no data when obtaining initial channel-settings") from err
            except LoginPrivacyModeError:
                if "channel" not in self._host_data_raw:
                    raise
                json_data = self._host_data_raw["channel"]
            else:
                self._host_data_raw["channel"] = json_data

            self.map_channels_json_response(json_data, channels)
        else:
            json_data = []
            _LOGGER.debug(
                "Host %s:%s: get_host_data, no channels connected so skipping channel specific requests.",
                self._host,
                self._port,
            )

        # Baichuan capabilities
        await self.baichuan.get_channel_data()

        # Let's assume all channels of an NVR or multichannel-camera always have the same versions of commands... Not sure though...
        def check_command_exists(cmd: str) -> int:
            for x in json_data:
                if x["cmd"] == cmd and x.get("Baichuan_fallback_succes", True):
                    return 1
            return 0

        self._api_version["GetEvents"] = check_command_exists("GetEvents")
        self._api_version["GetWhiteLed"] = check_command_exists("GetWhiteLed")
        self._api_version["GetDeviceAudioCfg"] = check_command_exists("GetDeviceAudioCfg")
        self._api_version["GetPtzGuard"] = check_command_exists("GetPtzGuard")
        if self.api_version("scheduleVersion") >= 1:
            self._api_version["GetEmail"] = check_command_exists("GetEmailV20")
            self._api_version["GetPush"] = check_command_exists("GetPushV20")
            self._api_version["GetFtp"] = check_command_exists("GetFtpV20")
            self._api_version["GetRec"] = check_command_exists("GetRecV20")
            self._api_version["GetAudioAlarm"] = check_command_exists("GetAudioAlarmV20")
        else:
            self._api_version["GetEmail"] = 0
            self._api_version["GetPush"] = 0
            self._api_version["GetFtp"] = 0
            self._api_version["GetRec"] = 0
            self._api_version["GetAudioAlarm"] = 0
        self._api_version["GetMdAlarm"] = check_command_exists("GetMdAlarm")

        self.construct_capabilities()

        # start task to close the battery cam connection when idle
        self.baichuan._close_battery_connection()

        for channel in self._channels:
            # fix for manual record firmware bug, it should be 0 or 1, other values are a bug and cause battery drain
            if self.supported(channel, "manual_record") and (val := self._manual_record_settings[channel]["enable"]) > 1:
                _LOGGER.warning("Manual recording of Reolink %s has value %s which is a firmware bug, disabling manual recording", self.camera_name(channel), val)
                await self.set_manual_record(channel, False)

        if self.protocol == "rtsp" and not self.baichuan_only:
            # Cache the RTSP urls
            for channel in self._stream_channels:
                if not self.baichuan.privacy_mode(channel):
                    for sub_ch in self.sub_channels(channel):
                        if self.supported(channel, "stream", sub_ch):
                            if self.supported(channel, "sub", sub_ch):
                                await self.get_rtsp_stream_source(channel, sub_ch, "sub")
                            if self.supported(channel, "main", sub_ch):
                                await self.get_rtsp_stream_source(channel, sub_ch, "main")
                            if self.supported(channel, "autotrack_stream", sub_ch):
                                await self.get_rtsp_stream_source(channel, sub_ch, "autotrack_main")
                # Check two way audio support from the RTSP describe response
                if self._rtsp_backchannel.get(channel, True) and (
                    self.api_version("talk", channel) > 0
                    or self.baichuan.api_version("ipcAudioTalk", channel) > 0
                    or (not self.is_nvr and self.baichuan.api_version("audioTalk") > 0)
                ):
                    self._add_capability("two_way_audio", channel)

        self._startup = False

    async def get_motion_state(self, channel: int) -> Optional[bool]:
        if channel not in self._channels:
            return None

        if self.api_version("GetEvents") >= 1:
            # Needed because battery cams use PIR detection with the "other" item
            body = [{"cmd": "GetEvents", "action": 0, "param": {"channel": channel}}]
        else:
            body = [{"cmd": "GetMdState", "action": 0, "param": {"channel": channel}}]

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError:
            _LOGGER.error(
                "Host %s:%s: error translating motion detection state response for channel %s.",
                self._host,
                self._port,
                channel,
            )
            self._motion_detection_states[(channel, None)] = False
            return False
        except NoDataError:
            _LOGGER.error(
                "Host %s:%s: error obtaining motion state response for channel %s.",
                self._host,
                self._port,
                channel,
            )
            self._motion_detection_states[(channel, None)] = False
            return False

        self.map_channel_json_response(json_data, channel)

        return self._motion_detection_states.get((channel, None))

    async def get_ai_state(self, channel: int) -> Optional[dict[str, bool]]:
        if channel not in self._channels:
            return None

        body = [{"cmd": "GetAiState", "action": 0, "param": {"channel": channel}}]

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError:
            _LOGGER.error(
                "Host %s:%s: error translating AI detection state response for channel %s.",
                self._host,
                self._port,
                channel,
            )
            for key in self._ai_detection_states.get((channel, None), {}):
                self._ai_detection_states[(channel, None)][key] = False
            return None
        except NoDataError:
            _LOGGER.error(
                "Host %s:%s: error obtaining AI detection state response for channel %s.",
                self._host,
                self._port,
                channel,
            )
            for key in self._ai_detection_states.get((channel, None), {}):
                self._ai_detection_states[(channel, None)][key] = False
            return None

        self.map_channel_json_response(json_data, channel)

        return self._ai_detection_states.get((channel, None))

    async def get_ai_state_all_ch(self) -> bool:
        """Fetch Ai and visitor state all channels at once (AI + visitor)."""
        body = []
        channels = []
        for channel in self._channels:
            if self.api_version("GetEvents") >= 1:
                ch_body = [{"cmd": "GetEvents", "action": 0, "param": {"channel": channel}}]
            else:
                if not self.supported(channel, "ai"):
                    continue
                ch_body = [{"cmd": "GetAiState", "action": 0, "param": {"channel": channel}}]
            body.extend(ch_body)
            channels.extend([channel] * len(ch_body))

        if not body:
            _LOGGER.warning(
                "Host %s:%s: get_ai_state_all_ch called while none of the channels support AI detection",
                self._host,
                self._port,
            )
            return False

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError as err:
            _LOGGER.error(
                "Host %s:%s: error translating AI states all channel response: %s",
                self._host,
                self._port,
                str(err),
            )
            return False
        except NoDataError:
            _LOGGER.error(
                "Host %s:%s: error obtaining AI states all channel response.",
                self._host,
                self._port,
            )
            return False

        try:
            self.map_channels_json_response(json_data, channels)
        except UnexpectedDataError as err:
            _LOGGER.error("Error in get_ai_state_all_ch: %s", err)
            return False

        return True

    async def get_all_motion_states(self, channel: int) -> Optional[bool]:
        """Fetch All motions states at once (regular + AI + visitor)."""
        if channel not in self._channels:
            return None

        if self.api_version("GetEvents") >= 1:
            body = [{"cmd": "GetEvents", "action": 0, "param": {"channel": channel}}]
        else:
            body = [{"cmd": "GetMdState", "action": 0, "param": {"channel": channel}}]
            if self.supported(channel, "ai"):
                body.append({"cmd": "GetAiState", "action": 0, "param": {"channel": channel}})

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError:
            _LOGGER.error(
                "Host %s:%s: error translating All Motion States response for channel %s.",
                self._host,
                self._port,
                channel,
            )
            self._motion_detection_states[(channel, None)] = False
            for key in self._ai_detection_states.get((channel, None), {}):
                self._ai_detection_states[(channel, None)][key] = False
            return False
        except NoDataError:
            _LOGGER.error(
                "Host %s:%s: error obtaining All Motion States response for channel %s.",
                self._host,
                self._port,
                channel,
            )
            self._motion_detection_states[(channel, None)] = False
            for key in self._ai_detection_states.get((channel, None), {}):
                self._ai_detection_states[(channel, None)][key] = False
            return False

        self.map_channel_json_response(json_data, channel)

        return self._motion_detection_states.get((channel, None))

    async def get_motion_state_all_ch(self) -> bool:
        """Fetch All motions states of all channels at once (regular + AI + visitor)."""
        body = []
        channels = []
        for channel in self._channels:
            if self.api_version("GetEvents") >= 1:
                ch_body = [{"cmd": "GetEvents", "action": 0, "param": {"channel": channel}}]
            else:
                ch_body = [{"cmd": "GetMdState", "action": 0, "param": {"channel": channel}}]
                if self.supported(channel, "ai"):
                    ch_body.append({"cmd": "GetAiState", "action": 0, "param": {"channel": channel}})
            body.extend(ch_body)
            channels.extend([channel] * len(ch_body))

        if not body:
            _LOGGER.debug(
                "Host %s:%s: get_motion_state_all_ch, no channels connected so skipping request.",
                self._host,
                self._port,
            )
            return True

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError as err:
            _LOGGER.error(
                "Host %s:%s: error translating All Motion States response: %s",
                self._host,
                self._port,
                str(err),
            )
            for channel in self._channels:
                self._motion_detection_states[(channel, None)] = False
                for key in self._ai_detection_states.get((channel, None), {}):
                    self._ai_detection_states[(channel, None)][key] = False
            return False
        except NoDataError:
            _LOGGER.error(
                "Host %s:%s: error obtaining All Motion States response.",
                self._host,
                self._port,
            )
            for channel in self._channels:
                self._motion_detection_states[(channel, None)] = False
                for key in self._ai_detection_states.get((channel, None), {}):
                    self._ai_detection_states[(channel, None)][key] = False
            return False

        try:
            self.map_channels_json_response(json_data, channels)
        except UnexpectedDataError as err:
            _LOGGER.error("Error in get_motion_state_all_ch: %s", err)
            return False

        return True

    async def _check_reolink_firmware(self, channel: int | None = None) -> NewSoftwareVersion:
        """Check for new firmware from reolink.com"""
        if not self.supported(channel, "firmware"):
            raise NotSupportedError(f"check firmware online: not supported by {self.camera_name(channel)}")

        ch_hw = self.camera_hardware_version(channel)
        ch_mod = self.camera_model(channel)
        now = time_now()
        if now - self._last_sw_id_check > 300 and (channel not in self._sw_hardware_id or channel not in self._sw_model_id):
            self._last_sw_id_check = now

            # alternative: "https://apis.reolink.com/v2/shop/download-center/hardware-versions/?lang=en&country=US"
            request_URL = "https://reolink.com/wp-json/reo-v2/download/hardware-version/selection-list?lang=en&country=US"
            json_data = await self.send_reolink_com(request_URL)

            chs: list[int | None] = [None]
            chs.extend(self.channels)
            for ch in chs:  # update the cache of all devices in one go
                hw_ch_i = strip_model_str(self.camera_hardware_version(ch))
                mod_ch_i = strip_model_str(self.camera_model(ch))
                for device in json_data["items"]:
                    hw_json = strip_model_str(device["title"])
                    mod_json = strip_model_str(device["downloadProduct"]["title"])
                    if hw_json == hw_ch_i and mod_json == mod_ch_i:
                        self._sw_hardware_id[ch] = device["id"]
                        self._sw_model_id[ch] = device["downloadProduct"]["id"]

        sw_model_id = self._sw_model_id.get(channel, 0)
        sw_hardware_id = self._sw_hardware_id.get(channel, 0)
        if sw_model_id == 0 and sw_hardware_id == 0 and not self.supported(channel, "battery"):
            sw_hardware_id = 1
        # alternative: f"https://apis.reolink.com/v2/shop/download-center/firmwares/?lang=en&country=US&download_product_id={sw_model_id}&hardware_version_id={sw_hardware_id}"
        request_URL = f"https://reolink.com/wp-json/reo-v2/download/firmware/?dlProductId={sw_model_id}&hardwareVersion={sw_hardware_id}&lang=en"
        json_data = await self.send_reolink_com(request_URL)

        if channel not in self._sw_hardware_id or channel not in self._sw_model_id:
            raise UnexpectedDataError(f"Could not find model '{ch_mod}' hardware '{ch_hw}' in list from reolink.com")

        ch_hw_match = strip_model_str(ch_hw)
        ch_mod_match = strip_model_str(ch_mod)
        key = f"{ch_mod}-{ch_hw}"
        firmware_info_list = json_data["data"][0]["firmwares"]
        for firmware_info in firmware_info_list:
            hw_ver = strip_model_str(firmware_info["hardwareVersion"][0]["title"])
            mod_ver = strip_model_str(firmware_info["hardwareVersion"][0]["dlProduct"]["title"])
            if hw_ver != ch_hw_match or mod_ver != ch_mod_match:
                raise UnexpectedDataError(
                    f"Hardware version of firmware info from reolink.com does not match: '{hw_ver}' != '{ch_hw_match}' or '{mod_ver}' != '{ch_mod_match}'"
                )
            new_sw_version = NewSoftwareVersion(firmware_info["version"], download_url=firmware_info["url"], release_notes=firmware_info["new"], last_check=now)
            if key not in self._latest_sw_model_version or new_sw_version >= self._latest_sw_model_version[key]:
                self._latest_sw_model_version[key] = new_sw_version

        return self._latest_sw_model_version[key]

    async def _check_reolink_ota(self, channel: int | None = None) -> NewSoftwareVersion | None:
        """Check for new firmware using the Reolink OTA API (as used by the Reolink app), returns None if no new firmware is offered for this device"""
        if not self.supported(channel, "firmware"):
            raise NotSupportedError(f"check firmware OTA: not supported by {self.camera_name(channel)}")

        # New firmware is rolled out per device: the OTA API only returns it for the UID of the device itself
        uid = self.camera_uid(channel).split("_")[0]
        sw_version = self.camera_sw_version(channel)
        if UNKNOWN in (uid, sw_version):
            return None

        request_URL = (
            "https://apis.reolink.com/v2/device-ota/devices/roms/latests"
            f"?device_key={parse.quote(uid, safe='')}&build={parse.quote(sw_version, safe='')}&channel=app_cloud_guide_upgrade"
        )
        json_data = await self.send_reolink_com(request_URL)

        version = json_data.get("version")
        if not version:  # up to date, or the firmware version is not known by the OTA API
            return None

        now = time_now()
        newest_sw_version: NewSoftwareVersion | None = None
        for file_info in json_data.get("files", []):
            if file_info.get("type") != "full" or not file_info.get("url"):
                continue
            new_sw_version = NewSoftwareVersion(file_info.get("ver") or version, download_url=file_info["url"], release_notes=json_data.get("changelog", ""), last_check=now)
            if newest_sw_version is None or new_sw_version > newest_sw_version:
                newest_sw_version = new_sw_version

        if newest_sw_version is None:
            _LOGGER.debug("Reolink OTA API offers firmware %s for %s without a full firmware file", version, self.camera_name(channel))
        return newest_sw_version

    async def check_new_firmware(self, ch_list: list[None | int] | None = None) -> dict[None | int, Literal[False] | NewSoftwareVersion | str]:
        """check for new firmware using camera API, returns False if no new firmware available."""
        new_firmware = 0
        ch: int | None
        if not ch_list:
            ch_list = [None]
            ch_list.extend(self.channels)

        # check current firmware version
        body: typings.reolink_json = []
        channels: list[int] = []
        if None in ch_list:
            body.append({"cmd": "GetDevInfo", "action": 0, "param": {}})
            channels.append(-1)
        for ch in self.channels:
            if ch in ch_list and self.supported(ch, "firmware"):
                body.append({"cmd": "GetChnTypeInfo", "action": 0, "param": {"channel": ch}})
                channels.append(ch)

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError as err:
            raise InvalidContentTypeError(f"Check current firmware: {str(err)}") from err
        except NoDataError as err:
            raise NoDataError(f"Host: {self._host}:{self._port}: error obtaining current firmware response") from err
        except LoginPrivacyModeError:
            _LOGGER.debug("Host: %s: could not check current firmware because privacy mode is enabled", self._host)
        else:
            self.map_channels_json_response(json_data, channels)

        # check for host update using API
        if None in ch_list and self.supported(None, "update"):
            body = [{"cmd": "CheckFirmware"}]

            self._new_online_firmware = 0
            try:
                async with asyncio.timeout(15):
                    json_data = await self.send(body, expected_response_type="json")
                if json_data[0].get("Baichuan_fallback_succes"):
                    new_firmware = self.baichuan.new_firmware
                else:
                    new_firmware = json_data[0].get("value", {}).get("newFirmware", 0)
                self._new_online_firmware = new_firmware
            except (InvalidContentTypeError, LoginPrivacyModeError) as err:
                _LOGGER.debug("CheckFirmware: %s", str(err))
            except NoDataError:
                _LOGGER.debug("Host: %s: error obtaining CheckFirmware response", self._host)
            except asyncio.TimeoutError:
                _LOGGER.debug("Host %s: Timeout waiting on CheckFirmware API cmd", self._host)

        # check latest available firmware version online from the Reolink Download Center
        for ch in ch_list:
            self._latest_sw_version[ch] = False
        for ch in ch_list:
            if not self.supported(ch, "firmware"):
                continue
            try:
                self._latest_sw_version[ch] = await self._check_reolink_firmware(ch)
            except (NotSupportedError, UnexpectedDataError) as err:
                _LOGGER.debug(err)
            except ApiError as err:
                if err.rspCode == 429:
                    _LOGGER.warning(err)
                else:
                    _LOGGER.debug(err)
                break
            except ReolinkError as err:
                _LOGGER.debug(err)
                break

        # check latest available firmware version online from the OTA API
        for ch in ch_list:
            if not self.supported(ch, "firmware"):
                continue
            try:
                ota_sw_version = await self._check_reolink_ota(ch)
            except (NotSupportedError, UnexpectedDataError) as err:
                _LOGGER.debug(err)
                continue
            except ApiError as err:
                if err.rspCode == 429:
                    _LOGGER.warning(err)
                else:
                    _LOGGER.debug(err)
                break
            except ReolinkError as err:
                _LOGGER.debug(err)
                break
            latest_sw_version = self._latest_sw_version[ch]
            if ota_sw_version is not None and (not isinstance(latest_sw_version, NewSoftwareVersion) or ota_sw_version > latest_sw_version):
                self._latest_sw_version[ch] = ota_sw_version

        # compare software versions
        for ch in ch_list:
            if self.camera_sw_version_object(ch) == SoftwareVersion(None):
                self._latest_sw_version[ch] = False
                continue
            if not isinstance(self._latest_sw_version[ch], NewSoftwareVersion):
                continue
            if self.camera_sw_version_object(ch) >= self._latest_sw_version[ch]:
                self._latest_sw_version[ch] = False

        # check host online update result
        if None in ch_list:
            latest_sw_version_host = self._latest_sw_version[None]
            if new_firmware != 0 and latest_sw_version_host is False:
                if new_firmware == 1:
                    latest_sw_version_host = "New firmware available"
                else:
                    latest_sw_version_host = str(new_firmware)
            if isinstance(latest_sw_version_host, NewSoftwareVersion):
                latest_sw_version_host.online_update_available = new_firmware == 1
            self._latest_sw_version[None] = latest_sw_version_host

        return {key: self.firmware_update_available(key) for key in ch_list}

    def firmware_update_available(self, channel: int | None = None) -> Literal[False] | NewSoftwareVersion | str:
        return self._latest_sw_version.get(channel, False)

    async def update_firmware(self, channel: int | None = None) -> None:
        """Start update of firmware using API or direct upload."""
        self._sw_upload_progress[channel] = 0
        try:
            if self._updating:
                raise InvalidParameterError(
                    "update_firmware: firmware update already running, wait on completion before starting another", translation_key="update_already_running"
                )
            self._updating = True

            cmd = "GetDevInfo" if channel is None else "GetChnTypeInfo"
            try:
                await self.get_state(cmd=cmd)
            except ReolinkError:
                pass

            if not self.supported(channel, "update"):
                raise NotSupportedError(f"update_firmware: not supported by {self.camera_name(channel)}")

            self._sw_upload_progress[channel] = 2

            if channel is None:
                # Online Updgrade of channels not yet available
                if self._new_online_firmware == 1:
                    body = [{"cmd": "UpgradeOnline"}]
                    try:
                        await self.send_setting(body)
                        await self._wait_untill_online_update_complete()
                        await self.wait_untill_firmware_update_complete(channel)
                        return
                    except ApiError as err:
                        if err.rspCode == -30:  # same version
                            _LOGGER.debug(
                                "Reolink device API could not find new firmware, "
                                "tring to download from the Reolink download center (https://reolink.com/download-center) and upload directly",
                            )
                        else:
                            _LOGGER.debug("UpgradeOnline: returned error, tyring direct upload next: %s", err)
                else:
                    _LOGGER.debug(
                        "Check Firmware did not report new online firmware for %s, "
                        "trying to download from the Reolink download center (https://reolink.com/download-center) and upload directly",
                        self.nvr_name,
                    )

            self._sw_upload_progress[channel] = 3
            await self.upload_firmware(channel)
        finally:
            self._updating = False
            self._sw_upload_progress[channel] = 100

    async def upload_firmware(self, channel: int | None = None, new_version: NewSoftwareVersion | None = None) -> None:
        """Start update of firmware using uploading."""
        try:
            if not self.supported(channel, "update"):
                raise NotSupportedError(f"update_firmware: not supported by {self.camera_name(channel)}")

            available_update = self.firmware_update_available(channel)
            if new_version is None and isinstance(available_update, NewSoftwareVersion):
                new_version = available_update

            if new_version is None or new_version.download_url is None:
                raise InvalidParameterError(
                    f"upload_firmware: no new firmware available for {self.camera_name(channel)}, please first check using check_new_firmware function"
                )

            self._updating = True

            # Check hourly rate limit on the Reolink servers
            request_URL = "https://reolink.com/wp-json/reo-v2/download/firmware"
            try:
                await self.send_reolink_com(request_URL, expected_response_type="application/json", user_agent="reolink-aio-firmware")
            except ApiError as err:
                if err.rspCode == 429:
                    raise ApiError(
                        f"Reolink firmware update server reached hourly rate limit: updating {self.camera_name(channel)} can be tried again in 1 hour",
                        rspCode=err.rspCode,
                        translation_key="firmware_rate_limit",
                    ) from err
                raise err

            # Download firmware file from the Reolink Download Center (.zip) or the Reolink OTA API (.pak or .paks)
            try:
                response = await self.send_reolink_com(new_version.download_url, expected_response_type="application/octet-stream")
            except ApiError as err:
                if err.rspCode == 429:
                    raise ApiError(
                        f"Reolink firmware update server reached hourly rate limit: updating {self.camera_name(channel)} can be tried again in 1 hour",
                        rspCode=err.rspCode,
                        translation_key="firmware_rate_limit",
                    ) from err
                raise err
            download_name = basename(parse.unquote(parse.urlsplit(new_version.download_url).path))
            if download_name.endswith((".pak", ".paks")):
                firmware_pak = await response.read()
                firmware_name = download_name
            else:
                with ZipFile(BytesIO(await response.read()), "r") as zip_file:
                    for info in zip_file.infolist():
                        if info.filename.endswith(".pak") or info.filename.endswith(".paks"):
                            firmware_pak = zip_file.read(info)
                            firmware_name = basename(info.filename)
                            break
            response.release()

            _LOGGER.debug("Downloaded firmware for %s: %s", self.camera_name(channel), firmware_name)
            self._sw_upload_progress[channel] = 4

            len_pak = len(firmware_pak)

            if self.baichuan_only:
                self._sw_upload_progress[channel] = 5
                await self.baichuan.upload_firmware(firmware_pak, firmware_name, channel)
                _LOGGER.debug("Finished uploading firmware to %s", self.camera_name(channel))
                await self.wait_untill_firmware_update_complete(channel)
                return

            # Check if firmware is correct
            param: dict[str, str | int] = {"restoreCfg": 0, "fileName": firmware_name}
            if self.is_nvr:
                if channel is None:
                    ipcChnBit = 0
                else:
                    ipcChnBit = 1 << channel
                param["ipcChnBit"] = str(ipcChnBit)
                param["fileSize"] = len_pak
            body = [{"cmd": "UpgradePrepare", "action": 0, "param": param}]
            await self.send_setting(body)
            self._sw_upload_progress[channel] = 5

            # Start uploading firmware
            param = {"cmd": "Upgrade", "token": str(self._token), "clearConfig": 0, "file": "upgrade-package"}
            chunk_size = 40960
            uuid = uuid4()
            N_chunks = ceil(len_pak / chunk_size)
            # Obtain mutex to not allow other communication during update
            async with self._send_mutex:
                for chunk in range(0, N_chunks, 1):
                    chunk_start = chunk * chunk_size
                    chunk_end = min((chunk + 1) * chunk_size, len_pak)
                    firm_chunk = firmware_pak[chunk_start:chunk_end]
                    filename = f"{firmware_name}&{uuid}&{chunk}&{len_pak}"
                    _LOGGER.debug("Sending Reolink firmware chunk %i of total %i chunks to %s", chunk + 1, N_chunks, self.camera_name(channel))
                    self._sw_upload_progress[channel] = 5 + round(((chunk + 1) / N_chunks) * 55)
                    with aiohttp.MultipartWriter("form-data", boundary="----WebKitFormBoundaryYkwJBwvTHAd3Nukl") as mpwriter:
                        payload = mpwriter.append(firm_chunk)
                        payload.set_content_disposition("form-data", name="upgrade-package", filename=filename, quote_fields=False)
                        payload.headers[aiohttp.hdrs.CONTENT_TYPE] = "application/octet-stream"
                        payload.headers.pop(aiohttp.hdrs.CONTENT_LENGTH, None)

                        response = await self._aiohttp_session.post(url=self._url, data=mpwriter, params=param, allow_redirects=False, timeout=self._timeout)
                        data = await response.text(encoding="utf-8")

                    json_data = json_loads(data)
                    if json_data[0]["code"] != 0 or json_data[0].get("value", {}).get("rspCode", 0) != 200:
                        raise ApiError(f"Error during firmware upload to {self.camera_name(channel)}: {data}", rspCode=json_data[0].get("value", {}).get("rspCode", 0))

            _LOGGER.debug("Finished uploading firmware to %s", self.camera_name(channel))
            await self.wait_untill_firmware_update_complete(channel)
        finally:
            self._updating = False
            self._sw_upload_progress[channel] = 100

    async def wait_untill_firmware_update_complete(self, channel: int | None = None) -> None:
        start_time = datetime.now()
        try:
            async with asyncio.timeout(300):
                while True:
                    start_loop_time = datetime.now()
                    # retrieve current firmware version
                    cmd = "GetDevInfo" if channel is None else "GetChnTypeInfo"
                    try:
                        async with asyncio.timeout(7):
                            await self.get_state(cmd)
                    except Exception:
                        pass

                    # compare firmware versions
                    if not isinstance(self._latest_sw_version[channel], NewSoftwareVersion):
                        _LOGGER.debug("Finished firmware update of %s", self.camera_name(channel))
                        return
                    if self.camera_sw_version_object(channel) >= self._latest_sw_version[channel]:
                        _LOGGER.debug("Finished firmware update of %s", self.camera_name(channel))
                        return

                    sleep_time = max(0, 5 - (datetime.now() - start_loop_time).total_seconds())
                    await asyncio.sleep(sleep_time)

                    # firmware update reboot normally takes about 60 seconds
                    time_diff = (datetime.now() - start_time).total_seconds()
                    self._sw_upload_progress[channel] = 60 + round(min(39 * (time_diff / 60), 39))
                    _LOGGER.debug("Waiting already %s seconds for firmware install reboot of %s", time_diff, self.camera_name(channel))

        except asyncio.TimeoutError as err:
            raise ReolinkTimeoutError("Timeout waiting on firmware update completion") from err
        finally:
            self._sw_upload_progress[channel] = 100
            self._new_devices = True  # signal for a reload after a firmware update

    async def _wait_untill_online_update_complete(self) -> None:
        start_time = datetime.now()
        try:
            async with asyncio.timeout(300):
                while True:
                    start_loop_time = datetime.now()
                    # retrieve current firmware version
                    try:
                        async with asyncio.timeout(7):
                            progress = await self.update_progress()
                    except Exception:
                        progress = False

                    # Check if done
                    if not progress:
                        time_diff = (datetime.now() - start_time).total_seconds()
                        if time_diff > 50:
                            self._sw_upload_progress[None] = 60
                            _LOGGER.debug("Finished online update of %s, rebooting now", self.nvr_name)
                            return
                        progress = int(100 * (time_diff / 50))

                    # Update the progress status
                    self._sw_upload_progress[None] = 2 + round(0.58 * progress)
                    _LOGGER.debug("Waiting for online update of %s which is at %s %%", self.nvr_name, progress)

                    sleep_time = max(0, 5 - (datetime.now() - start_loop_time).total_seconds())
                    await asyncio.sleep(sleep_time)
        except asyncio.TimeoutError as err:
            raise ReolinkTimeoutError("Timeout waiting on firmware update completion") from err

    def sw_upload_progress(self, channel: int | None = None) -> int:
        return self._sw_upload_progress.get(channel, 100)

    async def update_progress(self) -> bool | int:
        """check progress of firmware update, returns False if not in progress."""
        if not self.supported(None, "update"):
            raise NotSupportedError(f"update_progress: not supported by {self.nvr_name}")

        body = [{"cmd": "UpgradeStatus"}]

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError as err:
            raise InvalidContentTypeError(f"Update progress: {str(err)}") from err
        except NoDataError as err:
            raise NoDataError(f"Host: {self._host}:{self._port}: error obtaining update progress response") from err

        if json_data[0].get("Baichuan_fallback_succes"):
            return self.baichuan._upgrade_state

        if json_data[0]["code"] != 0:
            return False

        return json_data[0]["value"]["Status"]["Persent"]

    async def reboot(self, channel: int | None = None) -> None:
        """Reboot the camera."""
        if channel is not None:
            await self.baichuan.reboot(channel)
            return

        if not self.supported(None, "reboot"):
            raise NotSupportedError(f"Reboot: not supported by {self.nvr_name}")

        body = [{"cmd": "Reboot"}]
        try:
            json_data = await self.send(body, expected_response_type="json")

            if json_data[0]["code"] != 0 or json_data[0].get("value", {}).get("rspCode", -1) != 200:
                err_mess: dict = json_data[0]["error"]
                rspCode = json_data[0].get("value", err_mess)["rspCode"]
                detail = json_data[0].get("value", err_mess).get("detail", "")
                raise ApiError(f"Reboot: API returned error code {json_data[0]['code']}, response code {rspCode}/{detail}", rspCode=rspCode)
        except ReolinkError as err:
            _LOGGER.debug("Error trying to reboot %s over HTTP(s): %s, trying baichuan reboot instead", err, self.nvr_name)
            await self.baichuan.reboot()

    async def get_snapshot(self, channel: int, sub_channel: int | None = None, stream: Optional[str] = None) -> bytes | None:
        """Get the still image."""
        if channel not in self._stream_channels or sub_channel not in self.sub_channels(channel):
            return None

        if stream is None:
            stream = "main"

        if self.baichuan.privacy_mode(channel):
            _LOGGER.debug(
                "Host: %s:%s: can not get snapshot from channel %s while privacy mode is on",
                self._host,
                self._port,
                channel,
            )
            return None

        param: dict[str, Any] = {"cmd": "Snap", "channel": channel}

        if stream.startswith("autotrack_") or stream.startswith("telephoto_"):
            param["iLogicChannel"] = 1
            stream = stream.removeprefix("autotrack_")
            stream = stream.removeprefix("telephoto_")
        if sub_channel is not None:
            param["iLogicChannel"] = sub_channel

        if stream.startswith("snapshots_"):
            stream = stream.removeprefix("snapshots_")

        if stream not in ["main", "sub"]:
            stream = "main"

        param["snapType"] = stream

        if stream == "sub":
            height = self._enc_settings.get(channel, {}).get(f"{stream}Stream", {}).get("height")
            width = self._enc_settings.get(channel, {}).get(f"{stream}Stream", {}).get("width")
            if height is not None and width is not None:
                param["width"] = width
                param["height"] = height

        if self.baichuan_only or sub_channel is not None:
            return await self.baichuan.snapshot(**param)

        body: typings.reolink_json = [{}]
        try:
            response = await self.send(body, param, expected_response_type="image/jpeg")
        except ReolinkError as err:
            _LOGGER.debug(
                "Host: %s:%s: error getting snapshot channel %s: %s, retry using baichuan...",
                self._host,
                self._port,
                channel,
                err,
            )
            return await self.baichuan.snapshot(**param)
        if response is None or response == b"":
            _LOGGER.error(
                "Host: %s:%s: error obtaining still image response for channel %s.",
                self._host,
                self._port,
                channel,
            )
            await self.expire_session(unsubscribe=False)
            return None

        return response

    def get_flv_stream_source(self, channel: int, sub_channel: int | None = None, stream: Optional[str] = None) -> Optional[str]:
        if channel not in self._stream_channels or sub_channel not in self.sub_channels(channel):
            return None

        if stream is None:
            stream = self._stream

        if sub_channel == 1:
            stream = "ext" if stream == "main" else "mobile"

        if self._use_https:
            http_s = "https"
        else:
            http_s = "http"

        # FLV needs unencoded password
        return f"{http_s}://{self._host}:{self._port}/flv?port={self._rtmp_port}&app=bcs&stream=channel{channel}_{stream}.bcs&user={self._username}&password={self._password}"

    def get_rtmp_stream_source(self, channel: int, sub_channel: int | None = None, stream: Optional[str] = None) -> Optional[str]:
        if channel not in self._stream_channels or sub_channel not in self.sub_channels(channel):
            return None

        if stream is None:
            stream = self._stream

        if sub_channel == 1:
            stream = "ext" if stream == "main" else "mobile"

        stream_type = None
        if stream in ["sub", "autotrack_sub", "telephoto_sub", "mobile"]:
            stream_type = 1
        else:
            stream_type = 0
        if self._rtmp_auth_method == DEFAULT_RTMP_AUTH_METHOD:
            # RTMP needs unencoded password
            return (
                f"rtmp://{self._host}:{self._rtmp_port}/bcs/"
                f"channel{channel}_{stream}.bcs?channel={channel}&stream={stream_type}&user={self._username}&password={self._password}"
            )

        return f"rtmp://{self._host}:{self._rtmp_port}/bcs/channel{channel}_{stream}.bcs?channel={channel}&stream={stream_type}&token={self._token}"

    async def get_encoding(self, channel: int, stream: str = "main") -> str:
        if not self._enc_settings:
            try:
                await self.get_state(cmd="GetEnc")
            except ReolinkError:
                pass

        return self.encoding(channel, stream)

    def encoding(self, channel: int, stream: str = "main") -> str:
        encoding = self._enc_settings.get(channel, {}).get(f"{stream}Stream", {}).get("vType")
        if encoding is not None:
            return encoding
        if stream == "sub":
            return "h264"
        if self.api_version("mainEncType", channel) > 0:
            return "h265"
        return "h264"

    async def _check_rtsp_url(self, url: str, channel: int, stream: str) -> bool:
        if channel not in self._rtsp_verified:
            self._rtsp_verified[channel] = {}
        if stream not in self._rtsp_verified[channel]:
            # save the first tried URL (based on camera capabilities) in case all attempts fail
            self._rtsp_verified[channel][stream] = url

        url_clean = url.replace(f"{self._username}:{self._enc_password}@", "")

        backchannel: bool | None = None
        try:
            async with RTSPConnection(host=self._host, port=self._rtsp_port, username=self._username, password=self._password, logger=_LOGGER_RTSP) as rtsp_conn:
                if channel not in self._rtsp_backchannel:
                    # Also check if the camera supports a ONVIF audio backchannel (two way audio over RTSP)
                    try:
                        response = await rtsp_conn.send_request("DESCRIBE", url_clean, headers={"Require": "www.onvif.org/ver20/backchannel"})
                    except RTSPResponseError as err:
                        _LOGGER.debug("RTSP url '%s' did not accept the backchannel Require header, retrying without: %s", url_clean, err)
                        backchannel = False
                        response = await rtsp_conn.send_request("DESCRIBE", url_clean)
                    else:
                        backchannel = b"a=sendonly" in response.data
                else:
                    response = await rtsp_conn.send_request("DESCRIBE", url_clean)
        except RTSPError as err:
            _LOGGER.debug("Error while checking RTSP url '%s': %s", url_clean, err)
            return False

        if response.status != 200 or response.status_msg != "OK":
            _LOGGER.debug("Error while checking RTSP url '%s': status %s, message %s", url_clean, response.status, response.status_msg)
            return False

        # only store the backchannel result once the URL itself is verified to work
        if backchannel is not None:
            self._rtsp_backchannel[channel] = backchannel

        self._rtsp_verified[channel][stream] = url
        return True

    async def get_rtsp_stream_source(self, channel: int, sub_channel: int | None = None, stream: Optional[str] = None, check: bool = True) -> Optional[str]:
        if channel not in self._stream_channels or sub_channel not in self.sub_channels(channel):
            return None
        if self.supported(channel, "battery"):
            check = False

        if stream is None:
            stream = self._stream

        if stream in ["autotrack_main", "telephoto_main"]:
            stream = "autotrack"

        if channel in self._rtsp_verified and stream in self._rtsp_verified[channel]:
            return self._rtsp_verified[channel][stream]

        if check:
            _LOGGER.debug("Checking RTSP urls host %s:%s, channel %s, stream %s", self._host, self._port, channel, stream)

        if self._is_battery and not self.baichuan._wired_power:
            return None

        if self.api_version("rtsp") >= 3 and stream == "main" and channel in self._rtsp_mainStream:
            if not check:
                return self._rtsp_mainStream[channel]
            if await self._check_rtsp_url(self._rtsp_mainStream[channel], channel, stream):
                return self._rtsp_mainStream[channel]
        if self.api_version("rtsp") >= 3 and stream == "sub" and channel in self._rtsp_subStream:
            if not check:
                return self._rtsp_subStream[channel]
            if await self._check_rtsp_url(self._rtsp_subStream[channel], channel, stream):
                return self._rtsp_subStream[channel]

        channel_str = f"{channel + 1:02d}"

        if stream == "autotrack" or self.baichuan_only:
            url = f"rtsp://{self._username}:{self._enc_password}@{self._host}:{self._rtsp_port}/Preview_{channel_str}_{stream}"
            if not check:
                return url
            if await self._check_rtsp_url(url, channel, stream):
                return url

        if not self._enc_settings:
            try:
                await self.get_state(cmd="GetEnc")
            except ReolinkError:
                pass

        encoding = self._enc_settings.get(channel, {}).get(f"{stream}Stream", {}).get("vType")
        if encoding is None and stream == "main" and channel in self._rtsp_mainStream:
            if not check:
                return self._rtsp_mainStream[channel]
            if await self._check_rtsp_url(self._rtsp_mainStream[channel], channel, stream):
                return self._rtsp_mainStream[channel]

        if encoding is None and stream == "sub" and channel in self._rtsp_subStream:
            if not check:
                return self._rtsp_subStream[channel]
            if await self._check_rtsp_url(self._rtsp_subStream[channel], channel, stream):
                return self._rtsp_subStream[channel]

        if encoding is None and stream == "main":
            if self.api_version("mainEncType", channel) > 0:
                encoding = "h265"
            else:
                encoding = "h264"

        if encoding is None:
            _LOGGER.debug(
                "Host %s:%s rtsp stream: GetEnc incomplete, GetRtspUrl unavailable, falling back to h264 encoding for channel %i, Enc: %s",
                self._host,
                self._port,
                channel,
                self._enc_settings,
            )
            encoding = "h264"

        # RTSP needs encoded password
        url = f"rtsp://{self._username}:{self._enc_password}@{self._host}:{self._rtsp_port}/{encoding}Preview_{channel_str}_{stream}"
        if not check:
            return url
        if await self._check_rtsp_url(url, channel, stream):
            return url

        encoding = "h265" if encoding == "h264" else "h264"
        url = f"rtsp://{self._username}:{self._enc_password}@{self._host}:{self._rtsp_port}/{encoding}Preview_{channel_str}_{stream}"
        if await self._check_rtsp_url(url, channel, stream):
            return url

        url = f"rtsp://{self._username}:{self._enc_password}@{self._host}:{self._rtsp_port}/Preview_{channel_str}_{stream}"
        if await self._check_rtsp_url(url, channel, stream):
            return url

        # return the first tried URL (based on camera capabilities as above)
        _LOGGER.warning("Host %s:%s, could not verify a working RTSP url for channel %s, stream %s", self._host, self._port, channel, stream)
        return self._rtsp_verified[channel][stream]

    async def get_stream_source(self, channel: int, sub_channel: int | None = None, stream: Optional[str] = None, check: bool = True) -> Optional[str]:
        """Return the stream source url."""
        try:
            await self.login()
        except LoginPrivacyModeError:
            pass
        except LoginError:
            return None

        if stream is None:
            stream = self._stream

        if stream not in ["main", "sub", "ext", "autotrack_sub", "autotrack_main", "telephoto_sub", "telephoto_main"]:
            return None

        no_rtsp = stream == "ext" or sub_channel == 1
        if (self.protocol == "rtmp" or (no_rtsp and not self.supported(None, "FLV"))) and not self.baichuan_only:
            return self.get_rtmp_stream_source(channel, sub_channel, stream)
        if (self.protocol == "flv" or no_rtsp or stream in ["autotrack_sub", "telephoto_sub"]) and not self.baichuan_only:
            return self.get_flv_stream_source(channel, sub_channel, stream)
        if self.protocol == "rtsp" or self.baichuan_only:
            return await self.get_rtsp_stream_source(channel, sub_channel, stream, check)
        return None

    async def get_vod_source(
        self,
        channel: int,
        filename: str,
        stream: Optional[str] = None,
        request_type: VodRequestType = VodRequestType.FLV,
    ) -> tuple[str, str]:
        """Return the VOD source url."""
        if channel not in self._stream_channels:
            raise InvalidParameterError(f"get_vod_source: no camera connected to channel '{channel}'")

        # Since no request is made, make sure we are logged in.
        await self.login()

        if stream is None:
            stream = self._stream

        if self._is_nvr and request_type in [VodRequestType.RTMP]:
            _LOGGER.warning("get_vod_source: NVRs do not yet support '%s' vod requests, using FLV instead", request_type.value)
            request_type = VodRequestType.FLV

        if stream == "sub":
            stream_type = 1
        elif stream in {"autotrack_sub", "telephoto_sub"}:
            stream_type = 3
        elif stream in {"autotrack_main", "telephoto_main"}:
            stream_type = 2
        else:
            stream_type = 0

        if request_type in [VodRequestType.FLV, VodRequestType.RTMP]:
            mime = "application/x-mpegURL"
            # Looks like it only works with login/password method, not with token
            # RTMP and FLV need unencoded password
            credentials = f"&user={self._username}&password={self._password}"
        else:
            mime = "video/mp4"
            credentials = f"&token={self._token}"

        if request_type == VodRequestType.NVR_DOWNLOAD:
            # prepare the file for downloading and overwrite the new filename
            start_time, end_time = filename.split("_", 1)
            filename = await self._generate_NVR_download_vod(start_time, end_time, channel, stream)

        if request_type == VodRequestType.RTMP:
            # RTMP port needs to be enabled for playback to work
            if self._rtmp_enabled is None:
                await self.get_state("GetNetPort")
            if self._rtmp_enabled is False:
                await self.set_net_port(enable_rtmp=True)

            url = f"rtmp://{self._host}:{self._rtmp_port}/vod/{filename.replace('/', '%20')}?channel={channel}&stream={stream_type}"
        elif request_type == VodRequestType.FLV:
            if self._use_https:
                http_s = "https"
            else:
                http_s = "http"

            # seek = start x seconds into the file
            url = f"{http_s}://{self._host}:{self._port}/flv?port={self._rtmp_port}&app=bcs&stream=playback.bcs&channel={channel}&type={stream_type}&start={filename}&seek=0"
        elif request_type in {VodRequestType.PLAYBACK, VodRequestType.DOWNLOAD, VodRequestType.NVR_DOWNLOAD}:
            start_time = ""
            time_start = ""
            match = re.match(r".*Rec(\w{3})(?:_|_DST)(\d{8})_(\d{6})_.*", filename)
            if match is not None:
                time_start = f"{match.group(2)}{match.group(3)}"
                start_time = f"&start={time_start}"
            cmd = request_type.value
            if request_type == VodRequestType.NVR_DOWNLOAD:
                cmd = VodRequestType.DOWNLOAD.value

            url = f"{self._url}?cmd={cmd}&source={filename.replace(' ', '%20')}&output=ha_playback_{time_start}.mp4{start_time}"
        else:
            raise InvalidParameterError(f"get_vod_source: unsupported request_type '{request_type.value}'")

        return (mime, f"{url}{credentials}")

    async def _generate_NVR_download_vod(
        self,
        start_time: str,
        end_time: str,
        channel: int,
        stream: str,
    ) -> str:
        start = datetime_to_reolink_time(start_time)
        end = datetime_to_reolink_time(end_time)
        iLogicChannel = 0
        if stream.startswith("autotrack_") or stream.startswith("telephoto_"):
            iLogicChannel = 1
            stream = stream.removeprefix("autotrack_")
            stream = stream.removeprefix("telephoto_")

        body = [
            {
                "cmd": "NvrDownload",
                "action": 1,
                "param": {
                    "NvrDownload": {
                        "channel": channel,
                        "iLogicChannel": iLogicChannel,
                        "streamType": stream,
                        "StartTime": start,
                        "EndTime": end,
                    }
                },
            }
        ]

        try:
            json_data = await self.send(body, expected_response_type="json")
        except InvalidContentTypeError as err:
            raise InvalidContentTypeError(f"Request NvrDownload error: {str(err)}") from err
        except NoDataError as err:
            raise NoDataError(f"Request NvrDownload error: {str(err)}") from err

        if json_data[0].get("code") != 0:
            raise ApiError(f"Host: {self._host}:{self._port}: Request NvrDownload: API returned error code {json_data[0].get('code', -1)}, response: {json_data}")

        max_filesize = 0
        filename = ""
        for file in json_data[0]["value"]["fileList"]:
            filesize = int(file["fileSize"])
            if filesize > max_filesize:
                max_filesize = filesize
                filename = file["fileName"]

        _LOGGER.debug("NVR prepared file %s", filename)

        return filename

    async def download_vod(
        self,
        filename: str,
        wanted_filename: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        channel: Optional[int] = None,
        stream: Optional[str] = None,
    ) -> typings.VOD_download:
        if wanted_filename is None:
            wanted_filename = filename.replace("/", "_")

        body: typings.reolink_json
        if self.is_nvr:
            # NVRs require a additional NvrDownload command to prepare the file for download
            if start_time is None or end_time is None or channel is None or stream is None:
                raise InvalidParameterError("download_vod: for a NVR 'start_time', 'end_time', 'channel' and 'stream' parameters are required")

            filename = await self._generate_NVR_download_vod(start_time, end_time, channel, stream)

        param: dict[str, Any] = {"cmd": "Download", "source": filename, "output": wanted_filename}
        body = [{}]
        response = await self.send(body, param, expected_response_type="application/octet-stream")

        if response.content_length is None:
            response.release()
            raise UnexpectedDataError(f"Host {self._host}:{self._port}: Download VOD: no 'content_length' in the response")
        if response.content_disposition is None or response.content_disposition.filename is None:
            response.release()
            raise UnexpectedDataError(f"Host {self._host}:{self._port}: Download VOD: no 'content_disposition.filename' in the response")

        return typings.VOD_download(response.content_length, response.content_disposition.filename, response.content, response.release, response.headers.get("ETag"))

    def ensure_channel_uid_unique(self) -> None:
        """Make sure the channel UIDs are all unique."""
        rev_channel_uids: dict[str, set[int]] = {}
        for key, value in self._uid.items():
            if key is None:
                continue
            rev_channel_uids.setdefault(value, set()).add(key)
        duplicate_uids = [values for key, values in rev_channel_uids.items() if len(values) > 1]
        for duplicate in duplicate_uids:
            for ch in duplicate:
                self._uid[ch] = f"{self._uid[ch]}_{ch}"

    def map_host_json_response(self, json_data: typings.reolink_json) -> None:
        """Map the JSON objects to internal cache-objects."""
        for data in json_data:
            try:
                if data["code"] == 1:  # Error, like "ability error"
                    if not data.get("Baichuan_fallback_succes") and not self.baichuan_only:
                        _LOGGER.debug("Host %s:%s received response error code: %s", self._host, self._port, data)
                    continue

                if data["cmd"] == "GetChannelstatus":
                    cur_status = data["value"]["status"]

                    if not self._GetChannelStatus_present and (self._num_channels == 0 or len(self._channels) == 0):
                        self._channels.clear()
                        self._is_doorbell.clear()

                        self._num_channels = data["value"]["count"]
                        if self._num_channels > 0:
                            # Not all Reolink devices respond with "name" attribute.
                            if "name" in cur_status[0]:
                                self._GetChannelStatus_has_name = True
                            else:
                                self._GetChannelStatus_has_name = False

                            for ch_info in cur_status:
                                if ch_info["online"] == 1:
                                    cur_channel = ch_info["channel"]

                                    if "typeInfo" in ch_info:  # Not all Reolink devices respond with "typeInfo" attribute.
                                        self._model[cur_channel] = ch_info["typeInfo"]
                                        self._is_doorbell[cur_channel] = "Doorbell" in self._model[cur_channel]

                                    if "uid" in ch_info and ch_info["uid"] != "":
                                        self._uid[cur_channel] = ch_info["uid"]

                                    self._channels.append(cur_channel)

                            self.ensure_channel_uid_unique()

                    for ch_info in cur_status:
                        cur_channel = ch_info["channel"]
                        online = ch_info["online"] == 1
                        self._channel_online[cur_channel] = online
                        if online:
                            if "name" in ch_info and ch_info["name"] not in ["0", "1"]:
                                self._name[cur_channel] = ch_info["name"]
                            if "sleep" in ch_info:
                                self._sleep[cur_channel] = ch_info["sleep"] == 1

                    if not self._GetChannelStatus_present:
                        self._GetChannelStatus_present = True

                    if not self._startup:
                        # check for new devices
                        if data["value"]["count"] != self._num_channels:
                            _LOGGER.info(
                                "New Reolink device discovered connected to %s, number of channels now %s and was %s",
                                self.nvr_name,
                                data["value"]["count"],
                                self._num_channels,
                            )
                            self._new_devices = True
                        for ch_info in cur_status:
                            if ch_info["online"] == 1:
                                cur_channel = ch_info["channel"]
                                if cur_channel in self._other_brand_channels:
                                    continue
                                if cur_channel not in self._channels:
                                    _LOGGER.info(
                                        "New Reolink device discovered connected to %s, new channel %s",
                                        self.nvr_name,
                                        cur_channel,
                                    )
                                    self._new_devices = True
                                    break
                                if "uid" in ch_info and ch_info["uid"] != "":
                                    if not self.camera_uid(cur_channel).startswith(ch_info["uid"]):
                                        _LOGGER.info(
                                            "New Reolink device discovered connected to %s, new UID %s",
                                            self.nvr_name,
                                            ch_info["uid"],
                                        )
                                        self._new_devices = True
                                        break
                                if "typeInfo" in ch_info:  # Not all Reolink devices respond with "typeInfo" attribute.
                                    if self.camera_model(cur_channel) != ch_info["typeInfo"]:
                                        _LOGGER.info(
                                            "New Reolink device discovered connected to %s, new model %s",
                                            self.nvr_name,
                                            ch_info["typeInfo"],
                                        )
                                        self._new_devices = True
                                        break

                    break

            except Exception as err:  # pylint: disable=bare-except
                _LOGGER.error(
                    "Host %s:%s failed mapping JSON data: %s, traceback:\n%s\n",
                    self._host,
                    self._port,
                    str(err),
                    traceback.format_exc(),
                )
                continue

        for data in json_data:
            try:
                if data["code"] == 1:  # Error, like "ability error"
                    continue

                if data["cmd"] == "GetDevInfo":
                    dev_info = data["value"]["DevInfo"]
                    self._is_nvr = dev_info.get("exactType", "IPC") in ["NVR", "WIFI_NVR", "HOMEHUB"]
                    self._is_nvr = self._is_nvr or dev_info.get("type", "IPC") in ["NVR", "WIFI_NVR", "HOMEHUB"]
                    self._is_hub = dev_info.get("exactType", "IPC") == "HOMEHUB" or dev_info.get("type", "IPC") == "HOMEHUB"
                    self._serial[None] = dev_info["serial"]
                    self._name[None] = dev_info["name"]
                    self._model[None] = dev_info["model"]
                    self._item_number[None] = dev_info.get("itemNo")
                    self._hw_version[None] = dev_info["hardVer"]
                    self._sw_version[None] = dev_info["firmVer"]
                    if self._sw_version[None] is not None:
                        self._sw_version_object[None] = SoftwareVersion(self._sw_version[None])

                    # In case the "GetChannelStatus" command not supported by the device.
                    if not self._GetChannelStatus_present and self._num_channels == 0:
                        self._channels.clear()

                        self._num_channels = dev_info["channelNum"]

                        if self._is_nvr:
                            _LOGGER.warning(
                                "Your %s NVR doesn't support the 'Getchannelstatus' command. "
                                "Probably you need to update your firmware.\n"
                                "No way to recognize active channels, all %s channels will be considered 'active' as a result",
                                self.nvr_name,
                                self._num_channels,
                            )

                        if self._num_channels > 0:
                            for ch in range(self._num_channels):
                                self._channels.append(ch)
                                if ch not in self._model and self.model != UNKNOWN:
                                    self._model[ch] = self.model
                                    self._is_doorbell[ch] = "Doorbell" in self.model

                elif data["cmd"] == "GetHddInfo":
                    self._hdd_info = data["value"]["HddInfo"]

                elif data["cmd"] == "GetLocalLink":
                    self._local_link = data["value"]
                    self._mac_address = data["value"]["LocalLink"]["mac"]

                elif data["cmd"] == "GetWifiSignal":
                    self._wifi_signal[None] = -85 + 10 * data["value"]["wifiSignal"]

                elif data["cmd"] == "GetPerformance":
                    self._performance = data["value"]["Performance"]

                elif data["cmd"] == "GetStateLight":
                    self._state_light = data["value"]["stateLight"]

                elif data["cmd"] == "GetNetPort":
                    self._netport_settings = data["value"]
                    net_port = data["value"]["NetPort"]
                    self._rtsp_port = net_port.get("rtspPort", 554)
                    self._rtmp_port = net_port.get("rtmpPort", 1935)
                    self._onvif_port = net_port.get("onvifPort", 8000)
                    self._rtsp_enabled = net_port.get("rtspEnable", 1) == 1
                    self._rtmp_enabled = net_port.get("rtmpEnable", 1) == 1
                    self._onvif_enabled = net_port.get("onvifEnable", 1) == 1
                    self._subscribe_url = f"http://{self._host}:{self._onvif_port}/onvif/event_service"
                    if "mediaPort" in net_port:
                        self.baichuan.port = net_port["mediaPort"]

                elif data["cmd"] == "GetP2p":
                    self._uid[None] = data["value"]["P2p"]["uid"]

                elif data["cmd"] == "GetUser":
                    self._users = data["value"]["User"]

                elif data["cmd"] == "GetNtp":
                    self._ntp_settings = data["value"]

                elif data["cmd"] == "GetTime":
                    time_diffrence = (datetime.now() - reolink_time_to_datetime(data["value"]["Time"])).total_seconds()
                    if abs(time_diffrence) < 10:
                        time_diffrence = 0
                    self._host_time_difference = time_diffrence
                    self._time_settings = data["value"]

                elif data["cmd"] == "GetPushCfg":
                    self._push_config = data["value"]

                elif data["cmd"] == "GetAbility":
                    self._abilities = data["value"]["Ability"]

            except Exception as err:  # pylint: disable=bare-except
                _LOGGER.error(
                    "Host %s:%s failed mapping JSON data: %s, traceback:\n%s\n",
                    self._host,
                    self._port,
                    str(err),
                    traceback.format_exc(),
                )
                continue

    def map_channels_json_response(self, json_data: typings.reolink_json, channels: list[int], chime_ids: list[int] | None = None) -> None:
        if len(json_data) != len(channels):
            raise UnexpectedDataError(
                f"Host {self._host}:{self._port} error mapping response to channels, received {len(json_data)} responses while requesting {len(channels)} responses",
            )

        if not chime_ids:
            chime_ids = [-1] * len(channels)
        elif len(channels) != len(chime_ids):
            raise UnexpectedDataError(
                f"Host {self._host}:{self._port} error mapping response to channels, channel length {len(channels)} != chime id length {len(chime_ids)}",
            )

        for data, channel, chime_id in zip(json_data, channels, chime_ids):
            if channel == -1:
                self.map_host_json_response([data])
                continue

            self.map_channel_json_response([data], channel, chime_id)

    def map_channel_json_response(self, json_data: typings.reolink_json, channel: int, chime_id: int = -1) -> None:
        """Map the JSON objects to internal cache-objects."""
        response_channel = channel
        for data in json_data:
            try:
                if data["code"] == 1:  # Error, like "ability error"
                    if not data.get("Baichuan_fallback_succes") and not self.baichuan_only:
                        _LOGGER.debug("Host %s:%s received response error code: %s", self._host, self._port, data)
                    continue

                if data["cmd"] == "GetChnTypeInfo":
                    self._GetChnTypeInfo_present = True
                    self._channel_online_check[channel] = True
                    if data["value"]["typeInfo"] != "":
                        self._model[channel] = data["value"]["typeInfo"]
                    self._is_doorbell[channel] = "Doorbell" in self._model.get(channel, "")
                    if data["value"].get("firmVer", "") != "":
                        self._sw_version[channel] = data["value"]["firmVer"]
                        if self._sw_version[channel] is not None:
                            try:
                                self._sw_version_object[channel] = SoftwareVersion(self._sw_version[channel])
                            except UnexpectedDataError as err:
                                _LOGGER.debug("Reolink %s: %s", self.camera_name(channel), err)
                    if data["value"].get("boardInfo", "") != "":
                        self._hw_version[channel] = data["value"]["boardInfo"]

                if data["cmd"] == "GetEvents":
                    response_channel = data["value"]["channel"]
                    if response_channel != channel:
                        _LOGGER.error("Host %s:%s: GetEvents response channel %s does not equal requested channel %s", self._host, self._port, response_channel, channel)
                        continue
                    if "ai" in data["value"]:
                        self._ai_detection_states.setdefault((channel, None), {})
                        # ai_detect = self.baichuan._ai_detect.setdefault((channel, None), {})
                        for key, value in data["value"]["ai"].items():
                            if isinstance(value, list):  # smart AI
                                # The state can hang for at least crossline on the
                                # Elite Floodlight WiFi, IPC_NT18NA68MPW, v3.2.0.6530_2606232191, relaying on Baichuan only
                                continue
                                # for item in value:
                                #    location = item.get("index")
                                #    if item.get("enable") != 1 or item.get("support") != 1 or location is None:
                                #        continue
                                #    ai_type_set = set(AI_DETECT_MAP).intersection(item)
                                #    for ai_type in ai_type_set:
                                #        ai_detect.setdefault(key, {}).setdefault(location, {})[AI_DETECT_MAP[ai_type]] = item[ai_type] == 1
                                # continue
                            supported: bool = value.get("support", 0) == 1
                            if not supported:
                                continue
                            self._ai_detection_states[(channel, None)][key] = value.get("alarm_state", 0) == 1
                        if "other" in data["value"]["ai"]:  # Battery cams use PIR detection with the "other" item
                            if data["value"]["ai"]["other"].get("support", 0) == 1:
                                self._motion_detection_states[(channel, None)] = data["value"]["ai"]["other"]["alarm_state"] == 1
                    if "md" in data["value"]:
                        if data["value"]["md"].get("support", 1) == 1:  # Battery cams use PIR detection with the "other" item
                            self._motion_detection_states[(channel, None)] = data["value"]["md"]["alarm_state"] == 1
                    if "visitor" in data["value"]:
                        value = data["value"]["visitor"]
                        supported = value.get("support", 0) == 1
                        self._visitor_states[channel] = supported and value.get("alarm_state", 0) == 1
                        self._is_doorbell[channel] = supported

                elif data["cmd"] == "GetMdState":
                    self._motion_detection_states[(channel, None)] = data["value"]["state"] == 1

                elif data["cmd"] == "GetAlarm":
                    self._md_alarm_settings[channel] = data["value"]["Alarm"]

                elif data["cmd"] == "GetMdAlarm":
                    self._md_alarm_settings[channel] = data["value"]["MdAlarm"]

                elif data["cmd"] == "GetAiAlarm":
                    ai_type = data["value"]["AiAlarm"]["ai_type"]
                    self._ai_alarm_settings.setdefault(channel, {})[ai_type] = data["value"]["AiAlarm"]

                elif data["cmd"] == "GetAiState":
                    self._ai_detection_states.setdefault((channel, None), {})
                    response_channel = data["value"].get("channel", channel)
                    if response_channel != channel:
                        _LOGGER.error("Host %s:%s: GetAiState response channel %s does not equal requested channel %s", self._host, self._port, response_channel, channel)
                        continue

                    for key, value in data["value"].items():
                        if key == "channel":
                            continue

                        if isinstance(value, int):  # compatibility with firmware < 3.0.0-494
                            self._ai_detection_states[(channel, None)][key] = value == 1
                        else:
                            # from firmware 3.0.0.0-494 there is a new json structure:
                            # [
                            #     {
                            #         "cmd" : "GetAiState",
                            #         "code" : 0,
                            #         "value" : {
                            #             "channel" : 0,
                            #             "face" : {
                            #                 "alarm_state" : 0,
                            #                 "support" : 0
                            #             },
                            #             "people" : {
                            #                 "alarm_state" : 0,
                            #                 "support" : 1
                            #             },
                            #             "vehicle" : {
                            #                 "alarm_state" : 0,
                            #                 "support" : 1
                            #             }
                            #         }
                            #     }
                            # ]
                            supported = value.get("support", 0) == 1
                            if not supported:
                                continue
                            self._ai_detection_states[(channel, None)][key] = value.get("alarm_state", 0) == 1

                elif data["cmd"] == "GetOsd":
                    response_channel = data["value"]["Osd"]["channel"]
                    self._osd_settings[channel] = data["value"]
                    if not self._GetChannelStatus_present or not self._GetChannelStatus_has_name:
                        self._name[channel] = data["value"]["Osd"]["osdChannel"]["name"]

                elif data["cmd"] == "GetFtp":
                    self._ftp_settings[channel] = data["value"]["Ftp"]

                elif data["cmd"] == "GetFtpV20":
                    self._ftp_settings[channel] = data["value"]["Ftp"]

                elif data["cmd"] == "GetPush":
                    self._push_settings[channel] = data["value"]["Push"]

                elif data["cmd"] == "GetPushV20":
                    self._push_settings[channel] = data["value"]["Push"]

                elif data["cmd"] == "GetWebHook":
                    self._webhook_settings[channel] = data["value"]

                elif data["cmd"] == "GetEnc":
                    # GetEnc returns incorrect channel for DUO camera
                    # response_channel = data["value"]["Enc"]["channel"]
                    self._enc_settings[channel] = data["value"]["Enc"]
                    if "range" in data:
                        self._enc_range[channel] = data["range"]["Enc"]

                elif data["cmd"] == "GetRtspUrl":
                    response_channel = data["value"]["rtspUrl"]["channel"]
                    mainStream = data["value"]["rtspUrl"]["mainStream"]
                    subStream = data["value"]["rtspUrl"]["subStream"]
                    self._rtsp_mainStream[channel] = mainStream.replace("rtsp://", f"rtsp://{self._username}:{self._enc_password}@")
                    self._rtsp_subStream[channel] = subStream.replace("rtsp://", f"rtsp://{self._username}:{self._enc_password}@")

                elif data["cmd"] == "GetEmail":
                    self._email_settings[channel] = data["value"]["Email"]

                elif data["cmd"] == "GetEmailV20":
                    self._email_settings[channel] = data["value"]["Email"]

                elif data["cmd"] == "GetBuzzerAlarmV20":
                    self._buzzer_settings[channel] = data["value"]

                elif data["cmd"] == "GetIsp":
                    response_channel = data["value"]["Isp"]["channel"]
                    self._isp_settings[channel] = data["value"]["Isp"]

                elif data["cmd"] == "GetImage":
                    self._image_settings[channel] = data["value"]

                elif data["cmd"] == "GetIrLights":
                    self._ir_settings[channel] = data["value"]["IrLights"]

                elif data["cmd"] == "GetPowerLed":
                    # GetPowerLed returns incorrect channel
                    # response_channel = data["value"]["PowerLed"]["channel"]
                    self._status_led_settings[channel] = data["value"]["PowerLed"]
                    if "range" in data:
                        self._status_led_range[channel] = data["range"]["PowerLed"]

                elif data["cmd"] == "GetWhiteLed":
                    value = data["value"]["WhiteLed"]
                    response_channel = value["channel"]
                    self._whiteled_settings.setdefault(channel, {}).update(value)

                elif data["cmd"] == "GetBatteryInfo":
                    self._battery[channel] = data["value"]["Battery"]

                elif data["cmd"] == "GetPirInfo":
                    self._pir[channel] = data["value"]["pirInfo"]

                elif data["cmd"] == "GetMask":
                    self._privacy_mask.setdefault(channel, {})[None] = data["value"]["Mask"]

                elif data["cmd"] == "GetRec":
                    self._recording_settings.setdefault(channel, {}).update(data["value"]["Rec"])
                    if "range" in data:
                        self._recording_range[channel] = data["range"]["Rec"]

                elif data["cmd"] == "GetRecV20":
                    self._recording_settings.setdefault(channel, {}).update(data["value"]["Rec"])
                    if "range" in data:
                        self._recording_range[channel] = data["range"]["Rec"]

                elif data["cmd"] == "GetManualRec":
                    self._manual_record_settings[channel] = data["value"]["Rec"]

                elif data["cmd"] == "GetPtzPreset":
                    presets: dict[str, int] = {}
                    for preset in data["value"]["PtzPreset"]:
                        if int(preset["enable"]) == 1:
                            preset_name = preset["name"]
                            preset_id = int(preset["id"])
                            presets[preset_name] = preset_id
                    self._ptz_presets.setdefault(channel, {})[None] = presets

                elif data["cmd"] == "GetPtzPatrol":
                    self._ptz_patrol_settings[channel] = data["value"]
                    patrols: dict[str, int] = {}
                    for patrol in data["value"]["PtzPatrol"]:
                        if int(patrol["enable"]) == 1:
                            patrol_name = patrol.get("name", f"patrol {patrol['id']}")
                            patrol_id = int(patrol["id"])
                            patrols[patrol_name] = patrol_id
                    self._ptz_patrols.setdefault(channel, {})[None] = patrols

                elif data["cmd"] == "GetPtzGuard":
                    self._ptz_guard_settings.setdefault(channel, {})[None] = data["value"]["PtzGuard"]

                elif data["cmd"] == "GetPtzCurPos":
                    self._ptz_position.setdefault(channel, {})[None] = data["value"].get("PtzCurPos", {})

                elif data["cmd"] == "GetAiCfg":
                    self._auto_track_settings[channel] = data["value"]
                    if "range" in data:
                        self._auto_track_range[channel] = data["range"]

                elif data["cmd"] == "GetPtzTraceSection":
                    self._auto_track_limits[channel] = data["value"]["PtzTraceSection"]

                elif data["cmd"] == "GetAudioCfg":
                    value = data["value"]["AudioCfg"]
                    self._audio_settings.setdefault(channel, {}).update(value)

                elif data["cmd"] == "GetDeviceAudioCfg":
                    self._hub_audio_settings[channel] = data["value"]

                elif data["cmd"] == "GetAudioAlarm":
                    self._audio_alarm_settings[channel] = data["value"]["Audio"]

                elif data["cmd"] == "GetAudioAlarmV20":
                    self._audio_alarm_settings[channel] = data["value"]["Audio"]

                elif data["cmd"] == "GetAudioFileList":
                    self._audio_file_list[channel] = data["value"]["AudioFileList"]

                elif data["cmd"] in {"GetDingDongList", "GetDingDongCfg", "DingDongOpt"}:
                    self.map_chime_json_response(data, channel, chime_id)

                elif data["cmd"] == "GetAutoReply":
                    self._auto_reply_settings[channel] = data["value"]["AutoReply"]

                elif data["cmd"] == "GetAutoFocus":
                    self._auto_focus_settings[channel] = data["value"]["AutoFocus"]

                elif data["cmd"] == "Get3DPos":
                    self._ptz_3d_zoom_range[channel] = data["value"]["3d_pos"]

                elif data["cmd"] == "GetZoomFocus":
                    zoom = self._zoom_focus_settings.setdefault(channel, {}).setdefault("zoom", {})
                    focus = self._zoom_focus_settings[channel].setdefault("focus", {})
                    val = data["value"]["ZoomFocus"]
                    zoom.update(val["zoom"])
                    focus.update(val["focus"])
                    if "range" in data:
                        val = data["range"]["ZoomFocus"]
                        focus.update(val["focus"]["pos"])
                        zoom.update(val["zoom"]["pos"])

            except Exception as err:
                _LOGGER.error(
                    "Host %s:%s (channel %s) failed mapping JSON data: %s, traceback:\n%s\n",
                    self._host,
                    self._port,
                    channel,
                    str(err),
                    traceback.format_exc(),
                )
                continue
            if response_channel != channel:
                _LOGGER.error("Host %s:%s: command %s response channel %s does not equal requested channel %s", self._host, self._port, data["cmd"], response_channel, channel)

    def map_chime_json_response(self, data: dict[str, Any], channel: int | None = None, chime_id: int = -1) -> None:
        """Map the JSON objects to internal cache-objects for the chime."""
        if data["cmd"] == "GetDingDongList":
            self._GetDingDong_present[channel] = True
            id_list = []
            for dev in data["value"]["DingDongList"].get("pairedlist", {}):
                chime_id = dev["deviceId"]
                id_list.append(chime_id)
                if chime_id not in self._chime_list:
                    self._chime_list[chime_id] = Chime(
                        host=self,
                        dev_id=chime_id,
                        channel=channel,
                    )
                    if not self._startup:
                        _LOGGER.info(
                            "New Reolink chime discovered connected to %s, new chime ID %s",
                            self.nvr_name,
                            chime_id,
                        )
                        self._new_devices = True
                chime = self._chime_list[chime_id]
                if dev.get("deviceName"):
                    chime.name = dev["deviceName"]
                chime.connect_state = dev["netState"]

            for dev_id, chime in self._chime_list.items():
                if chime.channel == channel and dev_id not in id_list:
                    chime.connect_state = -1

        elif data["cmd"] == "GetDingDongCfg":
            self._GetDingDong_present[channel] = True
            for dev in data["value"]["DingDongCfg"]["pairedlist"]:
                chime_id = dev["ringId"]
                if chime_id < 0:
                    return
                if chime_id not in self._chime_list:
                    self._chime_list[chime_id] = Chime(
                        host=self,
                        dev_id=chime_id,
                        channel=channel,
                    )
                    if not self._startup:
                        _LOGGER.info(
                            "New Reolink chime discovered connected to %s, new chime ID %s",
                            self.nvr_name,
                            chime_id,
                        )
                        self._new_devices = True
                chime = self._chime_list[chime_id]
                if "ringName" in dev:
                    chime.name = dev["ringName"]
                if "version" in dev:
                    chime.sw_version = dev["version"]
                if "type" in dev:
                    chime.event_info = dev["type"]
                    chime.update_enums()

        elif data["cmd"] == "DingDongOpt":
            if chime_id not in self._chime_list:
                return
            chime = self._chime_list[chime_id]
            value = data["value"]["DingDong"]
            if value.get("name"):
                chime.name = value["name"]
            chime.led_state = value["ledState"] == 1
            chime.volume = value["volLevel"]

    async def set_net_port(
        self,
        enable_onvif: bool | None = None,
        enable_rtmp: bool | None = None,
        enable_rtsp: bool | None = None,
    ) -> None:
        """Set Network Port parameters on the host (NVR or camera)."""
        if self._netport_settings is None:
            await self.get_state("GetNetPort")

        if self._netport_settings is None:
            if enable_onvif is not None:
                await self.baichuan.set_port_enabled(PortType.onvif, enable_onvif)
            if enable_rtmp is not None:
                await self.baichuan.set_port_enabled(PortType.rtmp, enable_rtmp)
            if enable_rtsp is not None:
                await self.baichuan.set_port_enabled(PortType.rtsp, enable_rtsp)
            return

        body: typings.reolink_json = [{"cmd": "SetNetPort", "param": self._netport_settings}]

        if enable_onvif is not None:
            body[0]["param"]["NetPort"]["onvifEnable"] = 1 if enable_onvif else 0
        if enable_rtmp is not None:
            body[0]["param"]["NetPort"]["rtmpEnable"] = 1 if enable_rtmp else 0
        if enable_rtsp is not None:
            body[0]["param"]["NetPort"]["rtspEnable"] = 1 if enable_rtsp else 0

        await self.send_setting(body)
        await self.expire_session()  # When changing network port settings, tokens are invalidated.

    async def set_time(self, dateFmt=None, hours24=None, tzOffset=None) -> None:
        """Set time on the host (NVR or camera).
        Arguments:
        dateFmt (string) Format of the date in the OSD timestamp
        hours24 (boolean) True selects 24h format, False selects 12h format
        tzoffset (int) Timezone offset versus UTC in seconds

        Always get current time first"""
        await self.get_state("GetTime")
        if self._time_settings is None:
            raise NotSupportedError(f"set_time: failed to retrieve current time settings from {self._host}:{self._port}")

        body: typings.reolink_json = [{"cmd": "SetTime", "action": 0, "param": self._time_settings}]

        if dateFmt is not None:
            if dateFmt in ["DD/MM/YYYY", "MM/DD/YYYY", "YYYY/MM/DD"]:
                body[0]["param"]["Time"]["timeFmt"] = dateFmt
            else:
                raise InvalidParameterError(f"set_time: date format {dateFmt} not in ['DD/MM/YYYY', 'MM/DD/YYYY', 'YYYY/MM/DD']")

        if hours24 is not None:
            if hours24:
                body[0]["param"]["Time"]["hourFmt"] = 0
            else:
                body[0]["param"]["Time"]["hourFmt"] = 1

        if tzOffset is not None:
            if not isinstance(tzOffset, int):
                raise InvalidParameterError(f"set_time: time zone offset {tzOffset} is not integer")
            if tzOffset < -43200 or tzOffset > 50400:
                raise InvalidParameterError(f"set_time: time zone offset {tzOffset} not in range -43200..50400")
            body[0]["param"]["Time"]["timeZone"] = tzOffset

        await self.send_setting(body)

    async def set_ntp(self, enable: bool | None = None, server: str | None = None, port: int | None = None, interval: int | None = None) -> None:
        """
        Set NTP parameters on the host (NVR or camera).
        Arguments:
        enable (boolean) Enable synchronization
        server (string) Name or IP-Address of time server (or pool)
        port (int) Port number in range of (1..65535)
        interval (int) Interval of synchronization in minutes in range of (60-65535)
        """
        if self._ntp_settings is None:
            await self.get_state("GetNtp")

        if self._ntp_settings is None:
            raise NotSupportedError(f"set_ntp: failed to retrieve current NTP settings from {self._host}:{self._port}")

        body: typings.reolink_json = [{"cmd": "SetNtp", "action": 0, "param": self._ntp_settings}]

        if enable is not None:
            if enable:
                body[0]["param"]["Ntp"]["enable"] = 1
            else:
                body[0]["param"]["Ntp"]["enable"] = 0

        if server is not None:
            body[0]["param"]["Ntp"]["server"] = server

        if port is not None:
            if not isinstance(port, int):
                raise InvalidParameterError(f"set_ntp: Invalid NTP port {port} specified, type is not integer")
            if port < 1 or port > 65535:
                raise InvalidParameterError(f"set_ntp: Invalid NTP port {port} specified, out of valid range 1...65535")
            body[0]["param"]["Ntp"]["port"] = port

        if interval is not None:
            if not isinstance(interval, int):
                raise InvalidParameterError(f"set_ntp: Invalid NTP interval {interval} specified, type is not integer")
            if interval < 60 or interval > 65535:
                raise InvalidParameterError(f"set_ntp: Invalid NTP interval {interval} specified, out of valid range 60...65535")
            body[0]["param"]["Ntp"]["interval"] = interval

        await self.send_setting(body)

    async def sync_ntp(self) -> None:
        """Sync date and time on the host via NTP now."""
        if self._ntp_settings is None:
            await self.get_state("GetNtp")

        if self._ntp_settings is None:
            raise NotSupportedError(f"set_ntp: failed to retrieve current NTP settings from {self._host}:{self._port}")

        body: typings.reolink_json = [{"cmd": "SetNtp", "action": 0, "param": self._ntp_settings}]
        body[0]["param"]["Ntp"]["interval"] = 0

        await self.send_setting(body)

    async def set_state_light(self, enable: bool) -> None:
        """Set the state light of the NVR/Hub."""
        if not self.supported(None, "state_light"):
            raise NotSupportedError(f"set_state_light: not supported by {self.nvr_name}")

        body: typings.reolink_json = [{"cmd": "SetStateLight", "param": {"stateLight": {"enable": 1 if enable else 0}}}]
        await self.send_setting(body)

    def get_focus(self, channel: int) -> int:
        """Get absolute focus value."""
        if channel not in self._channels:
            raise InvalidParameterError(f"get_focus: no camera connected to channel '{channel}'")
        if channel not in self._zoom_focus_settings or not self._zoom_focus_settings[channel]:
            raise NotSupportedError(f"get_focus: ZoomFocus on camera {self.camera_name(channel)} is not available")

        return self._zoom_focus_settings[channel]["focus"]["pos"]

    async def set_focus(self, channel: int, focus: int) -> None:
        """Set absolute focus value.
        Parameters:
        focus (int) 0..223"""
        if channel not in self._channels:
            raise InvalidParameterError(f"set_focus: no camera connected to channel '{channel}'")
        if not self.supported(channel, "focus"):
            raise NotSupportedError(f"set_focus: not supported by camera {self.camera_name(channel)}")
        min_focus = self.zoom_range(channel)["focus"]["min"]
        max_focus = self.zoom_range(channel)["focus"]["max"]
        if not isinstance(focus, int):
            raise InvalidParameterError(f"set_focus: focus value {focus} not integer")
        if focus not in range(min_focus, max_focus + 1):
            raise InvalidParameterError(f"set_focus: focus value {focus} not in range {min_focus}..{max_focus}")

        body = [
            {
                "cmd": "StartZoomFocus",
                "action": 0,
                "param": {"ZoomFocus": {"channel": channel, "op": "FocusPos", "pos": focus}},
            }
        ]

        await self.send_setting(body, getcmd="GetZoomFocus", wait_before_get=3)

    def autofocus_enabled(self, channel: int) -> bool:
        """Auto focus enabled."""
        if channel not in self._auto_focus_settings:
            return True

        return self._auto_focus_settings[channel]["disable"] == 0

    async def set_autofocus(self, channel: int, enable: bool) -> None:
        """Enable/Disable AutoFocus on a camera."""
        if channel not in self._channels:
            raise InvalidParameterError(f"set_autofocus: no camera connected to channel '{channel}'")
        if channel not in self._auto_focus_settings:
            raise NotSupportedError(f"set_autofocus: AutoFocus on camera {self.camera_name(channel)} is not available")

        body: typings.reolink_json = [{"cmd": "SetAutoFocus", "action": 0, "param": {"AutoFocus": {"disable": 0 if enable else 1, "channel": channel}}}]
        await self.send_setting(body)

    def get_zoom(self, channel: int) -> int:
        """Get absolute zoom value."""
        if channel not in self._stream_channels:
            raise InvalidParameterError(f"get_zoom: no camera connected to channel '{channel}'")
        if channel not in self._zoom_focus_settings or not self._zoom_focus_settings[channel]:
            raise NotSupportedError(f"get_zoom: ZoomFocus on camera {self.camera_name(channel)} is not available")

        return self._zoom_focus_settings[channel]["zoom"]["pos"]

    async def set_zoom(self, channel: int, zoom: int) -> None:
        """Set absolute zoom value.
        Parameters:
        zoom (int) 0..33"""
        if channel not in self._stream_channels:
            raise InvalidParameterError(f"set_zoom: no camera connected to channel '{channel}'")
        if not self.supported(channel, "zoom"):
            raise NotSupportedError(f"set_zoom: not supported by camera {self.camera_name(channel)}")
        min_zoom = self.zoom_range(channel)["zoom"]["min"]
        max_zoom = self.zoom_range(channel)["zoom"]["max"]
        if not isinstance(zoom, int):
            raise InvalidParameterError(f"set_zoom: zoom value {zoom} not integer")
        if zoom not in range(min_zoom, max_zoom + 1):
            raise InvalidParameterError(f"set_zoom: zoom value {zoom} not in range {min_zoom}..{max_zoom}")

        body = [
            {
                "cmd": "StartZoomFocus",
                "action": 0,
                "param": {"ZoomFocus": {"channel": channel, "op": "ZoomPos", "pos": zoom}},
            }
        ]

        await self.send_setting(body, getcmd="GetZoomFocus", wait_before_get=3)

    def ptz_3d_zoom_range(self, channel: int) -> dict:
        """Get the stream resolutions for 3D zoom (from Get3DPos).

        Returns dict with mainStream/subStream/extStream, each containing width/height.
        These values are used as the width/height parameters when calling set_ptz_3d_zoom.
        """
        if channel not in self._channels:
            raise InvalidParameterError(f"ptz_3d_zoom_range: no camera connected to channel '{channel}'")
        if not self.supported(channel, "ptz_3d_zoom"):
            raise NotSupportedError(f"ptz_3d_zoom_range: 3D zoom on camera {self.camera_name(channel)} is not available")

        return self._ptz_3d_zoom_range.get(channel, {})

    async def set_ptz_3d_zoom(
        self,
        channel: int,
        pos_x: int,
        pos_y: int,
        pos_width: int,
        pos_height: int,
        stream_width: int | None = None,
        stream_height: int | None = None,
        speed: int = 20,
    ) -> None:
        """Send a 3D zoom (area zoom) command to the PTZ camera.

        The camera will pan, tilt, and zoom in a single motion to frame the specified rectangle.

        Parameters:
        pos_x (int): X coordinate of the center of the zoom box, in stream pixel coordinates.
        pos_y (int): Y coordinate of the center of the zoom box, in stream pixel coordinates.
        pos_width (int): Width of the zoom box in pixels. Smaller values = more zoom.
        pos_height (int): Height of the zoom box in pixels. Smaller values = more zoom.
        stream_width (int): Width of the video stream (default: mainStream width from Get3DPos).
        stream_height (int): Height of the video stream (default: mainStream height from Get3DPos).
        speed (int): Movement speed, 1-64 (default: 20).
        """
        if channel not in self._channels:
            raise InvalidParameterError(f"set_ptz_3d_zoom: no camera connected to channel '{channel}'")
        if not self.supported(channel, "ptz_3d_zoom"):
            raise NotSupportedError(f"set_ptz_3d_zoom: 3D zoom on camera {self.camera_name(channel)} is not available")

        if stream_width is None or stream_height is None:
            range_data = self._ptz_3d_zoom_range.get(channel, {})
            main_stream = range_data.get("mainStream", {})
            if stream_width is None:
                stream_width = main_stream.get("width")
            if stream_height is None:
                stream_height = main_stream.get("height")
            if stream_width is None or stream_height is None:
                raise InvalidParameterError(
                    f"set_ptz_3d_zoom: stream resolution not available for camera {self.camera_name(channel)}, provide stream_width and stream_height explicitly"
                )

        for name, val in [("pos_x", pos_x), ("pos_y", pos_y), ("pos_width", pos_width), ("pos_height", pos_height)]:
            if not isinstance(val, int):
                raise InvalidParameterError(f"set_ptz_3d_zoom: {name} value {val} is not an integer")
        if pos_width <= 0 or pos_height <= 0:
            raise InvalidParameterError(f"set_ptz_3d_zoom: pos_width ({pos_width}) and pos_height ({pos_height}) must be positive")
        if pos_x < 0 or pos_x > stream_width:
            raise InvalidParameterError(f"set_ptz_3d_zoom: pos_x ({pos_x}) out of range 0..{stream_width}")
        if pos_y < 0 or pos_y > stream_height:
            raise InvalidParameterError(f"set_ptz_3d_zoom: pos_y ({pos_y}) out of range 0..{stream_height}")
        if not 1 <= speed <= 64:
            raise InvalidParameterError(f"set_ptz_3d_zoom: speed {speed} not in range 1..64")

        body: typings.reolink_json = [
            {
                "cmd": "Set3DPos",
                "action": 0,
                "param": {
                    "3DPos": {
                        "channel": channel,
                        "posX": pos_x,
                        "posY": pos_y,
                        "posWidth": pos_width,
                        "posHeight": pos_height,
                        "speed": speed,
                        "width": stream_width,
                        "height": stream_height,
                    }
                },
            }
        ]

        await self.send_setting(body)

    def ptz_presets(self, channel: int, sub_channel: int | None = None) -> dict:
        return self._ptz_presets.get(channel, {}).get(sub_channel, {})

    def ptz_patrols(self, channel: int, sub_channel: int | None = None) -> dict:
        return self._ptz_patrols.get(channel, {}).get(sub_channel, {})

    async def ctrl_ptz_patrol(self, channel: int, value: bool, sub_channel: int | None = None) -> None:
        """Start/Stop PTZ patrol."""
        if not self.supported(channel, "ptz_patrol", sub_channel):
            raise NotSupportedError(f"ctrl_ptz_patrol: ptz patrol on camera {self.camera_name(channel)} is not available")

        patrol = list(self.ptz_patrols(channel, sub_channel).values())[0]
        if value:
            cmd = "StartPatrol"
        else:
            cmd = "StopPatrol"

        await self.set_ptz_command(channel, sub_channel, command=cmd, patrol=patrol)
        await asyncio.sleep(1)
        await self.baichuan.get_ptz_patrol(channel, sub_channel)

    async def set_ptz_command(
        self, channel: int, sub_channel: int | None = None, command: str | None = None, preset: int | str | None = None, speed: int | None = None, patrol: int | None = None
    ) -> None:
        """Send PTZ command to the camera, list of possible commands see PtzEnum."""

        if channel not in self._stream_channels:
            raise InvalidParameterError(f"set_ptz_command: no camera connected to channel '{channel}'")
        if speed is not None and not isinstance(speed, int):
            raise InvalidParameterError(f"set_ptz_command: speed {speed} is not integer")
        if speed is not None and not self.supported(channel, "ptz_speed", sub_channel):
            raise NotSupportedError(f"set_ptz_command: ptz speed on camera {self.camera_name(channel)} is not available")
        command_list = [com.value for com in PtzEnum]
        if command is not None and command not in command_list and patrol is None:
            raise InvalidParameterError(f"set_ptz_command: command {command} not in {command_list}")

        if preset is not None:
            command = "ToPos"
            if isinstance(preset, str):
                presets = self.ptz_presets(channel, sub_channel)
                if preset not in presets:
                    raise InvalidParameterError(f"set_ptz_command: preset '{preset}' not in available presets {list(presets.keys())}")
                preset = presets[preset]
            if not isinstance(preset, int):
                raise InvalidParameterError(f"set_ptz_command: preset {preset} is not integer")

        if command is None:
            raise InvalidParameterError("set_ptz_command: No command or preset specified.")

        params = {"channel": channel, "op": command}
        if speed:
            params["speed"] = speed
        if preset is not None:
            params["id"] = preset
        if patrol is not None:
            params["id"] = patrol

        if sub_channel is not None:
            await self.baichuan.set_ptz_command(sub_channel=sub_channel, **params)
            return

        body: typings.reolink_json = [
            {
                "cmd": "PtzCtrl",
                "action": 0,
                "param": params,
            }
        ]
        await self.send_setting(body)

    def ptz_pan_position(self, channel: int, sub_channel: int | None = None) -> int | None:
        """pan position"""
        return self._ptz_position.get(channel, {}).get(sub_channel, {}).get("Ppos")

    def ptz_tilt_position(self, channel: int, sub_channel: int | None = None) -> int | None:
        """tilt position"""
        return self._ptz_position.get(channel, {}).get(sub_channel, {}).get("Tpos")

    def ptz_guard_enabled(self, channel: int, sub_channel: int | None = None) -> bool:
        values = self._ptz_guard_settings.get(channel, {}).get(sub_channel)
        if not values:
            return False

        return values["benable"] == 1 and values["bexistPos"] == 1

    def ptz_guard_time(self, channel: int, sub_channel: int | None = None) -> int:
        """Guard point return time in seconds"""
        return self._ptz_guard_settings.get(channel, {}).get(sub_channel, {}).get("timeout", 60)

    async def set_ptz_guard(self, channel: int, sub_channel: int | None = None, command: str | None = None, enable: bool | None = None, time: int | None = None) -> None:
        """Send PTZ guard."""

        if channel not in self._stream_channels:
            raise InvalidParameterError(f"set_ptz_guard: no camera connected to channel '{channel}'")
        if time is not None and not isinstance(time, int):
            raise InvalidParameterError(f"set_ptz_guard: guard time {time} is not integer")
        command_list = [com.value for com in GuardEnum]
        if command is not None and command not in command_list:
            raise InvalidParameterError(f"set_ptz_guard: command {command} not in {command_list}")

        params: dict[str, Any] = {"channel": channel}
        if command is not None:
            params["cmdStr"] = command
            if command == "setPos":
                params["bSaveCurrentPos"] = 1
        if command is None:
            params["cmdStr"] = "setPos"
        if enable is not None:
            params["benable"] = 1 if enable else 0
        if time is not None:
            params["timeout"] = time

        if sub_channel is not None:
            await self.baichuan.set_ptz_guard(PtzGuard=params, sub_channel=sub_channel)
            return

        body: typings.reolink_json = [{"cmd": "SetPtzGuard", "action": 0, "param": {"PtzGuard": params}}]
        await self.send_setting(body)

    async def ptz_callibrate(self, channel: int, sub_channel: int | None = None) -> None:
        """Callibrate PTZ of the camera."""
        if channel not in self._stream_channels:
            raise InvalidParameterError(f"ptz_callibrate: no camera connected to channel '{channel}'")

        if sub_channel is not None:
            await self.baichuan.ptz_callibrate(channel, sub_channel)
            return

        body: typings.reolink_json = [{"cmd": "PtzCheck", "action": 0, "param": {"channel": channel}}]
        await self.send_setting(body)

    def auto_track_enabled(self, channel: int) -> bool:
        if channel not in self._auto_track_settings:
            return False

        if "bSmartTrack" in self._auto_track_settings[channel]:
            return self._auto_track_settings[channel]["bSmartTrack"] == 1

        return self._auto_track_settings[channel]["aiTrack"] == 1

    def auto_track_disappear_time(self, channel: int) -> int:
        if channel not in self._auto_track_settings:
            return -1

        return self._auto_track_settings[channel].get("aiDisappearBackTime", -1)

    def auto_track_stop_time(self, channel: int) -> int:
        if channel not in self._auto_track_settings:
            return -1

        return self._auto_track_settings[channel].get("aiStopBackTime", -1)

    def auto_track_method(self, channel: int) -> Optional[int]:
        if channel not in self._auto_track_settings:
            return None

        return self._auto_track_settings[channel].get("aiTrack")

    async def set_auto_tracking(
        self, channel: int, enable: bool | None = None, disappear_time: int | None = None, stop_time: int | None = None, method: int | str | None = None
    ) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_auto_tracking: no camera connected to channel '{channel}'")
        if not self.supported(channel, "auto_track"):
            raise NotSupportedError(f"set_auto_tracking: Auto tracking on camera {self.camera_name(channel)} is not available")

        params = {"channel": channel}
        if enable is not None:
            if "bSmartTrack" in self._auto_track_settings[channel]:
                params["bSmartTrack"] = 1 if enable else 0
            else:
                params["aiTrack"] = 1 if enable else 0
        if disappear_time is not None:
            params["aiDisappearBackTime"] = disappear_time
        if stop_time is not None:
            params["aiStopBackTime"] = stop_time
        if method is not None:
            if isinstance(method, str):
                method_int = TrackMethodEnum[method].value
            else:
                method_int = method
            params["aiTrack"] = method_int
            method_list = [val.value for val in TrackMethodEnum]
            if method_int not in method_list:
                raise InvalidParameterError(f"set_auto_tracking: method {method_int} not in {method_list}")

        body = [{"cmd": "SetAiCfg", "action": 0, "param": params}]
        await self.send_setting(body)

    def auto_track_limit_left(self, channel: int) -> int:
        """-1 = limit not set"""
        return self._auto_track_limits.get(channel, {}).get("LimitLeft", -1)

    def auto_track_limit_right(self, channel: int) -> int:
        """-1 = limit not set"""
        return self._auto_track_limits.get(channel, {}).get("LimitRight", -1)

    async def set_auto_track_limit(self, channel: int, left: int | None = None, right: int | None = None) -> None:
        """-1 = disable limit"""
        if channel not in self._channels:
            raise InvalidParameterError(f"set_auto_track_limit: no camera connected to channel '{channel}'")
        if not self.supported(channel, "auto_track_limit"):
            raise NotSupportedError(f"set_auto_track_limit: Auto track limits on camera {self.camera_name(channel)} is not available")
        if left is None and right is None:
            raise InvalidParameterError("set_auto_track_limit: either left or right limit needs to be specified")
        if left is not None and (left < -1 or left > 2700):
            raise InvalidParameterError(f"set_auto_track_limit: left limit {left} not in range -1...2700")
        if right is not None and (right < -1 or right > 2700):
            raise InvalidParameterError(f"set_auto_track_limit: right limit {right} not in range -1...2700")

        params = {"channel": channel}
        if left is not None:
            params["LimitLeft"] = left
        if right is not None:
            params["LimitRight"] = right

        body = [{"cmd": "SetPtzTraceSection", "action": 0, "param": {"PtzTraceSection": params}}]
        await self.send_setting(body)

    def validate_osd_pos(self, pos) -> bool:
        """Helper function for validating an OSD position
        Returns True, if a valid position is specified"""
        return pos in [
            "Upper Left",
            "Upper Right",
            "Top Center",
            "Bottom Center",
            "Lower Left",
            "Lower Right",
        ]

    async def set_osd(self, channel: int, namePos=None, datePos=None, enableWaterMark=None) -> None:
        """Set OSD parameters.
        Parameters:
        namePos (string) specifies the position of the camera name - "Off" disables this OSD
        datePos (string) specifies the position of the date - "Off" disables this OSD
        enableWaterMark (boolean) enables/disables the Logo (WaterMark) if supported"""
        if channel not in self._channels:
            raise InvalidParameterError(f"set_osd: no camera connected to channel '{channel}'")

        await self.get_state("GetOsd")

        if channel not in self._osd_settings or not self._osd_settings[channel]:
            raise NotSupportedError(f"set_osd: OSD on camera {self.camera_name(channel)} is not available")

        body: typings.reolink_json = [{"cmd": "SetOsd", "action": 0, "param": self._osd_settings[channel]}]

        if namePos is not None:
            if namePos == "Off":
                body[0]["param"]["Osd"]["osdChannel"]["enable"] = 0
            else:
                if not self.validate_osd_pos(namePos):
                    raise InvalidParameterError(f"set_osd: Invalid name OSD position specified '{namePos}'")
                body[0]["param"]["Osd"]["osdChannel"]["enable"] = 1
                body[0]["param"]["Osd"]["osdChannel"]["pos"] = namePos

        if datePos is not None:
            if datePos == "Off":
                body[0]["param"]["Osd"]["osdTime"]["enable"] = 0
            else:
                if not self.validate_osd_pos(datePos):
                    raise InvalidParameterError(f"set_osd: Invalid date OSD position specified '{datePos}'")
                body[0]["param"]["Osd"]["osdTime"]["enable"] = 1
                body[0]["param"]["Osd"]["osdTime"]["pos"] = datePos

        if enableWaterMark is not None:
            if "watermark" in body[0]["param"]["Osd"]:
                if enableWaterMark:
                    body[0]["param"]["Osd"]["watermark"] = 1
                else:
                    body[0]["param"]["Osd"]["watermark"] = 0
            else:
                _LOGGER.debug(
                    'Ignoring "enable watermark" request. Not supported by camera %s.',
                    self.camera_name(channel),
                )

        await self.send_setting(body)

    async def set_push(self, channel: int | None, enable: bool) -> None:
        """Set the Push-notifications parameter."""
        if not self.supported(channel, "push"):
            raise NotSupportedError(f"set_push: push-notifications on camera {self.camera_name(channel)} are not available")

        body: typings.reolink_json
        on_off = 1 if enable else 0
        if channel is None:
            if self.api_version("GetPush") >= 1:
                body = [{"cmd": "SetPushV20", "action": 0, "param": {"Push": {"enable": on_off}}}]
                await self.send_setting(body)
                if self.supported(None, "push_config"):
                    await self.get_state(cmd="GetPushCfg")
                return

            for ch in self._channels:
                if self.supported(ch, "push"):
                    body = [{"cmd": "SetPush", "action": 0, "param": {"Push": {"schedule": {"enable": on_off, "channel": ch}}}}]
                    await self.send_setting(body)
            if self.supported(None, "push_config"):
                await self.get_state(cmd="GetPushCfg")
            return

        if channel not in self._channels:
            raise InvalidParameterError(f"set_push: no camera connected to channel '{channel}'")

        if self.api_version("GetPush") >= 1:
            body = [{"cmd": "SetPushV20", "action": 0, "param": {"Push": {"scheduleEnable": on_off, "schedule": {"channel": channel}}}}]
        else:
            body = [{"cmd": "SetPush", "action": 0, "param": {"Push": {"schedule": {"enable": on_off, "channel": channel}}}}]

        await self.send_setting(body)

    async def set_ftp(self, channel: int | None, enable: bool) -> None:
        """Set the FTP-notifications parameter."""
        if not self.supported(channel, "ftp"):
            raise NotSupportedError(f"set_ftp: FTP on camera {self.camera_name(channel)} is not available")

        body: typings.reolink_json
        on_off = 1 if enable else 0
        if channel is None:
            if self.api_version("GetFtp") >= 1:
                body = [{"cmd": "SetFtpV20", "action": 0, "param": {"Ftp": {"enable": on_off}}}]
                await self.send_setting(body)
                return

            for ch in self._channels:
                if self.supported(ch, "ftp"):
                    body = [{"cmd": "SetFtp", "action": 0, "param": {"Ftp": {"schedule": {"enable": on_off, "channel": ch}}}}]
                    await self.send_setting(body)
            return

        if channel not in self._channels:
            raise InvalidParameterError(f"set_ftp: no camera connected to channel '{channel}'")

        if self.api_version("GetFtp") >= 1:
            body = [{"cmd": "SetFtpV20", "action": 0, "param": {"Ftp": {"scheduleEnable": on_off, "schedule": {"channel": channel}}}}]
        else:
            body = [{"cmd": "SetFtp", "action": 0, "param": {"Ftp": {"schedule": {"enable": on_off, "channel": channel}}}}]

        await self.send_setting(body)

    async def set_ftp_settings(
        self,
        channel: int,
        *,
        server: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        anonymous: bool | None = None,
        remote_dir: str | None = None,
        auto_dir: bool | None = None,
        only_ftps: bool | None = None,
        mode: int | None = None,
        stream_type: int | None = None,
        max_size: int | None = None,
        interval: int | None = None,
        schedule_table: dict[str, str] | str | None = None,
    ) -> None:
        """Set detailed FTP configuration parameters."""
        if not (self.supported(channel, "ftp") or self.supported(None, "ftp")):
            raise NotSupportedError(f"set_ftp_settings: FTP on camera {self.camera_name(channel)} is not available")
        if channel not in self._channels:
            raise InvalidParameterError(f"set_ftp_settings: no camera connected to channel '{channel}'")

        ftp_param: dict[str, Any] = {}
        if server is not None:
            ftp_param["server"] = server
        if port is not None:
            ftp_param["port"] = port
        if username is not None:
            ftp_param["userName"] = username
        if password is not None:
            ftp_param["password"] = password
        if anonymous is not None:
            ftp_param["anonymous"] = 1 if anonymous else 0
        if remote_dir is not None:
            ftp_param["remoteDir"] = remote_dir
        if auto_dir is not None:
            ftp_param["autoDir"] = 1 if auto_dir else 0
        if only_ftps is not None:
            ftp_param["onlyFtps"] = 1 if only_ftps else 0
        if mode is not None:
            ftp_param["mode"] = mode
        if stream_type is not None:
            ftp_param["streamType"] = stream_type
        if max_size is not None:
            ftp_param["maxSize"] = max_size
        if interval is not None:
            ftp_param["interval"] = interval
        if schedule_table is not None:
            ftp_param["schedule"] = {"channel": channel, "table": schedule_table}

        if not ftp_param:
            return

        cmd = "SetFtpV20" if self.api_version("GetFtp") >= 1 else "SetFtp"
        body: typings.reolink_json = [{"cmd": cmd, "action": 0, "param": {"Ftp": ftp_param}}]
        await self.send_setting(body)

    async def set_email(self, channel: int | None, enable: bool) -> None:
        if not self.supported(channel, "email"):
            raise NotSupportedError(f"set_email: Email on camera {self.camera_name(channel)} is not available")

        body: typings.reolink_json
        on_off = 1 if enable else 0
        if channel is None:
            if self.api_version("GetEmail") >= 1:
                body = [{"cmd": "SetEmailV20", "action": 0, "param": {"Email": {"enable": on_off}}}]
                await self.send_setting(body)
                return

            for ch in self._channels:
                if self.supported(ch, "email"):
                    body = [{"cmd": "SetEmail", "action": 0, "param": {"Email": {"schedule": {"enable": on_off, "channel": ch}}}}]
                    await self.send_setting(body)
            return

        if channel not in self._channels:
            raise InvalidParameterError(f"set_email: no camera connected to channel '{channel}'")

        if self.api_version("GetEmail") >= 1:
            body = [{"cmd": "SetEmailV20", "action": 0, "param": {"Email": {"scheduleEnable": on_off, "schedule": {"channel": channel}}}}]
        else:
            body = [{"cmd": "SetEmail", "action": 0, "param": {"Email": {"schedule": {"enable": on_off, "channel": channel}}}}]

        await self.send_setting(body)

    async def set_recording(self, channel: int | None, enable: bool) -> None:
        """Set the recording parameter."""
        if not self.supported(channel, "recording"):
            raise NotSupportedError(f"set_recording: recording on camera {self.camera_name(channel)} is not available")

        body: typings.reolink_json
        on_off = 1 if enable else 0
        if channel is None:
            if self.api_version("GetRec") >= 1:
                body = [{"cmd": "SetRecV20", "action": 0, "param": {"Rec": {"enable": on_off}}}]
                await self.send_setting(body)
                return

            for ch in self._channels:
                if self.supported(ch, "recording"):
                    body = [{"cmd": "SetRec", "action": 0, "param": {"Rec": {"schedule": {"enable": on_off, "channel": ch}}}}]
                    await self.send_setting(body)
            return

        if channel not in self._channels:
            raise InvalidParameterError(f"set_recording: no camera connected to channel '{channel}'")

        await self.get_state(cmd="GetRec", ch=channel)
        if channel not in self._recording_settings:
            raise NotSupportedError(f"set_recording: recording on camera {self.camera_name(channel)} is not available")

        params = self._recording_settings[channel]
        if self.api_version("GetRec") >= 1:
            params["scheduleEnable"] = on_off
            body = [{"cmd": "SetRecV20", "action": 0, "param": {"Rec": params}}]
        else:
            params["schedule"]["enable"] = on_off
            body = [{"cmd": "SetRec", "action": 0, "param": {"Rec": params}}]

        await self.send_setting(body)

    async def set_recording_packing_time(self, value: str) -> None:
        """Set the recording packing time."""
        if not self.supported(None, "pak_time"):
            raise NotSupportedError(f"set_recording_packing_time: pak time on {self.nvr_name} is not available")
        if value not in self.recording_packing_time_list:
            raise InvalidParameterError(f"set_recording_packing_time: value {value} not in {self.recording_packing_time_list}")

        if self.api_version("GetRec") >= 1:
            body = [{"cmd": "SetRecV20", "action": 0, "param": {"Rec": {"packTime": value}}}]
            await self.send_setting(body)
            return

        body = [{"cmd": "SetRec", "action": 0, "param": {"Rec": {"packTime": value}}}]
        await self.send_setting(body)

    async def set_post_recording_time(self, channel: int, value: str) -> None:
        """Set the post recording time."""
        if not self.supported(channel, "post_rec_time"):
            raise NotSupportedError(f"set_post_recording_time: post recording time on {self.camera_name(channel)} is not available")
        if value not in self.post_recording_time_list(channel):
            raise InvalidParameterError(f"set_post_recording_time: value {value} not in {self.post_recording_time_list(channel)}")

        params = self._recording_settings[channel]
        params["postRec"] = value
        if self.api_version("GetRec") >= 1:
            body = [{"cmd": "SetRecV20", "action": 0, "param": {"Rec": params}}]
            await self.send_setting(body)
            return

        body = [{"cmd": "SetRec", "action": 0, "param": {"Rec": params}}]
        await self.send_setting(body)

    async def set_manual_record(self, channel: int, enable: bool) -> None:
        """Start/Stop manual recording."""
        if not self.supported(channel, "manual_record"):
            raise NotSupportedError(f"set_manual_record: manual recording on camera {self.camera_name(channel)} is not available")
        if channel not in self._channels:
            raise InvalidParameterError(f"set_manual_record: no camera connected to channel '{channel}'")

        params = {"channel": channel, "enable": 1 if enable else 0}
        if enable:
            params["duration"] = 600
        body = [{"cmd": "SetManualRec", "action": 0, "param": {"Rec": params}}]
        await self.send_setting(body)

    async def set_buzzer(self, channel: int | None, enable: bool) -> None:
        """Set the NVR buzzer parameter."""
        if not self.supported(channel, "buzzer"):
            raise NotSupportedError(f"set_buzzer: NVR buzzer on camera {self.camera_name(channel)} is not available")

        body: typings.reolink_json
        on_off = 1 if enable else 0
        if channel is None:
            body = [{"cmd": "SetBuzzerAlarmV20", "action": 0, "param": {"Buzzer": {"enable": on_off}}}]
            await self.send_setting(body)
            return

        if channel not in self._channels:
            raise InvalidParameterError(f"set_recording: no camera connected to channel '{channel}'")

        body = [{"cmd": "SetBuzzerAlarmV20", "action": 0, "param": {"Buzzer": {"scheduleEnable": on_off, "schedule": {"channel": channel}}}}]
        await self.send_setting(body)

    async def set_privacy_mask(self, channel: int, enable: bool, sub_channel: int | None = None) -> None:
        """Turn the privacy mask on/off"""
        if not self.supported(channel, "privacy_mask", sub_channel):
            raise NotSupportedError(f"set_privacy_mask: privacy mask on camera {self.camera_name(channel)} is not available")

        on_off = 1 if enable else 0
        params = {"Mask": {"channel": channel, "enable": on_off}}
        if sub_channel is not None:
            await self.baichuan.SetMask(**params, sub_channel=sub_channel)
            return

        body = [{"cmd": "SetMask", "action": 0, "param": params}]
        await self.send_setting(body)

    async def set_audio(self, channel: int, enable: bool) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_audio: no camera connected to channel '{channel}'")
        await self.get_state(cmd="GetEnc", ch=channel)
        if channel not in self._enc_settings:
            raise NotSupportedError(f"set_audio: Audio on camera {self.camera_name(channel)} is not available")

        body: typings.reolink_json = [{"cmd": "SetEnc", "action": 0, "param": {"Enc": self._enc_settings[channel]}}]
        body[0]["param"]["Enc"]["audio"] = 1 if enable else 0

        await self.send_setting(body)

    async def set_bit_rate(self, channel: int, value: int, stream: str | None = None) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_bit_rate: no camera connected to channel '{channel}'")
        await self.get_state(cmd="GetEnc", ch=channel)
        if channel not in self._enc_settings:
            raise NotSupportedError(f"set_bit_rate: Bit rate on camera {self.camera_name(channel)} is not available")
        if stream is None:
            stream = "main"

        body: typings.reolink_json = [{"cmd": "SetEnc", "action": 0, "param": {"Enc": self._enc_settings[channel]}}]
        body[0]["param"]["Enc"][f"{stream}Stream"]["bitRate"] = value

        await self.send_setting(body)

    async def set_frame_rate(self, channel: int, value: int, stream: str | None = None) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_frame_rate: no camera connected to channel '{channel}'")
        await self.get_state(cmd="GetEnc", ch=channel)
        if channel not in self._enc_settings:
            raise NotSupportedError(f"set_frame_rate: Frame rate on camera {self.camera_name(channel)} is not available")
        if stream is None:
            stream = "main"

        body: typings.reolink_json = [{"cmd": "SetEnc", "action": 0, "param": {"Enc": self._enc_settings[channel]}}]
        body[0]["param"]["Enc"][f"{stream}Stream"]["frameRate"] = value

        await self.send_setting(body)

    async def set_encoding(self, channel: int, value: str, stream: str | None = None) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_encoding: no camera connected to channel '{channel}'")
        await self.get_state(cmd="GetEnc", ch=channel)
        if channel not in self._enc_settings:
            raise NotSupportedError(f"set_encoding: Encoding on camera {self.camera_name(channel)} is not available")
        val_list = [val.value for val in EncodingEnum]
        if value not in val_list:
            raise InvalidParameterError(f"set_encoding: value {value} not in {val_list}")
        if stream is None:
            stream = "main"

        await self.baichuan.SetEnc(channel=channel, stream=stream, encoding=value)

    async def set_ir_lights(self, channel: int, enable: bool) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_ir_lights: no camera connected to channel '{channel}'")
        if channel not in self._ir_settings:
            raise NotSupportedError(f"set_ir_lights: IR light on camera {self.camera_name(channel)} is not available")

        state = "Auto" if enable else "Off"
        body: typings.reolink_json = [
            {
                "cmd": "SetIrLights",
                "action": 0,
                "param": {"IrLights": {"channel": channel, "state": state}},
            }
        ]

        await self.send_setting(body)

    async def set_status_led(self, channel: int, state: bool | str, doorbell: bool = False) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_status_led: no camera connected to channel '{channel}'")
        if not self.supported(channel, "status_led"):
            raise NotSupportedError(f"set_status_led: Status led on camera {self.camera_name(channel)} is not available")

        if isinstance(state, bool):
            value = "On" if state else "Off"
        else:
            value = state

        val_list = [val.value for val in StatusLedEnum]
        if value not in val_list:
            raise InvalidParameterError(f"set_status_led: value {value} not in {val_list}")

        if doorbell:
            param = {"channel": channel, "eDoorbellLightState": value}
        else:
            param = {"channel": channel, "state": value}

        body: typings.reolink_json = [{"cmd": "SetPowerLed", "action": 0, "param": {"PowerLed": param}}]
        await self.send_setting(body)

    async def set_whiteled(self, channel: int, state: bool | None = None, brightness: int | None = None, mode: int | str | None = None) -> None:
        """
        Set the WhiteLed parameter.
        with Reolink Duo GetWhiteLed returns an error state
        SetWhiteLed appears to require 4 parameters
          state - two values 0/1 possibly OFF/ON
          channel - appears to default to 0
          mode - three values I think
            0  Night Mode Off
            1  Night Mode On , AUTO on
            3  Night Mode On, Set Time On
          brightness - brigtness level range 0 to 100

          TO BE CONFIRMED
          There may be an extra set of parameters with Duo - dont know with others
          LightingSchedule : { EndHour , EndMin, StartHour,StartMin  }
        """
        if channel not in self._channels:
            raise InvalidParameterError(f"set_whiteled: no camera connected to channel '{channel}'")
        if channel not in self._whiteled_settings or not self._whiteled_settings[channel]:
            raise NotSupportedError(f"set_whiteled: White Led on camera {self.camera_name(channel)} is not available")

        settings = {"channel": channel}
        if state is not None:
            settings["state"] = 1 if state else 0
        if brightness is not None:
            settings["bright"] = brightness
            if brightness < 0 or brightness > 100:
                raise InvalidParameterError(f"set_whiteled: brightness {brightness} not in range 0..100")
        if mode is not None:
            if isinstance(mode, str):
                mode_int = SpotlightModeEnum[mode].value
            else:
                mode_int = mode
            settings["mode"] = mode_int
            mode_list = [mode.value for mode in SpotlightModeEnum]
            if mode_int not in mode_list:
                raise InvalidParameterError(f"set_whiteled: mode {mode_int} not in {mode_list}")

        body = [
            {
                "cmd": "SetWhiteLed",
                "param": {"WhiteLed": settings},
            }
        ]

        await self.send_setting(body, wait_before_get=3)

    async def set_spotlight_lighting_schedule(
        self, channel: int, endhour: int | None = None, endmin: int | None = None, starthour: int | None = None, startmin: int | None = None
    ) -> None:
        """Stub to handle setting the time period where spotlight (WhiteLed) will be on when NightMode set and AUTO is off.
        Time in 24-hours format"""
        if channel not in self._channels:
            raise InvalidParameterError(f"set_spotlight_lighting_schedule: no camera connected to channel '{channel}'")
        if channel not in self._whiteled_settings or not self._whiteled_settings[channel]:
            raise NotSupportedError(f"set_spotlight_lighting_schedule: White Led on camera {self.camera_name(channel)} is not available")

        schedule = self._whiteled_settings.get(channel, {}).get("LightingSchedule", {})
        if starthour is None:
            starthour = schedule.get("StartHour", 0)
        if startmin is None:
            startmin = schedule.get("StartMin", 0)
        if endhour is None:
            endhour = schedule.get("EndHour", 23)
        if endmin is None:
            endmin = schedule.get("EndMin", 59)

        if (
            starthour < 0
            or starthour > 23
            or startmin < 0
            or startmin > 59
            or endhour < 0
            or endhour > 23
            or endmin < 0
            or endmin > 59
            or (endhour == starthour and endmin == startmin)
        ):
            raise InvalidParameterError(
                f"set_spotlight_lighting_schedule: Parameter error on camera {self.camera_name(channel)} start time: {starthour}:{startmin}, end time: {endhour}:{endmin}"
            )

        body = [
            {
                "cmd": "SetWhiteLed",
                "param": {
                    "WhiteLed": {
                        "LightingSchedule": {
                            "EndHour": endhour,
                            "EndMin": endmin,
                            "StartHour": starthour,
                            "StartMin": startmin,
                        },
                        "channel": channel,
                        "mode": 3,
                    }
                },
            }
        ]

        await self.send_setting(body)

    async def set_spotlight(self, channel: int, enable: bool) -> None:
        """Simply calls set_whiteled with brightness 100, mode 3 after setting lightning schedule to on all the time 0000 to 2359."""
        if enable:
            await self.set_spotlight_lighting_schedule(channel, 23, 59, 0, 0)
            await self.set_whiteled(channel, enable, 100, 3)
            return

        await self.set_spotlight_lighting_schedule(channel, 0, 0, 0, 0)
        await self.set_whiteled(channel, enable, 100, 1)

    async def set_volume(
        self, channel: int, volume: int | None = None, volume_speak: int | None = None, volume_doorbell: int | None = None, doorbell_button_sound: bool | None = None
    ) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_volume: no camera connected to channel '{channel}'")
        if volume is not None:
            if not self.supported(channel, "volume"):
                raise NotSupportedError(f"set_volume: Volume control on camera {self.camera_name(channel)} is not available")
            if not isinstance(volume, int):
                raise InvalidParameterError(f"set_volume: volume {volume} not integer")
            if volume < 0 or volume > 100:
                raise InvalidParameterError(f"set_volume: volume {volume} not in range 0...100")
        if volume_speak is not None:
            if not self.supported(channel, "volume_speak"):
                raise NotSupportedError(f"set_volume: Volume speak control on camera {self.camera_name(channel)} is not available")
            if not isinstance(volume_speak, int):
                raise InvalidParameterError(f"set_volume: volume_speak {volume_speak} not integer")
            if volume_speak < 0 or volume_speak > 100:
                raise InvalidParameterError(f"set_volume: volume_speak {volume_speak} not in range 0...100")
        if volume_doorbell is not None:
            if not self.supported(channel, "volume_doorbell"):
                raise NotSupportedError(f"set_volume: Volume doorbell control on camera {self.camera_name(channel)} is not available")
            if not isinstance(volume_doorbell, int):
                raise InvalidParameterError(f"set_volume: volume_doorbell {volume_doorbell} not integer")
            if volume_doorbell < 0 or volume_doorbell > 100:
                raise InvalidParameterError(f"set_volume: volume_doorbell {volume_doorbell} not in range 0...100")
        if doorbell_button_sound is not None:
            if not self.supported(channel, "doorbell_button_sound"):
                raise NotSupportedError(f"set_volume: Doorbell button sound control on camera {self.camera_name(channel)} is not available")
            if not isinstance(doorbell_button_sound, bool):
                raise InvalidParameterError(f"set_volume: doorbell_button_sound {doorbell_button_sound} not boolean")

        params = {"channel": channel}
        if volume is not None:
            params["volume"] = volume
        if volume_speak is not None:
            params["talkAndReplyVolume"] = volume_speak
        if volume_doorbell is not None:
            params["visitorVolume"] = volume_doorbell
        if doorbell_button_sound is not None:
            params["visitorLoudspeaker"] = 1 if doorbell_button_sound else 0

        # body = [{"cmd": "SetAudioCfg", "action": 0, "param": {"AudioCfg": params}}]
        param = {"AudioCfg": params}
        await self.baichuan.SetAudioCfg(**param)
        await self.baichuan.GetAudioCfg(channel)

    async def set_hub_audio(
        self,
        channel: int | None = None,
        alarm_volume: int | None = None,
        message_volume: int | None = None,
        alarm_tone_id: int | None = None,
        visitor_tone_id: int | None = None,
    ) -> None:
        if channel is None:
            channel = self._channels[0]
        if channel not in self._channels:
            raise InvalidParameterError(f"set_hub_audio: no camera connected to channel '{channel}'")
        if not self.supported(channel, "hub_audio"):
            raise NotSupportedError(f"set_hub_audio: Hub audio control is not available on {self.nvr_name}")
        if alarm_volume is not None:
            if not isinstance(alarm_volume, int):
                raise InvalidParameterError(f"set_hub_audio: alarm_volume {alarm_volume} not integer")
            if alarm_volume < 0 or alarm_volume > 100:
                raise InvalidParameterError(f"set_hub_audio: alarm_volume {alarm_volume} not in range 0...100")
        if message_volume is not None:
            if not isinstance(message_volume, int):
                raise InvalidParameterError(f"set_hub_audio: message_volume {message_volume} not integer")
            if message_volume < 0 or message_volume > 100:
                raise InvalidParameterError(f"set_hub_audio: message_volume {message_volume} not in range 0...100")
        tone_id_list = [val.value for val in HubToneEnum]
        if alarm_tone_id is not None and alarm_tone_id not in tone_id_list:
            raise InvalidParameterError(f"set_hub_audio: alarm_tone_id {alarm_tone_id} not in {tone_id_list}")
        if visitor_tone_id is not None:
            if visitor_tone_id not in tone_id_list:
                raise InvalidParameterError(f"set_hub_audio: visitor_tone_id {visitor_tone_id} not in {tone_id_list}")
            if not self.is_doorbell(channel):
                raise InvalidParameterError("set_hub_audio: visitor_tone_id only supported for doorbells")

        params = {"channel": channel}
        if alarm_volume is not None:
            params["alarmVolume"] = alarm_volume
        if message_volume is not None:
            params["cuesVolume"] = message_volume
        if alarm_tone_id is not None:
            params["alarmRingToneId"] = alarm_tone_id
        if visitor_tone_id is not None:
            params["ringToneId"] = visitor_tone_id

        body = [{"cmd": "SetDeviceAudioCfg", "action": 0, "param": {"DeviceAudioCfg": params}}]
        await self.send_setting(body)

    async def play_quick_reply(self, channel: int, file_id: int) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"play_quick_reply: no camera connected to channel '{channel}'")
        if not self.supported(channel, "play_quick_reply"):
            raise NotSupportedError(f"play_quick_reply: Play quick reply on camera {self.camera_name(channel)} is not available")
        if file_id is not None and not isinstance(file_id, int):
            raise InvalidParameterError(f"play_quick_reply: file_id {file_id} not integer")
        if file_id is not None and file_id not in self.quick_reply_dict(channel):
            raise InvalidParameterError(f"play_quick_reply: file_id {file_id} not in {list(self.quick_reply_dict(channel))}")

        body = [{"cmd": "QuickReplyPlay", "action": 0, "param": {"id": file_id, "channel": channel}}]
        await self.send_setting(body)

    async def set_quick_reply(self, channel: int, enable: bool | None = None, file_id: int | None = None, time: int | None = None) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_quick_reply: no camera connected to channel '{channel}'")
        if not self.supported(channel, "quick_reply"):
            raise NotSupportedError(f"set_quick_reply: Quick reply on camera {self.camera_name(channel)} is not available")
        if file_id is not None and not isinstance(file_id, int):
            raise InvalidParameterError(f"set_quick_reply: file_id {file_id} not integer")
        if file_id is not None and file_id not in self.quick_reply_dict(channel):
            raise InvalidParameterError(f"set_quick_reply: file_id {file_id} not in {list(self.quick_reply_dict(channel))}")
        if time is not None and not isinstance(time, int):
            raise InvalidParameterError(f"set_quick_reply: time {time} not integer")
        if time is not None and time < 0:
            raise InvalidParameterError(f"set_quick_reply: time {time} can not be < 0")

        params: dict[str, Any] = {"channel": channel}
        if enable is not None:
            if enable:
                params["enable"] = 1
                current_file_id = self.quick_reply_file(channel)
                if current_file_id == -1:
                    current_file_id = list(self.quick_reply_dict(channel))[1]
                params["fileId"] = current_file_id
            else:
                params["enable"] = 0
        if file_id is not None:
            if file_id >= 0:
                params["enable"] = 1
                params["fileId"] = file_id
            else:
                params["enable"] = 0
        if time is not None:
            params["timeout"] = time

        body = [{"cmd": "SetAutoReply", "action": 0, "param": {"AutoReply": params}}]
        await self.send_setting(body)

    async def set_pre_alarm(self, channel: int, pre_alarm: bool) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_pre_alarm: no camera connected to channel '{channel}'")
        if not self.supported(channel, "pre_siren"):
            raise NotSupportedError(f"set_pre_alarm: pre-alarm on camera {self.camera_name(channel)} is not available")

        params = {"channel": channel, "preAlarm": 1 if pre_alarm else 0}
        param = {"AudioCfg": params}
        await self.baichuan.SetAudioCfg(**param)
        await self.baichuan.GetAudioCfg(channel)

    async def set_audio_alarm(self, channel: int, enable: bool) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_audio_alarm: no camera connected to channel '{channel}'")
        if not self.supported(channel, "siren"):
            raise NotSupportedError(f"set_audio_alarm: AudioAlarm on camera {self.camera_name(channel)} is not available")

        if self.api_version("GetAudioAlarm") >= 1:
            body = [{"cmd": "SetAudioAlarmV20", "param": {"Audio": {"enable": 1 if enable else 0, "schedule": {"channel": channel}}}}]
        else:
            body = [
                {
                    "cmd": "SetAudioAlarm",
                    "param": {
                        "Audio": {
                            "schedule": {
                                "enable": 1 if enable else 0,
                                "channel": channel,
                            }
                        }
                    },
                }
            ]

        await self.send_setting(body)

    async def set_siren(self, channel: int | None = None, enable: bool = True, duration: int | None = 2) -> None:
        if channel not in self._channels and channel is not None:
            raise InvalidParameterError(f"set_siren: no camera connected to channel '{channel}'")
        if duration is not None and not isinstance(duration, int):
            raise InvalidParameterError(f"set_siren: duration '{duration}' is not integer")
        if not self.supported(channel, "siren_play"):
            raise NotSupportedError(f"set_siren: AudioAlarmPlay on camera {self.camera_name(channel)} is not available")

        if enable:
            if duration is not None:
                params = {
                    "alarm_mode": "times",
                    "times": duration,
                }
            else:
                params = {
                    "alarm_mode": "manul",
                    "manual_switch": 1,
                }
        else:
            params = {
                "alarm_mode": "manul",
                "manual_switch": 0,
            }

        if channel is not None:
            params["channel"] = channel

        await self.baichuan.AudioAlarmPlay(**params)

    async def set_daynight(self, channel: int, value: str) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_daynight: no camera connected to channel '{channel}'")
        await self.get_state(cmd="GetIsp", ch=channel)
        if channel not in self._isp_settings or not self._isp_settings[channel]:
            raise NotSupportedError(f"set_daynight: ISP on camera {self.camera_name(channel)} is not available")

        val_list = [val.value for val in DayNightEnum]
        if value not in val_list:
            raise InvalidParameterError(f"set_daynight: value {value} not in {val_list}")

        body: typings.reolink_json = [{"cmd": "SetIsp", "action": 0, "param": {"Isp": self._isp_settings[channel]}}]
        body[0]["param"]["Isp"]["dayNight"] = value

        await self.send_setting(body)

    async def set_binning_mode(self, channel: int, value: int) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_binning_mode: no camera connected to channel '{channel}'")
        if not self.supported(channel, "binning_mode"):
            raise NotSupportedError(f"set_binning_mode: ISP Binning mode on camera {self.camera_name(channel)} is not available")
        await self.get_state(cmd="GetIsp", ch=channel)
        if channel not in self._isp_settings or not self._isp_settings[channel]:
            raise NotSupportedError(f"set_binning_mode: ISP on camera {self.camera_name(channel)} is not available")

        val_list = [val.value for val in BinningModeEnum]
        if value not in val_list:
            raise InvalidParameterError(f"set_binning_mode: value {value} not in {val_list}")

        body: typings.reolink_json = [{"cmd": "SetIsp", "action": 0, "param": {"Isp": self._isp_settings[channel]}}]
        body[0]["param"]["Isp"]["binningMode"] = value

        await self.send_setting(body)

    async def set_HDR(self, channel: int, value: bool | int) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_HDR: no camera connected to channel '{channel}'")
        if not self.supported(channel, "HDR"):
            raise NotSupportedError(f"set_HDR: ISP HDR on camera {self.camera_name(channel)} is not available")
        await self.get_state(cmd="GetIsp", ch=channel)
        if channel not in self._isp_settings or not self._isp_settings[channel]:
            raise NotSupportedError(f"set_HDR: ISP on camera {self.camera_name(channel)} is not available")

        val_list = [val.value for val in HDREnum]
        val_list.extend([True, False])
        if value not in val_list:
            raise InvalidParameterError(f"set_HDR: value {value} not in {val_list}")

        body: typings.reolink_json = [{"cmd": "SetIsp", "action": 0, "param": {"Isp": self._isp_settings[channel]}}]
        if isinstance(value, bool):
            body[0]["param"]["Isp"]["hdr"] = 2 if value else 0
        else:
            body[0]["param"]["Isp"]["hdr"] = value

        await self.send_setting(body)

    async def set_exposure(self, channel: int, value: str) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_exposure: no camera connected to channel '{channel}'")
        if not self.supported(channel, "exposure"):
            raise NotSupportedError(f"set_exposure: ISP exposure on camera {self.camera_name(channel)} is not available")
        await self.get_state(cmd="GetIsp", ch=channel)
        if channel not in self._isp_settings or not self._isp_settings[channel]:
            raise NotSupportedError(f"set_exposure: ISP on camera {self.camera_name(channel)} is not available")

        val_list = [val.value for val in ExposureEnum]
        if value not in val_list:
            raise InvalidParameterError(f"set_exposure: value {value} not in {val_list}")

        body: typings.reolink_json = [{"cmd": "SetIsp", "action": 0, "param": {"Isp": self._isp_settings[channel]}}]
        body[0]["param"]["Isp"]["exposure"] = value

        await self.send_setting(body)

    async def set_daynight_threshold(self, channel: int, value: int) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_daynight_threshold: no camera connected to channel '{channel}'")
        await self.get_state(cmd="GetIsp", ch=channel)
        if channel not in self._isp_settings or not self._isp_settings[channel]:
            raise NotSupportedError(f"set_daynight_threshold: ISP on camera {self.camera_name(channel)} is not available")
        if value < 0 or value > 100:
            raise InvalidParameterError(f"set_daynight_threshold: value {value} not in 0-100")

        body: typings.reolink_json = [{"cmd": "SetIsp", "action": 0, "param": {"Isp": self._isp_settings[channel]}}]
        body[0]["param"]["Isp"]["dayNightThreshold"] = value

        await self.send_setting(body)

    async def set_backlight(self, channel: int, value: str) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_backlight: no camera connected to channel '{channel}'")
        await self.get_state(cmd="GetIsp", ch=channel)
        if channel not in self._isp_settings or not self._isp_settings[channel]:
            raise NotSupportedError(f"set_backlight: ISP on camera {self.camera_name(channel)} is not available")

        if value not in ["BackLightControl", "DynamicRangeControl", "Off"]:
            raise InvalidParameterError(f"set_backlight: value {value} not in ['BackLightControl', 'DynamicRangeControl', 'Off']")

        body: typings.reolink_json = [{"cmd": "SetIsp", "action": 0, "param": {"Isp": self._isp_settings[channel]}}]
        body[0]["param"]["Isp"]["backLight"] = value

        await self.send_setting(body)

    async def set_anti_flicker(self, channel: int, value: str) -> None:
        if channel not in self._channels:
            raise InvalidParameterError(f"set_anti_flicker: no camera connected to channel '{channel}'")
        await self.get_state(cmd="GetIsp", ch=channel)
        if channel not in self._isp_settings or not self._isp_settings[channel]:
            raise NotSupportedError(f"set_anti_flicker: ISP on camera {self.camera_name(channel)} is not available")

        val_list = [val.value for val in AntiFlickerEnum]
        if value not in val_list:
            raise InvalidParameterError(f"set_anti_flicker: value {value} not in {val_list}")

        body: typings.reolink_json = [{"cmd": "SetIsp", "action": 0, "param": {"Isp": self._isp_settings[channel]}}]
        body[0]["param"]["Isp"]["antiFlicker"] = value

        await self.send_setting(body)

    async def set_motion_detection(self, channel: int, enable: bool) -> None:
        """Set the motion detection parameter."""
        if channel not in self._channels:
            raise InvalidParameterError(f"set_motion_detection: no camera connected to channel '{channel}'")
        if channel not in self._md_alarm_settings:
            raise NotSupportedError(f"set_motion_detection: alarm on camera {self.camera_name(channel)} is not available")

        body: typings.reolink_json = [{"cmd": "SetAlarm", "action": 0, "param": {"Alarm": self._md_alarm_settings[channel]}}]
        body[0]["param"]["Alarm"]["enable"] = 1 if enable else 0

        await self.send_setting(body)

    async def set_pir(self, channel: int, enable: bool | None = None, reduce_alarm: bool | None = None, sensitivity: int | None = None, interval: int | None = None) -> None:
        """Set PIR settings."""
        if channel not in self._channels:
            raise InvalidParameterError(f"set_pir: no camera connected to channel '{channel}'")
        if channel not in self._pir:
            raise NotSupportedError(f"set_pir: PIR settings on camera {self.camera_name(channel)} are not available")
        if sensitivity is not None and not isinstance(sensitivity, int):
            raise InvalidParameterError(f"set_pir: sensitivity '{sensitivity}' is not integer")
        if sensitivity is not None and (sensitivity < 1 or sensitivity > 100):
            raise InvalidParameterError(f"set_pir: sensitivity {sensitivity} not in range 1...100")

        pir = {"channel": channel}
        if enable is not None:
            pir["enable"] = 1 if enable else 0
        if reduce_alarm is not None:
            pir["reduceAlarm"] = 1 if reduce_alarm else 0
        if sensitivity is not None:
            pir["sensitive"] = int(101 - sensitivity)

        if interval is not None:
            pir["interval"] = interval
            await self.baichuan.SetPirInfo(pirInfo=pir)
            return

        body: typings.reolink_json = [{"cmd": "SetPirInfo", "action": 0, "param": {"pirInfo": pir}}]
        await self.send_setting(body)

    async def set_md_sensitivity(self, channel: int, value: int) -> None:
        """Set motion detection sensitivity.
        Here the camera web and windows application show a completely different value than set.
        So the calculation <51 - value> makes the "real" value.
        """
        if channel not in self._channels:
            raise InvalidParameterError(f"set_md_sensitivity: no camera connected to channel '{channel}'")
        if channel not in self._md_alarm_settings:
            raise NotSupportedError(f"set_md_sensitivity: md sensitivity on camera {self.camera_name(channel)} is not available")
        if not isinstance(value, int):
            raise InvalidParameterError(f"set_md_sensitivity: sensitivity '{value}' is not integer")
        if value < 1 or value > 50:
            raise InvalidParameterError(f"set_md_sensitivity: sensitivity {value} not in range 1...50")

        body: typings.reolink_json
        if self.api_version("GetMdAlarm") >= 1:
            body = [{"cmd": "SetMdAlarm", "action": 0, "param": {"MdAlarm": {"channel": channel, "useNewSens": 1, "newSens": {"sensDef": int(51 - value)}}}}]
        else:
            body = [
                {
                    "cmd": "SetAlarm",
                    "action": 0,
                    "param": {
                        "Alarm": {
                            "channel": channel,
                            "type": "md",
                            "sens": self._md_alarm_settings[channel]["sens"],
                        }
                    },
                }
            ]
            for setting in body[0]["param"]["Alarm"]["sens"]:
                setting["sensitivity"] = int(51 - value)

        await self.send_setting(body)

    async def set_ai_sensitivity(self, channel: int, value: int, ai_type: str) -> None:
        """Set AI detection sensitivity."""
        if channel not in self._channels:
            raise InvalidParameterError(f"set_ai_sensitivity: no camera connected to channel '{channel}'")
        if channel not in self._ai_alarm_settings:
            raise NotSupportedError(f"set_ai_sensitivity: ai sensitivity on camera {self.camera_name(channel)} is not available")
        if not isinstance(value, int):
            raise InvalidParameterError(f"set_ai_sensitivity: sensitivity '{value}' is not integer")
        if value < 0 or value > 100:
            raise InvalidParameterError(f"set_ai_sensitivity: sensitivity {value} not in range 0...100")
        if not self.supported(channel, f"ai_{ai_type}", any_sub=True):
            raise InvalidParameterError(f"set_ai_sensitivity: ai type '{ai_type}' not supported for channel {channel}, supported types are {self.ai_supported_types(channel)}")

        if self.supported(channel, "ai_yolo"):
            await self.baichuan.set_yolo_settings(channel, ai_type=ai_type, sensitivity=value)
            return

        body: typings.reolink_json = [{"cmd": "SetAiAlarm", "action": 0, "param": {"AiAlarm": {"channel": channel, "ai_type": ai_type, "sensitivity": value}}}]
        await self.send_setting(body)

    async def set_ai_delay(self, channel: int, value: int, ai_type: str) -> None:
        """Set AI detection delay time in seconds."""
        if channel not in self._channels:
            raise InvalidParameterError(f"set_ai_delay: no camera connected to channel '{channel}'")
        if channel not in self._ai_alarm_settings:
            raise NotSupportedError(f"set_ai_delay: ai delay on camera {self.camera_name(channel)} is not available")
        if not isinstance(value, int):
            raise InvalidParameterError(f"set_ai_delay: delay '{value}' is not integer")
        if value < 0 or value > 8:
            raise InvalidParameterError(f"set_ai_delay: delay {value} not in range 0...8")
        if not self.supported(channel, f"ai_{ai_type}", any_sub=True):
            raise InvalidParameterError(f"set_ai_delay: ai type '{ai_type}' not supported for channel {channel}, supported types are {self.ai_supported_types(channel)}")

        if self.supported(channel, "ai_yolo"):
            await self.baichuan.set_yolo_settings(channel, ai_type=ai_type, delay=value)
            return

        body: typings.reolink_json = [{"cmd": "SetAiAlarm", "action": 0, "param": {"AiAlarm": {"channel": channel, "ai_type": ai_type, "stay_time": value}}}]
        await self.send_setting(body)

    async def set_image(
        self, channel: int, bright: int | None = None, contrast: int | None = None, saturation: int | None = None, hue: int | None = None, sharpen: int | None = None
    ) -> None:
        """Set image adjustments."""
        _image = {"Image": {"channel": channel}}

        if bright is not None:
            if not self.supported(channel, "isp_bright"):
                raise NotSupportedError(f"set_image: bright on camera {self.camera_name(channel)} is not available")
            if not isinstance(bright, int):
                raise InvalidParameterError(f"set_image: bright '{bright}' is not integer")
            if bright < 0 or bright > 255:
                raise InvalidParameterError(f"set_image: bright {bright} not in range 0...255")
            _image["Image"]["bright"] = bright

        if contrast is not None:
            if not self.supported(channel, "isp_contrast"):
                raise NotSupportedError(f"set_image: contrast on camera {self.camera_name(channel)} is not available")
            if not isinstance(contrast, int):
                raise InvalidParameterError(f"set_image: contrast '{contrast}' is not integer")
            if contrast < 0 or contrast > 255:
                raise InvalidParameterError(f"set_image: contrast {contrast} not in range 0...255")
            _image["Image"]["contrast"] = contrast

        if saturation is not None:
            if not self.supported(channel, "isp_satruation"):
                raise NotSupportedError(f"set_image: saturation on camera {self.camera_name(channel)} is not available")
            if not isinstance(saturation, int):
                raise InvalidParameterError(f"set_image: saturation '{saturation}' is not integer")
            if saturation < 0 or saturation > 255:
                raise InvalidParameterError(f"set_image: saturation {saturation} not in range 0...255")
            _image["Image"]["saturation"] = saturation

        if hue is not None:
            if not self.supported(channel, "isp_hue"):
                raise NotSupportedError(f"set_image: hue on camera {self.camera_name(channel)} is not available")
            if not isinstance(hue, int):
                raise InvalidParameterError(f"set_image: hue '{hue}' is not integer")
            if hue < 0 or hue > 255:
                raise InvalidParameterError(f"set_image: hue {hue} not in range 0...255")
            _image["Image"]["hue"] = hue

        if sharpen is not None:
            if not self.supported(channel, "isp_sharpen"):
                raise NotSupportedError(f"set_image: sharpen on camera {self.camera_name(channel)} is not available")
            if not isinstance(sharpen, int):
                raise InvalidParameterError(f"set_image: sharpen '{sharpen}' is not integer")
            if sharpen < 0 or sharpen > 255:
                raise InvalidParameterError(f"set_image: sharpen {sharpen} not in range 0...255")
            _image["Image"]["sharpen"] = sharpen

        body: typings.reolink_json = [{"cmd": "SetImage", "param": _image}]
        await self.send_setting(body)

    async def request_vod_files(
        self,
        channel: int,
        start: datetime,
        end: datetime,
        status_only: bool = False,
        stream: Optional[str] = None,
        split_time: timedelta | None = None,
        trigger: typings.VOD_trigger | None = None,
    ) -> tuple[list[typings.VOD_search_status], list[typings.VOD_file]]:
        """Send search VOD-files command."""
        if channel not in self._stream_channels:
            raise InvalidParameterError(f"Request VOD files: no camera connected to channel '{channel}'")
        if start > end:
            raise InvalidParameterError(f"Request VOD files: start date '{start}' needs to be before end date '{end}'")

        if stream is None:
            stream = self._stream

        if not self.is_nvr or self.is_hub:
            split_time = None

        trigger_dict: dict[str, typings.VOD_trigger] = {}
        if not status_only:
            # Search the files and the triggers of the files concurrently using Baichuan
            coroutines: list[Any] = [self.baichuan.search_vod_files(channel, start, end, stream)]
            if self.supported(None, "replay_trigger"):
                coroutines.append(self.baichuan.search_vod_type(channel=channel, start=start, end=end, stream=stream, split_time=split_time))
            results = await asyncio.gather(*coroutines, return_exceptions=True)
            bc_files = results[0]
            bc_types = results[1] if len(results) > 1 else None

            if isinstance(bc_types, ReolinkError):
                _LOGGER.debug("Error while searching VOD type: %s", bc_types)
            elif isinstance(bc_types, BaseException):
                raise bc_types
            elif bc_types is not None:
                trigger_dict, trigger_vods = bc_types
                if trigger is not None:
                    return [], trigger_vods[trigger]

            if isinstance(bc_files, ReolinkError):
                if self.baichuan_only:
                    raise bc_files  # No HTTP(s) API to fall back on
                _LOGGER.debug("Error while searching VOD files using Baichuan, trying HTTP(s): %s", bc_files)
            elif isinstance(bc_files, BaseException):
                raise bc_files
            else:
                vod_files = self._split_vod_files(bc_files, split_time)
                if trigger is not None:
                    # search_vod_type not supported or failed, filter on the triggers parsed from the file names
                    return [], [file for file in vod_files if trigger in file.triggers]
                for file in vod_files:
                    file.bc_triggers = trigger_dict.get(file.start_time_id)
                return [], vod_files

        iLogicChannel = 0
        if stream.startswith("autotrack_") or stream.startswith("telephoto_"):
            iLogicChannel = 1
            stream = stream.removeprefix("autotrack_")
            stream = stream.removeprefix("telephoto_")

        if status_only and self.baichuan_only:
            # No HTTP(s) API, the Search cmd has no Baichuan equivalent
            statuses = await self.baichuan.search_vod_days(channel, start, end)
            return statuses, []

        times = [(start, end)]
        if status_only:
            times = []
            end_month = end.month + (end.year - start.year) * 12
            for month_year in range(end_month, start.month - 1, -2):
                month = int((month_year - 0.5) % 12 + 0.5)
                year = start.year + int((month_year - 0.5) / 12)
                if month_year > start.month:
                    start_month = start.replace(year=year, month=month, day=1, hour=0, minute=0) - timedelta(minutes=5)
                else:
                    start_month = start.replace(year=year, month=month, day=1, hour=0, minute=0)
                times.append((start_month, start.replace(year=year, month=month, day=1, hour=0, minute=5)))

        body = []
        for time in times:
            search_body: dict = {
                "cmd": "Search",
                "action": 0,
                "param": {
                    "Search": {
                        "channel": channel,
                        "onlyStatus": 1 if status_only else 0,
                        "streamType": stream,
                        "StartTime": datetime_to_reolink_time(time[0]),
                        "EndTime": datetime_to_reolink_time(time[1]),
                    }
                },
            }
            if iLogicChannel:
                search_body["param"]["Search"]["iLogicChannel"] = 1
            body.append(search_body)

        if not body:
            raise InvalidParameterError(f"Request VOD files: no search body, start date '{start}' end date '{end}'")

        try:
            json_data = await self.send(body, {"cmd": "Search"}, expected_response_type="json")
        except ReolinkError:
            if status_only:
                statuses = await self.baichuan.search_vod_days(channel, start, end)
                return statuses, []
            raise

        if status_only and any(data.get("code", -1) != 0 for data in json_data):
            # The Search cmd returned an error without raising, try Baichuan before giving up
            try:
                statuses = await self.baichuan.search_vod_days(channel, start, end)
            except ReolinkError as err:
                _LOGGER.debug("Host %s:%s: Request VOD files: Baichuan search for recording days failed: %s", self._host, self._port, err)
            else:
                return statuses, []

        statuses = []
        vod_files = []
        for data in json_data:
            if data.get("code", -1) != 0:
                raise ApiError(f"Host: {self._host}:{self._port}: Request VOD files: API returned error code {data.get('code', -1)}, response: {json_data}")

            search_result = data.get("value", {}).get("SearchResult", {})
            if "Status" not in search_result:
                continue

            statuses.extend([typings.VOD_search_status(status) for status in search_result["Status"]])
            if status_only:
                continue

            if "File" not in search_result:
                # When there are now recordings available in the indicated time window, "File" will not be in the response.
                continue

            vod_files.extend([typings.VOD_file(file, self.timezone()) for file in search_result["File"]])

        if not statuses:
            # When there are now recordings at all, their will be no "Status"
            _LOGGER.debug("Host %s:%s: Request VOD files: no 'Status' in the response, most likely their are no recordings: %s", self._host, self._port, json_data)

        vod_files = self._split_vod_files(vod_files, split_time)
        for file in vod_files:
            file.bc_triggers = trigger_dict.get(file.start_time_id)

        return statuses, vod_files

    def _split_vod_files(self, vod_files: list[typings.VOD_file], split_time: timedelta | None) -> list[typings.VOD_file]:
        """Split the recoding files in smaller time chunks"""
        if not split_time:
            return vod_files

        split_vod_files = []
        for file in vod_files:
            split_start = reolink_time_to_datetime(file.data["StartTime"])
            file_end = reolink_time_to_datetime(file.data["EndTime"])
            while file_end - split_start > split_time + timedelta(minutes=1):
                data = file.data.copy()
                data["StartTime"] = datetime_to_reolink_time(split_start)
                data["EndTime"] = datetime_to_reolink_time(split_start + split_time)
                split_vod_files.append(typings.VOD_file(data, self.timezone()))
                split_start = split_start + split_time
            if file_end - split_start > timedelta(seconds=0):
                if file_end - split_start > split_time:
                    split_delta = (file_end - split_start) / 2
                    data = file.data.copy()
                    data["StartTime"] = datetime_to_reolink_time(split_start)
                    data["EndTime"] = datetime_to_reolink_time(split_start + split_delta)
                    split_vod_files.append(typings.VOD_file(data, self.timezone()))
                    split_start = split_start + split_delta
                data = file.data.copy()
                data["StartTime"] = datetime_to_reolink_time(split_start)
                data["EndTime"] = datetime_to_reolink_time(file_end)
                split_vod_files.append(typings.VOD_file(data, self.timezone()))
        return split_vod_files

    async def send_setting(self, body: typings.reolink_json, wait_before_get: int = 0, getcmd: str = "") -> None:
        command = body[0]["cmd"]
        _LOGGER.debug(
            'Sending command: "%s" to: %s:%s with body: %s',
            command,
            self._host,
            self._port,
            body,
        )

        try:
            json_data = await self.send(body, {"cmd": command}, expected_response_type="json")
        except InvalidContentTypeError as err:
            raise InvalidContentTypeError(f"Command '{command}': {str(err)}") from err
        except NoDataError as err:
            raise NoDataError(f"Host: {self._host}:{self._port}: error receiving response for command '{command}'") from err

        _LOGGER.debug("Response from cmd '%s' from %s:%s: %s", command, self._host, self._port, json_data)

        try:
            if (json_data[0]["code"] != 0 or json_data[0].get("value", {}).get("rspCode", -1) != 200) and not json_data[0].get("Baichuan_fallback_succes", False):
                _LOGGER.debug("ApiError for command '%s', response: %s", command, json_data)
                err_mess: dict = json_data[0]["error"]
                rspCode = json_data[0].get("value", err_mess)["rspCode"]
                detail = json_data[0].get("value", err_mess).get("detail", "")
                raise ApiError(f"cmd '{command}': API returned error code {json_data[0]['code']}, response code {rspCode}/{detail}", rspCode=rspCode)
        except KeyError as err:
            raise UnexpectedDataError(f"Host {self._host}:{self._port}: received an unexpected response from command '{command}': {json_data}") from err

        if not getcmd and command[:3] == "Set":
            getcmd = command.replace("Set", "Get")
        if getcmd:
            ch = search_channel(body)
            if wait_before_get > 0:
                await asyncio.sleep(wait_before_get)
            await self.get_state(cmd=getcmd, ch=ch)

    @overload
    async def send(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        expected_response_type: Literal["json"],
        retry: int = RETRY_ATTEMPTS,
    ) -> typings.reolink_json: ...

    @overload
    async def send(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        expected_response_type: Literal["image/jpeg"],
        retry: int = RETRY_ATTEMPTS,
    ) -> bytes: ...

    @overload
    async def send(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        expected_response_type: Literal["text/html"],
        retry: int = RETRY_ATTEMPTS,
    ) -> str: ...

    @overload
    async def send(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        expected_response_type: Literal["application/octet-stream"],
        retry: int = RETRY_ATTEMPTS,
    ) -> aiohttp.ClientResponse: ...

    @overload
    async def send(
        self,
        body: typings.reolink_json,
        *,
        expected_response_type: Literal["json"],
        retry: int = RETRY_ATTEMPTS,
    ) -> typings.reolink_json: ...

    @overload
    async def send(
        self,
        body: typings.reolink_json,
        *,
        expected_response_type: Literal["image/jpeg"],
        retry: int = RETRY_ATTEMPTS,
    ) -> bytes: ...

    @overload
    async def send(
        self,
        body: typings.reolink_json,
        *,
        expected_response_type: Literal["text/html"],
        retry: int = RETRY_ATTEMPTS,
    ) -> str: ...

    @overload
    async def send(
        self,
        body: typings.reolink_json,
        *,
        expected_response_type: Literal["application/octet-stream"],
        retry: int = RETRY_ATTEMPTS,
    ) -> aiohttp.ClientResponse: ...

    async def send(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None = None,
        expected_response_type: Literal["json", "image/jpeg", "text/html", "application/octet-stream"] = "json",
        retry: int = RETRY_ATTEMPTS,
    ) -> typings.reolink_json | bytes | str | aiohttp.ClientResponse:
        """
        If a body contains more than MAX_CHUNK_ITEMS requests, split it up in chunks.
        Otherwise you get a 'error': {'detail': 'send failed', 'rspCode': -16} response.
        """
        len_body = len(body)
        if len_body <= MAX_CHUNK_ITEMS or expected_response_type != "json":
            return await self.send_chunk(body, param, expected_response_type, retry)

        response: typings.reolink_json = []
        for chunk in range(0, len_body, MAX_CHUNK_ITEMS):
            chunk_end = min(chunk + MAX_CHUNK_ITEMS, len_body)
            _LOGGER.debug("sending chunks %i:%i of total %i requests", chunk + 1, chunk_end, len_body)
            response.extend(await self.send_chunk(body[chunk:chunk_end], param, expected_response_type, retry))

        return response

    @overload
    async def send_chunk(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        expected_response_type: Literal["json"],
        retry: int,
    ) -> typings.reolink_json: ...

    @overload
    async def send_chunk(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        expected_response_type: Literal["image/jpeg"],
        retry: int,
    ) -> bytes: ...

    @overload
    async def send_chunk(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        expected_response_type: Literal["text/html"],
        retry: int,
    ) -> str: ...

    @overload
    async def send_chunk(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        expected_response_type: Literal["application/octet-stream"],
        retry: int,
    ) -> aiohttp.ClientResponse: ...

    async def send_chunk(
        self,
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        expected_response_type: Literal["json", "image/jpeg", "text/html", "application/octet-stream"],
        retry: int,
    ) -> typings.reolink_json | bytes | str | aiohttp.ClientResponse:
        """Generic send method."""
        retry = retry - 1

        if self.baichuan_only:
            return await self._baichuan_alternative(body, expected_response_type)

        cmds = [cmd.get("cmd", "") for cmd in body]
        filtered_idxs: dict[int, tuple[str, int]] = {}
        if expected_response_type in ["image/jpeg", "application/octet-stream"]:
            cur_command = "" if param is None else param.get("cmd", "")
            is_login_logout = False
        else:
            cur_command = "" if len(cmds) == 0 else cmds[0]
            is_login_logout = cur_command in ["Login", "Logout"]

        if not is_login_logout:
            await self._login_open_port()
            if self.baichuan_only:  # another check needed in case this is the first command
                return await self._baichuan_alternative(body, expected_response_type)

        if not param:
            param = {}
        if cur_command == "Login":
            param["token"] = "null"
        elif self._token is not None:
            param["token"] = self._token

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("%s/%s:%s::send() HTTP Request params =\n%s\n", self.nvr_name, self._host, self._port, self.hide_password(param))

        # filter baichuan fallbacks and broken cmds
        filtered_body = body
        if expected_response_type == "json" and (self.baichuan_cmds or self.broken_cmds):
            filtered_body = body.copy()
            coroutines = []
            for idx, cmd_i in enumerate(cmds):
                if cmd_i in self.baichuan_cmds:
                    # Strip cmds for which the baichuan fallback succeded
                    func = self.baichuan.cmd_funcs[cmd_i]
                    args = body[idx].get("param", {})
                    coroutines.append((idx, cmd_i, func(**args)))
                    continue
                if cmd_i in self.broken_cmds:
                    # Strip cmds known to hang this firmware (see broken_cmds)
                    filtered_idxs[idx] = (cmd_i, -8)
            if coroutines:
                results = await asyncio.gather(*[cor[2] for cor in coroutines], return_exceptions=True)
                for i, result in enumerate(results):
                    idx, baichuan_cmd, _ = coroutines[i]
                    if isinstance(result, ReolinkError):
                        _LOGGER.debug("Baichuan failed for %s: %s", baichuan_cmd, str(result))
                        continue
                    if isinstance(result, BaseException):
                        raise result
                    _LOGGER.debug("Used Baichuan for %s successfully", baichuan_cmd)
                    filtered_idxs[idx] = (baichuan_cmd, -9998)
            # filter the body
            for idx in sorted(filtered_idxs, reverse=True):
                filtered_body.pop(idx)
            if not filtered_body and filtered_idxs:
                _LOGGER.debug("No commands left after Baichuan/Broken cmd filtering, continuing with parsing")
                return await self._parse_json("[]", filtered_idxs, body, param, retry)

        if self._aiohttp_session.closed:
            self._aiohttp_session = self._get_aiohttp_session()

        try:
            data: bytes | str
            if expected_response_type == "image/jpeg":
                async with asyncio.timeout(self.timeout + 5):
                    async with self._send_mutex:
                        response = await self._aiohttp_session.get(url=self._url, params=param, allow_redirects=False, timeout=self._timeout)

                    data = await response.read()  # returns bytes
            elif expected_response_type == "application/octet-stream":
                async with self._send_mutex:
                    dl_timeout = aiohttp.ClientTimeout(connect=self.timeout, sock_read=self.timeout)
                    response = await self._aiohttp_session.get(url=self._url, params=param, allow_redirects=False, timeout=dl_timeout)

                data = ""  # Response will be a file and be large, pass the response instead of reading it here.
                if response.content_type == "text/html":
                    data = await response.text(encoding="utf-8")  # Error occured, read the error message
            else:
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    _LOGGER.debug("%s/%s:%s::send() HTTP Request body =\n%s\n", self.nvr_name, self._host, self._port, self.hide_password(filtered_body))

                async with asyncio.timeout(self.timeout + 5):
                    async with self._send_mutex:
                        response = await self._aiohttp_session.post(url=self._url, json=filtered_body, params=param, allow_redirects=False, timeout=self._timeout)

                    data = await response.text(encoding="utf-8")  # returns str

            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "%s/%s:%s::send() HTTP Response status = %s, content-type = (%s).", self.nvr_name, self._host, self._port, response.status, response.content_type
                )
                if cur_command == "Search" and len(data) > 10000:
                    _LOGGER_DATA.debug("%s/%s:%s::send() HTTP Response (VOD search) data scrapped because it's too large.", self.nvr_name, self._host, self._port)
                elif cur_command in ["Snap", "Download"]:
                    _LOGGER_DATA.debug("%s/%s:%s::send() HTTP Response (snapshot/download) data scrapped because it's too large.", self.nvr_name, self._host, self._port)
                else:
                    _LOGGER_DATA.debug("%s/%s:%s::send() HTTP Response data:\n%s\n", self.nvr_name, self._host, self._port, self.hide_password(data))

            if len(data) < 500 and response.content_type == "text/html":
                if isinstance(data, bytes):
                    login_err = b'detail" : "please login first' in data and cur_command != "Logout"
                    cred_err = (
                        b'"detail" : "invalid user"' in data
                        or b'"detail" : "login failed"' in data
                        or b'"detail" : "password wrong"' in data
                        or b"Login has been locked" in data
                    )
                else:
                    login_err = ('"detail" : "please login first"' in data) and cur_command != "Logout"
                    cred_err = (
                        '"detail" : "invalid user"' in data or '"detail" : "login failed"' in data or '"detail" : "password wrong"' in data or "Login has been locked" in data
                    )
                if login_err or cred_err:
                    try:
                        json_data = json_loads(data)
                        detail = json_data[0]["error"]["detail"]
                    except Exception:
                        detail = ""
                    response.release()
                    await self.expire_session()
                    if cred_err and cur_command == "Login":
                        raise CredentialsInvalidError(f"Host {self._host}:{self._port}: Invalid credentials during login, '{detail}'")
                    if retry <= 0:
                        if cred_err and cur_command != "Logout":
                            raise CredentialsInvalidError(f"Host {self._host}:{self._port}: Invalid credentials after retries, '{detail}'")
                        raise LoginError(f"Host {self._host}:{self._port}: LoginError: received '{detail}'")
                    _LOGGER.debug(
                        'Host %s:%s: "invalid login" response, trying to login again and retry the command.',
                        self._host,
                        self._port,
                    )
                    return await self.send(body, param, expected_response_type, retry)

            if is_login_logout and response.status == 300:
                response.release()
                raise ApiError(
                    f"API returned HTTP status ERROR code {response.status}/{response.reason}, this may happen if you use HTTP and the camera expects HTTPS",
                    rspCode=response.status,
                )

            if response.status in [404, 502] and retry > 0:
                _LOGGER.debug("Host %s:%s: %s/%s response, trying to login again and retry the command.", self._host, self._port, response.status, response.reason)
                response.release()
                await self.expire_session()
                return await self.send(body, param, expected_response_type, retry)

            if response.status >= 400 or (is_login_logout and response.status != 200):
                response.release()
                raise ApiError(f"API returned HTTP status ERROR code {response.status}/{response.reason}", rspCode=response.status)

            expected_content_type: list[str] = [expected_response_type]
            if expected_response_type == "json":
                expected_content_type = ["text/html"]
            if expected_response_type == "application/octet-stream":
                # Reolink typo "apolication/octet-stream" instead of "application/octet-stream"
                expected_content_type = ["application/octet-stream", "apolication/octet-stream"]
            if response.content_type not in expected_content_type:
                response.release()
                err_mess = f"Expected type '{expected_content_type[0]}' but received '{response.content_type}'"
                if response.content_type == "text/html":
                    if isinstance(data, bytes):
                        data = data.decode("utf8")
                    err_mess = f"{err_mess}, response: {data}"
                raise InvalidContentTypeError(err_mess)

            if expected_response_type == "json" and isinstance(data, str):
                return await self._parse_json(data, filtered_idxs, body, param, retry)

            if expected_response_type == "image/jpeg" and isinstance(data, bytes):
                return data

            if expected_response_type == "text/html" and isinstance(data, str):
                return data

            if expected_response_type == "application/octet-stream":
                # response needs to be read or released from the calling function
                return response

            response.release()
            raise InvalidContentTypeError(f"Expected {expected_response_type}, unexpected data received: {data!r}")
        except (aiohttp.ClientConnectorError, aiohttp.ClientOSError, aiohttp.ServerConnectionError, aiohttp.ClientPayloadError) as err:
            if retry <= 0:
                _LOGGER.debug("Host %s:%s: connection error: %s", self._host, self._port, str(err))
                await self.expire_session()
                raise ReolinkConnectionError(f"Host {self._host}:{self._port}: connection error: {str(err)}") from err
            _LOGGER.debug("Host %s:%s: connection error, trying again: %s", self._host, self._port, str(err))
            if time_now() - self.baichuan.last_privacy_on < 60:
                await asyncio.sleep(7.5)
            return await self.send(body, param, expected_response_type, retry)
        except UnicodeDecodeError as err:
            if retry <= 0:
                raise InvalidContentTypeError(
                    f"Error decoding response to text: {str(err)}, from commands {cmds}, " f"content type '{response.content_type}', charset '{response.charset}'"
                ) from err
            if retry == 1 and len(body) > 1 and expected_response_type == "json":
                _LOGGER.debug(
                    "Host %s error decoding response to text: %s, retrying by sending each command separately",
                    self._host,
                    str(err),
                )
                json_data_sep = []
                for command in body:
                    try:
                        # since len(body) will be 1, it is safe to increase retry to 2 for the individual command, this can not be reached again.
                        json_data_sep.extend(await self.send([command], param, expected_response_type, retry + 1))
                    except ReolinkError as individual_err:
                        json_data_sep.append({"cmd": "Failed", "code": 1, "error": {"detail": f"Error decoding response to {command}", "rspCode": -9999}})
                        _LOGGER.debug("Error decoding response to text during separete sending retry of cmd '%s' got error: %s", command, str(individual_err))
                return json_data_sep
            _LOGGER.debug("Error decoding response to text: %s, trying again", str(err))
            await self.expire_session(unsubscribe=False)
            return await self.send(body, param, expected_response_type, retry)
        except asyncio.TimeoutError as err:
            if retry <= 0:
                _LOGGER.debug(
                    "Host %s:%s: connection timeout. Please check the connection to this host.",
                    self._host,
                    self._port,
                )
                await self.expire_session()
                raise ReolinkTimeoutError(f"Host {self._host}:{self._port}: Timeout error: {str(err)}") from err
            _LOGGER.debug(
                "Host %s:%s: connection timeout, trying again.",
                self._host,
                self._port,
            )
            return await self.send(body, param, expected_response_type, retry)
        except RuntimeError as err:
            if self._aiohttp_session.closed and retry > 0:
                # catch RuntimeError("Session is closed") from aiohttp, can happen due to async
                _LOGGER.debug("Host %s:%s: aiohttp session closed, retrying.", self._host, self._port)
                return await self.send(body, param, expected_response_type, retry)
            _LOGGER.error('Host %s:%s: RuntimeError "%s" occurred, traceback:\n%s\n', self._host, self._port, str(err), traceback.format_exc())
            await self.expire_session()
            raise err
        except ApiError as err:
            _LOGGER.error("Host %s:%s: API error: %s.", self._host, self._port, str(err))
            await self.expire_session(unsubscribe=False)
            raise err
        except CredentialsInvalidError as err:
            _LOGGER.error(str(err))
            raise err
        except InvalidContentTypeError as err:
            _LOGGER.debug("Host %s:%s: content type error: %s.", self._host, self._port, str(err))
            if expected_response_type != "image/jpeg":
                await self.expire_session(unsubscribe=False)
            raise err
        except Exception as err:
            _LOGGER.error('Host %s:%s: unknown exception "%s" occurred, traceback:\n%s\n', self._host, self._port, str(err), traceback.format_exc())
            await self.expire_session()
            raise err

    async def _parse_json(
        self,
        data: str,
        filtered_idxs: dict[int, tuple[str, int]],
        body: typings.reolink_json,
        param: dict[str, Any] | None,
        retry: int,
    ) -> typings.reolink_json:
        """Parse a json response."""
        try:
            json_data = json_loads(data)
        except (TypeError, JSONDecodeError) as err:
            if retry <= 0:
                cmds = [cmd.get("cmd", "") for cmd in body]
                raise InvalidContentTypeError(f"Error translating JSON response: {str(err)}, from commands {cmds}, data:\n{data}\n") from err
            _LOGGER.debug("Error translating JSON response: %s, trying again, data:\n%s\n", str(err), self.hide_password(data))
            await self.expire_session(unsubscribe=False)
            return await self.send(body, param, "json", retry)
        if json_data is None:
            await self.expire_session(unsubscribe=False)
            raise NoDataError(f"Host {self._host}:{self._port}: returned no data: {data}")

        def re_insert_filtered(full_json_data: typings.reolink_json, filtered_idxs: dict[int, tuple[str, int]]) -> typings.reolink_json:
            # Re-inserted as error placeholders so the caller's index mapping is preserved.
            for idx, tup in sorted(filtered_idxs.items()):
                cmd, code = tup
                if code == -8:
                    full_json_data.insert(idx, {"cmd": cmd, "code": 1, "error": {"detail": "cmd blacklisted on this firmware", "rspCode": code}})
                else:
                    full_json_data.insert(idx, {"cmd": cmd, "Baichuan_fallback_succes": True, "code": 1, "error": {"detail": "used baichuan instead", "rspCode": code}})
            return full_json_data

        sent_body_len = len(body) - len(filtered_idxs)
        if len(json_data) != sent_body_len and sent_body_len > 1:
            # Some firmwares collapse a multi-cmd batch into a single error response
            # (rspCode -8 "timeout" or -10 "protocol") when one cmd misbehaves;
            # treat that like a mismatch and skip the sleep + batch retry.
            is_global_timeout = (
                len(json_data) == 1 and isinstance(json_data[0], dict) and json_data[0].get("code") == 1 and json_data[0].get("error", {}).get("rspCode", 0) < 0
            )
            if retry <= 0:
                raise UnexpectedDataError(
                    f"Host {self._host}:{self._port} error mapping responses to requests, received {len(json_data)} responses while requesting {sent_body_len} responses",
                )
            if not is_global_timeout:
                # back-off a bit, this is mostly caused by a timeout error because the camera is too busy
                await asyncio.sleep(5)
            # filter out the already succeded baichuan fallbacks/broken cmds
            for idx in sorted(filtered_idxs, reverse=True):
                body.pop(idx)
            if is_global_timeout or retry == 1:
                if is_global_timeout:
                    _LOGGER.debug(
                        "Host %s:%s: device returned a single global timeout for a batch of %s commands, retrying each separately",
                        self._host,
                        self._port,
                        sent_body_len,
                    )
                else:
                    _LOGGER.debug(
                        "Host %s:%s error mapping responses to requests, received %s responses while requesting %s responses, retrying each separately",
                        self._host,
                        self._port,
                        len(json_data),
                        sent_body_len,
                    )
                json_data_sep: typings.reolink_json = []
                for command in body:
                    cmd_name = command.get("cmd", "")
                    try:
                        # since len(body) will be 1, it is safe to increase retry to 2 for the individual command, this can not be reached again.
                        res = await self.send([command], param, "json", retry + 1)
                    except ReolinkError as err:
                        if not is_global_timeout:
                            raise UnexpectedDataError(
                                f"Host {self._host}:{self._port} error mapping responses to requests, originally received {len(json_data)} responses "
                                f"while requesting {sent_body_len} responses, during separete sending retry of cmd '{command}' got error: {str(err)}",
                            ) from err
                        _LOGGER.debug("Host %s: cmd '%s' failed during global-timeout split: %s", self._host, cmd_name, err)
                        res = [{"cmd": cmd_name, "code": 1, "error": {"detail": str(err), "rspCode": -8}}]
                    json_data_sep.extend(res)
                    if (
                        cmd_name
                        and cmd_name not in self.broken_cmds
                        and res
                        and isinstance(res[0], dict)
                        and res[0].get("code") == 1
                        and res[0].get("error", {}).get("rspCode") == -8
                    ):
                        _LOGGER.warning(
                            "Host %s:%s: command '%s' returns timeout (-8) on its own, blacklisting it for this session",
                            self._host,
                            self._port,
                            cmd_name,
                        )
                        self.broken_cmds.add(cmd_name)
                return re_insert_filtered(json_data_sep, filtered_idxs)

            _LOGGER.debug(
                "Host %s:%s error mapping responses to requests, received %s responses while requesting %s responses, trying again",
                self._host,
                self._port,
                len(json_data),
                sent_body_len,
            )
            await self.expire_session(unsubscribe=False)
            # re-insert the already succeded baichuan fallbacks/broken cmds in the final response
            filtered_json_data = await self.send(body, param, "json", retry)
            return re_insert_filtered(filtered_json_data, filtered_idxs)

        # re-insert baichuan fallbacks/broken cmds
        re_insert_filtered(json_data, filtered_idxs)

        # retry commands that have not been received by the camera (battery cam waking from sleep)
        retry_cmd = []
        retry_idxs = []
        coroutines = []
        for idx, cmd_data in enumerate(json_data):
            if cmd_data["code"] != 0:
                cmd_body = body[idx]
                cmd = cmd_body.get("cmd", "")
                rsp_code = cmd_data.get("error", {}).get("rspCode", 0)
                args = cmd_body.get("param", {})
                channel = args.get("channel")
                if channel is not None and not self.camera_online(channel) and cmd != "GetChnTypeInfo":
                    # GetChnTypeInfo needed to check camera_online
                    _LOGGER.debug("Host %s: skipping baichuan fallback for %s of channel %s because it is offline", self._host, cmd, channel)
                    continue
                # check if baichuan has a fallback function
                if cmd not in self.baichuan_cmds and cmd in self.baichuan.cmd_funcs and rsp_code in [-4, -9, -12, -13, -16, -17]:
                    func = self.baichuan.cmd_funcs[cmd]
                    coroutines.append((idx, cmd, func(**args)))
                elif rsp_code in [-12, -13, -17]:
                    # add to the list of cmds to retry
                    retry_cmd.append(cmd_body)
                    retry_idxs.append(idx)
        if coroutines and retry > 0:
            results = await asyncio.gather(*[cor[2] for cor in coroutines], return_exceptions=True)
            for i, result in enumerate(results):
                idx, cmd, _ = coroutines[i]
                if isinstance(result, ReolinkError):
                    _LOGGER.debug("Baichuan fallback failed for %s: %s", cmd, str(result))
                    json_data[idx]["Baichuan_fallback_succes"] = False
                else:
                    _LOGGER.debug("Baichuan fallback succeeded for %s", cmd)
                    json_data[idx]["Baichuan_fallback_succes"] = True
                    self.baichuan_cmds.add(cmd)
        if retry_cmd and retry > 0:
            _LOGGER.debug(
                "cmd %s: returned response code %s/%s, retrying in 1.0 s",
                [cmd.get("cmd") for cmd in retry_cmd],
                [json_data[idx].get("error", {}).get("rspCode") for idx in retry_idxs],
                [json_data[idx].get("error", {}).get("detail") for idx in retry_idxs],
            )
            await asyncio.sleep(1.0)  # give the battery cam time to wake
            retry_data = await self.send(retry_cmd, param, "json", retry)
            for idx, retry_resp in enumerate(retry_data):
                json_data[retry_idxs[idx]] = retry_resp
        return json_data

    async def _baichuan_alternative(
        self,
        body: typings.reolink_json,
        expected_response_type: Literal["json", "image/jpeg", "text/html", "application/octet-stream"],
    ) -> typings.reolink_json:
        """Send commands using Baichuan if HTTP(s) API not supported."""
        if expected_response_type != "json":
            raise NotSupportedError(f"Host {self._host} only supports Baichuan, response type {expected_response_type} not supported")

        coroutines = []
        json_data = []
        for idx, cmd_data in enumerate(body):
            cmd = cmd_data.get("cmd", "")
            if cmd in self.baichuan.cmd_funcs:
                json_data.append({"cmd": cmd, "Baichuan_fallback_succes": False, "code": 1, "error": {"detail": "used baichuan only", "rspCode": -9997}})
                func = self.baichuan.cmd_funcs[cmd]
                args = cmd_data.get("param", {})
                coroutines.append((idx, cmd, func(**args)))
            else:
                json_data.append(
                    {"cmd": cmd, "Baichuan_fallback_succes": False, "code": 1, "error": {"detail": f"cmd {cmd} not supported by Baichuan, no HTTP(s) API", "rspCode": -9996}}
                )
                _LOGGER.debug("Host %s: cmd %s not supported by Baichuan, no HTTP(s) API", self._host, cmd)

        if coroutines:
            results = await asyncio.gather(*[cor[2] for cor in coroutines], return_exceptions=True)
            for i, result in enumerate(results):
                idx, cmd, _ = coroutines[i]
                if isinstance(result, (LoginError, ReolinkConnectionError)):
                    raise result
                if isinstance(result, ReolinkError):
                    json_data[idx]["error"]["detail"] = str(result)
                    if isinstance(result, ApiError):
                        json_data[idx]["error"]["rspCode"] = result.rspCode
                    _LOGGER.debug("Baichuan failed for %s: %s", cmd, str(result))
                    continue
                if isinstance(result, BaseException):
                    raise result
                json_data[idx]["Baichuan_fallback_succes"] = True

        return json_data

    @overload
    async def send_reolink_com(
        self,
        URL: str,
    ) -> dict[str, Any]: ...

    @overload
    async def send_reolink_com(
        self,
        URL: str,
        expected_response_type: Literal["application/octet-stream"],
    ) -> aiohttp.ClientResponse: ...

    @overload
    async def send_reolink_com(
        self,
        URL: str,
        expected_response_type: Literal["application/json"],
        user_agent: str,
    ) -> dict[str, Any]: ...

    @overload
    async def send_reolink_com(
        self,
        URL: str,
        expected_response_type: Literal["application/octet-stream"],
        user_agent: str,
    ) -> aiohttp.ClientResponse: ...

    async def send_reolink_com(
        self,
        URL: str,
        expected_response_type: Literal["application/json"] | Literal["application/octet-stream"] = "application/json",
        user_agent: str = "reolink_aio",
    ) -> dict[str, Any] | aiohttp.ClientResponse:
        """Generic send method for reolink.com site."""

        if self._aiohttp_session.closed:
            self._aiohttp_session = self._get_aiohttp_session()

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("%s requesting reolink.com '%s'", self.nvr_name, self.hide_password(URL))

        com_timeout_sec = 2 * self.timeout
        com_timeout = aiohttp.ClientTimeout(total=com_timeout_sec)
        try:
            async with asyncio.timeout(com_timeout_sec + 5):
                response = await self._aiohttp_session.get(url=URL, headers={"user-agent": user_agent}, timeout=com_timeout)
        except (aiohttp.ClientConnectorError, aiohttp.ClientOSError, aiohttp.ServerConnectionError) as err:
            raise ReolinkConnectionError(f"Connetion error to {self.hide_password(URL)}: {str(err)}") from err
        except asyncio.TimeoutError as err:
            raise ReolinkTimeoutError(f"Timeout requesting {self.hide_password(URL)}: {str(err)}") from err

        if response.status != 200:
            response.release()
            raise ApiError(f"Request to {self.hide_password(URL)} returned HTTP status ERROR code {response.status}/{response.reason}", rspCode=response.status)

        if response.content_type != expected_response_type:
            response.release()
            raise InvalidContentTypeError(f"Request to {self.hide_password(URL)}, expected type '{expected_response_type}' but received '{response.content_type}'")

        if expected_response_type == "application/octet-stream":
            return response

        try:
            async with asyncio.timeout(com_timeout_sec):
                data = await response.text()
        except (aiohttp.ClientConnectorError, aiohttp.ClientOSError, aiohttp.ServerConnectionError) as err:
            raise ReolinkConnectionError(f"Connetion error reading response from {self.hide_password(URL)}: {str(err)}") from err
        except asyncio.TimeoutError as err:
            raise ReolinkTimeoutError(f"Timeout reading response from {self.hide_password(URL)}: {str(err)}") from err

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER_DATA.debug("%s reolink.com response: %s\n", self.nvr_name, data)

        try:
            json_data = json_loads(data)
        except (TypeError, JSONDecodeError) as err:
            raise InvalidContentTypeError(
                f"Error translating JSON response: {str(err)}, from {self.hide_password(URL)}, " f"content type '{response.content_type}', data:\n{data}\n"
            ) from err

        if json_data is None:
            raise NoDataError(f"Request to {self.hide_password(URL)} returned no data: {data}")

        resp_code = json_data.get("result", {}).get("code", 0)
        if resp_code != 0:
            raise ApiError(f"Request to {self.hide_password(URL)} returned error code {resp_code}, data:\n{json_data}", rspCode=resp_code)

        return json_data

    ##############################################################################
    # WEBHOOK managing
    async def webhook_add(self, channel: int, webhook_url: str) -> None:
        """
        Add a new webhook, reolink web interface -> settings -> survailance -> push -> For developers.
        Webhook will be called on motion or AI person/vehicle/animal.
        Webhook will only be called if push is on, the corresponding type is on and the scheduale on that time is enabled.
        """
        if not self.supported(channel, "webhook"):
            raise NotSupportedError(f"Webhooks not supported on camera {self.camera_name(channel)}")

        await self.get_state("GetWebHook")

        index = None
        # use same index if webhook already used before
        for webhook in self._webhook_settings[channel]["WebHook"]:
            if webhook_url == webhook["hookUrl"]:
                index = webhook["index"]
                break

        # if not used before find the first index not in use, if all in use default to idx 0
        if index is None:
            index = 0
            for webhook in self._webhook_settings[channel]["WebHook"]:
                if webhook["indexEnable"] == -1:
                    index = webhook["index"]
                    break

        body: typings.reolink_json = [
            {
                "cmd": "SetWebHook",
                "action": 0,
                "param": {"WebHook": {"channel": channel, "index": index, "indexEnable": 1, "hookUrl": webhook_url, "bCustom": 0, "hookBody": ""}},
            }
        ]
        await self.send_setting(body)

    async def webhook_test(self, channel: int, webhook_url: str) -> None:
        """Send a test message to a webhook"""
        if not self.supported(channel, "webhook"):
            raise NotSupportedError(f"Webhooks not supported on camera {self.camera_name(channel)}")

        body: typings.reolink_json = [
            {
                "cmd": "TestWebHook",
                "action": 0,
                "param": {"WebHook": {"alarmChannel": channel, "type": 3, "source": "hook", "hookUrl": webhook_url, "bCustom": 0, "hookBody": ""}},
            }
        ]
        try:
            await self.send_setting(body)
        except ApiError as err:
            raise ApiError(f"Webhook test for url '{webhook_url}' failed: {str(err)}", rspCode=err.rspCode) from err

    async def webhook_remove(self, channel: int, webhook_url: str) -> None:
        """Remove a webhook"""
        if not self.supported(channel, "webhook"):
            raise NotSupportedError(f"Webhooks not supported on camera {self.camera_name(channel)}")

        await self.get_state("GetWebHook")

        index = None
        for webhook in self._webhook_settings[channel]["WebHook"]:
            if webhook_url == webhook["hookUrl"]:
                index = webhook["index"]
                break

        if index is None:
            return

        body: typings.reolink_json = [
            {
                "cmd": "SetWebHook",
                "action": 0,
                "param": {"WebHook": {"channel": channel, "index": index, "indexEnable": -1, "hookUrl": webhook_url, "bCustom": 0, "hookBody": ""}},
            }
        ]
        await self.send_setting(body)

    async def webhook_disable(self, channel: int, webhook_url: str) -> None:
        """Disable a webhook"""
        if not self.supported(channel, "webhook"):
            raise NotSupportedError(f"Webhooks not supported on camera {self.camera_name(channel)}")

        await self.get_state("GetWebHook")

        index = None
        for webhook in self._webhook_settings[channel]["WebHook"]:
            if webhook_url == webhook["hookUrl"]:
                index = webhook["index"]
                break

        if index is None:
            return

        body: typings.reolink_json = [
            {
                "cmd": "SetWebHook",
                "action": 0,
                "param": {"WebHook": {"channel": channel, "index": index, "indexEnable": 0, "hookUrl": webhook_url, "bCustom": 0, "hookBody": ""}},
            }
        ]
        await self.send_setting(body)

    ##############################################################################
    # SUBSCRIPTION managing
    def renewtimer(self, sub_type: SubType = SubType.all) -> int:
        """Return the renew time in seconds. Negative if expired."""
        if sub_type == SubType.all:
            t_push = self.renewtimer(SubType.push)
            t_long_poll = self.renewtimer(SubType.long_poll)
            if t_long_poll == -1:
                return t_push
            if t_push == -1:
                return t_long_poll
            return min(t_push, t_long_poll)

        if sub_type not in self._subscription_time_difference or sub_type not in self._subscription_termination_time:
            return -1

        diff = self._subscription_termination_time[sub_type] - datetime.utcnow()
        return int(diff.total_seconds())

    def subscribed(self, sub_type: Literal[SubType.push, SubType.long_poll] = SubType.push) -> bool:
        return sub_type in self._subscription_manager_url and self.renewtimer(sub_type) > 0

    def convert_time(self, time) -> Optional[datetime]:
        """Convert time object to printable."""
        try:
            return datetime.strptime(time, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None

    async def calc_time_difference(self, local_time, remote_time) -> float:
        """Calculate the time difference between local and remote."""
        return remote_time.timestamp() - local_time.timestamp()

    async def get_digest(self) -> dict:
        """Get the authorisation digest."""
        time_created = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")

        raw_nonce = uuid4().bytes
        nonce = base64.b64encode(raw_nonce)

        sha1 = hashlib.sha1()
        sha1.update(raw_nonce + time_created.encode("utf8") + self._password.encode("utf8"))
        raw_digest = sha1.digest()
        digest_pwd = base64.b64encode(raw_digest)

        return {
            "UsernameToken": str(uuid4()),
            "Username": self._username,
            "PasswordDigest": digest_pwd.decode("utf8"),
            "Nonce": nonce.decode("utf8"),
            "Created": time_created,
        }

    async def subscription_send(self, headers, data, timeout: aiohttp.ClientTimeout | None = None, mutex: asyncio.Lock | None = None) -> str:
        """Send subscription data to the camera."""
        if self.baichuan.privacy_mode():
            await self._check_privacy_mode()

        if self._subscribe_url is None:
            await self.get_state("GetNetPort")

        if self._subscribe_url is None:
            raise NotSupportedError(f"subscription_send: failed to retrieve subscribe_url from {self._host}:{self._port}")

        _LOGGER.debug(
            "Host %s:%s: subscription request data:\n%s\n",
            self._host,
            self._port,
            data,
        )

        if self._aiohttp_session.closed:
            self._aiohttp_session = self._get_aiohttp_session()

        if timeout is None:
            timeout = self._timeout
        if mutex is None:
            mutex = self._send_mutex
        timeout_sec = timeout.total or DEFAULT_TIMEOUT

        try:
            async with asyncio.timeout(timeout_sec + 5):
                async with mutex:
                    response = await self._aiohttp_session.post(
                        url=self._subscribe_url,
                        data=data,
                        headers=headers,
                        allow_redirects=False,
                        timeout=timeout,
                    )

                response_text = await response.text()

            _LOGGER.debug(
                "Host %s:%s: subscription got response status: %s. Payload:\n%s\n",
                self._host,
                self._port,
                response.status,
                response_text,
            )

            if response.status != 200:
                if response.status == 400 and "SOAP-ENV:Fault" in response_text and self.api_version("onvif") <= 1:
                    raise NotSupportedError(
                        f"Host {self._host}:{self._port}: subscription request got HTTP status response "
                        f"{response.status}: {response.reason} with 'SOAP-ENV:Fault' as response text"
                    )
                raise ApiError(
                    f"Host {self._host}:{self._port}: subscription request got a response with wrong HTTP status {response.status}: {response.reason}", rspCode=response.status
                )

            return response_text

        except (aiohttp.ClientConnectorError, aiohttp.ClientOSError, aiohttp.ServerConnectionError) as err:
            raise ReolinkConnectionError(f"Host {self._host}:{self._port}: connection error: {str(err)}.") from err
        except asyncio.TimeoutError as err:
            raise ReolinkTimeoutError(f"Host {self._host}:{self._port}: connection timeout exception.") from err

    async def subscribe(self, webhook_url: str | None = None, sub_type: Literal[SubType.push, SubType.long_poll] = SubType.push, retry: bool = False) -> None:
        """Subscribe to ONVIF events."""
        headers = templates.HEADERS
        if sub_type == SubType.push:
            headers.update(templates.SUBSCRIBE_ACTION)
            template = templates.SUBSCRIBE_XML
        elif sub_type == SubType.long_poll:
            headers.update(templates.PULLPOINT_ACTION)
            template = templates.PULLPOINT_XML
        else:
            raise SubscriptionError(f"Host {self._host}:{self._port}: subscription type '{sub_type}' not supported")

        parameters = {
            "InitialTerminationTime": f"PT{SUBSCRIPTION_TERMINATION_TIME}M",
        }
        if webhook_url is not None and sub_type == SubType.push:
            parameters["Address"] = webhook_url

        parameters.update(await self.get_digest())
        local_time = datetime.utcnow()

        xml = template.format(**parameters)

        try:
            response = await self.subscription_send(headers, xml)
        except NotSupportedError as err:
            raise err
        except ReolinkError as err:
            if not retry:
                _LOGGER.debug("Reolink %s subscribe error: %s", sub_type, str(err))
                await self.unsubscribe_all(sub_type)
                await self.subscribe(webhook_url, sub_type, retry=True)
                return
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to subscribe {sub_type}: {str(err)}") from err
        root = XML.fromstring(response)

        address_element = root.find(".//{http://www.w3.org/2005/08/addressing}Address")
        if address_element is None:
            if not retry:
                await self.unsubscribe_all(sub_type)
                await self.subscribe(webhook_url, sub_type, retry=True)
                return
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to subscribe {sub_type}, could not find subscription manager url")
        sub_manager_url = address_element.text

        if sub_manager_url is None:
            if not retry:
                await self.unsubscribe_all(sub_type)
                await self.subscribe(webhook_url, sub_type, retry=True)
                return
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to subscribe {sub_type}, subscription manager url not available")
        self._subscription_manager_url[sub_type] = sub_manager_url

        current_time_element = root.find(".//{http://docs.oasis-open.org/wsn/b-2}CurrentTime")
        if current_time_element is None:
            if not retry:
                await self.unsubscribe_all(sub_type)
                await self.subscribe(webhook_url, sub_type, retry=True)
                return
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to subscribe {sub_type}, could not find CurrentTime")
        remote_time = self.convert_time(current_time_element.text)

        if remote_time is None:
            if not retry:
                await self.unsubscribe_all(sub_type)
                await self.subscribe(webhook_url, sub_type, retry=True)
                return
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to subscribe {sub_type}, CurrentTime not available")

        self._subscription_time_difference[sub_type] = await self.calc_time_difference(local_time, remote_time)

        termination_time_element = root.find(".//{http://docs.oasis-open.org/wsn/b-2}TerminationTime")
        if termination_time_element is None:
            if not retry:
                await self.unsubscribe_all(sub_type)
                await self.subscribe(webhook_url, sub_type, retry=True)
                return
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to subscribe {sub_type}, could not find TerminationTime")

        termination_time = self.convert_time(termination_time_element.text)
        if termination_time is None:
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to subscribe {sub_type}, TerminationTime not available")

        self._subscription_termination_time[sub_type] = termination_time - timedelta(seconds=self._subscription_time_difference[sub_type])

        _LOGGER.debug(
            "%s, local time: %s, camera time: %s (difference: %s), termination time: %s",
            sub_type,
            local_time.strftime("%Y-%m-%d %H:%M"),
            remote_time.strftime("%Y-%m-%d %H:%M"),
            self._subscription_time_difference[sub_type],
            self._subscription_termination_time[sub_type].strftime("%Y-%m-%d %H:%M"),
        )

        return

    async def renew(self, sub_type: Literal[SubType.push, SubType.long_poll] = SubType.push) -> None:
        """Renew the ONVIF event subscription."""
        if not self.subscribed(sub_type):
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to renew {sub_type} subscription, not previously subscribed")

        headers = templates.HEADERS
        headers.update(templates.RENEW_ACTION)
        template = templates.RENEW_XML

        parameters = {
            "To": self._subscription_manager_url[sub_type],
            "TerminationTime": f"PT{SUBSCRIPTION_TERMINATION_TIME}M",
        }

        parameters.update(await self.get_digest())
        local_time = datetime.utcnow()

        xml = template.format(**parameters)

        try:
            response = await self.subscription_send(headers, xml)
        except ReolinkError as err:
            await self.unsubscribe_all(sub_type)
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to renew {sub_type} subscription: {str(err)}") from err
        root = XML.fromstring(response)

        current_time_element = root.find(".//{http://docs.oasis-open.org/wsn/b-2}CurrentTime")
        if current_time_element is None:
            await self.unsubscribe_all(sub_type)
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to renew {sub_type} subscription, could not find CurrentTime")
        remote_time = self.convert_time(current_time_element.text)

        if remote_time is None:
            await self.unsubscribe_all(sub_type)
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to renew {sub_type} subscription, CurrentTime not available")

        self._subscription_time_difference[sub_type] = await self.calc_time_difference(local_time, remote_time)

        # The Reolink renew functionality has a bug: it always returns the INITIAL TerminationTime.
        # By adding the duration to the CurrentTime parameter, the new termination time can be calculated.
        # This will not work before the Reolink bug gets fixed on all devices
        # termination_time_element = root.find('.//{http://docs.oasis-open.org/wsn/b-2}TerminationTime')
        # if termination_time_element is None:
        #     await self.unsubscribe_all(sub_type)
        #     raise SubscriptionError(f"Host {self._host}:{self._port}: failed to renew {sub_type} subscription, unexpected response")
        # remote_termination_time = self.convert_time(termination_time_element.text)
        # if remote_termination_time is None:
        #     await self.unsubscribe_all(sub_type)
        #     raise SubscriptionError(f"Host {self._host}:{self._port}: failed to renew {sub_type} subscription, unexpected response")
        # self._subscription_termination_time[sub_type] = remote_termination_time - timedelta(seconds = self._subscription_time_difference[sub_type])
        self._subscription_termination_time[sub_type] = local_time + timedelta(minutes=SUBSCRIPTION_TERMINATION_TIME)

        _LOGGER.debug(
            "Renewed subscription successfully, local time: %s, camera time: %s (difference: %s), termination time: %s",
            local_time.strftime("%Y-%m-%d %H:%M"),
            remote_time.strftime("%Y-%m-%d %H:%M"),
            self._subscription_time_difference[sub_type],
            self._subscription_termination_time[sub_type].strftime("%Y-%m-%d %H:%M"),
        )

    async def pull_point_request(self) -> list[int] | None:
        """Request message from ONVIF pull point."""
        if not self.subscribed(SubType.long_poll):
            raise SubscriptionError(f"Host {self._host}:{self._port}: failed to request pull point message, not yet subscribed")

        headers = templates.HEADERS
        headers.update(templates.PULLMESSAGE_ACTION)
        template = templates.PULLMESSAGE_XML

        parameters = {
            "To": self._subscription_manager_url[SubType.long_poll],
            "Timeout": f"PT{LONG_POLL_TIMEOUT}M",
        }
        parameters.update(await self.get_digest())

        xml = template.format(**parameters)
        _LOGGER.debug("Reolink %s requesting ONVIF pull point message", self.nvr_name)

        timeout = aiohttp.ClientTimeout(total=LONG_POLL_TIMEOUT * 60 + 30, connect=self.timeout)

        # If a firmware update is in progress, quite sending pull_point_requests (only one not using send_mutex)
        while self._updating:
            await asyncio.sleep(10)

        try:
            response = await self.subscription_send(headers, xml, timeout, mutex=self._long_poll_mutex)
        except ReolinkError as err:
            raise SubscriptionError(f"Failed to request pull point message: {str(err)}") from err

        root = XML.fromstring(response)
        if root.find(".//{http://docs.oasis-open.org/wsn/b-2}NotificationMessage") is None:
            _LOGGER.debug("Reolink %s received ONVIF pull point message without event", self.nvr_name)
            return []

        _LOGGER.debug("Reolink %s received ONVIF pull point event", self.nvr_name)

        return await self.ONVIF_event_callback(response, root)

    async def unsubscribe(self, sub_type: SubType = SubType.all) -> None:
        """Unsubscribe from ONVIF events."""
        if sub_type == SubType.all:
            await self.unsubscribe(SubType.push)
            await self.unsubscribe(SubType.long_poll)
            return

        if sub_type in self._subscription_manager_url:
            headers = templates.HEADERS
            headers.update(templates.UNSUBSCRIBE_ACTION)
            template = templates.UNSUBSCRIBE_XML

            parameters = {"To": self._subscription_manager_url[sub_type]}
            parameters.update(await self.get_digest())

            xml = template.format(**parameters)

            try:
                await self.subscription_send(headers, xml)
            except ReolinkError as err:
                _LOGGER.error("Error while unsubscribing %s: %s", sub_type, str(err))

            self._subscription_manager_url.pop(sub_type, None)

        self._subscription_termination_time.pop(sub_type, None)
        self._subscription_time_difference.pop(sub_type, None)
        return

    async def unsubscribe_all(self, sub_type: SubType = SubType.all) -> None:
        """Unsubscribe from ONVIF events. Normally only needed during entry initialization/setup, to free possibly dangling subscriptions."""
        await self.unsubscribe(sub_type)

        if self._is_nvr and sub_type in [SubType.push, SubType.all]:
            _LOGGER.debug("Attempting to unsubscribe previous (dead) sessions notifications...")

            headers = templates.HEADERS
            headers.update(templates.UNSUBSCRIBE_ACTION)
            template = templates.UNSUBSCRIBE_XML

            # These work for RLN8-410 NVR, so up to 3 maximum subscriptions on it
            for idx in range(0, 3):
                parameters = {"To": f"http://{self._host}:{self._onvif_port}/onvif/Notification?Idx=00_{idx}"}
                parameters.update(await self.get_digest())
                xml = template.format(**parameters)
                try:
                    await self.subscription_send(headers, xml)
                except ReolinkError as err:
                    _LOGGER.debug("Expected error from unsubscribing all: %s", str(err))

    async def ONVIF_event_callback(self, data: str, root: XML.Element | None = None) -> list[int] | None:
        """Handle incoming ONVIF event from the webhook called by the Reolink device."""
        _LOGGER_DATA.debug("ONVIF event callback from '%s' received payload:\n%s", self.nvr_name, data)

        event_channels: list[int] = []
        contains_channels = False

        sub_type: Literal[SubType.push, SubType.long_poll]
        if root is None:
            sub_type = SubType.push
            root = XML.fromstring(data)
        else:
            sub_type = SubType.long_poll
        for message in root.iter("{http://docs.oasis-open.org/wsn/b-2}NotificationMessage"):
            channel = None

            # find NotificationMessage Rule (type of event)
            topic_element = message.find("{http://docs.oasis-open.org/wsn/b-2}Topic[@Dialect='http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet']")
            if topic_element is None or topic_element.text is None:
                continue
            rule = basename(topic_element.text)
            if not rule:
                continue

            # find camera channel
            if self.num_channels == 1:
                channel = self.channels[0]
            else:
                source_element = message.find(".//{http://www.onvif.org/ver10/schema}SimpleItem[@Name='Source']")
                if source_element is None:
                    source_element = message.find(".//{http://www.onvif.org/ver10/schema}SimpleItem[@Name='VideoSourceConfigurationToken']")
                if source_element is not None and "Value" in source_element.attrib:
                    try:
                        channel = int(source_element.attrib["Value"])
                    except ValueError:
                        if f"ONVIF_{rule}_invalid_channel" not in self._log_once:
                            self._log_once.add(f"ONVIF_{rule}_invalid_channel")
                            _LOGGER.warning("Reolink ONVIF event '%s' data contained invalid channel '%s', issuing poll instead", rule, source_element.attrib["Value"])

            if channel is None:
                # Unknown which channel caused the event, poll all channels
                if f"ONVIF_{rule}_no_channel" not in self._log_once:
                    self._log_once.add(f"ONVIF_{rule}_no_channel")
                    _LOGGER.warning("Reolink ONVIF event '%s' does not contain channel", rule)
                if not await self.get_motion_state_all_ch():
                    _LOGGER.error("Could not poll motion state after receiving ONVIF event with unknown channel")
                return None

            if channel not in self.channels:
                # Channel has no camera connected, ignoring this notification
                contains_channels = True
                continue

            key = "State"
            if rule == "Motion":
                key = "IsMotion"
            data_element = message.find(f".//\u007bhttp://www.onvif.org/ver10/schema\u007dSimpleItem[@Name='{key}']")
            if data_element is None or "Value" not in data_element.attrib:
                if f"ONVIF_{rule}_no_data" not in self._log_once:
                    self._log_once.add(f"ONVIF_{rule}_no_data")
                    _LOGGER.warning("ONVIF event '%s' did not contain data:\n%s", rule, data)
                continue

            if rule not in ["Motion", "MotionAlarm", "FaceDetect", "PeopleDetect", "VehicleDetect", "DogCatDetect", "Package", "Visitor"]:
                if f"ONVIF_unknown_{rule}" not in self._log_once:
                    self._log_once.add(f"ONVIF_unknown_{rule}")
                    _LOGGER.warning("ONVIF event with unknown rule: '%s'", rule)
                continue

            if channel not in event_channels:
                event_channels.append(channel)
            if rule in ["FaceDetect", "PeopleDetect", "VehicleDetect", "DogCatDetect", "Package", "Visitor"]:
                self._onvif_only_motion[sub_type] = False

            state = data_element.attrib["Value"] == "true"
            _LOGGER.debug("Reolink %s ONVIF event channel %s, %s: %s", self.nvr_name, channel, rule, state)

            if rule == "Motion":
                self._motion_detection_states[(channel, None)] = state
            elif rule == "MotionAlarm":
                self._motion_detection_states[(channel, None)] = state
            elif rule == "Visitor":
                self._visitor_states[channel] = state
            else:
                ai_type = {"FaceDetect": "face", "PeopleDetect": "people", "VehicleDetect": "vehicle", "DogCatDetect": "dog_cat", "Package": "package"}[rule]
                ai_states = self._ai_detection_states.get((channel, None), {})
                if ai_type in ai_states:
                    ai_states[ai_type] = state

        if not event_channels and not contains_channels:
            # ONVIF notification withouth known events
            if "ONVIF_no_known" not in self._log_once:
                self._log_once.add("ONVIF_no_known")
                _LOGGER.warning("Reolink ONVIF notification received withouth any known events:\n%s", data)
            if not await self.get_motion_state_all_ch():
                _LOGGER.error("Could not poll motion state after receiving ONVIF event without any known events")
            return None

        if self._onvif_only_motion[sub_type] and any(self.supported(ch, "ai") for ch in event_channels):
            # Poll all other states since not all cameras have rich notifications including the specific events
            if f"ONVIF_only_motion_{sub_type}" not in self._log_once:
                self._log_once.add(f"ONVIF_only_motion_{sub_type}")
                _LOGGER.debug("Reolink model '%s' appears to not support rich notifications for %s", self.model, sub_type)
            if not await self.get_ai_state_all_ch():
                _LOGGER.error("Could not poll AI event state after receiving ONVIF event with only motion event")
            return None

        return event_channels


class Chime:
    """Reolink chime class."""

    def __init__(self, host: Host, dev_id: int, channel: int | None) -> None:
        self.host = host
        self.dev_id = dev_id
        self.channel = channel
        self.name: str = "Chime"
        self.volume: int | None = None
        self.silent_time: int = 0
        self.led_state: bool | None = None
        self.connect_state: int | None = None
        self.event_info: dict[str, dict[str, int]] | None = None
        self.sw_version: str | None = None
        self._log_once: set[str] = set()
        self._tone_names: dict[str, str | None] = {}

    def __repr__(self) -> str:
        if self.channel is None:
            return f"<Chime name: {self.name}, id: {self.dev_id}, volume: {self.volume}, online: {self.online}, silent: {self.silent_time} s>"
        return f"<Chime name: {self.name}, id: {self.dev_id}, ch: {self.channel}, volume: {self.volume}, online: {self.online}, silent: {self.silent_time} s>"

    @property
    def chime_event_types(self) -> list[str]:
        if self.event_info is None:
            return []
        return list(self.event_info.keys())

    @property
    def online(self) -> bool:
        if self.channel is not None and not self.host.camera_online(self.channel):
            return False
        if self.connect_state == 2:
            return True
        return False

    def tone(self, event_type: str) -> int | None:
        if self.event_info is None:
            return None
        state = self.event_info.get(event_type, {}).get("switch")
        if state is None:
            return None
        if state != 1:
            return -1
        return self.event_info.get(event_type, {}).get("musicId")

    def update_enums(self) -> None:
        self._tone_names = {}
        for event_type in self.chime_event_types:
            tone = self.tone(event_type)
            tone_name = None
            if tone is not None:
                try:
                    tone_name = ChimeToneEnum(tone).name
                except (ValueError, KeyError):
                    if f"tone_name_{event_type}" not in self._log_once:
                        self._log_once.add(f"tone_name_{event_type}")
                        _LOGGER.exception("Reolink chime '%s' has an unknown value", self.name)
            self._tone_names[event_type] = tone_name

    def tone_name(self, event_type: str) -> str | None:
        return self._tone_names.get(event_type)

    async def play(self, tone_id: int) -> None:
        tone_id_list = [val.value for val in ChimeToneEnum]
        tone_id_list.remove(-1)
        if tone_id not in tone_id_list:
            raise InvalidParameterError(f"play_chime: tone_id {tone_id} not in {tone_id_list}")

        param = {"id": self.dev_id, "option": 4, "musicId": tone_id}
        if self.channel is not None:
            param["channel"] = self.channel

        body = [{"cmd": "DingDongOpt", "action": 0, "param": {"DingDong": param}}]
        await self.host.send_setting(body)

    async def set_silent_time(self, time: int) -> None:
        if time < 0 or time > 43200:
            raise InvalidParameterError(f"set_silent_time: value {time} not in 0-43200")

        await self.host.baichuan.set_ding_dong_silent(chime_id=self.dev_id, time=time, channel=self.channel)

    async def set_option(self, volume: int | None = None, led: bool | None = None) -> None:
        if self.volume is None or self.led_state is None:
            await self.host.get_state("DingDongOpt")

        if volume is None:
            volume = self.volume
        elif volume < 0 or volume > 4:
            raise InvalidParameterError(f"set_chime_volume: value {volume} not in 0-4")
        if led is None:
            led = self.led_state
        led_state = 1 if led else 0

        param = {"id": self.dev_id, "option": 3, "name": self.name, "volLevel": volume, "ledState": led_state}
        if self.channel is not None:
            param["channel"] = self.channel

        body = [
            {
                "cmd": "DingDongOpt",
                "action": 0,
                "param": {"DingDong": param},
            }
        ]
        await self.host.send_setting(body, getcmd="DingDongOpt")

    async def set_tone(self, event_type: str, tone_id: int) -> None:
        tone_id_list = [val.value for val in ChimeToneEnum]
        if tone_id not in tone_id_list:
            raise InvalidParameterError(f"set_chime_tone: tone_id {tone_id} not in {tone_id_list}")
        if event_type not in self.chime_event_types:
            raise InvalidParameterError(f"set_chime_tone: event type '{event_type}' not supported, supported types are {self.chime_event_types}")

        state = 1
        if tone_id == -1:
            current_tone_id = self.tone(event_type)
            if current_tone_id == -1 or current_tone_id is None:
                tone_id = 1
            else:
                tone_id = current_tone_id
            state = 0

        if event_type == "md" and "other" in self.chime_event_types:
            event_type = "other"

        params = {"ringId": self.dev_id, "type": {event_type: {"switch": state, "musicId": tone_id}}}
        if self.channel is not None:
            params["channel"] = self.channel

        # body = [{"cmd": "SetDingDongCfg", "action": 0, "param": {"DingDongCfg": param}}]
        param = {"DingDongCfg": params}
        await self.host.baichuan.SetDingDongCfg(**param)
        await self.host.baichuan.GetDingDongCfg(self.channel)

    async def remove(self) -> None:
        param = {"id": self.dev_id, "option": 1}
        if self.channel is not None:
            param["channel"] = self.channel

        body = [{"cmd": "DingDongOpt", "action": 0, "param": {"DingDong": param}}]
        try:
            await self.host.send_setting(body)
        except ReolinkError as err:
            _LOGGER.warning("Error while removing chime %s, channel %s: %s", self.dev_id, self.channel, str(err))
