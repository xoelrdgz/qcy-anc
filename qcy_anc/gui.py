"""Compact dark-themed PyQt6 GUI for QCY MeloBuds Pro (HT08)."""

from __future__ import annotations

import logging
import queue
import sys
import threading
from typing import Optional

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .ble import BleError, DiscoveredDevice, QcyBleClient
from .protocol import (
    ANC_LEVEL_MAX,
    ANC_LEVEL_MIN,
    ANC_SCENE_ORDER,
    DEFAULT_ANC_SCENE_LEVEL,
    DEFAULT_TRANSPARENCY_LEVEL,
    TRANSPARENCY_LEVEL_MAX,
    TRANSPARENCY_LEVEL_MIN,
    AncMode,
    AncScene,
    AncState,
    BatteryComponent,
    BatteryStatus,
)

logger = logging.getLogger(__name__)

STYLESHEET = """
QMainWindow, QWidget#root {
    background-color: #141519;
    color: #ECEEF2;
}
QLabel {
    color: #ECEEF2;
    font-family: "Inter", "Noto Sans", "DejaVu Sans", sans-serif;
}
QLabel#title {
    font-size: 16px;
    font-weight: 700;
    color: #F4F6FA;
}
QLabel#subtitle {
    font-size: 11px;
    color: #8B92A2;
}
QLabel#sectionLabel {
    font-size: 11px;
    font-weight: 600;
    color: #939BAD;
    letter-spacing: 0.4px;
}
QLabel#statusBadge {
    font-size: 11px;
    font-weight: 600;
    padding: 3px 9px;
    border-radius: 9px;
    background-color: #23262E;
    color: #9AA2B2;
}
QLabel#statusBadge[state="connected"] {
    background-color: #173329;
    color: #5CE0A8;
}
QLabel#statusBadge[state="busy"] {
    background-color: #352B17;
    color: #F5C35B;
}
QLabel#statusBadge[state="error"] {
    background-color: #3A1E24;
    color: #F27B8A;
}
QFrame#card {
    background-color: #1B1D23;
    border: 1px solid #262A34;
    border-radius: 12px;
}
QLabel#batteryPill {
    background-color: #23262F;
    border: 1px solid #2E323E;
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 600;
    color: #DCE1EA;
}
QPushButton#modeBtn {
    background-color: #23262F;
    border: 1px solid #2E323E;
    border-radius: 9px;
    padding: 9px 10px;
    font-size: 12px;
    font-weight: 600;
    color: #B8C0D0;
}
QPushButton#modeBtn:hover:!checked {
    background-color: #2A2E39;
    color: #ECEEF2;
}
QPushButton#modeBtn:checked {
    background-color: #2F6FED;
    border: 1px solid #4A83F5;
    color: #FFFFFF;
}
QPushButton#sceneBtn {
    background-color: #22252D;
    border: 1px solid #2D323E;
    border-radius: 8px;
    padding: 7px 9px;
    font-size: 11.5px;
    font-weight: 500;
    color: #B4BCCB;
}
QPushButton#sceneBtn:hover:!checked {
    background-color: #2A2E39;
    color: #F0F3F8;
}
QPushButton#sceneBtn:checked {
    background-color: #24385F;
    border: 1px solid #4A83F5;
    color: #9CC0FF;
    font-weight: 600;
}
QPushButton#levelBtn {
    background-color: #22252D;
    border: 1px solid #2D323E;
    border-radius: 7px;
    padding: 6px 0px;
    font-size: 12px;
    font-weight: 600;
    color: #B4BCCB;
}
QPushButton#levelBtn:hover:!checked {
    background-color: #2A2E39;
    color: #FFFFFF;
}
QPushButton#levelBtn:checked {
    background-color: #2F6FED;
    border: 1px solid #4A83F5;
    color: #FFFFFF;
}
QPushButton#actionBtn {
    background-color: #22252D;
    border: 1px solid #303543;
    border-radius: 8px;
    padding: 6px 12px;
    font-size: 11.5px;
    font-weight: 600;
    color: #D2D7E2;
}
QPushButton#actionBtn:hover {
    background-color: #2C303B;
    color: #FFFFFF;
}
QPushButton#actionBtn:disabled,
QPushButton#modeBtn:disabled,
QPushButton#sceneBtn:disabled,
QPushButton#levelBtn:disabled {
    color: #5C6373;
    background-color: #1A1C22;
    border-color: #242832;
}
QLabel#errorBanner {
    background-color: #341D22;
    border: 1px solid #5B2E36;
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 11px;
    color: #F4A2AC;
}
"""

_ANC_LEVEL_LABELS = {
    1: "1 · Suave",
    2: "2 · Medio",
    3: "3 · Máximo",
}


def _battery_color(comp: BatteryComponent) -> str:
    if comp.percent is None:
        return "#7A8191"
    if comp.charging:
        return "#5CE0A8"
    if comp.percent <= 20:
        return "#F27B8A"
    if comp.percent <= 40:
        return "#F5C35B"
    return "#DCE1EA"


def _format_battery_label(prefix: str, comp: BatteryComponent) -> str:
    if comp.percent is None:
        return f"{prefix}: —"
    bolt = " ⚡" if comp.charging else ""
    return f"{prefix}: {comp.percent}%{bolt}"


class _BleWorker(QObject):
    """Runs all BLE calls on a dedicated worker thread via a command queue."""

    connected = pyqtSignal(object)  # DiscoveredDevice
    disconnected = pyqtSignal()
    anc_updated = pyqtSignal(object)  # AncState
    battery_updated = pyqtSignal(object)  # BatteryStatus
    busy_changed = pyqtSignal(bool, str)
    error_occurred = pyqtSignal(str)

    def __init__(self, mac: Optional[str] = None) -> None:
        super().__init__()
        self._mac = mac
        self._queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._stop = threading.Event()
        self._client: Optional[QcyBleClient] = None
        self._thread = threading.Thread(
            target=self._run, name="qcy-anc-gui-worker", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def request_connect(self) -> None:
        self._queue.put(("connect", None))

    def request_refresh(self) -> None:
        self._queue.put(("refresh", None))

    def request_set_anc(self, state: AncState) -> None:
        self._queue.put(("set_anc", state))

    def stop(self) -> None:
        self._stop.set()
        self._queue.put(("quit", None))
        if self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _ensure_client(self) -> QcyBleClient:
        if self._client is None:
            self._client = QcyBleClient(
                on_anc_update=lambda state, _raw: self.anc_updated.emit(state),
                on_battery_update=lambda bat, _raw: self.battery_updated.emit(bat),
                on_disconnect=lambda: self.disconnected.emit(),
            )
        return self._client

    def _do_connect(self) -> None:
        self.busy_changed.emit(True, "Conectando…")
        try:
            client = self._ensure_client()
            dev = client.connect(mac=self._mac)
            self.connected.emit(dev)
            if dev.info and dev.info.battery:
                self.battery_updated.emit(dev.info.battery)
            self._do_refresh(silent=True)
        except Exception as exc:
            self.error_occurred.emit(str(exc))
            self.disconnected.emit()
        finally:
            self.busy_changed.emit(False, "")

    def _do_refresh(self, silent: bool = False) -> None:
        if not silent:
            self.busy_changed.emit(True, "Actualizando…")
        try:
            client = self._ensure_client()
            if not client.connected:
                dev = client.connect(mac=self._mac)
                self.connected.emit(dev)
            try:
                bat = client.get_battery()
                self.battery_updated.emit(bat)
            except BleError as exc:
                logger.debug("Battery query skipped: %s", exc)
            anc = client.get_anc()
            self.anc_updated.emit(anc)
        except Exception as exc:
            self.error_occurred.emit(str(exc))
        finally:
            if not silent:
                self.busy_changed.emit(False, "")

    def _do_set_anc(self, state: AncState) -> None:
        self.busy_changed.emit(True, "Aplicando…")
        try:
            client = self._ensure_client()
            if not client.connected:
                dev = client.connect(mac=self._mac)
                self.connected.emit(dev)
            confirmed = client.set_anc(state, wait_confirm=True)
            self.anc_updated.emit(confirmed or state)
        except Exception as exc:
            self.error_occurred.emit(str(exc))
        finally:
            self.busy_changed.emit(False, "")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                cmd, payload = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if cmd == "quit":
                break
            if cmd == "connect":
                self._do_connect()
            elif cmd == "refresh":
                self._do_refresh()
            elif cmd == "set_anc":
                # Coalesce rapid consecutive ANC clicks so only the latest target is sent.
                latest = payload
                should_quit = False
                while True:
                    try:
                        next_cmd, next_payload = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if next_cmd == "set_anc":
                        latest = next_payload
                    elif next_cmd == "quit":
                        self._stop.set()
                        should_quit = True
                        break
                    else:
                        self._queue.put((next_cmd, next_payload))
                        break
                if should_quit:
                    break
                assert isinstance(latest, AncState)
                self._do_set_anc(latest)

        if self._client is not None:
            try:
                self._client.close(disconnect=True)
            except Exception:
                pass
            self._client = None


class QcyMainWindow(QMainWindow):
    """Main compact window for controlling QCY MeloBuds Pro ANC."""

    def __init__(self, *, mac: Optional[str] = None, auto_connect: bool = True) -> None:
        super().__init__()
        self._mac = mac
        self._syncing_ui = False
        self._connected = False
        self._last_scene: AncScene = AncScene.ADAPTIVE
        self._last_anc_levels: dict[AncScene, int] = {
            AncScene.INDOOR: DEFAULT_ANC_SCENE_LEVEL,
            AncScene.COMMUTING: DEFAULT_ANC_SCENE_LEVEL,
            AncScene.NOISY: DEFAULT_ANC_SCENE_LEVEL,
        }
        self._last_transparency_level: int = DEFAULT_TRANSPARENCY_LEVEL
        self._current_state: AncState = AncState.normal()

        self.setWindowTitle("QCY MeloBuds Pro")
        self.setMinimumSize(400, 360)
        self.resize(450, 460)

        self._build_ui()
        self.setStyleSheet(STYLESHEET)

        self._worker = _BleWorker(mac=mac)
        self._worker.connected.connect(self._on_connected)
        self._worker.disconnected.connect(self._on_disconnected)
        self._worker.anc_updated.connect(self._on_anc_updated)
        self._worker.battery_updated.connect(self._on_battery_updated)
        self._worker.busy_changed.connect(self._on_busy_changed)
        self._worker.error_occurred.connect(self._on_error)
        self._set_controls_enabled(False)

        if auto_connect:
            self._worker.start()
            self._worker.request_connect()

    def _build_ui(self) -> None:
        outer = QWidget(objectName="root")
        outer_v = QVBoxLayout(outer)
        outer_v.setContentsMargins(16, 16, 16, 14)
        outer_v.setSpacing(0)
        outer_v.addStretch(1)

        center_row = QHBoxLayout()
        center_row.setContentsMargins(0, 0, 0, 0)
        center_row.addStretch(1)

        root = QWidget(objectName="content")
        root.setMinimumWidth(380)
        root.setMaximumWidth(480)
        root.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(12)

        center_row.addWidget(root, 1)
        center_row.addStretch(1)
        outer_v.addLayout(center_row)
        outer_v.addStretch(1)
        self.setCentralWidget(outer)

        # Header
        header = QHBoxLayout()
        header.setSpacing(8)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self._title_label = QLabel("QCY MeloBuds Pro", objectName="title")
        self._subtitle_label = QLabel("Esperando conexión BLE…", objectName="subtitle")
        title_col.addWidget(self._title_label)
        title_col.addWidget(self._subtitle_label)
        header.addLayout(title_col, 1)

        self._status_badge = QLabel("Desconectado", objectName="statusBadge")
        self._status_badge.setProperty("state", "idle")
        self._status_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(self._status_badge, 0, Qt.AlignmentFlag.AlignTop)
        root_layout.addLayout(header)

        # Error banner (hidden when empty)
        self._error_banner = QLabel("", objectName="errorBanner")
        self._error_banner.setWordWrap(True)
        self._error_banner.hide()
        root_layout.addWidget(self._error_banner)

        # Battery card
        bat_card = QFrame(objectName="card")
        bat_layout = QHBoxLayout(bat_card)
        bat_layout.setContentsMargins(10, 10, 10, 10)
        bat_layout.setSpacing(8)

        self._bat_left = QLabel("I: —", objectName="batteryPill")
        self._bat_right = QLabel("D: —", objectName="batteryPill")
        self._bat_case = QLabel("Estuche: —", objectName="batteryPill")
        for lbl in (self._bat_left, self._bat_right, self._bat_case):
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            bat_layout.addWidget(lbl)
        root_layout.addWidget(bat_card)

        # Main mode card
        ctrl_card = QFrame(objectName="card")
        ctrl_layout = QVBoxLayout(ctrl_card)
        ctrl_layout.setContentsMargins(12, 12, 12, 12)
        ctrl_layout.setSpacing(12)

        mode_header = QLabel("MODO", objectName="sectionLabel")
        ctrl_layout.addWidget(mode_header)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self._mode_buttons: dict[AncMode, QPushButton] = {}
        for mode in (AncMode.ANC, AncMode.NORMAL, AncMode.TRANSPARENCY):
            btn = QPushButton(mode.label_es, objectName="modeBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._mode_group.addButton(btn, mode.value)
            self._mode_buttons[mode] = btn
            mode_row.addWidget(btn, 1)
        self._mode_buttons[AncMode.NORMAL].setChecked(True)
        self._mode_group.idClicked.connect(self._on_mode_clicked)
        ctrl_layout.addLayout(mode_row)

        # Scene container (visible for ANC mode)
        self._scene_container = QWidget()
        scene_v = QVBoxLayout(self._scene_container)
        scene_v.setContentsMargins(0, 0, 0, 0)
        scene_v.setSpacing(6)
        scene_v.addWidget(QLabel("ESCENA", objectName="sectionLabel"))

        self._scene_group = QButtonGroup(self)
        self._scene_group.setExclusive(True)
        self._scene_buttons: dict[AncScene, QPushButton] = {}

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        for idx, scene in enumerate(ANC_SCENE_ORDER):
            btn = QPushButton(scene.label_es, objectName="sceneBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._scene_group.addButton(btn, scene.value)
            self._scene_buttons[scene] = btn
            (row1 if idx < 3 else row2).addWidget(btn, 1)
        self._scene_buttons[AncScene.ADAPTIVE].setChecked(True)
        self._scene_group.idClicked.connect(self._on_scene_clicked)
        scene_v.addLayout(row1)
        scene_v.addLayout(row2)
        ctrl_layout.addWidget(self._scene_container)

        # Level container for ANC (1..3)
        self._anc_level_container = QWidget()
        anc_lvl_v = QVBoxLayout(self._anc_level_container)
        anc_lvl_v.setContentsMargins(0, 0, 0, 0)
        anc_lvl_v.setSpacing(6)
        anc_lvl_v.addWidget(QLabel("INTENSIDAD", objectName="sectionLabel"))

        anc_lvl_row = QHBoxLayout()
        anc_lvl_row.setSpacing(6)
        self._anc_level_group = QButtonGroup(self)
        self._anc_level_group.setExclusive(True)
        self._anc_level_buttons: dict[int, QPushButton] = {}
        for lvl in range(ANC_LEVEL_MIN, ANC_LEVEL_MAX + 1):
            btn = QPushButton(_ANC_LEVEL_LABELS[lvl], objectName="levelBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._anc_level_group.addButton(btn, lvl)
            self._anc_level_buttons[lvl] = btn
            anc_lvl_row.addWidget(btn, 1)
        self._anc_level_buttons[DEFAULT_ANC_SCENE_LEVEL].setChecked(True)
        self._anc_level_group.idClicked.connect(self._on_anc_level_clicked)
        anc_lvl_v.addLayout(anc_lvl_row)
        ctrl_layout.addWidget(self._anc_level_container)

        # Level container for Transparency (1..7)
        self._trans_level_container = QWidget()
        trans_lvl_v = QVBoxLayout(self._trans_level_container)
        trans_lvl_v.setContentsMargins(0, 0, 0, 0)
        trans_lvl_v.setSpacing(6)
        trans_lvl_v.addWidget(QLabel("NIVEL DE TRANSPARENCIA", objectName="sectionLabel"))

        trans_lvl_row = QHBoxLayout()
        trans_lvl_row.setSpacing(5)
        self._trans_level_group = QButtonGroup(self)
        self._trans_level_group.setExclusive(True)
        self._trans_level_buttons: dict[int, QPushButton] = {}
        for lvl in range(TRANSPARENCY_LEVEL_MIN, TRANSPARENCY_LEVEL_MAX + 1):
            btn = QPushButton(str(lvl), objectName="levelBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._trans_level_group.addButton(btn, lvl)
            self._trans_level_buttons[lvl] = btn
            trans_lvl_row.addWidget(btn, 1)
        self._trans_level_buttons[DEFAULT_TRANSPARENCY_LEVEL].setChecked(True)
        self._trans_level_group.idClicked.connect(self._on_trans_level_clicked)
        trans_lvl_v.addLayout(trans_lvl_row)
        ctrl_layout.addWidget(self._trans_level_container)

        root_layout.addWidget(ctrl_card)

        # Footer
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self._state_summary = QLabel("Estado: —", objectName="subtitle")
        footer.addWidget(self._state_summary, 1)

        self._refresh_btn = QPushButton("Actualizar", objectName="actionBtn")
        self._refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_btn.clicked.connect(self._on_refresh_clicked)
        footer.addWidget(self._refresh_btn)

        self._reconnect_btn = QPushButton("Reconectar", objectName="actionBtn")
        self._reconnect_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reconnect_btn.clicked.connect(self._on_reconnect_clicked)
        footer.addWidget(self._reconnect_btn)
        root_layout.addLayout(footer)

        self._update_section_visibility(AncState.normal())

    def _set_badge(self, text: str, state: str) -> None:
        self._status_badge.setText(text)
        self._status_badge.setProperty("state", state)
        self._status_badge.style().unpolish(self._status_badge)
        self._status_badge.style().polish(self._status_badge)

    def _set_controls_enabled(self, enabled: bool) -> None:
        for btn in self._mode_buttons.values():
            btn.setEnabled(enabled)
        for btn in self._scene_buttons.values():
            btn.setEnabled(enabled)
        for btn in self._anc_level_buttons.values():
            btn.setEnabled(enabled)
        for btn in self._trans_level_buttons.values():
            btn.setEnabled(enabled)
        self._refresh_btn.setEnabled(enabled)

    def _update_section_visibility(self, state: AncState) -> None:
        is_anc = state.mode == AncMode.ANC
        is_trans = state.mode == AncMode.TRANSPARENCY
        has_anc_level = is_anc and state.scene is not None and state.scene.has_levels

        self._scene_container.setVisible(is_anc)
        self._anc_level_container.setVisible(has_anc_level)
        self._trans_level_container.setVisible(is_trans)

    def _sync_ui_to_state(self, state: AncState) -> None:
        self._current_state = state
        self._syncing_ui = True
        try:
            self._mode_buttons[state.mode].setChecked(True)
            if state.mode == AncMode.ANC and state.scene is not None:
                self._last_scene = state.scene
                self._scene_buttons[state.scene].setChecked(True)
                if state.scene.has_levels and state.level is not None:
                    self._last_anc_levels[state.scene] = state.level
                    self._anc_level_buttons[state.level].setChecked(True)
            elif state.mode == AncMode.TRANSPARENCY and state.level is not None:
                self._last_transparency_level = state.level
                self._trans_level_buttons[state.level].setChecked(True)
            self._state_summary.setText(f"Estado: {state.describe_es()}")
            self._update_section_visibility(state)
        finally:
            self._syncing_ui = False

    def _send_state(self, state: AncState) -> None:
        self._error_banner.hide()
        self._sync_ui_to_state(state)
        self._worker.request_set_anc(state)

    # ------------------------------------------------------------------
    # UI slots
    # ------------------------------------------------------------------

    def _on_mode_clicked(self, mode_val: int) -> None:
        if self._syncing_ui:
            return
        mode = AncMode(mode_val)
        if mode == AncMode.NORMAL:
            state = AncState.normal()
        elif mode == AncMode.ANC:
            scene = self._last_scene
            lvl = self._last_anc_levels.get(scene) if scene.has_levels else None
            state = AncState.anc(scene=scene, level=lvl)
        else:
            state = AncState.transparency(level=self._last_transparency_level)
        self._send_state(state)

    def _on_scene_clicked(self, scene_val: int) -> None:
        if self._syncing_ui:
            return
        scene = AncScene(scene_val)
        self._last_scene = scene
        lvl = self._last_anc_levels.get(scene) if scene.has_levels else None
        self._send_state(AncState.anc(scene=scene, level=lvl))

    def _on_anc_level_clicked(self, level: int) -> None:
        if self._syncing_ui:
            return
        scene = self._last_scene if self._last_scene.has_levels else AncScene.INDOOR
        self._last_anc_levels[scene] = level
        self._send_state(AncState.anc(scene=scene, level=level))

    def _on_trans_level_clicked(self, level: int) -> None:
        if self._syncing_ui:
            return
        self._last_transparency_level = level
        self._send_state(AncState.transparency(level=level))

    def _on_refresh_clicked(self) -> None:
        self._error_banner.hide()
        self._worker.request_refresh()

    def _on_reconnect_clicked(self) -> None:
        self._error_banner.hide()
        self._worker.request_connect()

    # ------------------------------------------------------------------
    # Worker signal slots
    # ------------------------------------------------------------------

    def _on_connected(self, dev: DiscoveredDevice) -> None:
        self._connected = True
        self._error_banner.hide()
        self._set_badge("Conectado", "connected")
        self._subtitle_label.setText(f"{dev.name} · {dev.address}")
        self._set_controls_enabled(True)

    def _on_disconnected(self) -> None:
        self._connected = False
        self._set_badge("Desconectado", "idle")
        self._set_controls_enabled(False)

    def _on_anc_updated(self, state: AncState) -> None:
        self._sync_ui_to_state(state)

    def _on_battery_updated(self, bat: BatteryStatus) -> None:
        for lbl, prefix, comp in (
            (self._bat_left, "I", bat.left),
            (self._bat_right, "D", bat.right),
            (self._bat_case, "Estuche", bat.case),
        ):
            lbl.setText(_format_battery_label(prefix, comp))
            lbl.setStyleSheet(
                f"QLabel#batteryPill {{ color: {_battery_color(comp)}; }}"
            )

    def _on_busy_changed(self, busy: bool, text: str) -> None:
        if busy:
            self._set_badge(text or "Ocupado…", "busy")
        elif self._error_banner.isVisible():
            self._set_badge("Error", "error")
        elif self._connected:
            self._set_badge("Conectado", "connected")
        else:
            self._set_badge("Desconectado", "idle")

    def _on_error(self, message: str) -> None:
        self._set_badge("Error", "error")
        self._error_banner.setText(message)
        self._error_banner.show()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._worker.stop()
        super().closeEvent(event)


def run_gui(mac: Optional[str] = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("QCY MeloBuds Pro")
    app.setDesktopFileName("qcy-anc")
    app.setFont(QFont("Inter", 10))
    window = QcyMainWindow(mac=mac)
    window.show()
    return app.exec()
