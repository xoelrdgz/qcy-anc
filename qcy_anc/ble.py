"""BlueZ D-Bus BLE client for QCY MeloBuds Pro (HT08).

Uses pure python-dbus + GLib MainLoop running on a dedicated background thread
so all D-Bus calls execute safely on a single thread and never block a Qt UI
or race on BlueZ GATT operations (avoiding org.bluez.Error.InProgress).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import dbus
import dbus.mainloop.glib
from gi.repository import GLib

from .protocol import (
    BATTERY_CHAR_UUID,
    CMD_ANC,
    CMD_BATTERY,
    MANUFACTURER_ID_QCY,
    NOTIFY_CHAR_UUID,
    SERVICE_UUID,
    VENDOR_ID_MELOBUDS_PRO,
    WRITE_CHAR_UUID,
    AncState,
    BatteryStatus,
    CommandBlock,
    ManufacturerInfo,
    ProtocolError,
    decode_frame,
    encode_query,
    encode_set_anc,
    parse_battery_payload,
    parse_manufacturer_data,
)

logger = logging.getLogger(__name__)

BLUEZ_SERVICE = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
GATT_SERVICE_IFACE = "org.bluez.GattService1"
GATT_CHAR_IFACE = "org.bluez.GattCharacteristic1"
OBJ_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

DEFAULT_CACHE_PATH = Path.home() / ".cache" / "qcy-anc" / "device.json"


class BleError(RuntimeError):
    """Raised when BLE discovery, connection, or GATT I/O fails."""


@dataclass(frozen=True)
class DiscoveredDevice:
    """QCY BLE device found in BlueZ object tree or during LE discovery."""

    path: str
    address: str
    address_type: str
    name: str
    rssi: Optional[int]
    connected: bool
    info: Optional[ManufacturerInfo]

    def to_dict(self) -> dict[str, object]:
        return {
            "address": self.address,
            "address_type": self.address_type,
            "name": self.name,
            "rssi": self.rssi,
            "connected": self.connected,
            "manufacturer": self.info.to_dict() if self.info else None,
        }


def load_cached_device(cache_path: Path = DEFAULT_CACHE_PATH) -> Optional[dict[str, Any]]:
    try:
        if not cache_path.exists():
            return None
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("ble_mac"):
            return data
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("Failed to read cache %s: %s", cache_path, exc)
    return None


def save_cached_device(
    ble_mac: str,
    *,
    classic_mac: Optional[str] = None,
    vendor_id: Optional[int] = None,
    name: Optional[str] = None,
    cache_path: Path = DEFAULT_CACHE_PATH,
) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ble_mac": ble_mac.upper(),
            "classic_mac": classic_mac,
            "vendor_id": vendor_id,
            "name": name,
            "updated_at": int(time.time()),
        }
        cache_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("Failed to write cache %s: %s", cache_path, exc)


def _dbus_bytes(val: Any) -> bytes:
    return bytes(int(b) & 0xFF for b in val)


def _to_dbus_byte_array(data: bytes) -> dbus.Array:
    return dbus.Array([dbus.Byte(b) for b in data], signature="y")


class _GLibThread:
    """Owns a SystemBus + GLib.MainLoop on a single daemon thread."""

    def __init__(self) -> None:
        self._ready = threading.Event()
        self._init_error: Optional[BaseException] = None
        self._loop: Optional[GLib.MainLoop] = None
        self.bus: Optional[dbus.SystemBus] = None
        self._thread = threading.Thread(
            target=self._run, name="qcy-anc-dbus", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=5.0)
        if self._init_error is not None:
            raise BleError(f"Failed to initialize D-Bus/GLib loop: {self._init_error}")
        if self.bus is None or self._loop is None:
            raise BleError("Timed out initializing D-Bus/GLib loop")

    def _run(self) -> None:
        try:
            dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
            self.bus = dbus.SystemBus()
            self._loop = GLib.MainLoop()
        except BaseException as exc:  # pragma: no cover - system dependent
            self._init_error = exc
            self._ready.set()
            return
        self._ready.set()
        self._loop.run()

    def call(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        """Execute fn synchronously on the GLib thread."""
        if threading.current_thread() is self._thread:
            return fn()
        fut: Future[Any] = Future()

        def _wrapper() -> bool:
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn())
                except BaseException as exc:
                    fut.set_exception(exc)
            return False

        GLib.idle_add(_wrapper)
        return fut.result(timeout=timeout)

    def schedule(self, fn: Callable[[], Any]) -> None:
        """Fire-and-forget callback on the GLib thread."""

        def _wrapper() -> bool:
            try:
                fn()
            except Exception:
                logger.exception("Unhandled error in GLib callback")
            return False

        GLib.idle_add(_wrapper)

    def stop(self) -> None:
        if self._loop is not None and self._loop.is_running():
            GLib.idle_add(self._loop.quit)
        self._thread.join(timeout=2.0)


class QcyBleClient:
    """High-level BLE GATT client for QCY MeloBuds Pro over BlueZ D-Bus."""

    def __init__(
        self,
        *,
        adapter_path: Optional[str] = None,
        cache_path: Path = DEFAULT_CACHE_PATH,
        on_anc_update: Optional[Callable[[AncState, bytes], None]] = None,
        on_battery_update: Optional[Callable[[BatteryStatus, bytes], None]] = None,
        on_raw_frame: Optional[Callable[[bytes, list[CommandBlock]], None]] = None,
        on_disconnect: Optional[Callable[[], None]] = None,
    ) -> None:
        self._adapter_override = adapter_path
        self._cache_path = cache_path
        self._on_anc_update = on_anc_update
        self._on_battery_update = on_battery_update
        self._on_raw_frame = on_raw_frame
        self._on_disconnect = on_disconnect

        self._glib = _GLibThread()
        self._bus = self._glib.bus
        assert self._bus is not None

        self._adapter_path: Optional[str] = None
        self._device_path: Optional[str] = None
        self._device_info: Optional[DiscoveredDevice] = None
        self._write_char_path: Optional[str] = None
        self._write_type: str = "command"
        self._notify_char_path: Optional[str] = None
        self._battery_char_path: Optional[str] = None
        self._battery_char_notify: bool = False
        self._notifying = False
        self._battery_notifying = False
        self._connected = False

        # Serializes all GATT operations so BlueZ never gets concurrent ops.
        self._gatt_lock = threading.Lock()
        # Pending waiters for specific command IDs in notifications.
        self._waiters_lock = threading.Lock()
        self._waiters: list[tuple[int, Future[CommandBlock]]] = []
        self._signal_matches: list[Any] = []

        self.observed_frames: list[str] = []
        self._last_anc: Optional[AncState] = None
        self._last_battery: Optional[BatteryStatus] = None

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def device(self) -> Optional[DiscoveredDevice]:
        return self._device_info

    @property
    def last_anc(self) -> Optional[AncState]:
        return self._last_anc

    @property
    def last_battery(self) -> Optional[BatteryStatus]:
        return self._last_battery

    def close(self, disconnect: bool = True) -> None:
        try:
            if disconnect:
                self.disconnect()
        finally:
            self._glib.stop()

    def __enter__(self) -> QcyBleClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close(disconnect=True)

    # ------------------------------------------------------------------
    # BlueZ helpers (invoked on GLib thread)
    # ------------------------------------------------------------------

    def _get_managed_objects(self) -> dict[str, dict[str, dict[str, Any]]]:
        mgr = dbus.Interface(
            self._bus.get_object(BLUEZ_SERVICE, "/"), OBJ_MANAGER_IFACE
        )
        return mgr.GetManagedObjects()

    def _ensure_adapter(self) -> str:
        if self._adapter_path:
            return self._adapter_path
        if self._adapter_override:
            self._adapter_path = self._adapter_override
            return self._adapter_path
        objects = self._get_managed_objects()
        for path, ifaces in objects.items():
            if ADAPTER_IFACE in ifaces:
                self._adapter_path = str(path)
                return self._adapter_path
        raise BleError("No Bluetooth adapter found in BlueZ")

    def _device_from_props(
        self, path: str, props: dict[str, Any]
    ) -> Optional[DiscoveredDevice]:
        addr = str(props.get("Address", "")).upper()
        if not addr:
            return None
        mfg_info: Optional[ManufacturerInfo] = None
        mfg_data = props.get("ManufacturerData")
        if mfg_data:
            for key, value in mfg_data.items():
                if int(key) == MANUFACTURER_ID_QCY:
                    try:
                        mfg_info = parse_manufacturer_data(_dbus_bytes(value))
                    except ProtocolError as exc:
                        logger.debug(
                            "Ignoring unparseable QCY mfg data for %s: %s", addr, exc
                        )
                    break
        rssi = int(props["RSSI"]) if "RSSI" in props else None
        return DiscoveredDevice(
            path=str(path),
            address=addr,
            address_type=str(props.get("AddressType", "unknown")),
            name=str(props.get("Name") or props.get("Alias") or addr),
            rssi=rssi,
            connected=bool(props.get("Connected", False)),
            info=mfg_info,
        )

    def _find_qcy_devices_in_objects(
        self,
        objects: Optional[dict[str, dict[str, dict[str, Any]]]] = None,
        mac: Optional[str] = None,
    ) -> list[DiscoveredDevice]:
        if objects is None:
            objects = self._get_managed_objects()
        target_mac = mac.upper() if mac else None
        found: list[DiscoveredDevice] = []
        for path, ifaces in objects.items():
            dev_props = ifaces.get(DEVICE_IFACE)
            if not dev_props:
                continue
            dev = self._device_from_props(str(path), dev_props)
            if dev is None:
                continue
            if target_mac:
                if dev.address == target_mac:
                    found.append(dev)
            elif dev.info is not None:
                found.append(dev)
        found.sort(
            key=lambda d: (
                0 if (d.info and d.info.is_melobuds_pro) else 1,
                -(d.rssi if d.rssi is not None else -999),
            )
        )
        return found

    def _get_props(self, path: str, iface: str) -> dict[str, Any]:
        proxy = self._bus.get_object(BLUEZ_SERVICE, path)
        props_iface = dbus.Interface(proxy, PROPS_IFACE)
        return dict(props_iface.GetAll(iface))

    def _remove_signals(self) -> None:
        for match in self._signal_matches:
            try:
                match.remove()
            except Exception:
                pass
        self._signal_matches.clear()

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    def scan(
        self,
        timeout: float = 6.0,
        target_mac: Optional[str] = None,
        stop_on_first: bool = False,
    ) -> list[DiscoveredDevice]:
        """Run a BlueZ LE-only scan and return discovered QCY devices."""
        target = target_mac.upper() if target_mac else None
        found: dict[str, DiscoveredDevice] = {}
        stop_event = threading.Event()
        matches: list[Any] = []
        started_discovery = False

        def _record(path: str, props: dict[str, Any]) -> None:
            dev = self._device_from_props(path, props)
            if dev is None:
                return
            if target and dev.address != target:
                return
            if not target and dev.info is None:
                return
            prev = found.get(dev.address)
            # Keep parsed manufacturer info if a subsequent update omits it.
            if prev and prev.info and not dev.info:
                dev = DiscoveredDevice(
                    path=dev.path,
                    address=dev.address,
                    address_type=dev.address_type,
                    name=dev.name,
                    rssi=dev.rssi if dev.rssi is not None else prev.rssi,
                    connected=dev.connected,
                    info=prev.info,
                )
            found[dev.address] = dev
            if stop_on_first and (
                target or (dev.info is not None and dev.info.is_melobuds_pro)
            ):
                stop_event.set()

        def _setup() -> str:
            nonlocal started_discovery
            adapter_path = self._ensure_adapter()

            # Pre-seed from objects BlueZ already cached.
            for dev in self._find_qcy_devices_in_objects(mac=target):
                found[dev.address] = dev
                if stop_on_first and target and dev.address == target:
                    stop_event.set()
                    return adapter_path

            def _on_interfaces_added(path: Any, ifaces: Any) -> None:
                if DEVICE_IFACE in ifaces:
                    _record(str(path), dict(ifaces[DEVICE_IFACE]))

            def _on_props_changed(
                iface: Any, changed: Any, invalidated: Any, path: Any = None
            ) -> None:
                if str(iface) != DEVICE_IFACE or not path:
                    return
                if (
                    "ManufacturerData" in changed
                    or "RSSI" in changed
                    or "Name" in changed
                    or (target and str(path).upper().endswith(target.replace(":", "_")))
                ):
                    try:
                        props = self._get_props(str(path), DEVICE_IFACE)
                        _record(str(path), props)
                    except dbus.DBusException:
                        pass

            matches.append(
                self._bus.add_signal_receiver(
                    _on_interfaces_added,
                    signal_name="InterfacesAdded",
                    dbus_interface=OBJ_MANAGER_IFACE,
                )
            )
            matches.append(
                self._bus.add_signal_receiver(
                    _on_props_changed,
                    signal_name="PropertiesChanged",
                    dbus_interface=PROPS_IFACE,
                    path_keyword="path",
                )
            )

            adapter = dbus.Interface(
                self._bus.get_object(BLUEZ_SERVICE, adapter_path), ADAPTER_IFACE
            )
            adapter.SetDiscoveryFilter(
                {
                    "Transport": dbus.String("le"),
                    "DuplicateData": dbus.Boolean(True),
                }
            )
            try:
                adapter.StartDiscovery()
                started_discovery = True
            except dbus.DBusException as exc:
                if exc.get_dbus_name() != "org.bluez.Error.InProgress":
                    raise
            return adapter_path

        def _teardown(adapter_path: Optional[str]) -> None:
            # Final sweep in case an advertisement landed before/between signals.
            try:
                for dev in self._find_qcy_devices_in_objects(mac=target):
                    _record(dev.path, self._get_props(dev.path, DEVICE_IFACE))
            except Exception:
                pass
            for match in matches:
                try:
                    match.remove()
                except Exception:
                    pass
            if started_discovery and adapter_path:
                try:
                    adapter = dbus.Interface(
                        self._bus.get_object(BLUEZ_SERVICE, adapter_path), ADAPTER_IFACE
                    )
                    adapter.StopDiscovery()
                except dbus.DBusException as exc:
                    logger.debug("StopDiscovery ignored: %s", exc)

        adapter_path: Optional[str] = None
        try:
            adapter_path = self._glib.call(_setup, timeout=10.0)
            stop_event.wait(timeout=timeout)
        finally:
            self._glib.call(lambda: _teardown(adapter_path), timeout=5.0)
            if started_discovery:
                # Let BlueZ finish tearing down LE scan before GATT Connect().
                time.sleep(0.25)

        devices = list(found.values())
        devices.sort(
            key=lambda d: (
                0 if (d.info and d.info.is_melobuds_pro) else 1,
                -(d.rssi if d.rssi is not None else -999),
            )
        )
        return devices

    # ------------------------------------------------------------------
    # Connection & GATT setup
    # ------------------------------------------------------------------

    def connect(
        self,
        mac: Optional[str] = None,
        *,
        scan_timeout: float = 8.0,
        connect_timeout: float = 15.0,
        retries: int = 3,
    ) -> DiscoveredDevice:
        """Connect to the QCY MeloBuds Pro BLE endpoint and subscribe to notifications."""
        if self._connected:
            self.disconnect()

        # Candidate MAC order: explicit override -> cached MAC -> LE scan
        candidates: list[str] = []
        if mac:
            candidates.append(mac.upper())
        else:
            cached = load_cached_device(self._cache_path)
            if cached and cached.get("ble_mac"):
                candidates.append(str(cached["ble_mac"]).upper())

        dev: Optional[DiscoveredDevice] = None
        last_error: Optional[Exception] = None

        # First try known/cached MAC directly if BlueZ already knows it or via quick scan.
        for candidate in candidates:
            existing = self._glib.call(
                lambda c=candidate: self._find_qcy_devices_in_objects(mac=c)
            )
            if not existing:
                logger.info("BLE device %s not in BlueZ cache, scanning...", candidate)
                existing = self.scan(
                    timeout=min(scan_timeout, 5.0),
                    target_mac=candidate,
                    stop_on_first=True,
                )
            if existing:
                try:
                    self._connect_device(
                        existing[0], timeout=connect_timeout, retries=retries
                    )
                    dev = existing[0]
                    break
                except BleError as exc:
                    last_error = exc
                    logger.warning("Failed to connect to %s: %s", candidate, exc)
                    if mac:
                        # Explicit MAC requested — don't silently connect to another device.
                        raise

        # Fallback: full LE scan by QCY manufacturer key 0x521C
        if dev is None and not mac:
            logger.info("Auto-discovering QCY BLE device via 0x521C advertisement...")
            devices = self.scan(timeout=scan_timeout, stop_on_first=True)
            if not devices:
                detail = f" (last error: {last_error})" if last_error else ""
                raise BleError(
                    f"No QCY MeloBuds Pro BLE device found during LE scan{detail}. "
                    "Make sure the earbuds are out of the case and powered on."
                )
            for candidate_dev in devices:
                try:
                    self._connect_device(
                        candidate_dev, timeout=connect_timeout, retries=retries
                    )
                    dev = candidate_dev
                    break
                except BleError as exc:
                    last_error = exc
                    logger.warning(
                        "Failed to connect to discovered %s: %s",
                        candidate_dev.address,
                        exc,
                    )

        if dev is None:
            raise BleError(f"Could not connect to QCY earbuds: {last_error}")

        existing_cache = load_cached_device(self._cache_path)
        same_cached = (
            existing_cache
            if existing_cache
            and str(existing_cache.get("ble_mac", "")).upper() == dev.address.upper()
            else {}
        )
        save_cached_device(
            dev.address,
            classic_mac=(
                dev.info.classic_mac
                if (dev.info and dev.info.classic_mac)
                else same_cached.get("classic_mac")
            ),
            vendor_id=(
                dev.info.vendor_id
                if dev.info
                else same_cached.get("vendor_id")
            ),
            name=dev.name,
            cache_path=self._cache_path,
        )
        return dev

    def _connect_device(
        self, dev: DiscoveredDevice, *, timeout: float, retries: int
    ) -> None:
        self._device_path = dev.path
        self._device_info = dev
        self._write_char_path = None
        self._notify_char_path = None
        self._battery_char_path = None
        self._notifying = False

        # Connect with retries
        last_exc: Optional[Exception] = None
        for attempt in range(1, retries + 1):
            try:
                def _do_connect() -> None:
                    props = self._get_props(dev.path, DEVICE_IFACE)
                    if bool(props.get("Connected", False)):
                        return
                    proxy = self._bus.get_object(BLUEZ_SERVICE, dev.path)
                    iface = dbus.Interface(proxy, DEVICE_IFACE)
                    iface.Connect(timeout=timeout)

                self._glib.call(_do_connect, timeout=timeout + 5.0)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Connect attempt %d/%d to %s failed: %s",
                    attempt,
                    retries,
                    dev.address,
                    exc,
                )
                if attempt < retries:
                    time.sleep(0.8 * attempt)

        if last_exc is not None:
            raise BleError(f"Connect to {dev.address} failed: {last_exc}") from last_exc

        # Wait for ServicesResolved
        resolved = self._wait_for_services_resolved(dev.path, timeout=timeout)
        if not resolved:
            self.disconnect()
            raise BleError(
                f"Timed out waiting for GATT ServicesResolved on {dev.address}"
            )

        # Locate GATT characteristics
        self._glib.call(lambda: self._discover_characteristics(dev.path))
        if not self._write_char_path or not self._notify_char_path:
            self.disconnect()
            raise BleError(
                f"Required QCY GATT characteristics not found on {dev.address} "
                f"(write={self._write_char_path}, notify={self._notify_char_path})"
            )

        # Subscribe to PropertiesChanged for notifications and disconnect events
        self._glib.call(self._attach_device_signals)
        self._start_notify()
        self._connected = True
        if dev.info and dev.info.battery and self._last_battery is None:
            self._last_battery = dev.info.battery

    def _wait_for_services_resolved(self, path: str, timeout: float) -> bool:
        done = threading.Event()
        result = {"resolved": False}
        match_holder: list[Any] = []

        def _setup() -> bool:
            try:
                props = self._get_props(path, DEVICE_IFACE)
                if bool(props.get("ServicesResolved", False)):
                    result["resolved"] = True
                    done.set()
                    return True
            except dbus.DBusException:
                return False

            def _on_props(iface: Any, changed: Any, invalidated: Any) -> None:
                if str(iface) != DEVICE_IFACE:
                    return
                if "ServicesResolved" in changed and bool(changed["ServicesResolved"]):
                    result["resolved"] = True
                    done.set()
                elif "Connected" in changed and not bool(changed["Connected"]):
                    done.set()

            match_holder.append(
                self._bus.add_signal_receiver(
                    _on_props,
                    signal_name="PropertiesChanged",
                    dbus_interface=PROPS_IFACE,
                    path=path,
                )
            )
            return False

        def _cleanup() -> None:
            for match in match_holder:
                try:
                    match.remove()
                except Exception:
                    pass

        try:
            already = self._glib.call(_setup, timeout=5.0)
            if already:
                return True
            deadline = time.monotonic() + timeout
            while not done.is_set() and time.monotonic() < deadline:
                done.wait(timeout=0.4)
                if done.is_set():
                    break
                # Fallback poll in case signal arrived before receiver attached
                try:
                    props = self._glib.call(
                        lambda: self._get_props(path, DEVICE_IFACE), timeout=3.0
                    )
                    if bool(props.get("ServicesResolved", False)):
                        return True
                    if not bool(props.get("Connected", False)):
                        return False
                except Exception:
                    pass
            return result["resolved"]
        finally:
            self._glib.call(_cleanup, timeout=3.0)

    def _discover_characteristics(self, device_path: str) -> None:
        objects = self._get_managed_objects()
        prefix = device_path + "/"
        service_path: Optional[str] = None
        for path, ifaces in objects.items():
            if not str(path).startswith(prefix):
                continue
            svc = ifaces.get(GATT_SERVICE_IFACE)
            if svc and str(svc.get("UUID", "")).lower() == SERVICE_UUID:
                service_path = str(path)
                break

        for path, ifaces in objects.items():
            if not str(path).startswith(prefix):
                continue
            ch = ifaces.get(GATT_CHAR_IFACE)
            if not ch:
                continue
            uuid = str(ch.get("UUID", "")).lower()
            flags = [str(f) for f in ch.get("Flags", [])]
            if service_path and not str(path).startswith(service_path + "/"):
                continue
            if uuid == WRITE_CHAR_UUID:
                self._write_char_path = str(path)
                self._write_type = "request" if "write" in flags else "command"
                logger.debug(
                    "Found write char %s flags=%s -> type=%s",
                    path,
                    flags,
                    self._write_type,
                )
            elif uuid == NOTIFY_CHAR_UUID:
                self._notify_char_path = str(path)
                logger.debug("Found notify char %s flags=%s", path, flags)
            elif uuid == BATTERY_CHAR_UUID:
                self._battery_char_path = str(path)
                self._battery_char_notify = "notify" in flags
                logger.debug("Found battery char %s flags=%s", path, flags)

    def _attach_device_signals(self) -> None:
        self._remove_signals()
        if not self._device_path or not self._notify_char_path:
            return

        notify_path = self._notify_char_path
        device_path = self._device_path

        def _on_notify_props(iface: Any, changed: Any, invalidated: Any) -> None:
            if str(iface) != GATT_CHAR_IFACE:
                return
            if "Value" in changed:
                raw = _dbus_bytes(changed["Value"])
                self._handle_notification(raw)

        def _on_device_props(iface: Any, changed: Any, invalidated: Any) -> None:
            if str(iface) != DEVICE_IFACE:
                return
            if "Connected" in changed and not bool(changed["Connected"]):
                was_connected = self._connected
                self._connected = False
                self._notifying = False
                self._cancel_all_waiters(BleError("Device disconnected"))
                if was_connected and self._on_disconnect:
                    self._on_disconnect()

        self._signal_matches.append(
            self._bus.add_signal_receiver(
                _on_notify_props,
                signal_name="PropertiesChanged",
                dbus_interface=PROPS_IFACE,
                path=notify_path,
            )
        )
        self._signal_matches.append(
            self._bus.add_signal_receiver(
                _on_device_props,
                signal_name="PropertiesChanged",
                dbus_interface=PROPS_IFACE,
                path=device_path,
            )
        )
        if self._battery_char_path and self._battery_char_notify:
            bat_path = self._battery_char_path

            def _on_bat_props(iface: Any, changed: Any, invalidated: Any) -> None:
                if str(iface) != GATT_CHAR_IFACE or "Value" not in changed:
                    return
                raw = _dbus_bytes(changed["Value"])
                logger.debug("RX battery notify 0x0008: %s", raw.hex(" "))
                try:
                    bat = parse_battery_payload(raw, source="char_0x0008")
                    self._last_battery = bat
                    if self._on_battery_update:
                        self._on_battery_update(bat, raw)
                except ProtocolError as exc:
                    logger.warning(
                        "Could not decode 0x0008 battery notify %s: %s",
                        raw.hex(" "),
                        exc,
                    )

            self._signal_matches.append(
                self._bus.add_signal_receiver(
                    _on_bat_props,
                    signal_name="PropertiesChanged",
                    dbus_interface=PROPS_IFACE,
                    path=bat_path,
                )
            )

    def _start_notify(self) -> None:
        if not self._notify_char_path:
            raise BleError("Notify characteristic not discovered")

        with self._gatt_lock:
            def _do_start() -> None:
                proxy = self._bus.get_object(BLUEZ_SERVICE, self._notify_char_path)
                ch = dbus.Interface(proxy, GATT_CHAR_IFACE)
                props = self._get_props(self._notify_char_path, GATT_CHAR_IFACE)
                if bool(props.get("Notifying", False)):
                    return
                try:
                    ch.StartNotify()
                except dbus.DBusException as exc:
                    if exc.get_dbus_name() not in (
                        "org.bluez.Error.InProgress",
                        "org.bluez.Error.Failed",
                    ) or "Already notifying" not in str(exc):
                        raise

            self._glib.call(_do_start, timeout=10.0)
            self._notifying = True

            if self._battery_char_path and self._battery_char_notify:
                def _do_start_bat() -> None:
                    proxy = self._bus.get_object(
                        BLUEZ_SERVICE, self._battery_char_path
                    )
                    ch = dbus.Interface(proxy, GATT_CHAR_IFACE)
                    props = self._get_props(self._battery_char_path, GATT_CHAR_IFACE)
                    if bool(props.get("Notifying", False)):
                        return
                    try:
                        ch.StartNotify()
                    except dbus.DBusException as exc:
                        logger.debug("Battery StartNotify ignored: %s", exc)

                try:
                    self._glib.call(_do_start_bat, timeout=8.0)
                    self._battery_notifying = True
                except Exception as exc:
                    logger.debug("Could not enable battery notify: %s", exc)

    def disconnect(self) -> None:
        was_path = self._device_path
        was_notify = self._notify_char_path
        was_bat_notify = self._battery_char_path
        was_notifying = self._notifying
        was_bat_notifying = self._battery_notifying
        self._connected = False
        self._notifying = False
        self._battery_notifying = False
        self._cancel_all_waiters(BleError("Disconnected"))

        def _do_disconnect() -> None:
            self._remove_signals()
            if was_bat_notifying and was_bat_notify:
                try:
                    proxy = self._bus.get_object(BLUEZ_SERVICE, was_bat_notify)
                    dbus.Interface(proxy, GATT_CHAR_IFACE).StopNotify()
                except dbus.DBusException:
                    pass
            if was_notifying and was_notify:
                try:
                    proxy = self._bus.get_object(BLUEZ_SERVICE, was_notify)
                    dbus.Interface(proxy, GATT_CHAR_IFACE).StopNotify()
                except dbus.DBusException:
                    pass
            if was_path:
                try:
                    proxy = self._bus.get_object(BLUEZ_SERVICE, was_path)
                    dbus.Interface(proxy, DEVICE_IFACE).Disconnect()
                except dbus.DBusException:
                    pass

        try:
            self._glib.call(_do_disconnect, timeout=8.0)
        except Exception as exc:
            logger.debug("Disconnect cleanup error: %s", exc)
        self._write_char_path = None
        self._notify_char_path = None
        self._battery_char_path = None

    # ------------------------------------------------------------------
    # Notifications & GATT I/O
    # ------------------------------------------------------------------

    def _cancel_all_waiters(self, error: Exception) -> None:
        with self._waiters_lock:
            pending = self._waiters[:]
            self._waiters.clear()
        for _, fut in pending:
            if not fut.done():
                fut.set_exception(error)

    def _register_waiter(self, cmd_id: int) -> Future[CommandBlock]:
        fut: Future[CommandBlock] = Future()
        with self._waiters_lock:
            self._waiters.append((cmd_id, fut))
        return fut

    def _unregister_waiter(self, fut: Future[CommandBlock]) -> None:
        with self._waiters_lock:
            self._waiters = [(cid, f) for cid, f in self._waiters if f is not fut]

    def _handle_notification(self, raw: bytes) -> None:
        hex_str = raw.hex(" ")
        self.observed_frames.append(hex_str)
        logger.debug("RX notify: %s", hex_str)
        try:
            blocks = decode_frame(raw)
        except ProtocolError as exc:
            logger.warning("Unparseable notification %s: %s", hex_str, exc)
            return

        if self._on_raw_frame:
            try:
                self._on_raw_frame(raw, blocks)
            except Exception:
                logger.exception("on_raw_frame callback failed")

        for block in blocks:
            if block.cmd_id == CMD_ANC:
                try:
                    anc = AncState.from_payload(block.params)
                    self._last_anc = anc
                    if self._on_anc_update:
                        self._on_anc_update(anc, raw)
                except ProtocolError as exc:
                    logger.warning(
                        "Could not decode 0x17 payload %s: %s",
                        block.params.hex(" "),
                        exc,
                    )
            elif block.cmd_id == CMD_BATTERY:
                try:
                    bat = parse_battery_payload(block.params, source="cmd_0x2f")
                    self._last_battery = bat
                    if self._on_battery_update:
                        self._on_battery_update(bat, raw)
                except ProtocolError as exc:
                    logger.warning(
                        "Could not decode 0x2F payload %s: %s",
                        block.params.hex(" "),
                        exc,
                    )

            with self._waiters_lock:
                matched: list[Future[CommandBlock]] = []
                remaining: list[tuple[int, Future[CommandBlock]]] = []
                for cid, fut in self._waiters:
                    if cid == block.cmd_id and not fut.done():
                        matched.append(fut)
                    elif not fut.done():
                        remaining.append((cid, fut))
                self._waiters = remaining
            for fut in matched:
                if not fut.done():
                    fut.set_result(block)

    def write_frame(self, frame: bytes, *, retries: int = 3) -> None:
        """Write a raw frame to the command characteristic (serialized)."""
        if not self._write_char_path or not self._connected:
            raise BleError("Not connected to QCY earbuds")
        hex_str = frame.hex(" ")
        logger.debug("TX write (%s): %s", self._write_type, hex_str)
        with self._gatt_lock:
            for attempt in range(1, retries + 1):
                try:
                    def _do_write() -> None:
                        proxy = self._bus.get_object(
                            BLUEZ_SERVICE, self._write_char_path
                        )
                        ch = dbus.Interface(proxy, GATT_CHAR_IFACE)
                        options = {"type": dbus.String(self._write_type)}
                        ch.WriteValue(_to_dbus_byte_array(frame), options)

                    self._glib.call(_do_write, timeout=8.0)
                    return
                except dbus.DBusException as exc:
                    if (
                        exc.get_dbus_name() == "org.bluez.Error.InProgress"
                        and attempt < retries
                    ):
                        time.sleep(0.15 * attempt)
                        continue
                    raise BleError(f"WriteValue failed ({hex_str}): {exc}") from exc

    def read_battery_characteristic(self) -> Optional[BatteryStatus]:
        """Direct read from optional 00000008 battery characteristic."""
        if not self._battery_char_path or not self._connected:
            return None
        with self._gatt_lock:
            try:
                def _do_read() -> bytes:
                    proxy = self._bus.get_object(
                        BLUEZ_SERVICE, self._battery_char_path
                    )
                    ch = dbus.Interface(proxy, GATT_CHAR_IFACE)
                    return _dbus_bytes(ch.ReadValue({}))

                raw = self._glib.call(_do_read, timeout=8.0)
                logger.debug("RX battery char 0x0008: %s", raw.hex(" "))
                bat = parse_battery_payload(raw, source="char_0x0008")
                self._last_battery = bat
                return bat
            except (dbus.DBusException, ProtocolError) as exc:
                logger.debug("Direct battery read failed: %s", exc)
                return None

    def query(self, cmd_id: int, timeout: float = 3.0) -> CommandBlock:
        """Send FF 03 FE 01 <cmd_id> and wait for matching notification block."""
        fut = self._register_waiter(cmd_id)
        try:
            self.write_frame(encode_query(cmd_id))
            return fut.result(timeout=timeout)
        except TimeoutError as exc:
            raise BleError(
                f"Timed out waiting for response to query 0x{cmd_id:02x}"
            ) from exc
        finally:
            self._unregister_waiter(fut)

    def get_anc(self, timeout: float = 3.0) -> AncState:
        block = self.query(CMD_ANC, timeout=timeout)
        state = AncState.from_payload(block.params)
        self._last_anc = state
        return state

    def get_battery(self, timeout: float = 3.0) -> BatteryStatus:
        """Read battery via 0x0008 characteristic first, falling back to 0x2F or adv data.

        On MeloBuds Pro (HT08) hardware, direct reads on 00000008 respond instantly
        with [left, right, case] while FF 03 FE 01 2F may not return a reply.
        """
        bat = self.read_battery_characteristic()
        if bat is not None:
            return bat
        try:
            block = self.query(CMD_BATTERY, timeout=timeout)
            bat = parse_battery_payload(block.params, source="cmd_0x2f")
            self._last_battery = bat
            return bat
        except (BleError, ProtocolError) as exc:
            logger.debug("0x2F battery query failed (%s)", exc)
        if self._device_info and self._device_info.info and self._device_info.info.battery:
            return self._device_info.info.battery
        raise BleError("Could not read battery status from earbuds")

    def set_anc(
        self,
        state: AncState,
        *,
        wait_confirm: bool = True,
        timeout: float = 5.0,
    ) -> Optional[AncState]:
        """Set ANC state and optionally wait for 0x17 confirmation notification."""
        if not wait_confirm:
            self.write_frame(encode_set_anc(state))
            return None

        fut = self._register_waiter(CMD_ANC)
        try:
            self.write_frame(encode_set_anc(state))
            try:
                block = fut.result(timeout=timeout)
                confirmed = AncState.from_payload(block.params)
                self._last_anc = confirmed
                return confirmed
            except TimeoutError:
                # Some firmware revisions do not push a notification on write.
                logger.debug("No push notification after ANC set; querying 0x17...")
                return self.get_anc(timeout=timeout)
        finally:
            self._unregister_waiter(fut)
