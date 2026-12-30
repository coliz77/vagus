# Vagus 只读独显探针

适用于 Windows x64、Python 3.12 x64。将压缩包完整解压到可写目录。探针独立运行，无需启动控制面板。

## 采集

双击 `Save-Probe.cmd` 会在解压目录新建一份带随机文件名的 UTF-8 JSON，窗口显示保存位置。也可以在解压目录的 PowerShell 中任选一条命令。

```powershell
.\vagus-probe.cmd
.\vagus-probe.cmd --basic
.\vagus-probe.cmd --output .\blade-probe.json
```

- 默认向标准输出打印 JSON，不保存文件。也可直接运行 `python -B -X utf8 vagus_probe.py`。
- `--basic` 仅读取 Windows 提供的 SMBIOS、DSDT、PnP 和 HID 描述信息，不打开底层驱动。
- 只有明确指定 `--output` 或使用保存脚本时才创建报告。路径已存在时拒绝覆盖。返回码 0 表示成功生成报告，具体采集范围见 `intel.status`。
- 没有管理员权限、没有已经运行并通过项目签名与哈希校验的 InpOutx64 驱动时，仍可得到基础信息。具备这些条件的目标机可从管理员终端运行默认命令，或右键以管理员身份运行保存脚本。探针不会自行提权、安装或启动驱动。请保留 Windows 现有安全设置。
- 程序不上传报告，不采集序列号、UUID、设备实例路径、用户名或整份内存。报告含 BIOS 版本、表摘要、硬件型号、BDF、固件地址及选定引脚读数。分享前请检查内容。

## 读取范围

`SO6100` 和 `SO6120` 需要同时匹配 Razer SMBIOS、阶段一档案、唯一的 Intel 和 NVIDIA 显示设备以及直接连接的 Intel 根端口。其他机型（包括 SO6110）只输出基础信息。探针不会调用断电、停用设备、服务控制、HID Feature Report、EC 命令或 PCI 配置空间读写接口。它不执行 AML，不尝试解除 P2SB 隐藏或改锁，不修改机型档案。

Windows [GetSystemFirmwareTable](https://learn.microsoft.com/en-us/windows/win32/api/sysinfoapi/nf-sysinfoapi-getsystemfirmwaretable) 返回本次启动的 DSDT。探针核对签名、长度和校验和，识别 SystemMemory 区域及对应的整数或 Name 引用。物理读取仅限与仓库 BIOS 样本的 Field 布局摘要匹配的字段。组表以完整 GPCS 包摘要校验，SO6120 还需确认 GDSC 返回 GPCS。程序不接受外部地址、表文件或读写指令。每次运行都重新读取活表。

| 机型 | 已核对的固件 | NVS 读取 | 用于匹配的根端口 |
|---|---|---|---|
| SO6100 | 1.08 | GNVS 的 P1PE/P1PP/P1RE/P1RP，SANV 的 PWG0/PWA0/HRG0/HRA0，PNVA + 0x9C 的 32 位 SBRG | PEG1 00:01.0 或 RP01 00:1C.0 |
| SO6120 | 3.00、4.01 | TPNV 的 TPWG/TPWP/TRSG/TRSP/DRPD/DRPF/P0DL/P1SN，PNVA + 0x118 的 64 位 SBRG | RP11 00:06.2，另核对 DRPD 和 DRPF |

这两代 GNVS 来自内联 OperationRegion 地址。SO6120 的局部 SBIE.SBRG 不参与换算。只有当前根端口的一对有效、互异的 GPIO 才能进入 MMIO 读取。两代 GPIO 的偏移取自 AML 的 GPCS，核对 CfgMgr32 已分配给对应 Intel GPIO 控制器的 64 KiB 资源窗口后，再检查社区 REVID、PADBAR，读取该窗口首页的特定 DWORD。寄存器识别可参照 [Intel pinctrl 的 REVID 与 PADBAR 定义](https://codebrowser.dev/linux/linux/drivers/pinctrl/intel/pinctrl-intel.c.html#35)。非活动路径只列 NVS 和可推算的地址。

## 判读

- `devices.gpus` 分列独显端点与 `root_port`。各自的 `link_cap` 来自 Windows PnP 最大速率代码和最大宽度。系统未公布字段会保留 `null`。端点值不能替代根端口的能力，也不代表当前协商速率。
- `devices.razer_hid` 是枚举到的 VID:PID。`blade_hid_candidates` 只表示 1/2/91 描述符符合且排除了底座。不能据此认定某个外设就是 Blade 内置控制器。
- `dsdt.regions` 给出地址来源、长度和布局核验结果。占位符对应 `base: null`。数值地址和引脚 ID 在 JSON 中均为十进制整数。
- `intel.status` 为 `observed` 表示目标读数齐全。为 `partial` 时查看 `intel.errors` 和 `intel.pads`。若为 `unverified_primary_region`、`unsupported_root_port`、`trusted_driver_unavailable`、`requires_admin` 等，物理采集未启动。未知布局或不匹配的资源不会回退到猜测地址。
- `intel.gpio_windows` 来自 Windows 资源分配。即使没有底层驱动，完整窗口集合也可给出 `sbrg_resource_hint` 推算值。缺少 `PNVA.SBRG` 实读时绝不使用推算值进行映射，两者不一致时停止 MMIO 读取。
- `intel.nvs` 是选定字段原值。`intel.pads.<字段>.addresses` 是推算地址。只有 `status: observed` 的引脚才完成所有读取。`PADCFG_DW0` 为原值，`tx_state` 为 bit 0。`PADCFG_LOCK` 和 `PADCFG_LOCK_TX` 分别是配置锁和输出锁的单个位。`HOSTSW_OWN` 与 `PAD_OWN` 是归属字段，应与锁分开看。
- `p2sb_mmio_readable` 表示目标寄存器读取结果，不能用于推断 P2SB 的 PCI 可见性。`high_mmio_observed` 仅在高于 4 GB 的两个目标读数通过检查时为 true。仅有 64 位结构体无法证明驱动能映射高地址。
- `both_locks_clear` 仅反映两脚的两种锁位。`matches_d0` 仅在系统最近记录为 D0、设备已启动且目标是主机拥有的 GPIO 输出时比对极性。电源有效且复位释放符合在线模式。D3、已停用或设备消失均无法证明实际断电。
- `null` 表示未知或未测。全 1 返回值、短读和错误均不会被解释为未加锁。单次读数不证明硬件切换安全，探针没有自动转正路径。

归档 AML 和模拟 POST 回放覆盖 2024 与两版 2026 固件。实机回传前，Intel 映射、实际电平、锁状态和耗时均待验证。
