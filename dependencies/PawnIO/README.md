# HX 370 Curve Optimizer reference

Reviewed 2026-10-21. These files are references and optional dependencies, not executed installers.

- `PawnIO_setup_2.2.0.exe`: official signed installer; GitHub SHA256 digest and local Windows Authenticode both verified. Nothing installed by this review.
- `RyzenSMU.bin`: extracted only from official signed module release 0.2.11; pinned SHA256 in `SOURCE_MANIFEST.json`. PawnIO uses its own module signature, not PE Authenticode; the official driver checks it on explicit load. No module was loaded during this review.
- `PawnIO.Modules.COPYING`: module LGPL license. `RyzenSMU_0.2.11.p` is exact release-tag source and matches current main source at review time.
- `PawnIOLib.cpp`: official library ABI reference. The application uses direct native IOCTLs and needs no extra PawnIOLib DLL.
- G-Helper reference files remain GPL-3.0 source, kept for review. The narrow Python implementation follows protocol facts and uses the official separately licensed module.

HX 370 routes CPU all-core CO through MP1 command 0x4C. The signed module exposes raw SMU register operations covering that mailbox. Its generic `ioctl_send_smu_command` uses PSMU on this family and is not a replacement for MP1.

Only `cpu_curve.apply_all_core()` / `reset()` load the module and access the mailbox. `snapshot()` checks CPU, pinned dependencies, installed-driver signature and device accessibility; it does not start a service, load a module, or issue SMU commands.

A successful reply means request accepted, not independent proof of an applied CO offset. No direct current-CO getter exists in these references. Values are curve steps, not mV. Reset requests zero, rather than restoring an unreadable prior setting. No automatic startup or resume reapplication is implemented.

## Read-only monitoring (2026-10-31)

`AMDFamily17.bin` is the official signed 0.2.11 module, extracted from the existing official module archive. Its exact release-tag source is bundled as `AMDFamily17_0.2.11.p`; `MONITOR_SOURCE.json` records the source URL and binary SHA256. The same LGPL license above applies.

`system_monitor.py` loads this module to read the package energy MSRs and the temperature SMN register. It does not write CPU tuning registers or issue SMU mailbox commands. The existing battery sampling thread invokes it every 0.5 seconds; hardware writes/minimization pause monitoring and close its driver handle. Reading SMN takes the official shared PCI mutex for at most 10 ms.
