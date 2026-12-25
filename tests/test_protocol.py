"""Comprehensive unit tests for qcy_anc.protocol."""

from __future__ import annotations

import unittest

from qcy_anc.protocol import (
    CMD_ANC,
    CMD_BATTERY,
    VENDOR_ID_MELOBUDS_PRO,
    AncMode,
    AncScene,
    AncState,
    CommandBlock,
    ProtocolError,
    decode_frame,
    encode_frame,
    encode_multi_frame,
    encode_query,
    encode_query_anc,
    encode_query_battery,
    encode_set_anc,
    parse_battery_payload,
    parse_manufacturer_data,
)


class TestFrameCodec(unittest.TestCase):
    def test_encode_query_anc(self) -> None:
        self.assertEqual(encode_query_anc(), bytes.fromhex("FF 03 FE 01 17"))

    def test_encode_query_battery(self) -> None:
        self.assertEqual(encode_query_battery(), bytes.fromhex("FF 03 FE 01 2F"))

    def test_encode_query_arbitrary(self) -> None:
        self.assertEqual(encode_query(0x0A), bytes.fromhex("FF 03 FE 01 0A"))

    def test_encode_set_anc_frame(self) -> None:
        self.assertEqual(
            encode_set_anc(AncState.normal()),
            bytes.fromhex("FF 05 17 03 02 00 00"),
        )
        self.assertEqual(
            encode_set_anc(AncState.anc(AncScene.ADAPTIVE)),
            bytes.fromhex("FF 05 17 03 01 05 00"),
        )
        self.assertEqual(
            encode_set_anc(AncState.transparency(5)),
            bytes.fromhex("FF 05 17 03 03 01 04"),
        )

    def test_decode_single_block(self) -> None:
        blocks = decode_frame(bytes.fromhex("FF 05 17 03 01 02 01"))
        self.assertEqual(
            blocks, [CommandBlock(cmd_id=CMD_ANC, params=bytes.fromhex("01 02 01"))]
        )

    def test_decode_multiple_blocks_in_one_frame(self) -> None:
        # 17 03 01 05 00 (5 bytes) + 2F 03 64 5A 80 (5 bytes) -> body_len = 10 (0x0A)
        raw = bytes.fromhex("FF 0A 17 03 01 05 00 2F 03 64 5A 80")
        blocks = decode_frame(raw)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0], CommandBlock(CMD_ANC, bytes.fromhex("01 05 00")))
        self.assertEqual(blocks[1], CommandBlock(CMD_BATTERY, bytes.fromhex("64 5A 80")))

    def test_encode_decode_roundtrip_multi_frame(self) -> None:
        original = [
            CommandBlock(0x17, bytes.fromhex("03 01 06")),
            CommandBlock(0x2F, bytes.fromhex("50 4F 00")),
            CommandBlock(0x99, b""),
        ]
        encoded = encode_multi_frame(original)
        self.assertEqual(decode_frame(encoded), original)

    def test_decode_invalid_frames(self) -> None:
        with self.assertRaises(ProtocolError):
            decode_frame(b"")
        with self.assertRaises(ProtocolError):
            decode_frame(b"\xFF")
        with self.assertRaises(ProtocolError):
            decode_frame(bytes.fromhex("AA 03 FE 01 17"))  # bad header
        with self.assertRaises(ProtocolError):
            decode_frame(bytes.fromhex("FF 06 17 03 01 02"))  # truncated body
        with self.assertRaises(ProtocolError):
            decode_frame(bytes.fromhex("FF 04 17 03 01 02"))  # param_len overflows body
        with self.assertRaises(ProtocolError):
            decode_frame(bytes.fromhex("FF 01 17"))  # missing param_len

    def test_encode_invalid_args(self) -> None:
        with self.assertRaises(ProtocolError):
            encode_frame(0x1FF, b"")
        with self.assertRaises(ProtocolError):
            encode_frame(0x01, b"\x00" * 256)
        with self.assertRaises(ProtocolError):
            encode_query(-1)


class TestAncMappings(unittest.TestCase):
    def test_all_documented_payloads(self) -> None:
        cases = [
            (AncState.normal(), "02 00 00"),
            (AncState.anc(AncScene.ADAPTIVE), "01 05 00"),
            (AncState.anc(AncScene.WIND), "01 04 00"),
            (AncState.anc(AncScene.INDOOR, 1), "01 01 00"),
            (AncState.anc(AncScene.INDOOR, 2), "01 01 01"),
            (AncState.anc(AncScene.INDOOR, 3), "01 01 02"),
            (AncState.anc(AncScene.COMMUTING, 1), "01 02 00"),
            (AncState.anc(AncScene.COMMUTING, 2), "01 02 01"),
            (AncState.anc(AncScene.COMMUTING, 3), "01 02 02"),
            (AncState.anc(AncScene.NOISY, 1), "01 03 00"),
            (AncState.anc(AncScene.NOISY, 2), "01 03 01"),
            (AncState.anc(AncScene.NOISY, 3), "01 03 02"),
            (AncState.transparency(1), "03 01 00"),
            (AncState.transparency(2), "03 01 01"),
            (AncState.transparency(3), "03 01 02"),
            (AncState.transparency(4), "03 01 03"),
            (AncState.transparency(5), "03 01 04"),
            (AncState.transparency(6), "03 01 05"),
            (AncState.transparency(7), "03 01 06"),
        ]
        for state, expected_hex in cases:
            payload = state.to_payload()
            self.assertEqual(payload, bytes.fromhex(expected_hex), state)
            decoded = AncState.from_payload(payload)
            self.assertEqual(decoded, state)

    def test_defaults(self) -> None:
        self.assertEqual(AncState.transparency().level, 5)
        self.assertEqual(AncState.anc(AncScene.INDOOR).level, 3)
        self.assertIsNone(AncState.anc(AncScene.ADAPTIVE).level)
        self.assertIsNone(AncState.anc(AncScene.WIND).level)

    def test_invalid_states_and_payloads(self) -> None:
        with self.assertRaises(ProtocolError):
            AncState(mode=AncMode.NORMAL, scene=AncScene.INDOOR)
        with self.assertRaises(ProtocolError):
            AncState(mode=AncMode.ANC, scene=None)
        with self.assertRaises(ProtocolError):
            AncState.anc(AncScene.INDOOR, level=4)
        with self.assertRaises(ProtocolError):
            AncState.anc(AncScene.INDOOR, level=0)
        with self.assertRaises(ProtocolError):
            AncState(mode=AncMode.ANC, scene=AncScene.ADAPTIVE, level=1)
        with self.assertRaises(ProtocolError):
            AncState.transparency(level=0)
        with self.assertRaises(ProtocolError):
            AncState.transparency(level=8)
        with self.assertRaises(ProtocolError):
            AncState.from_payload(bytes.fromhex("01 02"))  # too short
        with self.assertRaises(ProtocolError):
            AncState.from_payload(bytes.fromhex("09 00 00"))  # unknown mode
        with self.assertRaises(ProtocolError):
            AncState.from_payload(bytes.fromhex("01 09 00"))  # unknown scene
        with self.assertRaises(ProtocolError):
            AncState.from_payload(bytes.fromhex("01 01 05"))  # level out of range
        with self.assertRaises(ProtocolError):
            AncState.from_payload(bytes.fromhex("03 01 07"))  # transparency > 7

    def test_descriptions(self) -> None:
        self.assertIn("Normal", AncState.normal().describe_es())
        self.assertIn("Adaptativo", AncState.anc(AncScene.ADAPTIVE).describe_es())
        self.assertIn("Transporte", AncState.anc(AncScene.COMMUTING, 2).describe_es())
        self.assertIn("Transparencia", AncState.transparency(5).describe_es())


class TestBatteryAndManufacturerData(unittest.TestCase):
    def test_observed_melobuds_pro_advertisement(self) -> None:
        raw = bytes.fromhex("4d4a50016e64640094790cac84606c94a400ac84604b1ba6")
        info = parse_manufacturer_data(raw)
        self.assertEqual(info.vendor_id, VENDOR_ID_MELOBUDS_PRO)
        self.assertTrue(info.is_melobuds_pro)
        self.assertEqual(info.classic_mac, "84:AC:60:A4:94:6C")
        self.assertIsNotNone(info.battery)
        assert info.battery is not None
        self.assertEqual(info.battery.left.percent, 100)
        self.assertFalse(info.battery.left.charging)
        self.assertEqual(info.battery.right.percent, 100)
        self.assertFalse(info.battery.right.charging)
        self.assertIsNone(info.battery.case.percent)
        self.assertFalse(info.battery.case.charging)

    def test_charging_flag_bit7(self) -> None:
        bat = parse_battery_payload(bytes([0x80 | 65, 0x80 | 100, 0x80 | 40]))
        self.assertEqual(bat.left.percent, 65)
        self.assertTrue(bat.left.charging)
        self.assertEqual(bat.right.percent, 100)
        self.assertTrue(bat.right.charging)
        self.assertEqual(bat.case.percent, 40)
        self.assertTrue(bat.case.charging)

    def test_invalid_battery_and_mfg(self) -> None:
        with self.assertRaises(ProtocolError):
            parse_battery_payload(b"\x64\x64")
        with self.assertRaises(ProtocolError):
            parse_manufacturer_data(b"\x4d")
        bat = parse_battery_payload(bytes([0xFF, 0x7F, 0x50]))
        self.assertIsNone(bat.left.percent)
        self.assertTrue(bat.left.charging)
        self.assertIsNone(bat.right.percent)
        self.assertFalse(bat.right.charging)
        self.assertEqual(bat.case.percent, 80)

        # Case 0x00 is treated as unknown (closed/unavailable) by default
        bat_hw = parse_battery_payload(bytes.fromhex("64 64 00"))
        self.assertEqual(bat_hw.left.percent, 100)
        self.assertEqual(bat_hw.right.percent, 100)
        self.assertIsNone(bat_hw.case.percent)
        bat_hw_raw = parse_battery_payload(
            bytes.fromhex("64 64 00"), case_zero_is_unknown=False
        )
        self.assertEqual(bat_hw_raw.case.percent, 0)


if __name__ == "__main__":
    unittest.main()
