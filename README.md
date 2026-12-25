# qcy-anc — Controlador Linux para QCY MeloBuds Pro (HT08)

Controlador CLI y GUI (PyQt6) en Python puro usando BlueZ por D-Bus (`dbus` + `GLib`, sin `bleak`) para controlar modos ANC, escenas, niveles y consultar batería de los QCY MeloBuds Pro (HT08).

## Requisitos

Paquetes del sistema en Arch Linux:

```bash
sudo pacman -S python-dbus python-gobject python-pyqt6 bluez
```

## Uso rápido

Haz ejecutable el lanzador si aún no lo está:

```bash
chmod +x ./qcy-anc
```

### CLI

```bash
# Buscar auriculares QCY por BLE (manufacturer data 0x521C)
./qcy-anc scan

# Ver estado actual (batería + modo ANC)
./qcy-anc status
./qcy-anc status --json
./qcy-anc status --raw

# Cambiar modo ANC
./qcy-anc set normal
./qcy-anc set anc adaptive
./qcy-anc set anc wind
./qcy-anc set anc indoor --level 3       # niveles 1..3
./qcy-anc set anc commuting --level 2    # niveles 1..3
./qcy-anc set anc noisy --level 3        # niveles 1..3
./qcy-anc set transparency --level 5     # niveles 1..7 (defecto: 5)

# Forzar MAC BLE manualmente (opcional)
./qcy-anc --mac C4:AC:60:A4:94:6D status
```

El último endpoint BLE conectado se cachea en `~/.cache/qcy-anc/device.json` para reconexiones rápidas. Si no responde, vuelve a hacer un escaneo LE automático.

### GUI (PyQt6)

```bash
./qcy-anc gui
```

Muestra batería de I / D / Estuche, selector de modo (`Cancelación de ruido`, `Normal`, `Transparencia`), escenas (`Adaptativo`, `Interior`, `Transporte`, `Ruidoso`, `Antiviento`), niveles (1–3 / 1–7) y se actualiza en vivo ante cambios hechos desde los propios auriculares.

## Atajos opcionales en Hyprland

Ejemplo para `~/.config/hypr/hyprland.conf`:

```ini
bind = SUPER SHIFT, A, exec, /ruta/a/qcy-anc gui
bind = SUPER ALT, 1, exec, /ruta/a/qcy-anc set anc adaptive
bind = SUPER ALT, 2, exec, /ruta/a/qcy-anc set transparency --level 5
bind = SUPER ALT, 3, exec, /ruta/a/qcy-anc set normal
```

## Notas de hardware verificadas (HT08 / `vendorId: 0x4D4A`)

- La característica de batería `00000008` (`read`, `notify`) responde al instante con `[left, right, case]`, mientras que la consulta `FF 03 FE 01 2F` no devuelve respuesta en este firmware; el cliente lee `00000008` primero (y se suscribe a sus notificaciones) con `0x2F` como respaldo.
- Cuando el estuche está cerrado/sin reportar, su byte vale `0x00` y se muestra como `—`.
- La característica de escritura `00001001` solo expone `write-without-response` (se usa `type='command'`).
- Al cambiar de modo/escena, los auriculares suelen emitir una notificación intermedia `FF 03 28 01 01` y tardar ~0,5–2,2 s en devolver la confirmación `FF 05 17 03 ...` (por lo que la espera por defecto es de 5 s).

## Tests

```bash
python3 -m unittest discover -s tests -v
```
