# Unreleased update / 待发布更新

## SO6110 dGPU switching and startup

- GPP9 telemetry now uses aligned reads and rejects invalid samples. The GPU panel reports GPIO readback separately from power limits and link performance.
- Before cutting power, Vagus checks that the link is down. If recovery is interrupted, it retains the recovery record. The low-level GPIO command line is read-only.
- Automatic GPIO reassertion after wake defaults to off for new settings. Existing preferences are preserved. Both manual and automatic reassertion require a confirmed cut from the same boot and operation.
- Vagus warns when a different installed copy owns the tray or the Windows logon task points elsewhere. To move installations, restore the dGPU in the old copy, exit via the tray, open the new copy and enable login startup there if needed.

## SO6110 独显切换与启动

- GPP9 遥测改用对齐读取，拒绝无效数据。独显面板区分 GPIO 引脚读回、功率上限和链路性能。
- 关电前复核链路是否已断开，恢复中断时保留恢复记录。底层 GPIO 命令行改为只读。
- 新配置默认关闭唤醒后自动补拉，已有偏好保持不变。自动和手动补拉都要求本次 Windows 启动期间存在同一轮已确认的关电记录。
- 如果其他目录的 Vagus 正在托盘运行，或登录任务指向其他目录，程序会提示。迁移时请先在原程序中恢复独显，从托盘退出，再打开新目录中的程序，按需重新开启登录自启。

---

# Vagus v0.7.0-beta.1 (Public Beta / 首个公开测试版)

English | [中文说明在下方](#vagus-v070-beta1-中文发布说明)

> Lightweight hardware, power, thermal, lighting, and runtime dGPU control center for Razer Blade 16 (Windows 11 x64).  
> Built-in **English / 简体中文** switcher (`Auto | 中文 | English`) in Settings, tray menu, and floating HUD. Closing the main window terminates Edge WebView2/.NET CLR completely and leaves ~12–15 MB resident tray RAM.

---

## Highlights & Supported Models

- **Razer Blade 16 (2025, `RZ09-0528` / `SO6110` · `1532:02C6`) — Hardware Verified**
  - EC performance modes (Quiet / Balanced / Performance / HyperBoost / Battery / Custom CPU+GPU levels)
  - Dual-fan manual RPM with live tachometer readback, battery care (`50–80%` / `100%` + 12h temporary full charge auto-restore)
  - Keyboard brightness & firmware effects + **rear lid Logo dimming (`0F:04`)** and toggle/breathing modes
  - One-click backup & stop/restore for Razer native services (Synapse / Cortex / Chroma; protects THX Spatial Audio & critical NVIDIA components)
  - **Runtime dGPU power isolation**: verified app release, PnP disable, `GPP9 Link Disable`, `GPIO40/9` cut & restore (optional tier via user-supplied locally verified `inpoutx64.sys`)
- **Razer Blade 16 (2024 `SO6100` / `1532:02B7`) & 2026 (`SO6120`) — Beta / Recruiting Probes**
  - Built-in one-click **Settings → Export Hardware Diagnostic JSON** (no Python and no `inpoutx64.sys` required).
  - Conservative safety policy: keeps Tier 1 (**app release only**) on unverified models and never runs power-increasing blind PnP disable without physical cut.
- **Razer Laptop Cooling Pad (`1532:0F43`) — Hardware Verified**
  - Presets, manual RPM, interactive SVG temperature curve, and concurrent keyboard+pad lighting sync.

---

## Downloads & Integrity Verification

| Asset | Audience | Description |
|---|---|---|
| **`Vagus-windows-x64-standalone.zip`** | **Recommended for most users** | Self-contained bundle with isolated portable Python 3.12 + all UI deps. Extract to a writable folder and run `Vagus.exe` (~16.7 MB) |
| **`Vagus-windows-x64.zip`** | Developers with Python 3.12 x64 installed | Lightweight package using system `C:\Program Files\Python312` (`pywebview` + `psutil`) (~3.5 MB) |
| **`vagus-probe.zip`** | CLI-only probe contributors | Standalone read-only diagnostic scripts only (~67 KB) |
| **`SHA256SUMS.txt`** | Checksums | SHA-256 digests for all three archives |

Verify downloaded ZIPs in PowerShell:

```powershell
Get-FileHash .\Vagus-*.zip, .\vagus-probe*.zip -Algorithm SHA256 | Format-Table Hash, @{N='File';E={Split-Path $_.Path -Leaf}} -AutoSize
```

---

## Blade 16 2024 / 2026 Owners: Submit a 10-Second Read-Only Probe

1. Download and extract **`Vagus-windows-x64-standalone.zip`**, then double-click **`Vagus.exe`**.
2. Open **⚙ Settings → Export Hardware Diagnostic JSON** (or click **Export Diagnostic JSON** on the Overview GPU banner).
3. Attach the highlighted `vagus-probe-*.json` file to **[Model Support & Hardware Probe](https://github.com/coliz77/vagus/issues/new?template=model-support-probe.yml)**.
- **100% Read-Only & Private**: Does not install drivers or modify hardware; omits serial numbers, UUIDs, full PnP instance paths, and usernames.

---

## Optional Advanced Guide: Installing BYO `inpoutx64.sys` for `SO6110` dGPU Power-Cut

> **Read Before Installing (Risks & Compatibility):**
> 1. **Core features need no extra driver**: Performance modes, fans, rear lid Logo brightness, cooling pad, Razer suite cleanup, CPU policies, memory boost, and Tier 1 dGPU release all work **without** `inpoutx64.sys`. Only Blade 16 2025 (`SO6110`) physical dGPU power-cut uses it.
> 2. **Security disclosure**: Vagus never bundles, downloads, or installs any `.sys` driver. `inpoutx64.sys` is a legacy third-party kernel driver exposing generic physical memory/I/O access (BYOVD surface); while Vagus itself restricts accesses strictly to whitelisted `GPIO9/40` and `GPP9` offsets, it cannot stop other local software from calling an installed driver.
> 3. **Keep Windows protections enabled**: `inpoutx64.sys` can conflict with **Windows 11 Memory Integrity (HVCI)**, **Microsoft Vulnerable Driver Blocklist**, or **kernel anti-cheat software** (Vanguard, FACEIT, EAC, BattlEye). **Never disable Secure Boot, HVCI, or driver blocklists.** If Windows blocks loading the driver, skip physical cut and follow Step 6 to uninstall cleanly.

1. **Download upstream package**: Obtain the official InpOut binary archive (`InpOutBinaries_1501.zip`) from https://www.highrez.co.uk/downloads/inpout32/ and extract it.
2. **Verify file hash & signature before installing** (PowerShell):
   ```powershell
   Get-FileHash .\x64\inpoutx64.sys -Algorithm SHA256
   Get-AuthenticodeSignature .\x64\inpoutx64.sys | Format-List Status, @{N='Subject';E={$_.SignerCertificate.Subject}}
   ```
   Confirm `Hash` is `F8965FDCE668692C3785AFA3559159F9A18287BC0D53ABB21902895A8ECF221B` and `Status` is `Valid` (`CN=Red Fox UK Limited, ...`). Do not proceed if either mismatches.
3. **Install via original installer**: Right-click `x64\InstallDriver.exe` → **Run as Administrator** (installs `C:\Windows\System32\drivers\inpoutx64.sys` and starts the `inpoutx64` service).
4. **Confirm all 4 checks Vagus enforces** (Administrator PowerShell):
   ```powershell
   $p = "$env:SystemRoot\System32\drivers\inpoutx64.sys"
   Test-Path $p
   (Get-FileHash $p -Algorithm SHA256).Hash -eq 'F8965FDCE668692C3785AFA3559159F9A18287BC0D53ABB21902895A8ECF221B'
   (Get-AuthenticodeSignature $p).Status
   sc.exe query inpoutx64
   reg query "HKLM\SYSTEM\CurrentControlSet\Services\inpoutx64" /v ImagePath
   ```
   Ensure `Test-Path` & hash match are `True`, signature is `Valid`, `sc.exe query` reports `STATE : 4  RUNNING`, and `ImagePath` points to `\??\C:\Windows\System32\drivers\inpoutx64.sys`.
5. **Use in Vagus**: Restart `Vagus.exe` from tray; on **Overview → Discrete GPU**, **Disable dGPU / Turn Off dGPU** (`Cut`) unlocks automatically when running on verified `SO6110` with internal display on iGPU and no active external dGPU monitors. Before manual NVIDIA Control Panel **Advanced Optimus** switching, click **Pause dGPU Monitor 30s** in the tray menu.
6. **Clean Uninstall** (Administrator CMD, then reboot):
   ```cmd
   sc stop inpoutx64
   sc delete inpoutx64
   del /f "%SystemRoot%\System32\drivers\inpoutx64.sys"
   ```

---

## Vagus v0.7.0-beta.1 中文发布说明

> 面向 Razer Blade 16 的轻量级 Windows 控制中心：**免雷云 · 极低占用 · 一键关独显 · 散热风扇与后盖 Logo 灯效控制**。  
> 设置内新增 **中 / 英双语即时切换（自动 / 中文 / English）**，同步覆盖主界面、托盘菜单与监控浮窗；关闭主界面留在托盘时自动销毁 WebView2/CLR 进程，常驻核心约 **12–15 MB** 私有内存。

### 本版亮点与支持范围

- **Blade 16 2025 (`RZ09-0528` / `SO6110` · `1532:02C6`) — 已实机验证**
  - 性能模式（静音 / 平衡 / 性能 / HyperBoost / 电池档 / 自定义 CPU & GPU 档位）
  - 双风扇自动/手动 RPM、电池养护（含 12 小时临时充满）、键盘亮度和固件灯效
  - **A 面后盖 Logo 物理亮度调光 (`0F:04`)** 与开关/呼吸灯控制
  - 雷蛇原生套件（Synapse / Cortex / Chroma）一键停用/恢复（保留 THX 音效与 NVIDIA 系统服务）
  - **独显运行时热隔离**：占用检查、释放、PnP 停用 + `GPP9 Link Disable` + `GPIO40/9` 物理断电与恢复（需配合本机已校验的自备 `inpoutx64.sys`）
- **Blade 16 2024 (`SO6100` / `1532:02B7`) & 2026 (`SO6120`) — 公测适配征集中**
  - 内置 **一键「导出硬件诊断 JSON（纯只读）」**，**无需安装 Python、无需安装 `inpoutx64.sys`**，即可协助解锁 24/26 机型完整支持。
  - 安全策略：在拿到真机数据并验证前，对未适配机型和 2024/2026 **保持 Tier 1（仅释放占用）**，不执行无断电的 PnP 驱动停用，避免反而增加待机功耗。
- **Razer Laptop Cooling Pad (`1532:0F43`) — 已实机验证**
  - 支持 HyperBoost 联动、手动 RPM、自定义 SVG 温度曲线与鼠标/底座联动灯效。

### 下载文件说明与校验

| 发布附件 | 适用人群 | 说明 |
|---|---|---|
| **`Vagus-windows-x64-standalone.zip`** | **绝大多数用户（主推）** | 内置精选隔离便携 Python 3.12 与全部界面依赖，解压到可写目录双击 `Vagus.exe` 即用（约 16.7 MB） |
| **`Vagus-windows-x64.zip`** | 本机已装 Python 3.12 x64 的开发者 | 轻量源码版，直接复用系统 Python 3.12 与 `pywebview` / `psutil`（约 3.5 MB） |
| **`vagus-probe.zip`** | 只需命令行采样的机主 | 仅含只读硬件探针脚本（约 67 KB） |
| **`SHA256SUMS.txt`** | 完整性校验 | 所有压缩包的 SHA-256 指纹 |

```powershell
Get-FileHash .\Vagus-*.zip, .\vagus-probe*.zip -Algorithm SHA256 | Format-Table Hash, @{N='File';E={Split-Path $_.Path -Leaf}} -AutoSize
```

### Blade 16 2024 / 2026 机主协助适配（10 秒免装环境）

1. 解压 **`Vagus-windows-x64-standalone.zip`**，双击运行 `Vagus.exe`。
2. 点击右上角 **⚙ 设置与诊断 →「导出硬件诊断 JSON」**（或在总览独显提示栏点 **「导出诊断 JSON」**）。
3. 将自动定位的 `vagus-probe-*.json` 拖拽附到 **[机型适配与硬件诊断提交](https://github.com/coliz77/vagus/issues/new?template=model-support-probe.yml)**，顺便勾选键盘/风扇/后盖灯控制是否正常。
- **100% 纯只读**：不改系统设置，不需要装 `inpoutx64.sys`，不含序列号、UUID 或用户名。

### 进阶可选：Blade 16 2025 (`SO6110`) 自备 `inpoutx64.sys` 完整安装与配合步骤

> **开始前必读（风险与安全红线）：**  
> 性能模式、风扇、后盖 Logo 亮度、底座、雷蛇服务清理、CPU 策略、内存清理和「释放占用」均**不需要**该驱动。仅 `SO6110` 物理断电需要。  
> Vagus 不随包捆绑、不下载、不自动安装 `.sys` 驱动。`inpoutx64.sys` 存在通用物理内存读写（BYOVD）攻击面，且可能与 **Win11 内存完整性 (HVCI)**、**微软易受攻击驱动阻止列表** 或 **内核级反作弊（Vanguard / FACEIT / EAC / BattlEye）** 冲突。**请务必保留 Windows 现有安全设置，切勿关闭安全启动、HVCI 或驱动阻止列表**；若系统拦截加载，请按第 6 步卸载并继续使用免驱功能。

1. 前往官方页面下载 `InpOut` 二进制包（如 `InpOutBinaries_1501.zip`）：https://www.highrez.co.uk/downloads/inpout32/
2. 解压后核对 `x64\inpoutx64.sys` 的 SHA-256 严格等于 `F8965FDCE668692C3785AFA3559159F9A18287BC0D53ABB21902895A8ECF221B` 且签名 `Valid`（命令见上方英文第 2 步）。
3. 右键以管理员身份运行 `x64\InstallDriver.exe` 安装并启动 `inpoutx64` 服务。
4. 用上方英文第 4 步的 PowerShell 命令确认 4 项准入条件：`inpoutx64.sys` 存在、SHA-256 匹配、`Valid` 签名、`sc.exe query inpoutx64` 为 `RUNNING`、`ImagePath` 正确。
5. 重启 `Vagus.exe`，在「总览 → 独立显卡」解锁「关闭独显」；手动在 NVIDIA 控制面板切换 **Advanced Optimus** 前，可先点托盘菜单 **「切屏前暂停独显监控 30 秒」**。
6. 彻底卸载清理（管理员 CMD 执行后重启）：`sc stop inpoutx64` → `sc delete inpoutx64` → `del /f "%SystemRoot%\System32\drivers\inpoutx64.sys"`。

---

## License & Attributions

- Source code licensed under the **[MIT License](../LICENSE)** (`LICENSE`).
- **OpenSynapse (MIT)** · **G-Helper (GPL-3.0 reference)** · **PawnIO Modules (LGPL)** (see [HARDWARE.md](HARDWARE.md) & [dependencies/PawnIO/README.md](../dependencies/PawnIO/README.md)).
