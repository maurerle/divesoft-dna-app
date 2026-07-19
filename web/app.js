/**
 * Divesoft DNA — static Web Bluetooth client.
 * Secure context required: https:// or http://localhost
 */

const P0_ATMOSPHERE = 101325;
const DEFAULT_CAL_O2_PERCENT = 21;
const CAL_STORAGE_KEY = "dna-oxygen-calibration-v1";

const SVC_DNA = "0bcb0001-0be0-4c5a-8f2b-ccb9e8cdbb1f";
const CHAR_DNA_DATA = "0bcb0002-0be0-4c5a-8f2b-ccb9e8cdbb1f";
const SVC_DIS = "0000180a-0000-1000-8000-00805f9b34fb";
const SVC_BATTERY = "0000180f-0000-1000-8000-00805f9b34fb";
const SVC_DIVESOFT = "0000fcef-0000-1000-8000-00805f9b34fb";

const CHAR_BATTERY = "00002a19-0000-1000-8000-00805f9b34fb";
const CHAR_MODEL = "00002a24-0000-1000-8000-00805f9b34fb";
const CHAR_SERIAL = "00002a25-0000-1000-8000-00805f9b34fb";
const CHAR_FW = "00002a26-0000-1000-8000-00805f9b34fb";
const CHAR_HW = "00002a27-0000-1000-8000-00805f9b34fb";
const CHAR_MFG = "00002a29-0000-1000-8000-00805f9b34fb";

const BATTERY_STATUS = { 0: "OK", 1: "WARNING", 2: "EMPTY" };

const el = {
  o2Value: document.getElementById("o2Value"),
  o2Unit: document.getElementById("o2Unit"),
  o2Hint: document.getElementById("o2Hint"),
  avgValue: document.getElementById("avgValue"),
  voltValue: document.getElementById("voltValue"),
  pressureValue: document.getElementById("pressureValue"),
  batteryValue: document.getElementById("batteryValue"),
  btnConnect: document.getElementById("btnConnect"),
  btnCalibrate: document.getElementById("btnCalibrate"),
  btnDisconnect: document.getElementById("btnDisconnect"),
  deviceInfo: document.getElementById("deviceInfo"),
  deviceLine: document.getElementById("deviceLine"),
  calLine: document.getElementById("calLine"),
  status: document.getElementById("status"),
  compat: document.getElementById("compat"),
};

/** @type {BluetoothDevice | null} */
let device = null;
/** @type {BluetoothRemoteGATTServer | null} */
let server = null;
/** @type {BluetoothRemoteGATTCharacteristic | null} */
let dnaChar = null;
/** @type {string | null} */
let serial = null;
/** @type {number | null} */
let coefficient = null;
/** @type {ReturnType<typeof parseDnaData> | null} */
let latestSample = null;
let calibrating = false;

function parseFlags(flags) {
  return {
    barometerAvailable: Boolean(flags & 0x01),
    lowTemperature: Boolean(flags & 0x02),
    batteryStatus: BATTERY_STATUS[(flags & 0x0c) >> 2] ?? "UNKNOWN",
    overrange: Boolean(flags & 0x10),
    measureRangeMv: flags & 0x20 ? 300 : 150,
    inaccurate: Boolean(flags & 0x40),
    reversedPolarity: Boolean(flags & 0x80),
  };
}

function parseDnaData(dataView) {
  if (dataView.byteLength < 8) {
    throw new Error(`expected >= 8 bytes, got ${dataView.byteLength}`);
  }
  const version = dataView.getUint8(0);
  const flags = parseFlags(dataView.getUint8(1));
  const voltageMv = dataView.getUint16(2, true) / 100;
  const averageVoltageMv = dataView.getUint16(4, true) / 100;
  const pressurePa = dataView.getUint16(6, true) * 10;
  return {
    version,
    flags,
    voltageMv,
    averageVoltageMv,
    pressurePa,
    pressureHpa: pressurePa / 100,
    raw: [...new Uint8Array(dataView.buffer, dataView.byteOffset, dataView.byteLength)]
      .map((b) => b.toString(16).padStart(2, "0"))
      .join(" "),
  };
}

/** App formula: k = FO2 * P / (V * 101325), V in volts */
function computeCoefficient(o2Percent, averageVoltageMv, pressurePa) {
  const fo2 = o2Percent / 100;
  const voltageV = averageVoltageMv / 1000;
  if (voltageV <= 0 || pressurePa <= 0) {
    throw new Error("invalid calibration sample");
  }
  return (fo2 * pressurePa) / (voltageV * P0_ATMOSPHERE);
}

/** App formula: O2% = round(V * k * (101325 / P) * 1000) / 10 */
function computeO2Percent(k, averageVoltageMv, pressurePa) {
  const voltageV = averageVoltageMv / 1000;
  const fo2 = voltageV * k * (P0_ATMOSPHERE / pressurePa);
  return Math.round(fo2 * 1000) / 10;
}

function loadStore() {
  try {
    return JSON.parse(localStorage.getItem(CAL_STORAGE_KEY) || "{}");
  } catch {
    return {};
  }
}

function saveStore(store) {
  localStorage.setItem(CAL_STORAGE_KEY, JSON.stringify(store));
}

function getSavedCoefficient(key) {
  const entry = loadStore()[key];
  return entry ? Number(entry.coefficient) : null;
}

function storeCoefficient(key, k, o2Percent, sample) {
  const store = loadStore();
  store[key] = {
    coefficient: k,
    calibratedO2Percent: o2Percent,
    averageVoltageMv: sample.averageVoltageMv,
    pressurePa: sample.pressurePa,
    calibratedAt: new Date().toISOString(),
  };
  saveStore(store);
}

function setStatus(msg, isError = false) {
  el.status.textContent = msg || "";
  el.status.classList.toggle("error", Boolean(isError));
}

function setConnectedUi(connected) {
  el.btnConnect.disabled = connected;
  el.btnDisconnect.disabled = !connected;
  el.btnCalibrate.disabled = !connected;
  el.btnConnect.textContent = connected ? "Connected" : "Connect Divesoft DNA";
}

function renderSample(sample) {
  latestSample = sample;
  el.avgValue.textContent = `${sample.averageVoltageMv.toFixed(2)} mV`;
  el.voltValue.textContent = `${sample.voltageMv.toFixed(2)} mV`;
  el.pressureValue.textContent = `${sample.pressureHpa.toFixed(2)} hPa`;

  const warnings = [];
  if (sample.flags.lowTemperature) warnings.push("low temp");
  if (sample.flags.overrange) warnings.push("overrange");
  if (sample.flags.inaccurate) warnings.push("inaccurate");
  if (sample.flags.reversedPolarity) warnings.push("reversed");
  if (sample.flags.batteryStatus !== "OK") warnings.push(`cell ${sample.flags.batteryStatus}`);

  if (coefficient == null) {
    el.o2Value.textContent = "—";
    el.o2Value.classList.remove("live");
    el.o2Hint.textContent = warnings.length
      ? warnings.join(" · ")
      : "Calibrate on air to show O₂%";
  } else {
    const o2 = computeO2Percent(coefficient, sample.averageVoltageMv, sample.pressurePa);
    el.o2Value.textContent = o2.toFixed(1);
    el.o2Value.classList.add("live");
    el.o2Hint.textContent = warnings.length
      ? warnings.join(" · ")
      : `range ${sample.flags.measureRangeMv} mV · ${sample.raw}`;
  }
}

function renderCalLine() {
  if (coefficient == null) {
    el.calLine.textContent = "Not calibrated — expose to air, then Calibrate.";
    return;
  }
  el.calLine.textContent = `Calibration k = ${coefficient.toPrecision(6)} (air ${DEFAULT_CAL_O2_PERCENT}%)`;
}

async function readString(service, uuid) {
  try {
    const ch = await service.getCharacteristic(uuid);
    const v = await ch.readValue();
    return new TextDecoder("utf-8").decode(v.buffer).replace(/\0/g, "").trim();
  } catch {
    return null;
  }
}

async function onDnaValue(event) {
  if (calibrating) return;
  try {
    const value = event.target.value;
    renderSample(parseDnaData(value));
  } catch (err) {
    setStatus(String(err.message || err), true);
  }
}

function onDisconnected() {
  dnaChar = null;
  server = null;
  setConnectedUi(false);
  el.o2Value.classList.remove("live");
  setStatus("Disconnected.");
}

async function connect() {
  if (!navigator.bluetooth) {
    setStatus("Web Bluetooth is not available in this browser.", true);
    return;
  }

  setStatus("Choose your DNA in the browser dialog…");
  try {
    device = await navigator.bluetooth.requestDevice({
      filters: [
        { namePrefix: "DNA " },
        { services: [SVC_DIVESOFT] },
      ],
      optionalServices: [SVC_DNA, SVC_DIS, SVC_BATTERY, SVC_DIVESOFT],
    });
  } catch (err) {
    if (err?.name === "NotFoundError") {
      setStatus("No device selected.");
      return;
    }
    setStatus(String(err.message || err), true);
    return;
  }

  device.addEventListener("gattserverdisconnected", onDisconnected);

  try {
    setStatus(`Connecting to ${device.name || "DNA"}…`);
    server = await device.gatt.connect();

    const dnaService = await server.getPrimaryService(SVC_DNA);
    dnaChar = await dnaService.getCharacteristic(CHAR_DNA_DATA);

    let mfg = null;
    let model = null;
    let fw = null;
    let hw = null;
    try {
      const dis = await server.getPrimaryService(SVC_DIS);
      mfg = await readString(dis, CHAR_MFG);
      model = await readString(dis, CHAR_MODEL);
      serial = await readString(dis, CHAR_SERIAL);
      fw = await readString(dis, CHAR_FW);
      hw = await readString(dis, CHAR_HW);
    } catch {
      serial = device.name || device.id;
    }

    try {
      const batSvc = await server.getPrimaryService(SVC_BATTERY);
      const batChar = await batSvc.getCharacteristic(CHAR_BATTERY);
      const batVal = await batChar.readValue();
      el.batteryValue.textContent = `${batVal.getUint8(0)}%`;
    } catch {
      el.batteryValue.textContent = "—";
    }

    const key = serial || device.id;
    coefficient = getSavedCoefficient(key);

    el.deviceInfo.hidden = false;
    el.deviceLine.textContent = [
      mfg || "Divesoft",
      model || "DNA",
      serial ? `SN ${serial}` : null,
      hw ? `HW ${hw}` : null,
      fw ? `FW ${fw}` : null,
    ]
      .filter(Boolean)
      .join(" · ");
    renderCalLine();

    const initial = await dnaChar.readValue();
    renderSample(parseDnaData(initial));

    await dnaChar.startNotifications();
    dnaChar.addEventListener("characteristicvaluechanged", onDnaValue);

    setConnectedUi(true);
    setStatus(`Live — ${device.name || key}`);
  } catch (err) {
    setStatus(String(err.message || err), true);
    await disconnect();
  }
}

async function disconnect() {
  try {
    if (dnaChar) {
      try {
        dnaChar.removeEventListener("characteristicvaluechanged", onDnaValue);
        await dnaChar.stopNotifications();
      } catch {
        /* ignore */
      }
    }
    if (device?.gatt?.connected) {
      device.gatt.disconnect();
    }
  } finally {
    dnaChar = null;
    server = null;
    device = null;
    setConnectedUi(false);
  }
}

async function calibrateAir() {
  if (!dnaChar || calibrating) return;
  calibrating = true;
  el.btnCalibrate.disabled = true;
  setStatus("Calibrating — hold in air, averaging samples…");

  const samples = [];
  const onSample = (event) => {
    try {
      samples.push(parseDnaData(event.target.value));
    } catch {
      /* ignore bad packet */
    }
  };

  try {
    // settle
    await new Promise((r) => setTimeout(r, 1500));
    dnaChar.addEventListener("characteristicvaluechanged", onSample);

    const deadline = Date.now() + 8000;
    while (samples.length < 10 && Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 100));
    }

    dnaChar.removeEventListener("characteristicvaluechanged", onSample);

    if (samples.length === 0) {
      const v = await dnaChar.readValue();
      samples.push(parseDnaData(v));
    }

    const avgMv =
      samples.reduce((s, x) => s + x.averageVoltageMv, 0) / samples.length;
    const avgPa = samples.reduce((s, x) => s + x.pressurePa, 0) / samples.length;
    const sample = {
      ...samples[samples.length - 1],
      averageVoltageMv: avgMv,
      pressurePa: Math.round(avgPa),
      pressureHpa: Math.round(avgPa) / 100,
    };

    const key = serial || device?.id || "default";
    coefficient = computeCoefficient(DEFAULT_CAL_O2_PERCENT, avgMv, sample.pressurePa);
    storeCoefficient(key, coefficient, DEFAULT_CAL_O2_PERCENT, sample);
    renderCalLine();
    renderSample(sample);

    const check = computeO2Percent(coefficient, avgMv, sample.pressurePa);
    setStatus(
      `Calibrated to ${DEFAULT_CAL_O2_PERCENT}% with ${samples.length} samples → ${check.toFixed(1)}% (k=${coefficient.toPrecision(6)})`
    );
  } catch (err) {
    setStatus(String(err.message || err), true);
  } finally {
    calibrating = false;
    el.btnCalibrate.disabled = !server;
  }
}

function initCompat() {
  const secure = window.isSecureContext;
  const hasBt = Boolean(navigator.bluetooth);
  if (!secure) {
    el.compat.textContent =
      "Open via http://localhost or https:// — Web Bluetooth requires a secure context.";
  } else if (!hasBt) {
    el.compat.textContent =
      "This browser has no Web Bluetooth. Use Chrome or Edge on desktop/Android.";
  } else {
    el.compat.textContent =
      "Compatible with Divesoft DNA · Chrome / Edge · offline after first visit · unofficial.";
  }
}

function registerServiceWorker() {
  if (!("serviceWorker" in navigator) || !window.isSecureContext) return;
  navigator.serviceWorker.register("./sw.js").catch((err) => {
    console.warn("Service worker registration failed:", err);
  });
}

el.btnConnect.addEventListener("click", () => {
  connect();
});
el.btnDisconnect.addEventListener("click", () => {
  disconnect();
  setStatus("Disconnected.");
});
el.btnCalibrate.addEventListener("click", () => {
  calibrateAir();
});

window.addEventListener("keydown", (e) => {
  if (e.key === "o" || e.key === "O") {
    if (!el.btnCalibrate.disabled) calibrateAir();
  }
});

initCompat();
registerServiceWorker();
setConnectedUi(false);
