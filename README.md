# divesoft-dna

Open tools for the **Divesoft DNA** oxygen analyzer over Bluetooth Low Energy.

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
| `o` | Calibrate to air (default **20.9%** O₂) |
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

## Roadmap

- [x] Python BLE client (`dna_client.py`)
- [ ] Static Web Bluetooth UI (Chrome / Edge)
- [ ] Packaging / releases

## License

Add a license before publishing if you distribute this further.
