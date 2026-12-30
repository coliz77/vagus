"""Build the Windows runtime ZIP from a closed list, without running any installer."""
import argparse
from hashlib import sha256
import importlib.util
from pathlib import Path, PurePosixPath
import sys
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

from gpio_signed import INPOUT_SHA256

ROOT = Path(__file__).resolve().parent
MODULES = """
apple_theme app_instance autostart background_cleanup battery_device battery_poll
blade_control blade_models boot_formats boot_visuals build_release cleanup_panel cleanup_protection
cooling_pad cooling_pad_panel cpu_curve cpu_panel cpu_power curve_panel desktop_guard
desktop_presence device_identity display_brightness display_paths display_refresh
eco_boot_control eco_boot_panel eco_control eco_persistent esp_identity fan_control_owner
firmware_api gpio_signed gpu_activity gpu_boot_mode gpu_capabilities gpu_cleanup
gpu_domain gpu_mode_board gpu_modes gpu_panel gpu_performance gpu_power gpu_power_state gpu_preferences
gpu_process_identity gpu_profiles gpu_runtime gpu_services gpu_switch hardware_panel
keyboard_lighting memory_booster monitor_view panel_layout
power_effective quick_panel quick_power rail_telemetry razer_hid responsive_ui
probe_acpi probe_devices probe_intel probe_resources vagus_probe
service_manager system_monitor temporary_charge webview_app
""".split()
CPU_PAWNIO = """
AMDFamily17.bin AMDFamily17_0.2.11.p MONITOR_SOURCE.json PawnIO.Modules.COPYING
PawnIO_setup_2.2.0.exe README.md RyzenSMU.bin RyzenSMU_0.2.11.p
SOURCE_MANIFEST.json
""".split()
FILES = (
    *(name + '.py' for name in MODULES),
    'LICENSE', 'README.md', 'README.zh-CN.md', 'docs/HARDWARE.md', 'gpu_profiles.json', 'boot_visuals_backend.ps1',
    'vagus-probe.cmd', 'Save-Probe.cmd', 'docs/PROBE.md',
    'Vagus.exe', 'assets/app.ico', 'assets/logo.svg', 'web/app.js', 'web/i18n.js', 'web/index.html',
    'web/styles.css', 'launcher/build.bat', 'launcher/vagus.manifest',
    'launcher/vagus.rc', 'launcher/vagus_launcher.c',
    *('dependencies/PawnIO/' + name for name in CPU_PAWNIO),
)
PROBE_FILES = (
    'vagus-probe.cmd', 'Save-Probe.cmd', 'docs/PROBE.md', 'gpu_profiles.json',
    'vagus_probe.py', 'probe_acpi.py', 'probe_devices.py', 'probe_intel.py',
    'probe_resources.py', 'blade_models.py', 'desktop_guard.py', 'device_identity.py',
    'gpio_signed.py',
    'gpu_capabilities.py', 'gpu_performance.py', 'gpu_profiles.py', 'gpu_runtime.py',
    'razer_hid.py',
)
_PY_ROOT_REQUIRED = ('python.exe', 'python312.dll')
_PY_ROOT_OPTIONAL = ('python3.dll', 'vcruntime140.dll', 'vcruntime140_1.dll', 'LICENSE.txt')
_PY_LIB_SKIP_TOP = frozenset({
    'site-packages', 'test', 'idlelib', 'turtledemo', 'ensurepip',
    'lib2to3', 'pydoc_data', 'venv', 'unittest', '__pycache__',
})
_SITE_PKG_DIRS = ('psutil', 'webview', 'pythonnet', 'clr_loader', 'cffi', 'pycparser', 'proxy_tools')
_SITE_PKG_MODULES = ('clr', 'bottle', 'typing_extensions', '_cffi_backend')
_SITE_DIST_PREFIXES = (
    'psutil', 'pywebview', 'pythonnet', 'clr_loader', 'cffi',
    'pycparser', 'bottle', 'proxy_tools', 'typing_extensions',
)
_BUNDLED_LAUNCHER_MARKER = 'PYTHONHOME'.encode('utf-16le')


def _security_check_bytes(arcname, payload, *, is_python_runtime=False):
    relative = PurePosixPath(arcname)
    if ('..' in relative.parts or 'inpout' in arcname.casefold()
            or relative.suffix.lower() == '.sys'):
        raise ValueError(f'禁止打包该文件或链接，{arcname}')
    digest = sha256(payload).hexdigest()
    if digest.upper() in INPOUT_SHA256:
        raise ValueError(f'检测到改名的 InpOut 驱动，{arcname}')
    if payload.startswith(b'MZ'):
        if is_python_runtime:
            if relative.suffix.lower() not in ('.dll', '.pyd') and arcname != 'python/python.exe':
                raise ValueError(f'意外的便携运行时可执行文件，{arcname}')
        elif arcname not in ('Vagus.exe', 'dependencies/PawnIO/PawnIO_setup_2.2.0.exe'):
            raise ValueError(f'意外的 Windows 可执行文件，{arcname}')
    if arcname == 'dependencies/PawnIO/PawnIO_setup_2.2.0.exe':
        from cpu_curve import INSTALLER_SHA256
        if digest != INSTALLER_SHA256:
            raise ValueError('PawnIO 安装包 SHA-256 校验失败。')
    return payload


def _read_checked(base_root, src_path, arcname, *, is_python_runtime=False):
    relative = PurePosixPath(arcname)
    if ('..' in relative.parts or not src_path.is_relative_to(base_root)
            or src_path.resolve(strict=True) != src_path or not src_path.is_file()):
        raise ValueError(f'禁止打包该文件或链接，{arcname}')
    return _security_check_bytes(arcname, src_path.read_bytes(), is_python_runtime=is_python_runtime)


def _payload(root, name):
    return _read_checked(root, root / name, name, is_python_runtime=False)


def _write_entries_zip(root, filename, entries):
    root = Path(root).resolve(strict=True)
    dist = root / 'dist'
    dist.mkdir(exist_ok=True)
    if dist.resolve() != dist:
        raise ValueError('发布目录不能是链接。')
    output = dist / filename
    expected = []
    with NamedTemporaryFile(dir=dist, suffix='.tmp', delete=False) as temp:
        staging = Path(temp.name)
    try:
        with ZipFile(staging, 'w', compression=ZIP_DEFLATED) as archive:
            for arcname, payload in entries:
                archive.writestr(arcname, payload)
                expected.append(arcname)
        with ZipFile(staging) as archive:
            if archive.namelist() != expected or archive.testzip() is not None:
                raise ValueError('发布包内容或 CRC 校验失败。')
        staging.replace(output)
    finally:
        staging.unlink(missing_ok=True)
    return output


def _archive(root, filename, files):
    root = Path(root).resolve(strict=True)
    return _write_entries_zip(root, filename, ((name, _payload(root, name)) for name in files))


def _resolve_site_entries(site_packages=None):
    seen_arc = set()
    items = []
    sp_roots = set()

    def add_file(sp_root, src_file, arc_rel):
        arc = f'python/Lib/site-packages/{arc_rel}'
        if arc in seen_arc:
            return
        seen_arc.add(arc)
        items.append((arc, _read_checked(sp_root, src_file, arc, is_python_runtime=True)))

    def add_dir(sp_root, src_dir, rel_prefix):
        for child in sorted(src_dir.rglob('*')):
            if not child.is_file():
                continue
            rel = child.relative_to(src_dir)
            if '__pycache__' in rel.parts or child.suffix.lower() == '.pyc':
                continue
            add_file(sp_root, child, f'{rel_prefix}/{rel.as_posix()}')

    if site_packages is not None:
        sp = Path(site_packages).resolve(strict=True)
        sp_roots.add(sp)
        for pkg in _SITE_PKG_DIRS:
            pkg_dir = sp / pkg
            if pkg_dir.is_dir():
                add_dir(sp, pkg_dir, pkg)
        for mod in _SITE_PKG_MODULES:
            py_file = sp / f'{mod}.py'
            if py_file.is_file():
                add_file(sp, py_file, py_file.name)
            else:
                for ext_file in sorted(sp.glob(f'{mod}*.pyd')):
                    if ext_file.is_file():
                        add_file(sp, ext_file, ext_file.name)
    else:
        for pkg in _SITE_PKG_DIRS:
            spec = importlib.util.find_spec(pkg)
            if not spec or not spec.submodule_search_locations:
                raise ValueError(f'缺少依赖包：{pkg}')
            pkg_dir = Path(spec.submodule_search_locations[0]).resolve(strict=True)
            sp = pkg_dir.parent
            sp_roots.add(sp)
            add_dir(sp, pkg_dir, pkg)
        for mod in _SITE_PKG_MODULES:
            spec = importlib.util.find_spec(mod)
            if not spec or not spec.origin or not Path(spec.origin).is_file():
                raise ValueError(f'缺少依赖模块：{mod}')
            src = Path(spec.origin).resolve(strict=True)
            sp = src.parent
            sp_roots.add(sp)
            add_file(sp, src, src.name)

    for sp in sorted(sp_roots):
        for prefix in _SITE_DIST_PREFIXES:
            for dist_dir in sorted(sp.glob(f'{prefix}-*.dist-info')):
                if dist_dir.is_dir():
                    add_dir(sp, dist_dir, dist_dir.name)
    return items


def _collect_python_entries(py_home, site_packages=None):
    py_home = Path(py_home).resolve(strict=True)
    entries = []

    for name in _PY_ROOT_REQUIRED:
        entries.append((f'python/{name}', _read_checked(py_home, py_home / name, f'python/{name}', is_python_runtime=True)))
    for name in _PY_ROOT_OPTIONAL:
        src = py_home / name
        if src.is_file():
            entries.append((f'python/{name}', _read_checked(py_home, src, f'python/{name}', is_python_runtime=True)))

    dlls = py_home / 'DLLs'
    if dlls.is_dir():
        for src in sorted(dlls.iterdir()):
            if not src.is_file():
                continue
            low = src.name.lower()
            if src.suffix.lower() == '.sys' or 'inpout' in low:
                raise ValueError(f'禁止打包该文件或链接，python/DLLs/{src.name}')
            if src.suffix.lower() not in ('.pyd', '.dll') or low.startswith('_test') or '_test' in low:
                continue
            arc = f'python/DLLs/{src.name}'
            entries.append((arc, _read_checked(py_home, src, arc, is_python_runtime=True)))

    lib_dir = py_home / 'Lib'
    if lib_dir.is_dir():
        for src in sorted(lib_dir.rglob('*')):
            if not src.is_file():
                continue
            rel = src.relative_to(lib_dir)
            if (rel.parts[0] in _PY_LIB_SKIP_TOP or '__pycache__' in rel.parts
                    or src.suffix.lower() == '.pyc'
                    or (len(rel.parts) >= 2 and rel.parts[0] == 'tkinter' and rel.parts[1] == 'test')):
                continue
            arc = f'python/Lib/{rel.as_posix()}'
            entries.append((arc, _read_checked(py_home, src, arc, is_python_runtime=True)))

    tcl_dir = py_home / 'tcl'
    if tcl_dir.is_dir():
        for sub in ('tcl8.6', 'tk8.6'):
            sub_dir = tcl_dir / sub
            if not sub_dir.is_dir():
                continue
            for src in sorted(sub_dir.rglob('*')):
                if not src.is_file():
                    continue
                rel = src.relative_to(sub_dir)
                if 'demos' in rel.parts or '__pycache__' in rel.parts:
                    continue
                arc = f'python/tcl/{sub}/{rel.as_posix()}'
                entries.append((arc, _read_checked(py_home, src, arc, is_python_runtime=True)))

    entries.extend(_resolve_site_entries(site_packages=site_packages))
    return entries


def _resolve_launcher_payload(root_resolved, launcher_exe):
    exe_path = Path(launcher_exe).resolve(strict=True)
    payload = _security_check_bytes('Vagus.exe', exe_path.read_bytes(), is_python_runtime=False)
    if not payload.startswith(b'MZ'):
        raise ValueError('无效的 Vagus.exe 启动器文件。')
    return payload


def build(root=ROOT, *, launcher_exe=None):
    root_resolved = Path(root).resolve(strict=True)
    if launcher_exe is None:
        return _archive(root_resolved, 'Vagus-windows-x64.zip', FILES)
    entries = []
    for name in FILES:
        if name == 'Vagus.exe':
            entries.append((name, _resolve_launcher_payload(root_resolved, launcher_exe)))
        else:
            entries.append((name, _payload(root_resolved, name)))
    return _write_entries_zip(root_resolved, 'Vagus-windows-x64.zip', entries)


def build_probe(root=ROOT):
    """Optional collector bundle without a driver, installer, or user state."""
    return _archive(root, 'vagus-probe.zip', PROBE_FILES)


def build_standalone(root=ROOT, *, launcher_exe=None, python_home=None, site_packages=None):
    """Self-contained Windows release ZIP bundling Vagus + portable Python 3.12 runtime."""
    root_resolved = Path(root).resolve(strict=True)
    py_home = Path(python_home) if python_home is not None else Path(sys.base_prefix)
    entries = []
    for name in FILES:
        if name == 'Vagus.exe':
            payload = (_resolve_launcher_payload(root_resolved, launcher_exe)
                       if launcher_exe is not None else _payload(root_resolved, name))
            if _BUNDLED_LAUNCHER_MARKER not in payload:
                raise ValueError(
                    'Vagus.exe 缺少内置便携 Python 支持，请先退出运行中的 Vagus 并执行 launcher\\build.bat 重编，或传入 --launcher-exe。'
                )
            entries.append((name, payload))
        else:
            entries.append((name, _payload(root_resolved, name)))
    entries.extend(_collect_python_entries(py_home, site_packages=site_packages))
    return _write_entries_zip(root_resolved, 'Vagus-windows-x64-standalone.zip', entries)


def write_checksums(root=ROOT, archives=None):
    """Atomically write dist/SHA256SUMS.txt for release ZIP archives."""
    root_resolved = Path(root).resolve(strict=True)
    dist = root_resolved / 'dist'
    dist.mkdir(exist_ok=True)
    if dist.resolve() != dist:
        raise ValueError('发布目录不能是链接。')
    targets = list(sorted(dist.glob('*.zip')) if archives is None else archives)
    lines = []
    seen = set()
    for path in sorted((Path(p) for p in targets), key=lambda p: p.name.casefold()):
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(dist) or resolved.parent != dist or not resolved.is_file():
            raise ValueError(f'校验文件必须在 dist 目录内：{path}')
        if resolved.name in seen:
            continue
        seen.add(resolved.name)
        digest = sha256(resolved.read_bytes()).hexdigest().lower()
        lines.append(f'{digest}  {resolved.name}')
    if not lines:
        raise ValueError('未找到可生成校验和的压缩包。')
    output = dist / 'SHA256SUMS.txt'
    with NamedTemporaryFile(dir=dist, suffix='.tmp', delete=False, mode='w',
                            encoding='utf-8', newline='\n') as temp:
        staging = Path(temp.name)
        temp.write('\n'.join(lines) + '\n')
    try:
        staging.replace(output)
    finally:
        staging.unlink(missing_ok=True)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description='Build Vagus Windows release archives.')
    parser.add_argument('--standalone', action='store_true', help='Build Vagus-windows-x64-standalone.zip')
    parser.add_argument('--probe', action='store_true', help='Build vagus-probe.zip')
    parser.add_argument('--all', action='store_true', help='Build all release archives and SHA256SUMS.txt')
    parser.add_argument('--checksums', action='store_true', help='Write dist/SHA256SUMS.txt')
    parser.add_argument('--launcher-exe', metavar='PATH', help='Optional staged Vagus.exe path for standalone bundle')
    args = parser.parse_args(argv)

    built = []
    if args.all or (not args.standalone and not args.probe and not args.checksums):
        release = build(launcher_exe=args.launcher_exe)
        built.append(('release', release))
    if args.all or args.probe:
        built.append(('probe', build_probe()))
    if args.all or args.standalone:
        built.append(('standalone', build_standalone(launcher_exe=args.launcher_exe)))
    if args.all or args.checksums:
        sums = write_checksums(ROOT, [p for _, p in built] if built else None)
        built.append(('checksums', sums))
    for kind, path in built:
        print(f'{kind}: {path} ({path.stat().st_size:,} bytes)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
