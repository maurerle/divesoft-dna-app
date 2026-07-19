# divesoft-dna

Open tools for the [Divesoft DNA](https://www.divesoft.com/en/products/analyzers/dna) oxygen analyzer over Bluetooth Low Energy.

This repository starts with a Python CLI that talks to the DNA the same way [DIVESOFT.APP](https://divesoft.com/) does: notify on the DNA Data characteristic, parse the 8-byte payload, and compute O₂% with a local one-point calibration.

> Unofficial / reverse‑engineered. Not affiliated with Divesoft.

## Requirements

- Python 3.10+
- A Bluetooth adapter with **BLE** support (Classic-only dongles will not work)
- Linux: BlueZ; be in the `bluetooth` group (or use appropriate permissions)

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Python client

```bash
# List nearby BLE devices (see what bleak sees)
python3 dna_client.py --scan

# Connect by name (recommended — DNA uses a random address)
python3 dna_client.py --name "DNA"

# Or by address from a fresh scan
python3 dna_client.py FB:75:14:A2:B2:90
```

While connected:

| Key | Action |
|-----|--------|
| `o` | Calibrate to air (default **21%** O₂) |
| `q` | Quit |

Useful flags:

```bash
python3 dna_client.py --name "DNA" --calibrate          # calibrate on connect, then watch
python3 dna_client.py --name "DNA" --o2 100               # calibrate key uses 100% O₂
python3 dna_client.py --name "DNA" --calibrate-only       # calibrate and exit
python3 dna_client.py --name "DNA" --coefficient 22.3     # use an explicit k
```

Calibration coefficient `k` is stored in `dna_calibration.json` (gitignored), keyed by device serial.

Only **one** central can hold a GATT connection at a time — disconnect nRF Connect / the official app / `bluetoothctl` first.

### DNA BLE map

| Role | UUID |
|------|------|
| DNA service | `0bcb0001-0be0-4c5a-8f2b-ccb9e8cdbb1f` |
| DNA Data (read + notify) | `0bcb0002-0be0-4c5a-8f2b-ccb9e8cdbb1f` |

Payload (8 bytes, little-endian):

| Offset | Field |
|--------|--------|
| 0 | version (`u8`) |
| 1 | flags (`u8`) |
| 2–3 | voltage mV (`u16 / 100`) |
| 4–5 | average voltage mV (`u16 / 100`) |
| 6–7 | pressure Pa (`u16 * 10`) |

Flags bit0 = barometer available; bits2–3 = battery; bit5 = measure range (0 → 150 mV, 1 → 300 mV); plus overrange / inaccurate / reversed polarity.

### O₂ math (matches DIVESOFT.APP)

```text
k   = FO2 × P / (V_avg × 101325)     # V in volts, FO2 as fraction, P in Pa
O2% = round(V_avg × k × (101325 / P) × 1000) / 10
```

`k` is computed on the phone/PC and is **not** written to the device.

## Web Bluetooth client

Static, **client-only** UI (no server API). Uses the same DNA parse + calibration math; stores `k` in the browser’s `localStorage`.

**Browsers:** Chrome or Edge on desktop/Android. Safari / iOS do not support Web Bluetooth.

Serve over a secure context (`localhost` or HTTPS):

```bash
cd web
python3 -m http.server 8080
```

Open [http://localhost:8080](http://localhost:8080) → **Connect DNA** → **Calibrate air (21%)** (or press `o`).

Fonts are self-hosted under `web/fonts/` (no Google Fonts / CDN).

A small service worker (`sw.js`) caches the page, scripts, styles, and local fonts so the UI works offline after the first visit. `manifest.webmanifest` + icons make it installable as a PWA in Chrome (look for the install icon in the address bar on desktop). Web Bluetooth still needs a BLE adapter; no network is required for DNA talk.

| Path | Role |
|------|------|
| `web/index.html` | Page shell |
| `web/app.js` | Web Bluetooth + O₂ logic |
| `web/styles.css` | UI |
| `web/sw.js` | Offline cache |
| `web/manifest.webmanifest` | PWA install metadata |
| `web/icons/` | 192 / 512 app icons |
| `web/fonts/` | Self-hosted Fraunces + Figtree |

## Roadmap

- [x] Python BLE client (`dna_client.py`)
- [x] Static Web Bluetooth UI (`web/`)
- [ ] Packaging / releases

## License

Add a license before publishing if you distribute this further.
