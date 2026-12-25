"""Pure-Python QCY BLE GATT protocol layer for MeloBuds Pro (HT08).

Protocol details verified against hui1601/Quicky for vendorId 19786 (0x4D4A)
and validated on real QCY MeloBuds Pro hardware.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

# GATT UUIDs
SERVICE_UUID = "0000a001-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID = "00001001-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR_UUID = "00001002-0000-1000-8000-00805f9b34fb"
BATTERY_CHAR_UUID = "00000008-0000-1000-8000-00805f9b34fb"

# BLE Advertisement Manufacturer Data
MANUFACTURER_ID_QCY = 0x521C
VENDOR_ID_MELOBUDS_PRO = 0x4D4A  # 19786

# Protocol framing & command IDs
FRAME_HEADER = 0xFF
CMD_ANC = 0x17
CMD_BATTERY = 0x2F
CMD_QUERY = 0xFE

DEFAULT_TRANSPARENCY_LEVEL = 5  # 1..7 (payload index 4 -> 03 01 04)
DEFAULT_ANC_SCENE_LEVEL = 3  # 1..3 (strongest)

ANC_LEVEL_MIN = 1
ANC_LEVEL_MAX = 3
TRANSPARENCY_LEVEL_MIN = 1
TRANSPARENCY_LEVEL_MAX = 7


class ProtocolError(ValueError):
    """Raised when a QCY protocol frame or payload cannot be parsed/encoded."""


class AncMode(Enum):
    """Top-level ANC operating mode (byte 0 of 0x17 payload)."""

    ANC = 0x01
    NORMAL = 0x02
    TRANSPARENCY = 0x03

    @property
    def cli_name(self) -> str:
        return self.name.lower()

    @property
    def label_es(self) -> str:
        return {
            AncMode.ANC: "Cancelación de ruido",
            AncMode.NORMAL: "Normal",
            AncMode.TRANSPARENCY: "Transparencia",
        }[self]


class AncScene(Enum):
    """ANC scene when mode == AncMode.ANC (byte 1 of 0x17 payload)."""

    INDOOR = 0x01
    COMMUTING = 0x02
    NOISY = 0x03
    WIND = 0x04
    ADAPTIVE = 0x05

    @property
    def cli_name(self) -> str:
        return self.name.lower()

    @property
    def has_levels(self) -> bool:
        return self in (AncScene.INDOOR, AncScene.COMMUTING, AncScene.NOISY)

    @property
    def label_es(self) -> str:
        return {
            AncScene.ADAPTIVE: "Adaptativo",
            AncScene.INDOOR: "Interior",
            AncScene.COMMUTING: "Transporte",
            AncScene.NOISY: "Ruidoso",
            AncScene.WIND: "Antiviento",
        }[self]


ANC_SCENE_FROM_CLI: dict[str, AncScene] = {s.cli_name: s for s in AncScene}
ANC_SCENE_ORDER: tuple[AncScene, ...] = (
    AncScene.ADAPTIVE,
    AncScene.INDOOR,
    AncScene.COMMUTING,
    AncScene.NOISY,
    AncScene.WIND,
)


@dataclass(frozen=True)
class CommandBlock:
    """Single command block inside a QCY protocol frame."""

    cmd_id: int
    params: bytes

    def to_bytes(self) -> bytes:
        if not (0 <= self.cmd_id <= 0xFF):
            raise ProtocolError(f"cmd_id out of range: {self.cmd_id:#x}")
        if len(self.params) > 0xFF:
            raise ProtocolError(f"params too long: {len(self.params)}")
        return bytes([self.cmd_id, len(self.params)]) + self.params

    def __repr__(self) -> str:
        return f"CommandBlock(cmd_id=0x{self.cmd_id:02x}, params={self.params.hex(' ')})"


@dataclass(frozen=True)
class AncState:
    """Decoded or desired state of QCY 0x17 ANC Setting."""

    mode: AncMode
    scene: Optional[AncScene] = None
    level: Optional[int] = None  # 1..3 for Indoor/Commuting/Noisy; 1..7 for Transparency

    def __post_init__(self) -> None:
        if self.mode == AncMode.NORMAL:
            if self.scene is not None or self.level is not None:
                raise ProtocolError("Normal mode does not accept scene or level")
        elif self.mode == AncMode.ANC:
            if self.scene is None:
                raise ProtocolError("ANC mode requires a scene")
            if self.scene.has_levels:
                if self.level is None:
                    object.__setattr__(self, "level", DEFAULT_ANC_SCENE_LEVEL)
                elif not (ANC_LEVEL_MIN <= self.level <= ANC_LEVEL_MAX):
                    raise ProtocolError(
                        f"ANC level for {self.scene.cli_name} must be "
                        f"{ANC_LEVEL_MIN}..{ANC_LEVEL_MAX}, got {self.level}"
                    )
            else:
                if self.level is not None:
                    raise ProtocolError(
                        f"ANC scene {self.scene.cli_name} does not support levels"
                    )
        elif self.mode == AncMode.TRANSPARENCY:
            if self.scene is not None:
                raise ProtocolError("Transparency mode does not accept a scene")
            if self.level is None:
                object.__setattr__(self, "level", DEFAULT_TRANSPARENCY_LEVEL)
            elif not (TRANSPARENCY_LEVEL_MIN <= self.level <= TRANSPARENCY_LEVEL_MAX):
                raise ProtocolError(
                    f"Transparency level must be "
                    f"{TRANSPARENCY_LEVEL_MIN}..{TRANSPARENCY_LEVEL_MAX}, got {self.level}"
                )

    @classmethod
    def normal(cls) -> AncState:
        return cls(mode=AncMode.NORMAL)

    @classmethod
    def anc(cls, scene: AncScene, level: Optional[int] = None) -> AncState:
        if scene.has_levels and level is None:
            level = DEFAULT_ANC_SCENE_LEVEL
        elif not scene.has_levels:
            level = None
        return cls(mode=AncMode.ANC, scene=scene, level=level)

    @classmethod
    def transparency(cls, level: int = DEFAULT_TRANSPARENCY_LEVEL) -> AncState:
        return cls(mode=AncMode.TRANSPARENCY, level=level)

    def to_payload(self) -> bytes:
        """Encode to the 3-byte payload for command 0x17."""
        if self.mode == AncMode.NORMAL:
            return bytes([0x02, 0x00, 0x00])
        if self.mode == AncMode.ANC:
            assert self.scene is not None
            level_byte = (self.level - 1) if (self.scene.has_levels and self.level is not None) else 0x00
            return bytes([0x01, self.scene.value, level_byte])
        if self.mode == AncMode.TRANSPARENCY:
            assert self.level is not None
            return bytes([0x03, 0x01, self.level - 1])
        raise ProtocolError(f"Unsupported ANC mode: {self.mode}")

    @classmethod
    def from_payload(cls, payload: bytes) -> AncState:
        """Decode a 0x17 command payload from hardware notification."""
        if len(payload) < 3:
            raise ProtocolError(
                f"ANC payload too short (expected >= 3 bytes): {payload.hex(' ')}"
            )
        mode_byte, scene_byte, level_byte = payload[0], payload[1], payload[2]
        try:
            mode = AncMode(mode_byte)
        except ValueError as exc:
            raise ProtocolError(
                f"Unknown ANC mode byte 0x{mode_byte:02x} in {payload.hex(' ')}"
            ) from exc

        if mode == AncMode.NORMAL:
            return cls(mode=AncMode.NORMAL)

        if mode == AncMode.ANC:
            try:
                scene = AncScene(scene_byte)
            except ValueError as exc:
                raise ProtocolError(
                    f"Unknown ANC scene byte 0x{scene_byte:02x} in {payload.hex(' ')}"
                ) from exc
            if scene.has_levels:
                level = level_byte + 1
                if not (ANC_LEVEL_MIN <= level <= ANC_LEVEL_MAX):
                    raise ProtocolError(
                        f"Out-of-range ANC level byte 0x{level_byte:02x} "
                        f"for scene {scene.cli_name}: {payload.hex(' ')}"
                    )
                return cls(mode=AncMode.ANC, scene=scene, level=level)
            return cls(mode=AncMode.ANC, scene=scene, level=None)

        # TRANSPARENCY
        level = level_byte + 1
        if not (TRANSPARENCY_LEVEL_MIN <= level <= TRANSPARENCY_LEVEL_MAX):
            raise ProtocolError(
                f"Out-of-range transparency level byte 0x{level_byte:02x}: "
                f"{payload.hex(' ')}"
            )
        return cls(mode=AncMode.TRANSPARENCY, level=level)

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode.cli_name,
            "scene": self.scene.cli_name if self.scene else None,
            "level": self.level,
            "payload": self.to_payload().hex(" "),
            "label_es": self.describe_es(),
        }

    def describe_es(self) -> str:
        if self.mode == AncMode.NORMAL:
            return "Normal (ANC desactivado)"
        if self.mode == AncMode.ANC:
            assert self.scene is not None
            if self.scene.has_levels and self.level is not None:
                return f"ANC — {self.scene.label_es} (nivel {self.level}/{ANC_LEVEL_MAX})"
            return f"ANC — {self.scene.label_es}"
        return f"Transparencia (nivel {self.level}/{TRANSPARENCY_LEVEL_MAX})"

    def describe_en(self) -> str:
        if self.mode == AncMode.NORMAL:
            return "Normal (ANC off)"
        if self.mode == AncMode.ANC:
            assert self.scene is not None
            if self.scene.has_levels and self.level is not None:
                return f"ANC - {self.scene.cli_name} (level {self.level}/{ANC_LEVEL_MAX})"
            return f"ANC - {self.scene.cli_name}"
        return f"Transparency (level {self.level}/{TRANSPARENCY_LEVEL_MAX})"


@dataclass(frozen=True)
class BatteryComponent:
    """Single battery reading (left earbud, right earbud, or charging case)."""

    raw: int
    percent: Optional[int]
    charging: bool

    @classmethod
    def from_byte(cls, value: int, zero_is_unknown: bool = False) -> BatteryComponent:
        charging = bool(value & 0x80)
        level = value & 0x7F
        if level > 100 or (zero_is_unknown and level == 0):
            return cls(raw=value, percent=None, charging=charging)
        return cls(raw=value, percent=level, charging=charging)

    def to_dict(self) -> dict[str, object]:
        return {
            "percent": self.percent,
            "charging": self.charging,
            "raw": self.raw,
        }

    def format_short(self) -> str:
        if self.percent is None:
            return "—"
        suffix = "+" if self.charging else ""
        return f"{self.percent}%{suffix}"


@dataclass(frozen=True)
class BatteryStatus:
    """Battery state for left earbud, right earbud, and charging case."""

    left: BatteryComponent
    right: BatteryComponent
    case: BatteryComponent
    source: str = "unknown"

    def to_dict(self) -> dict[str, object]:
        return {
            "left": self.left.to_dict(),
            "right": self.right.to_dict(),
            "case": self.case.to_dict(),
            "source": self.source,
        }

    def format_es(self) -> str:
        return (
            f"Izquierdo: {self.left.format_short()} | "
            f"Derecho: {self.right.format_short()} | "
            f"Estuche: {self.case.format_short()}"
        )


@dataclass(frozen=True)
class ManufacturerInfo:
    """Parsed BlueZ ManufacturerData for key 0x521C."""

    vendor_id: int
    classic_mac: Optional[str]
    battery: Optional[BatteryStatus]
    raw: bytes

    @property
    def is_melobuds_pro(self) -> bool:
        return self.vendor_id == VENDOR_ID_MELOBUDS_PRO

    def to_dict(self) -> dict[str, object]:
        return {
            "vendor_id": f"0x{self.vendor_id:04x}",
            "vendor_id_int": self.vendor_id,
            "is_melobuds_pro": self.is_melobuds_pro,
            "classic_mac": self.classic_mac,
            "battery": self.battery.to_dict() if self.battery else None,
            "raw": self.raw.hex(),
        }


def encode_multi_frame(blocks: list[CommandBlock] | tuple[CommandBlock, ...]) -> bytes:
    """Encode one or more CommandBlocks into a QCY protocol frame."""
    body = b"".join(block.to_bytes() for block in blocks)
    if len(body) > 0xFF:
        raise ProtocolError(f"Frame body too long: {len(body)} bytes")
    return bytes([FRAME_HEADER, len(body)]) + body


def encode_frame(cmd_id: int, params: bytes = b"") -> bytes:
    """Encode a single command into a QCY protocol frame."""
    return encode_multi_frame((CommandBlock(cmd_id=cmd_id, params=bytes(params)),))


def encode_query(target_cmd: int) -> bytes:
    """Encode a query frame for a given command ID (FF 03 FE 01 <target_cmd>)."""
    if not (0 <= target_cmd <= 0xFF):
        raise ProtocolError(f"target_cmd out of range: {target_cmd:#x}")
    return encode_frame(CMD_QUERY, bytes([target_cmd]))


def encode_query_anc() -> bytes:
    return encode_query(CMD_ANC)


def encode_query_battery() -> bytes:
    return encode_query(CMD_BATTERY)


def encode_set_anc(state: AncState) -> bytes:
    """Encode an ANC set command frame (FF 05 17 03 <mode> <scene> <level>)."""
    return encode_frame(CMD_ANC, state.to_payload())


def decode_frame(data: bytes | bytearray | list[int]) -> list[CommandBlock]:
    """Decode a QCY notification frame into one or more CommandBlocks."""
    raw = bytes(data)
    if len(raw) < 2:
        raise ProtocolError(f"Frame too short ({len(raw)} bytes): {raw.hex(' ')}")
    if raw[0] != FRAME_HEADER:
        raise ProtocolError(
            f"Invalid frame header 0x{raw[0]:02x} (expected 0xff): {raw.hex(' ')}"
        )
    body_len = raw[1]
    end = 2 + body_len
    if len(raw) < end:
        raise ProtocolError(
            f"Truncated frame: header says body_len={body_len}, "
            f"got {len(raw) - 2} bytes: {raw.hex(' ')}"
        )

    blocks: list[CommandBlock] = []
    offset = 2
    while offset < end:
        if offset + 2 > end:
            raise ProtocolError(
                f"Truncated command block header at offset {offset}: {raw.hex(' ')}"
            )
        cmd_id = raw[offset]
        param_len = raw[offset + 1]
        param_start = offset + 2
        param_end = param_start + param_len
        if param_end > end:
            raise ProtocolError(
                f"Truncated command block params for cmd 0x{cmd_id:02x} "
                f"(param_len={param_len}) at offset {offset}: {raw.hex(' ')}"
            )
        blocks.append(CommandBlock(cmd_id=cmd_id, params=raw[param_start:param_end]))
        offset = param_end

    return blocks


def parse_battery_payload(
    payload: bytes | bytearray | list[int],
    source: str = "gatt",
    zero_is_unknown: bool = False,
    case_zero_is_unknown: bool = True,
) -> BatteryStatus:
    """Parse a 3+ byte battery payload (left, right, case)."""
    raw = bytes(payload)
    if len(raw) < 3:
        raise ProtocolError(
            f"Battery payload too short (expected >= 3 bytes): {raw.hex(' ')}"
        )
    return BatteryStatus(
        left=BatteryComponent.from_byte(raw[0], zero_is_unknown=zero_is_unknown),
        right=BatteryComponent.from_byte(raw[1], zero_is_unknown=zero_is_unknown),
        case=BatteryComponent.from_byte(
            raw[2], zero_is_unknown=(zero_is_unknown or case_zero_is_unknown)
        ),
        source=source,
    )


def parse_manufacturer_data(data: bytes | bytearray | list[int]) -> ManufacturerInfo:
    """Parse QCY ManufacturerData payload for key 0x521C.

    Observed MeloBuds Pro layout (24 bytes):
      [0..1]   vendorId big-endian (0x4D4A = 19786)
      [5]      left battery  (bits 0-6 %, bit 7 charging)
      [6]      right battery (bits 0-6 %, bit 7 charging)
      [7]      case battery  (bits 0-6 %, bit 7 charging; 0x00 if unavailable)
      [11..16] scrambled Classic MAC: [12]:[11]:[13]:[16]:[15]:[14]
    """
    raw = bytes(data)
    if len(raw) < 2:
        raise ProtocolError(
            f"Manufacturer data too short ({len(raw)} bytes): {raw.hex()}"
        )
    vendor_id = (raw[0] << 8) | raw[1]

    battery: Optional[BatteryStatus] = None
    if len(raw) >= 8:
        battery = BatteryStatus(
            left=BatteryComponent.from_byte(raw[5], zero_is_unknown=False),
            right=BatteryComponent.from_byte(raw[6], zero_is_unknown=False),
            case=BatteryComponent.from_byte(raw[7], zero_is_unknown=True),
            source="advertisement",
        )

    classic_mac: Optional[str] = None
    if len(raw) >= 17:
        mac_bytes = (raw[12], raw[11], raw[13], raw[16], raw[15], raw[14])
        classic_mac = ":".join(f"{b:02X}" for b in mac_bytes)

    return ManufacturerInfo(
        vendor_id=vendor_id,
        classic_mac=classic_mac,
        battery=battery,
        raw=raw,
    )
