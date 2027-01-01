# Hardware Protocols & Attribution

This document summarizes the verified hardware interfaces used by **Vagus** on the **Razer Blade 16 (2025, `RZ09-0528` / `SO6110`)** and preserves required third-party license notices.

## Verified Device Endpoints

| Device | Interface | Identity | Notes |
|---|---|---|---|
| **Razer Blade 16 EC / Keyboard** | Win32 HID Feature Report (91 bytes) | VID `0x1532`, PID `0x02C6`, Usage Page `1`, Usage `2` | Performance modes (`0D:02`/`0D:82`), Custom CPU/GPU levels (`0D:07`/`0D:87`), fan targets & tachometer (`0D:01`/`0D:81`/`0D:88`), battery charge limit (`07:12`/`07:92`), keyboard brightness (`0E:04`/`0E:84`), rear lid Logo LED (`03:00`/`03:80` state, `03:02`/`03:82` effect `off`/`static`/`breathing`, `0F:04`/`0F:84` brightness `vs=1` + `vs=0`, `led=0x04`), firmware keyboard effects (`00:04`, `0F:02`, `03:0A` with 5 s brightness keepalive). |
| **Razer Laptop Cooling Pad** | Win32 HID Feature Report (91 bytes) | VID `0x1532`, PID `0x0F43`, Usage Page `12`, Usage `1` | Fan modes & targets (`0D:10`/`0D:90`/`0D:01`/`0D:81`, `500–3200 RPM` in 50 RPM steps; `0D:90` replies are 2 or 3 bytes depending on firmware vs manual source), brightness & native effects (`0F:80`/`0F:81`/`0F:82`/`0F:84`/`0F:04`/`0F:02`, `varstore=0`). |
| **dGPU Power Rail GPIO & GPP9 Link** | Signed `inpoutx64.sys` MMIO (`0xFED80000` GPIO; `0xE0019000` GPP9 ECAM) | ACPI `GPP9` (`GPIO40` REST / `GPIO9` PWEN; `1022:150B`) | Standard `CfgMgr32` PnP disable + aligned 16-bit GPP9 `Link Disable` (`0x68` bit 4) before OEM `POFF` (`REST=0` → 1 ms → `PWEN=0` → 100 ms), and `PON` (`REST=0` → 1 ms → `PWEN=1` → 7 ms → `REST=1` → 100 ms) followed by releasing `Link Disable` + `CEDR` RW1C clear (`0x62` bit 0) before re-enabling devices. |
| **AMD Strix Point Telemetry / CO** | Official signed PawnIO driver | `AMDFamily17.bin` (read-only) / `RyzenSMU.bin` (manual CO) | Read-only Tctl temperature & package energy MSR/SMN polling (`system_monitor.py`); optional manual all-core Curve Optimizer via MP1 `0x4C` (`cpu_curve.py`). See [`dependencies/PawnIO/README.md`](../dependencies/PawnIO/README.md). |
| **NVIDIA RTX 5090 Telemetry** | Dynamic `nvml.dll` (`nvmlDeviceGetHandleByPciBusId_v2`) | Bus-matched PCI ID | Skips querying while disabled, missing, or sleeping with no active dGPU display output so the dGPU is never woken up by monitoring. |

## Write-Safety & Recovery Rules

- Every persistent hardware write records an atomic pre-write baseline (`blade_backups/`, `cooling_pad/`, `service_backups/`, `power_backups/`, `gpu_backups/`, `gpio_backups/`) before issuing a `SET` command, followed by readback verification and rollback on mismatch.
- External modifications made by firmware hotkeys or third-party utilities are detected and preserved during restore instead of being blindly overwritten.
- `gpu_performance.py` captures the GPP9 link width/speed, Razer thermal profile and NVIDIA power limit after cleanup and before driver disable. On restore, it reads PnP and NVML first to wake the GPU, then GPP9 for the hardware link width. A confirmed GPP9 width below the port maximum triggers a warning even if cached driver values look healthy.
- Vagus compares matching NVIDIA limit readings with 90% of the pre-cut value. AC Performance and HyperBoost also use a 125 W check threshold to allow for variation around the nominal 135 W base. If the first comparable sample is low, the check waits 1, 2, 4 and 4 seconds between samples and stops early after two consecutive passing samples. Power source, mode, fan or measurement changes invalidate the comparison. The check never sets a power limit or changes a thermal profile. The [NVML enforced power limit](https://docs.nvidia.com/deploy/nvml-api/620/api/group__nvmlDeviceQueries.html) accounts for multiple active limiters and can vary independently of the default limit.
- GPP9 PCIe link management (`gpio_signed.Gpp9LinkControl`, `gpu_power.cut`/`restore`):
  - Every aligned 16-bit config write strictly re-verifies GPP9 vendor/device `1022:150B` and is restricted by whitelist to `Link Control` (`0x68` bit 4 `Link Disable` only) and `Device Status` (`0x62` write-`0x0001` RW1C `CEDR` clear only). `Slot Control (0x70)`, `DevCtl2 (0x80)`, OEM `7 ms` `PON`, and AMD SMN/EC mailboxes are untouched.
  - The legacy ECAM path requires a verified VBS-off environment. If VBS is enabled or its state cannot be checked, leave Windows protections in place and use the features available without physical switching.
  - GPP9 telemetry uses aligned scalar reads at fixed offsets. An invalid ID stops the sample immediately. Routine performance checks omit the firmware TPNV region.
  - Before POFF, require Link Disable and a fresh DLLLA=0, LT=0 sample even if the port was already disabled. Only a change initiated by this operation can be rolled back. Unconfirmed link recovery leaves a pending journal.
  - After PON, allow one bounded width retry, require confirmed link-up before restoring the domain, and warn on persistent width degradation. The power, driver, display and performance results are separate.
  - Manual and automatic reassertion require a completed cut from the same boot and operation, a stopped parent and two high pins. Starting restoration revokes eligibility. Automatic reassertion defaults to off for new configurations.
  - The low-level CLI is read-only. A GPIO readback does not measure physical rail voltage.
- Pre-cut NVML idle settle & rapid-cycle guard (`gpu_switch.So6110CutAdapter`): adds an advisory warning if re-cutting within `40 s` of a recent restore and waits up to `3 s` if NVML draw is `≥ 35 W` after cleanup before disabling the driver (no background threads/polling; no automatic `nvpcf` restart or EC profile resend on post-restore telemetry checks).
- OEM ACPI `PG00._OFF/_ON` additionally toggles Slot Control bit 12 and invokes `TPV0`/`ALIB` SMN mailboxes when `TPNV PTOF=1`. Live SO6110 A/B experiments confirmed standard PCIe `Link Disable` around the OEM GPIO timing is sufficient to keep `PCIe 4.0 x8` and `0` `CEDR` errors across consecutive cycles without SMN writes or rebooting.
- Ordered SO6110 NVIDIA container lifecycle (`gpu_switch.So6110CutAdapter`, `gpu_services.execute_for_gpu_off`/`restore_op`): cuts stop `NvContainerLocalSystem` (and auxiliary NVIDIA services) before `NVDisplay.ContainerLocalSystem` with a `10 s` per-phase timeout and Phase-1 abort-on-error; restores start `NVDisplay.ContainerLocalSystem` first with a `1 s` session settle before `NvContainerLocalSystem`, rebinding `DisplaySessionContainer`/`UXD` and tray plugins to the newly discovered dGPU LUID for reliable Advanced Optimus switching.
- Floating monitor & Win32 power/display event hardening (`desktop_presence.py`, `system_monitor.py`, `webview_app.py`): listens for `DBT_DEVNODES_CHANGED`, `PBT_APMSUSPEND`, and `GUID_CONSOLE_DISPLAY_STATE`, enforces `10 s` display/service quiet windows and `8 s` wake settle, throttles `D1–D3` `QueryDisplayConfig` checks to `10 s`, and applies `10 s` NVML error backoff so background polling does not collide with display MUX transitions or lid standby.
- Keyboard lighting on Product 710 (`1532:02C6`) has no verified effect/color `GET`; session state is tracked explicitly without forging unreadable original baselines, and closing/restoring returns the controller to firmware Normal mode (`00:04 [0, 0]`).

## Third-Party License (OpenSynapse — MIT)

Blade 16 (`1532:02C6`) and Cooling Pad (`1532:0F43`) HID packet layouts and protocol state machines were adapted from [OpenSynapse](https://github.com/A1mAssist/OpenSynapse) (MIT License):

```text
MIT License

Copyright (c) 2026 OpenSynapse contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
