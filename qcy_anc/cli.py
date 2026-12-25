"""Command-line interface for QCY MeloBuds Pro (HT08) controller."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Optional

from .ble import BleError, QcyBleClient
from .protocol import (
    ANC_LEVEL_MAX,
    ANC_LEVEL_MIN,
    ANC_SCENE_FROM_CLI,
    DEFAULT_TRANSPARENCY_LEVEL,
    TRANSPARENCY_LEVEL_MAX,
    TRANSPARENCY_LEVEL_MIN,
    AncScene,
    AncState,
    ProtocolError,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qcy-anc",
        description="Controlador Linux (CLI + GUI) para QCY MeloBuds Pro (HT08)",
    )
    parser.add_argument(
        "--mac",
        help="Dirección MAC BLE opcional (por defecto autodescubre o usa caché)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Mostrar trazas de depuración BLE/GATT",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # status
    p_status = sub.add_parser("status", help="Mostrar batería y estado ANC actual")
    p_status.add_argument(
        "--json", action="store_true", help="Salida en formato JSON"
    )
    p_status.add_argument(
        "--raw", action="store_true", help="Mostrar tramas hex observadas"
    )

    # set
    p_set = sub.add_parser("set", help="Cambiar modo, escena o nivel ANC")
    p_set.add_argument(
        "--json", action="store_true", default=False, help="Salida en formato JSON"
    )
    set_sub = p_set.add_subparsers(dest="target", required=True)

    p_normal = set_sub.add_parser("normal", help="Desactivar ANC (modo Normal)")
    p_normal.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Salida en formato JSON",
    )

    p_anc = set_sub.add_parser("anc", help="Activar cancelación de ruido (ANC)")
    p_anc.add_argument(
        "scene",
        choices=list(ANC_SCENE_FROM_CLI.keys()),
        help="Escena ANC",
    )
    p_anc.add_argument(
        "--level",
        type=int,
        default=None,
        help=f"Nivel ({ANC_LEVEL_MIN}..{ANC_LEVEL_MAX}) para indoor/commuting/noisy",
    )
    p_anc.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Salida en formato JSON",
    )

    p_trans = set_sub.add_parser("transparency", help="Activar modo Transparencia")
    p_trans.add_argument(
        "--level",
        type=int,
        default=DEFAULT_TRANSPARENCY_LEVEL,
        help=f"Nivel ({TRANSPARENCY_LEVEL_MIN}..{TRANSPARENCY_LEVEL_MAX}, defecto: {DEFAULT_TRANSPARENCY_LEVEL})",
    )
    p_trans.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Salida en formato JSON",
    )

    # scan
    p_scan = sub.add_parser("scan", help="Buscar dispositivos QCY por BLE (0x521C)")
    p_scan.add_argument(
        "--timeout",
        type=float,
        default=6.0,
        help="Segundos de escaneo LE (defecto: 6.0)",
    )
    p_scan.add_argument("--json", action="store_true", help="Salida en formato JSON")

    # gui
    sub.add_parser("gui", help="Abrir interfaz gráfica PyQt6")

    return parser


def _resolve_target_state(args: argparse.Namespace) -> AncState:
    if args.target == "normal":
        return AncState.normal()
    if args.target == "anc":
        scene: AncScene = ANC_SCENE_FROM_CLI[args.scene]
        if args.level is not None and not scene.has_levels:
            raise ProtocolError(
                f"La escena '{scene.cli_name}' no admite niveles (--level)"
            )
        return AncState.anc(scene=scene, level=args.level)
    if args.target == "transparency":
        return AncState.transparency(level=args.level)
    raise ProtocolError(f"Objetivo desconocido: {args.target}")


def _cmd_scan(args: argparse.Namespace) -> int:
    with QcyBleClient() as client:
        devices = client.scan(timeout=args.timeout)
    if args.json:
        print(json.dumps([d.to_dict() for d in devices], indent=2, ensure_ascii=False))
        return 0
    if not devices:
        print("No se encontraron dispositivos QCY (0x521C) en el escaneo LE.")
        return 1
    for dev in devices:
        tag = "MeloBuds Pro" if (dev.info and dev.info.is_melobuds_pro) else "QCY"
        rssi = f"{dev.rssi} dBm" if dev.rssi is not None else "—"
        print(f"{dev.address} ({dev.address_type})  [{tag}]  RSSI: {rssi}  {dev.name}")
        if dev.info:
            print(f"  vendorId: 0x{dev.info.vendor_id:04x} ({dev.info.vendor_id})")
            if dev.info.classic_mac:
                print(f"  classic MAC: {dev.info.classic_mac}")
            if dev.info.battery:
                print(f"  batería (adv): {dev.info.battery.format_es()}")
            print(f"  raw: {dev.info.raw.hex()}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    with QcyBleClient() as client:
        dev = client.connect(mac=args.mac)
        battery = None
        battery_error = None
        try:
            battery = client.get_battery()
        except BleError as exc:
            battery_error = str(exc)

        anc = client.get_anc()
        frames = list(client.observed_frames)

    if args.json:
        payload = {
            "device": dev.to_dict(),
            "battery": battery.to_dict() if battery else None,
            "battery_error": battery_error,
            "anc": anc.to_dict(),
        }
        if args.raw:
            payload["observed_frames"] = frames
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"Dispositivo: {dev.name} ({dev.address})")
    if dev.info and dev.info.classic_mac:
        print(f"MAC clásica: {dev.info.classic_mac}")
    print(f"ANC:         {anc.describe_es()}  [{anc.to_payload().hex(' ')}]")
    if battery:
        print(f"Batería:     {battery.format_es()}  (fuente: {battery.source})")
    else:
        print(f"Batería:     No disponible ({battery_error})")
    if args.raw:
        print("Tramas RX:")
        for frame in frames:
            print(f"  {frame}")
    return 0


def _cmd_set(args: argparse.Namespace) -> int:
    target = _resolve_target_state(args)
    with QcyBleClient() as client:
        dev = client.connect(mac=args.mac)
        confirmed = client.set_anc(target, wait_confirm=True)
        frames = list(client.observed_frames)

    effective = confirmed or target
    if args.json:
        payload = {
            "device": dev.address,
            "requested": target.to_dict(),
            "confirmed": confirmed.to_dict() if confirmed else None,
            "observed_frames": frames,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    status_note = "confirmado" if confirmed is not None else "enviado (sin eco)"
    print(f"{effective.describe_es()}  [{effective.to_payload().hex(' ')}]  ({status_note})")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    try:
        if args.command == "scan":
            return _cmd_scan(args)
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "set":
            return _cmd_set(args)
        if args.command == "gui":
            from .gui import run_gui

            return run_gui(mac=args.mac)
        parser.error(f"Comando no soportado: {args.command}")
    except (ProtocolError, BleError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
