<p align="center">
  <img src="assets/logo.svg" alt="Vagus Logo" width="72" height="72" />
</p>

<h1 align="center">Vagus</h1>

<p align="center">
  <strong>免雷云 · 极低占用 · 一键关独显 · 散热风扇与后盖 Logo 灯效控制中心</strong><br />
  <sub>Lightweight hardware, power, thermal, lighting, and runtime dGPU control center for Razer Blade laptops (Windows 11 x64).</sub>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

---

## 简介 | Overview

**Vagus** 是面向 **Razer Blade 16** 系列的轻量级 Windows 原生控制中心（已在 **Blade 16 2025 `RZ09-0528` / `SO6110`** 上完成全面实机验证），同时支持 **Razer Laptop Cooling Pad (`1532:0F43`)**。

它旨在替代臃肿的官方套件（Synapse / Cortex / Central / Chroma SDK），采用**常驻核心 + 按需 WebView2 窗口**的双进程分离架构：关闭主界面留在系统托盘时释放全部 Edge WebView2 / .NET CLR 内存，核心常驻仅约 **12–15 MB** 私有内存，内置**中 / 英双语界面一键切换**（设置内支持 `自动 / 中文 / English`，同步覆盖托盘与监控浮窗），且坚持**写入前原子备份 + 读回校验 + 零冗余后台轮询**。

> **免驱即可使用核心功能：** 雷蛇服务清理、性能模式、双风扇、键盘/后盖 Logo 亮度、散热底座、CPU 策略、内存整理及独显释放占用等功能**完全无需第三方内核驱动**；仅 **Blade 16 2025 (`SO6110`) 的独显物理断电（进阶可选功能）** 依赖用户自行在本机安装并通过校验的 `inpoutx64.sys`。

> **正在征集 Blade 16 2024 (`SO6100`) 与 2026 (`SO6120`) 实机诊断数据：** 主界面内置了一键「导出硬件诊断 JSON（纯只读）」按钮，免装 Python 即可生成不含序列号的只读硬件报告，欢迎通过 GitHub Issue 协助完成跨代适配！

---

## 机型支持矩阵 | Hardware Support Matrix

| 机型 / 设备 | 标识 | 性能 / 风扇 / 灯光 / 充电 | 独显热开关级别 | 状态 |
|---|---|---|---|---|
| **Razer Blade 16 (2025)** | `RZ09-0528` / `SO6110` · HID `1532:02C6` | 完整支持（含 A 面后盖 Logo 亮度 `0F:04`） | **Tier 3 物理断电（进阶可选）**：释放占用 + PnP 停用 + GPP9 Link Disable + `GPIO40/9` 断电与恢复（需用户自备本地校验驱动） | **已实机验证** |
| **Razer Blade 16 (2024)** | `RZ09-0510` / `SO6100` · HID `1532:02B7` | 已接入 HID 控制；等待实机反馈 | **Tier 1 释放占用** + 只读 DSDT/GPIO 探针 | **公测征集中** |
| **Razer Blade 16 (2026)** | `RZ09-0581` / `SO6120` · SMBIOS 探测 HID | 探测模式；等待实机反馈 PID 与控制 | **Tier 1 释放占用** + 64 位 SBRG 只读探针 | **公测征集中** |
| **Razer 散热底座** | PID `1532:0F43` | 档位 / 手动 RPM / SVG 温度曲线 / 联动灯效 | — | **已实机验证** |
| **其他双显卡笔记本** | 未匹配预设档案 | Windows 屏幕刷新率 / 亮度 / CPU 策略 / 内存整理 / 雷蛇服务清理 | **仅 Tier 1 释放占用**（见下方说明） | 通用保守模式 |

> **为什么不对未验证机型默认开启“仅软件停用独显 (`CM_Disable_DevNode`)”？**  
> 在没有物理切断独显供电轨的情况下单纯停用显卡驱动，会导致 NVIDIA 驱动与电源管理无法让 GPU 正常进入 D3 状态，反而可能增加整机待机功耗。因此 Vagus 对未适配机型及未验证实机锁位的 2024/2026 机型**默认保持 Tier 1（仅安全释放应用占用）**，不会盲目执行驱动停用或物理 GPIO 写入。

---

## 快速上手 | Quick Start

### 方式一：独立便携包（推荐，免安装 Python）
1. 在 Releases 下载 **`Vagus-windows-x64-standalone.zip`**（已内置精选隔离运行的便携 Python 3.12 与全部界面依赖）。
2. 解压到**可写目录**（如 `D:\Vagus`，程序会在同目录写入备份与日志）。
3. 双击 **`Vagus.exe`**（清单包含管理员权限请求；Windows 11 已自带 WebView2 Runtime）。

### 方式二：源码运行 / 轻量化包（本机已装 Python 3.12 x64）
- 若本机已安装 `C:\Program Files\Python312` 及 `pywebview`、`psutil` 等依赖，可直接使用 **`Vagus-windows-x64.zip`** 或克隆仓库直接运行 `Vagus.exe`。
- 启动参数：
  - `Vagus.exe` — 启动核心并打开主界面
  - `Vagus.exe --autostart` — 仅启动托盘与浮窗核心（零 WebView2 占用）
  - `Vagus.exe --legacy-tk` — 启动旧版 Tkinter 界面
  - `Vagus.exe --restart` — 等待单实例互斥锁释放后重启

---

## 协助适配 Blade 16 2024 / 2026（免装 Python）

如果你拥有 **Razer Blade 16 2024 (`RZ09-0510` / `SO6100`)** 或 **2026 (`RZ09-0581` / `SO6120`)**，只需 10 秒即可帮 Vagus 完成全功能适配：

1. 解压运行 `Vagus.exe`。
2. 在主界面点击右上角 **⚙ 设置与诊断 →「导出硬件诊断 JSON」**（或在未适配机型「独显状态」提示栏直接点击 **「导出诊断 JSON」**）。
   - 如果习惯命令行，也可双击解压目录中的 **`Save-Probe.cmd`** 或运行 `.\vagus-probe.cmd --output blade-probe.json`（详见 [`docs/PROBE.md`](docs/PROBE.md)）。
3. 程序会自动生成 `vagus-probe-<主板>-<时间戳>.json` 并在资源管理器中为你定位该文件。
4. 前往本仓库 **Issues → [机型适配与硬件诊断提交](https://github.com/coliz77/vagus/issues/new?template=model-support-probe.yml)**，附上或粘贴 JSON 内容，并简单反馈键盘/风扇/后盖灯效是否生效即可。

**隐私、安全与免驱说明：**
- **提交诊断无需安装 `inpoutx64.sys`**：未安装或未加载该驱动同样可采集 SMBIOS、活 DSDT、根端口 BDF、雷蛇 HID VID:PID 及 Windows 分配的 GPIO 资源窗口，足以完成首轮适配评估。
- **100% 纯只读**：不调用断电、不停用设备、不改写 EC/HID/GPIO/PCIe 配置、不安装或启用任何内核驱动。
- **零隐私泄露**：不采集机器序列号、UUID、设备完整实例路径、用户名或整份内存，仅记录 SMBIOS 机型/BIOS 版本、显卡拓扑、雷蛇 HID VID:PID 及只读 DSDT/GPIO 元数据。

---

## 核心功能 | Features

1. **高可靠独显运行时隔离 (`SO6110`)**：基于 Windows CCD DisplayConfig 与 LUID 绑定 GPU 进程检测，确认占用与释放流程；Ordered NVIDIA 容器启停保障系统托盘与 Advanced Optimus 可靠恢复；`GPP9` Link Disable + OEM `POFF/PON` + 功率/链路校验，支持睡眠唤醒自动补拉保护。
2. **雷蛇硬件直控与散热底座同步**：性能档位（静音/平衡/性能/HyperBoost/电池档/自定义）、双风扇手动 RPM 与转速读回、内屏/底座电池养护（含 12 小时临时充满自动恢复）、键盘亮度/固件灯效与 **A 面后盖 Logo 物理调光 (`0F:04`)**，支持鼠标联动双端灯效。
3. **G-Helper 风格雷蛇套件清理**：原子备份原服务启动类型与 `HKCU\...\Run` 自启项后，一键停止并禁用 Synapse / Cortex / Chroma 服务与进程，随时一键无损恢复（默认保护 THX Spatial Audio 与 NVIDIA 系统关键服务）。
4. **CPU 策略、电压曲线与无损清理**：AC/DC 电源策略编辑器与快速预设、可选手动全核 AMD Curve Optimizer（官方签名 PawnIO `RyzenSMU.bin`）、无损内存整理、Win32 原生可调透明度监控浮窗 (`MonitorFloat`) 与开机自启管理。

---

## 驱动信任与安全边界 | Driver Trust & Safety

- **关于 `inpoutx64.sys`（用户自备驱动）与安全风险提示**：
  - 本仓库及 Release 压缩包**不随包分发、不下载、不自动安装**任何 `.sys` 或 `inpout` 文件，也不提供第三方驱动二次搬运链接。
  - 仅进阶用户在已验证的 Blade 16 2025 (`SO6110`) 上需要开启「物理断电关独显」时，才需自行从官方渠道安装并核对本地签名与固定 SHA-256（`F8965FDCE668692C3785AFA3559159F9A18287BC0D53ABB21902895A8ECF221B`）。**详细安装校验、准入自查与彻底卸载步骤请见 [`docs/RELEASE_NOTES.md`](docs/RELEASE_NOTES.md)**。
  - 风险告知：`inpoutx64.sys` 会开放通用物理内存与 I/O 访问能力（存在 BYOVD 攻击面），且可能与 **Win11 内存完整性 (HVCI)**、**微软易受攻击驱动程序阻止列表** 或 **内核级反作弊（Vanguard / FACEIT / EAC / BattlEye 等）** 冲突。**请保留 Windows 现有安全设置，切勿关闭安全启动或 HVCI**；若环境拦截加载，直接正常使用免驱的全部其余功能即可。

- **PawnIO (Optional)：** 官方签名的 [`dependencies/PawnIO/`](dependencies/PawnIO/README.md) 安装包与 `.bin` 模块仅在用户于 CPU 页主动点击「安装」时按固定 SHA-256 启动，分别用于 AMD 只读温度/封装功耗采样与可选手动 CO 调节。
- 详细协议、寄存器约束与故障排查请见 [`docs/HARDWARE.md`](docs/HARDWARE.md) 与 [`docs/PROBE.md`](docs/PROBE.md)。

---

## 从源码打包与测试 | Build & Test

```powershell
# 运行全部单元测试
python -B -m unittest discover -s tests

# 构建全部发布包与 SHA256SUMS.txt：轻量源码包 + 独立 CLI 探针包 + 免安装 Python 便携包
python -B -X utf8 build_release.py --all

# 若修改了 C 启动器（launcher/vagus_launcher.c），需在 VS 2022 C++ Build Tools 下重编：
launcher\build.bat
```

---

## 致谢与许可 | Attributions & Licenses

- 本项目主体源码采用 **[MIT License](LICENSE)** 开源。
- **[OpenSynapse](https://github.com/A1mAssist/OpenSynapse) (MIT License):** 参考了 Blade 16 与 Razer Cooling Pad 的 HID 报文协议。完整 MIT 许可原文保留于 [`docs/HARDWARE.md`](docs/HARDWARE.md)。
- **[G-Helper](https://github.com/seerge/g-helper) (GPL-3.0 Reference):** 参考了紧凑型控制中心、低占用托盘以及一键接管原厂服务的交互设计理念；Vagus 的 Windows/Python 模块均为独立实现。
- **[PawnIO Modules](dependencies/PawnIO/README.md) (LGPL):** 使用官方签名模块进行 AMD SMU 遥测与可选 Curve Optimizer 调节。
