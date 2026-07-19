#!/usr/bin/env python3
"""Live Divesoft DNA BLE client with air/gas calibration and O2% display.

Calibration matches DIVESOFT.APP:
  FO2 = V_avg[V] * k * (101325 / P[Pa])
  k   = FO2 * P[Pa] / (V_avg[V] * 101325)     # one-point, uses average voltage
  O2% = round(FO2 * 1000) / 10

The coefficient is stored locally (not on the device), keyed by serial number.

Examples:
  python3 dna_client.py FB:75:14:A2:B2:90
  python3 dna_client.py --name "DNA"          # then press o to calibrate on air
  python3 dna_client.py --name "DNA" --o2 100 # o calibrates to 100% O2
  python3 dna_client.py FB:75:14:A2:B2:90 --calibrate --samples 15
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import struct
import sys
import termios
import tty
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from bleak import BleakClient, BleakScanner
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

P0_ATMOSPHERE = 101325.0  # Pa — same constant as the app
DEFAULT_CAL_O2_PERCENT = 21.0
DEFAULT_CAL_FILE = Path(__file__).resolve().parent / "dna_calibration.json"
DIVESOFT_COMPANY_ID = 0x0BCB
SVC_DIVESOFT_LEGACY = "0000fcef-0000-1000-8000-00805f9b34fb"

SVC_DNA = "0bcb0001-0be0-4c5a-8f2b-ccb9e8cdbb1f"
CHAR_DNA_DATA = "0bcb0002-0be0-4c5a-8f2b-ccb9e8cdbb1f"

CHAR_BATTERY = "00002a19-0000-1000-8000-00805f9b34fb"
CHAR_MODEL = "00002a24-0000-1000-8000-00805f9b34fb"
CHAR_SERIAL = "00002a25-0000-1000-8000-00805f9b34fb"
CHAR_FW = "00002a26-0000-1000-8000-00805f9b34fb"
CHAR_HW = "00002a27-0000-1000-8000-00805f9b34fb"
CHAR_MFG = "00002a29-0000-1000-8000-00805f9b34fb"

BATTERY_STATUS = {0: "OK", 1: "WARNING", 2: "EMPTY"}


def ts() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def parse_flags(flags: int) -> dict:
    return {
        "barometer_available": bool(flags & 0x01),
        "low_temperature": bool(flags & 0x02),
        "battery_status": BATTERY_STATUS.get((flags & 0x0C) >> 2, "UNKNOWN"),
        "overrange": bool(flags & 0x10),
        "measure_range_mv": 300 if flags & 0x20 else 150,
        "inaccurate": bool(flags & 0x40),
        "reversed_polarity": bool(flags & 0x80),
        "raw": flags,
    }


@dataclass
class DnaSample:
    version: int
    flags: dict
    voltage_mv: float
    average_voltage_mv: float
    pressure_pa: int
    raw: str

    @property
    def pressure_hpa(self) -> float:
        return self.pressure_pa / 100.0

    @property
    def average_voltage_v(self) -> float:
        return self.average_voltage_mv / 1000.0


def parse_dna_data(data: bytes) -> DnaSample:
    if len(data) < 8:
        raise ValueError(f"expected >= 8 bytes, got {len(data)}: {data.hex(' ')}")
    return DnaSample(
        version=data[0],
        flags=parse_flags(data[1]),
        voltage_mv=struct.unpack_from("<H", data, 2)[0] / 100.0,
        average_voltage_mv=struct.unpack_from("<H", data, 4)[0] / 100.0,
        pressure_pa=struct.unpack_from("<H", data, 6)[0] * 10,
        raw=data.hex(" "),
    )


def compute_coefficient(o2_percent: float, average_voltage_mv: float, pressure_pa: float) -> float:
    """App inverse: k = FO2 * P / (V * 101325), V in volts, FO2 as fraction."""
    fo2 = o2_percent / 100.0
    voltage_v = average_voltage_mv / 1000.0
    if voltage_v <= 0:
        raise ValueError("average voltage must be > 0")
    if pressure_pa <= 0:
        raise ValueError("pressure must be > 0")
    return fo2 * pressure_pa / (voltage_v * P0_ATMOSPHERE)


def compute_o2_percent(coefficient: float, average_voltage_mv: float, pressure_pa: float) -> float:
    """App forward: FO2 = V * k * (101325 / P); O2% = round(FO2 * 1000) / 10."""
    voltage_v = average_voltage_mv / 1000.0
    fo2 = voltage_v * coefficient * (P0_ATMOSPHERE / pressure_pa)
    return round(fo2 * 1000.0) / 10.0


def load_cal_store(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception as exc:
        print(f"Warning: could not read {path}: {exc}", file=sys.stderr)
        return {}


def save_cal_store(path: Path, store: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(store, indent=2, sort_keys=True) + "\n")


def get_saved_coefficient(store: dict, serial: str | None, address: str) -> float | None:
    key = serial or address
    entry = store.get(key) or store.get(address)
    if not entry:
        return None
    return float(entry["coefficient"])


def store_coefficient(
    path: Path,
    store: dict,
    *,
    serial: str | None,
    address: str,
    coefficient: float,
    o2_percent: float,
    sample: DnaSample,
) -> None:
    key = serial or address
    store[key] = {
        "address": address,
        "serial": serial,
        "coefficient": coefficient,
        "calibrated_o2_percent": o2_percent,
        "calibrated_average_voltage_mv": sample.average_voltage_mv,
        "calibrated_pressure_pa": sample.pressure_pa,
        "calibrated_at": datetime.now(timezone.utc).isoformat(),
    }
    if serial and address != serial:
        store[address] = store[key]
    save_cal_store(path, store)


def format_sample(sample: DnaSample, o2_percent: float | None, coefficient: float | None) -> str:
    f = sample.flags
    warn = []
    if f["low_temperature"]:
        warn.append("LOW_TEMP")
    if f["overrange"]:
        warn.append("OVERRANGE")
    if f["inaccurate"]:
        warn.append("INACCURATE")
    if f["reversed_polarity"]:
        warn.append("REVERSED")
    if f["battery_status"] != "OK":
        warn.append(f"BATTERY={f['battery_status']}")
    warn_s = f"  !{','.join(warn)}" if warn else ""

    if o2_percent is None:
        o2_s = "O2=  n/a  (not calibrated)"
    else:
        o2_s = f"O2={o2_percent:6.1f} %"

    k_s = f"  k={coefficient:.6g}" if coefficient is not None else ""

    return (
        f"[{ts()}] "
        f"{o2_s}  "
        f"V={sample.voltage_mv:7.2f} mV  "
        f"avg={sample.average_voltage_mv:7.2f} mV  "
        f"P={sample.pressure_hpa:7.2f} hPa  "
        f"range={f['measure_range_mv']} mV  "
        f"baro={'yes' if f['barometer_available'] else 'no'}"
        f"{k_s}  "
        f"raw={sample.raw}"
        f"{warn_s}"
    )


def print_status_line(line: str) -> None:
    """Overwrite the current terminal line with the latest sample."""
    # \\r return to start; \\033[K clear to end of line (drops leftover longer text)
    sys.stdout.write("\r\033[K" + line)
    sys.stdout.flush()


def print_message(msg: str = "", **kwargs) -> None:
    """Print a normal multi-line message below the live status line."""
    sys.stdout.write("\r\033[K")
    print(msg, **kwargs)


def normalize_address(address: str) -> str:
    return address.strip().upper()


def adv_name(device: BLEDevice, adv: AdvertisementData) -> str:
    return device.name or adv.local_name or ""


def looks_like_dna(device: BLEDevice, adv: AdvertisementData) -> bool:
    name = adv_name(device, adv)
    if name.startswith("DNA "):
        return True
    uuids = {u.lower() for u in (adv.service_uuids or [])}
    if SVC_DNA in uuids or SVC_DIVESOFT_LEGACY in uuids:
        return True
    if DIVESOFT_COMPANY_ID in (adv.manufacturer_data or {}):
        return True
    return False


async def discover_device(
    address: str | None,
    name: str | None,
    timeout: float,
) -> BLEDevice:
    """Active-scan for the DNA. BlueZ often needs a fresh advertisement before connect.

    `bluetoothctl info` can show a *cached* device that is not advertising right now;
    bleak will not see those until the DNA advertises again.
    """
    want_addr = normalize_address(address) if address else None
    want_name = name
    if not want_addr and not want_name:
        raise SystemExit("Provide a BLE address or --name")

    found: BLEDevice | None = None
    seen: dict[str, tuple[str, int | None]] = {}

    def callback(device: BLEDevice, adv: AdvertisementData) -> None:
        nonlocal found
        nm = adv_name(device, adv)
        seen[device.address.upper()] = (nm, adv.rssi)
        if found is not None:
            return
        if want_addr and device.address.upper() == want_addr:
            found = device
            return
        if want_name and nm.startswith(want_name):
            found = device
            return
        # If user passed an old/random address, still accept a live DNA by name/service.
        if want_addr and looks_like_dna(device, adv) and (not want_name or nm.startswith("DNA ")):
            # Keep scanning for exact address; fallback handled after timeout.
            return

    print(
        f"Scanning up to {timeout:.0f}s for "
        f"{want_addr or want_name!r} (quit bluetoothctl first if scan is still on) ..."
    )
    async with BleakScanner(detection_callback=callback):
        deadline = asyncio.get_running_loop().time() + timeout
        while found is None and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.25)

    if found is not None:
        print(f"Found {found.name!r} @ {found.address}")
        return found

    # Fallback: any advertising DNA if exact address missed (random addr may have changed)
    dna_hits = [(addr, nm, rssi) for addr, (nm, rssi) in seen.items() if nm.startswith("DNA ")]
    if want_addr and dna_hits:
        print(
            f"Address {want_addr} not seen, but DNA advertisements were:\n"
            + "\n".join(f"  {a}  RSSI={r}  name={n!r}" for a, n, r in dna_hits),
            file=sys.stderr,
        )
        print(
            "Note: DNA uses a random BLE address; bluetoothctl info may show a stale cached MAC.",
            file=sys.stderr,
        )
        # Prefer name match DNA 002510 style if possible
        raise SystemExit(
            "Re-run with the fresh address above, or:  python3 dna_client.py --name 'DNA'"
        )

    if seen:
        print("Devices seen during scan:", file=sys.stderr)
        for addr, (nm, rssi) in sorted(seen.items(), key=lambda x: (x[1][0] == "", x[0])):
            print(f"  {addr}  RSSI={rssi}  name={nm!r}", file=sys.stderr)
    else:
        print("No BLE advertisements seen at all.", file=sys.stderr)

    raise SystemExit(
        "Device not found in a live scan.\n"
        "bluetoothctl `info` can show cached devices that are not currently advertising.\n"
        "Wake/power-cycle the DNA, run `bluetoothctl scan on` until it appears, then:\n"
        "  python3 dna_client.py --scan\n"
        "  python3 dna_client.py --name 'DNA'"
    )


async def cmd_scan(timeout: float) -> None:
    print(f"Scanning {timeout:.0f}s for BLE advertisements ...")
    seen: dict[str, AdvertisementData] = {}
    names: dict[str, str] = {}

    def callback(device: BLEDevice, adv: AdvertisementData) -> None:
        seen[device.address.upper()] = adv
        names[device.address.upper()] = adv_name(device, adv)

    async with BleakScanner(detection_callback=callback):
        await asyncio.sleep(timeout)

    if not seen:
        print("No devices seen. Is the adapter up? Try: bluetoothctl power on && scan on")
        return

    print(f"{'ADDRESS':18} {'RSSI':>5}  NAME  (* = DNA/Divesoft-like)")
    for addr, adv in sorted(seen.items(), key=lambda kv: (-(kv[1].rssi or -999), kv[0])):
        nm = names.get(addr, "")
        uuids = {u.lower() for u in (adv.service_uuids or [])}
        is_ds = (
            nm.startswith("DNA ")
            or SVC_DNA in uuids
            or SVC_DIVESOFT_LEGACY in uuids
            or DIVESOFT_COMPANY_ID in (adv.manufacturer_data or {})
        )
        mark = "*" if is_ds else " "
        print(f"{mark}{addr:18} {adv.rssi or 0:5}  {nm!r}")


async def connect_dna(device: BLEDevice, timeout: float) -> BleakClient:
    """Connect using the scanned BLEDevice (preferred on BlueZ / random addresses)."""
    print(f"Connecting to {device.address} ...")
    client = BleakClient(device, timeout=timeout)
    try:
        await client.connect()
    except Exception as exc:
        # Last resort: connect by address string
        print(f"Connect via scanned device failed ({exc}); retrying by address ...", file=sys.stderr)
        client = BleakClient(device.address, timeout=timeout)
        await client.connect()
    print(f"Connected: {client.is_connected}")
    return client


async def read_text(client: BleakClient, uuid: str) -> str | None:
    try:
        value = await client.read_gatt_char(uuid)
        return bytes(value).decode("utf-8", errors="replace")
    except Exception:
        return None


@dataclass
class LiveState:
    coefficient: float | None = None
    calibrating: bool = False
    cal_samples: list[DnaSample] = field(default_factory=list)
    cal_done: asyncio.Event = field(default_factory=asyncio.Event)
    quiet: bool = False  # suppress normal prints while settling/calibrating


@contextlib.contextmanager
def cbreak_stdin():
    """Single-key reads without Enter (TTY only)."""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        yield fd
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def average_sample(samples: list[DnaSample]) -> DnaSample:
    if not samples:
        raise ValueError("no samples")
    avg_v = sum(s.average_voltage_mv for s in samples) / len(samples)
    avg_p = sum(s.pressure_pa for s in samples) / len(samples)
    last = samples[-1]
    return DnaSample(
        version=last.version,
        flags=last.flags,
        voltage_mv=sum(s.voltage_mv for s in samples) / len(samples),
        average_voltage_mv=avg_v,
        pressure_pa=int(round(avg_p)),
        raw=last.raw,
    )


async def run_client(args: argparse.Namespace) -> None:
    device = await discover_device(args.address, args.name, args.timeout)
    address = normalize_address(device.address)
    cal_path = Path(args.cal_file)
    store = load_cal_store(cal_path)

    client = await connect_dna(device, args.timeout)
    try:
        info = {
            "manufacturer": await read_text(client, CHAR_MFG),
            "model": await read_text(client, CHAR_MODEL),
            "serial": await read_text(client, CHAR_SERIAL),
            "hardware": await read_text(client, CHAR_HW),
            "firmware": await read_text(client, CHAR_FW),
        }
        try:
            bat = await client.read_gatt_char(CHAR_BATTERY)
            battery = bat[0]
        except Exception:
            battery = None

        serial = info["serial"]
        print(
            "Device: "
            f"{info['manufacturer'] or '?'} {info['model'] or '?'}  "
            f"SN={serial or '?'}  "
            f"HW={info['hardware'] or '?'}  "
            f"FW={info['firmware'] or '?'}  "
            f"battery={battery if battery is not None else '?'}%"
        )

        services = {str(s.uuid).lower() for s in client.services}
        if SVC_DNA not in services:
            raise SystemExit(f"DNA service {SVC_DNA} not found")

        state = LiveState()
        if args.coefficient is not None:
            state.coefficient = float(args.coefficient)
            print(f"Using coefficient from CLI: {state.coefficient:.6g}")
        else:
            state.coefficient = get_saved_coefficient(store, serial, address)
            if state.coefficient is not None:
                print(
                    f"Loaded coefficient for {serial or address}: "
                    f"{state.coefficient:.6g}  ({cal_path})"
                )
            else:
                print(
                    f"No calibration found for {serial or address}. "
                    f"Press o to calibrate to air ({args.o2:g}% O2)."
                )

        async def apply_calibration(samples: list[DnaSample]) -> None:
            avg = average_sample(samples)
            state.coefficient = compute_coefficient(
                args.o2, avg.average_voltage_mv, avg.pressure_pa
            )
            store_coefficient(
                cal_path,
                store,
                serial=serial,
                address=address,
                coefficient=state.coefficient,
                o2_percent=args.o2,
                sample=avg,
            )
            o2_check = compute_o2_percent(
                state.coefficient, avg.average_voltage_mv, avg.pressure_pa
            )
            print_message(
                f"Calibrated to {args.o2:g}% O2 using {len(samples)} samples:\n"
                f"  avg voltage = {avg.average_voltage_mv:.2f} mV\n"
                f"  pressure    = {avg.pressure_hpa:.2f} hPa\n"
                f"  coefficient = {state.coefficient:.6g}\n"
                f"  check O2%   = {o2_check:.1f}%\n"
                f"  saved to    = {cal_path}"
            )

        async def calibrate_from_stream() -> None:
            if state.calibrating:
                print_message("Calibration already in progress.")
                return
            state.calibrating = True
            state.quiet = True
            state.cal_samples = []
            state.cal_done = asyncio.Event()
            try:
                if args.settle > 0:
                    print_message(
                        f"Calibrating to {args.o2:g}% O2 — settling {args.settle:.1f}s ..."
                    )
                    await asyncio.sleep(args.settle)
                state.cal_samples = []
                state.cal_done.clear()
                print_message(f"Collecting {args.samples} samples ...")
                try:
                    await asyncio.wait_for(
                        state.cal_done.wait(),
                        timeout=max(15.0, args.samples * 2.0),
                    )
                except asyncio.TimeoutError:
                    # Fallback reads if notifications are sparse
                    while len(state.cal_samples) < args.samples:
                        raw = await client.read_gatt_char(CHAR_DNA_DATA)
                        state.cal_samples.append(parse_dna_data(bytes(raw)))
                        await asyncio.sleep(0.2)
                await apply_calibration(state.cal_samples[: args.samples])
            finally:
                state.calibrating = False
                state.quiet = False

        def on_notify(_: BleakGATTCharacteristic, data: bytearray) -> None:
            try:
                sample = parse_dna_data(bytes(data))
            except ValueError as exc:
                print(f"[{ts()}] parse error: {exc}", file=sys.stderr)
                return

            if state.calibrating:
                state.cal_samples.append(sample)
                if len(state.cal_samples) >= args.samples:
                    state.cal_done.set()
                return

            if state.quiet:
                return

            o2 = None
            if state.coefficient is not None:
                o2 = compute_o2_percent(
                    state.coefficient, sample.average_voltage_mv, sample.pressure_pa
                )
            print_status_line(format_sample(sample, o2, state.coefficient))

        try:
            initial = await client.read_gatt_char(CHAR_DNA_DATA)
            sample = parse_dna_data(bytes(initial))
            o2 = (
                compute_o2_percent(
                    state.coefficient, sample.average_voltage_mv, sample.pressure_pa
                )
                if state.coefficient is not None
                else None
            )
            print_status_line(format_sample(sample, o2, state.coefficient))
        except Exception as exc:
            print(f"Initial read failed: {exc}", file=sys.stderr)

        await client.start_notify(CHAR_DNA_DATA, on_notify)

        if args.calibrate:
            await calibrate_from_stream()
            if args.calibrate_only:
                return

        print_message(
            "Listening — keys: o = calibrate to "
            f"{args.o2:g}% O2, q = quit, Ctrl+C = quit"
        )

        loop = asyncio.get_running_loop()
        key_q: asyncio.Queue[str] = asyncio.Queue()
        started = loop.time()
        reader_fd: int | None = None

        def on_stdin() -> None:
            try:
                data = os.read(reader_fd, 32)  # type: ignore[arg-type]
            except OSError:
                return
            for b in data:
                key_q.put_nowait(chr(b) if b < 128 else "")

        try:
            with contextlib.ExitStack() as stack:
                if sys.stdin.isatty():
                    reader_fd = stack.enter_context(cbreak_stdin())
                    loop.add_reader(reader_fd, on_stdin)
                else:
                    print(
                        "stdin is not a TTY — live 'o' calibrate unavailable; "
                        "use --calibrate",
                        file=sys.stderr,
                    )

                while True:
                    if args.seconds > 0 and (loop.time() - started) >= args.seconds:
                        break
                    try:
                        ch = await asyncio.wait_for(key_q.get(), timeout=0.25)
                    except asyncio.TimeoutError:
                        continue
                    if ch in ("o", "O"):
                        await calibrate_from_stream()
                    elif ch in ("q", "Q", "\x03", "\x04"):
                        print_message("Quitting.")
                        break
        finally:
            if reader_fd is not None:
                try:
                    loop.remove_reader(reader_fd)
                except Exception:
                    pass
            try:
                await client.stop_notify(CHAR_DNA_DATA)
            except Exception:
                pass
            # Leave the cursor on a fresh line after the status line
            sys.stdout.write("\n")
            sys.stdout.flush()
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Divesoft DNA BLE client with O2 calibration")
    p.add_argument("address", nargs="?", help="BLE address, e.g. FB:75:14:A2:B2:90")
    p.add_argument("--name", default=None, help='Name prefix, e.g. "DNA 002510" or "DNA"')
    p.add_argument("--scan", action="store_true", help="Only scan and list BLE devices, then exit")
    p.add_argument("--timeout", type=float, default=20.0)
    p.add_argument("--seconds", type=float, default=0.0, help="Listen duration (0 = until Ctrl+C)")
    p.add_argument(
        "--calibrate",
        action="store_true",
        help=f"One-point calibrate to --o2 (default air {DEFAULT_CAL_O2_PERCENT}%) then watch",
    )
    p.add_argument(
        "--calibrate-only",
        action="store_true",
        help="Calibrate and exit (implies --calibrate)",
    )
    p.add_argument(
        "--o2",
        type=float,
        default=DEFAULT_CAL_O2_PERCENT,
        help=f"Known calibration gas O2%% (default {DEFAULT_CAL_O2_PERCENT})",
    )
    p.add_argument("--samples", type=int, default=10, help="Samples to average when calibrating")
    p.add_argument("--settle", type=float, default=3.0, help="Seconds to wait before cal samples")
    p.add_argument("--coefficient", type=float, default=None, help="Use this k instead of saved value")
    p.add_argument(
        "--cal-file",
        default=str(DEFAULT_CAL_FILE),
        help=f"Calibration JSON path (default {DEFAULT_CAL_FILE})",
    )
    return p


async def amain(args: argparse.Namespace) -> None:
    if args.scan:
        await cmd_scan(args.timeout)
        return
    if args.calibrate_only:
        args.calibrate = True
    await run_client(args)


def main() -> None:
    args = build_parser().parse_args()
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)


if __name__ == "__main__":
    main()
