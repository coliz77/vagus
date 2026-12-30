<p align="center">
  <img src="assets/logo.svg" alt="Vagus Logo" width="72" height="72" />
</p>

<h1 align="center">Vagus</h1>

<p align="center">
  <strong>Lightweight hardware, power, thermal, lighting, and runtime dGPU control center for Razer Blade laptops (Windows 11 x64).</strong><br />
  <sub>No Synapse bloat · ~12–15 MB tray RAM · Fan &amp; rear lid Logo control · Bilingual CN/EN UI</sub>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

---

## Overview

**Vagus** is a lightweight Windows-native control center built for **Razer Blade 16** laptops (fully hardware-verified on **Blade 16 2025 `RZ09-0528` / `SO6110`**) with first-class support for the **Razer Laptop Cooling Pad (`1532:0F43`)**.

It replaces heavy vendor suites (Synapse / Cortex / Central / Chroma SDK) using a split-process design: closing the main window terminates the WebView2/.NET CLR subprocess immediately while keeping the native tray core resident at **~12–15 MB private RAM**. Every persistent write creates an atomic pre-write backup, performs readback verification, and runs with zero idle background polling. Built-in **English / Simplified Chinese switching** (`Auto | 中文 | English` in Settings) updates the WebView2 UI, tray menu, and floating HUD.

> **Zero Third-Party Driver Needed for Core Features:** Razer service management, performance modes, manual fan RPM, keyboard & rear-lid Logo brightness, cooling pad curves, CPU power policies, memory boost, and Tier 1 dGPU occupation release all run **without any third-party kernel driver**. Only **Blade 16 2025 (`SO6110`) hardware dGPU power cut (optional advanced tier)** uses a pre-existing, locally verified `inpoutx64.sys`.

> **Collecting Blade 16 2024 (`SO6100`) & 2026 (`SO6120`) Read-Only Probes:** Use the built-in one-click **Export Hardware Diagnostic JSON** button in Vagus (no Python or extra drivers required) and submit it via GitHub Issues to help unlock full hardware support!

---

## Hardware Support Matrix

| Device / Model | Identity | Performance / Fans / Lighting / Charge | Runtime dGPU Control Tier | Status |
|---|---|---|---|---|
| **Razer Blade 16 (2025)** | `RZ09-0528` / `SO6110` · HID `1532:02C6` | Full support (including rear lid Logo dimming `0F:04`) | **Tier 3 Physical Cut (Optional)**: app release + PnP disable + GPP9 Link Disable + `GPIO40/9` cut & restore (requires BYO verified driver) | **Verified** |
| **Razer Blade 16 (2024)** | `RZ09-0510` / `SO6100` · HID `1532:02B7` | HID mapped; awaiting owner feedback | **Tier 1 Release Only** + read-only DSDT/GPIO probe | **Beta / Recruiting** |
| **Razer Blade 16 (2026)** | `RZ09-0581` / `SO6120` · SMBIOS-gated HID | Probe mode; awaiting PID & control feedback | **Tier 1 Release Only** + 64-bit SBRG read-only probe | **Beta / Recruiting** |
| **Razer Cooling Pad** | PID `1532:0F43` | Presets / manual RPM / SVG curve / linked lighting | — | **Verified** |
| **Other Dual-GPU Laptops** | Unregistered SMBIOS | Display refresh/brightness, CPU policies, RAM boost, Razer cleanup | **Tier 1 Release Only** (see note below) | Conservative fallback |

> **Why is software-only PnP disable (`CM_Disable_DevNode`) disabled by default on unverified models?**  
> Disabling the Windows display device without cutting physical GPU power prevents the NVIDIA driver from managing D3 power states properly and can *increase* idle power draw. Until a model's physical cut path is verified on real hardware, Vagus safely limits switching to Tier 1 (**app occupation release only**).

---

## Quick Start

### Option 1: Standalone Portable Bundle (Recommended · Zero Python Setup)
1. Download **`Vagus-windows-x64-standalone.zip`** from GitHub Releases (includes an isolated portable Python 3.12 runtime and all UI dependencies).
2. Extract to a **writable folder** (e.g., `D:\Vagus`, as backups and logs are written alongside the app).
3. Double-click **`Vagus.exe`** (manifest requests Administrator; Windows 11 includes WebView2 Runtime).

### Option 2: Lightweight Source Package / Existing Python 3.12 x64
- If Python 3.12 (`C:\Program Files\Python312`) with `pywebview` and `psutil` is already installed, use **`Vagus-windows-x64.zip`** or run directly from a source checkout via `Vagus.exe`.
- Supported CLI flags:
  - `Vagus.exe` — Start resident core and open WebView2 UI
  - `Vagus.exe --autostart` — Cold-boot lightweight tray + HUD core only (zero WebView2 RAM)
  - `Vagus.exe --legacy-tk` — Launch legacy Tkinter UI
  - `Vagus.exe --restart` — Wait for single-instance mutex release before restarting

---

## Help Add Blade 16 2024 / 2026 Support (10 Seconds, Zero Python)

If you own a **Razer Blade 16 2024 (`RZ09-0510` / `SO6100`)** or **2026 (`RZ09-0581` / `SO6120`)**:

1. Extract and run `Vagus.exe`.
2. Click **⚙ Settings → Export Hardware Diagnostic JSON** (or **Export Diagnostic JSON** right on the Overview GPU alert banner).
   - Prefer CLI? Double-click **`Save-Probe.cmd`** or run `.\vagus-probe.cmd --output blade-probe.json` (see [`docs/PROBE.md`](docs/PROBE.md)).
3. Explorer automatically highlights the generated `vagus-probe-<board>-<timestamp>.json`.
4. Submit it under **Issues → [Model Support & Hardware Probe](https://github.com/coliz77/vagus/issues/new?template=model-support-probe.yml)** along with quick notes on whether fan/keyboard/logo controls worked.

**Privacy & Read-Only Guarantee:**
- **No `inpoutx64.sys` required**: SMBIOS, live DSDT tables, root-port BDFs, Razer HID IDs, and Windows GPIO resource windows are collected without any extra kernel driver.
- **100% Read-Only**: Never cuts power, disables devices, writes EC/HID/GPIO/PCIe registers, or installs drivers.
- **No PII**: Excludes serial numbers, UUIDs, full PnP device instance paths, usernames, and raw memory dumps.

---

## Core Features

1. **Runtime dGPU Isolation (`SO6110`)**: CCD `DisplayConfig` output checks + LUID-scoped GPU process detection; ordered NVIDIA container stop/start preserves system tray icons and Advanced Optimus reliability; `GPP9` Link Disable + OEM `POFF/PON` + power/link readback verification + optional sleep/wake reassertion guard.
2. **Blade EC/HID & Cooling Pad Sync**: Performance modes (Quiet / Balanced / Performance / HyperBoost / Battery / Custom CPU+GPU levels), dual-fan manual RPM with tach readback, battery care (`50–80%` / `100%` + 12h temporary full charge auto-restore), keyboard brightness/effects, **rear lid Logo physical dimming (`0F:04`)**, and concurrent keyboard+pad lighting sync.
3. **G-Helper-Style Razer Suite Control**: Atomically backs up service `StartType` & `HKCU\...\Run` entries before stopping/disabling Synapse / Cortex / Chroma services & apps, with one-click restore (protects THX Spatial Audio and critical NVIDIA components).
4. **CPU Power, Curve Optimizer & Cleanup**: Independent AC/DC Windows power-policy editor & presets, optional manual all-core AMD Curve Optimizer via signed PawnIO `RyzenSMU.bin`, lossless RAM trimmer, native Win32 floating HUD (`MonitorFloat`, 40–100% opacity, fullscreen auto-passthrough), and clean Task Scheduler logon autostart.

---

## Driver Trust & Safety

- **BYO `inpoutx64.sys` Policy & Risk Disclosure**:
  - **Zero bundled drivers**: Neither this repository nor GitHub Releases distribute `inpoutx64.sys`, `InpOut32.dll`, or any third-party `.sys` file (`build_release.py` hard-blocks all `.sys` / `inpout` payloads). No third-party driver mirrors are provided.
  - **Optional `SO6110` physical power-cut**: Advanced users wishing to unlock GPIO power-cut on Blade 16 2025 (`SO6110`) must obtain and install `inpoutx64.sys` independently from the upstream vendor. Vagus only opens an already-running local driver matching Authenticode verification and pinned SHA-256 `F8965FDCE668692C3785AFA3559159F9A18287BC0D53ABB21902895A8ECF221B`, restricting accesses strictly to whitelisted `GPIO9/40` and `GPP9` registers. See [`docs/RELEASE_NOTES.md`](docs/RELEASE_NOTES.md) for the complete self-setup, verification, and clean uninstall steps.
  - **Security & compatibility notice**: `inpoutx64.sys` exposes generic physical memory/I/O access (BYOVD attack surface) and can conflict with **Windows 11 Memory Integrity (HVCI)**, **Microsoft Vulnerable Driver Blocklist**, or **kernel anti-cheat software** (e.g., Vanguard, FACEIT, EAC, BattlEye). **Keep all Windows security protections enabled**—never disable Secure Boot or HVCI to load legacy drivers; if blocked, simply use all driver-free features normally.
- **PawnIO (Optional)**: Official signed [`dependencies/PawnIO/`](dependencies/PawnIO/README.md) modules are invoked only when manually triggered on the CPU page after pinned SHA-256 verification.
- Protocol details & register limits are documented in [`docs/HARDWARE.md`](docs/HARDWARE.md) and [`docs/PROBE.md`](docs/PROBE.md).

---

## Build & Test from Source

```powershell
# Run full unit test suite
python -B -m unittest discover -s tests

# Build all ZIP packages + dist/SHA256SUMS.txt
python -B -X utf8 build_release.py --all

# Rebuild native C launcher (requires VS 2022 C++ Build Tools)
launcher\build.bat
```

---

## License & Attributions

- Source code in this repository is licensed under the **[MIT License](LICENSE)**.
- **[OpenSynapse](https://github.com/A1mAssist/OpenSynapse) (MIT License):** Blade 16 and Razer Cooling Pad HID packet protocols referenced per MIT terms preserved in [`docs/HARDWARE.md`](docs/HARDWARE.md).
- **[G-Helper](https://github.com/seerge/g-helper) (GPL-3.0 Reference):** UX inspiration for compact tray/service management; Windows/Python implementations in Vagus are independent.
- **[PawnIO Modules](dependencies/PawnIO/README.md) (LGPL):** Official signed modules used for AMD SMU telemetry and optional Curve Optimizer.
