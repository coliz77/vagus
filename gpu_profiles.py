"""SMBIOS identity reader and verified per-model GPU profile registry."""
import ctypes as C
from ctypes import wintypes as W
import json
from pathlib import Path
import re

DEFAULT_PATH = Path(__file__).with_name('gpu_profiles.json')


def _smbios_str(strings, formatted, offset):
    if offset >= len(formatted):
        return ''
    idx = formatted[offset]
    if 0 < idx <= len(strings):
        return strings[idx - 1]
    return ''


def parse_smbios_raw(raw_bytes):
    """Parse RawSMBIOSData bytes (Type 0 BIOS, Type 1 System, Type 2 BaseBoard)."""
    if not isinstance(raw_bytes, (bytes, bytearray, memoryview)) or len(raw_bytes) <= 8:
        raise ValueError('SMBIOS 数据不完整。')
    buf = bytes(raw_bytes)
    table_len = int.from_bytes(buf[4:8], 'little')
    data = buf[8:8 + table_len] if table_len > 0 and 8 + table_len <= len(buf) else buf[8:]
    bios, system, board = {}, {}, {}
    idx = 0
    while idx + 4 <= len(data):
        rec_type = data[idx]
        rec_len = data[idx + 1]
        if rec_len < 4 or idx + rec_len > len(data):
            break
        formatted = data[idx:idx + rec_len]
        end = idx + rec_len
        strings = []
        if end + 1 < len(data) and data[end] == 0 and data[end + 1] == 0:
            next_idx = end + 2
        else:
            while end < len(data) and data[end] != 0:
                nul = data.find(b'\0', end)
                if nul == -1:
                    end = len(data)
                    break
                strings.append(data[end:nul].decode('utf-8', 'replace').strip())
                end = nul + 1
            next_idx = end + 1
        if rec_type == 0 and not bios:
            bios = {
                'vendor': _smbios_str(strings, formatted, 4),
                'version': _smbios_str(strings, formatted, 5),
                'release_date': _smbios_str(strings, formatted, 8),
            }
        elif rec_type == 1 and not system:
            system = {
                'manufacturer': _smbios_str(strings, formatted, 4),
                'product': _smbios_str(strings, formatted, 5),
                'version': _smbios_str(strings, formatted, 6),
                'sku': _smbios_str(strings, formatted, 25),
                'family': _smbios_str(strings, formatted, 26),
            }
        elif rec_type == 2 and not board:
            board = {
                'manufacturer': _smbios_str(strings, formatted, 4),
                'product': _smbios_str(strings, formatted, 5),
                'version': _smbios_str(strings, formatted, 6),
            }
        if rec_type == 127:
            break
        idx = next_idx
    return {'bios': bios, 'system': system, 'board': board}


def read_smbios(raw_bytes=None):
    """Read local SMBIOS BIOS/System/Board tables via Win32 GetSystemFirmwareTable."""
    if raw_bytes is not None:
        return parse_smbios_raw(raw_bytes)
    try:
        kernel = C.WinDLL('kernel32', use_last_error=True)
        kernel.GetSystemFirmwareTable.argtypes = [W.DWORD, W.DWORD, C.c_void_p, W.DWORD]
        kernel.GetSystemFirmwareTable.restype = W.UINT
        provider = int.from_bytes(b'RSMB', 'big')
        size = kernel.GetSystemFirmwareTable(provider, 0, None, 0)
        if size <= 8 or size > 4 * 1024 * 1024:
            return {'bios': {}, 'system': {}, 'board': {}, 'error': 'SMBIOS 长度无效。'}
        buffer = C.create_string_buffer(size)
        written = kernel.GetSystemFirmwareTable(provider, 0, buffer, size)
        if written <= 8:
            return {'bios': {}, 'system': {}, 'board': {}, 'error': str(C.WinError(C.get_last_error()))}
        return parse_smbios_raw(buffer.raw[:written])
    except Exception as exc:
        return {'bios': {}, 'system': {}, 'board': {}, 'error': str(exc)}


def parse_bios_version(text):
    """Parse leading major.minor tuple from OEM BIOS version string."""
    match = re.match(r'^\s*v?(\d+)\.(\d+)', str(text or ''))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def load_profiles(path=DEFAULT_PATH):
    """Load and validate gpu_profiles.json schema."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('schema_version') != 1 or not isinstance(data.get('profiles'), list):
        raise ValueError('gpu_profiles.json 格式或版本无效。')
    profiles = []
    for entry in data['profiles']:
        if not isinstance(entry, dict):
            raise ValueError('gpu_profiles.json 条目格式无效。')
        pid = entry.get('profile_id')
        match = entry.get('match')
        caps = entry.get('capabilities')
        if (not isinstance(pid, str) or not pid.strip()
                or not isinstance(match, dict) or not isinstance(caps, dict)
                or type(caps.get('pnp_verified')) is not bool
                or type(caps.get('cut_verified')) is not bool):
            raise ValueError(f'Profile 定义不完整：{pid!r}')
        profiles.append(entry)
    return profiles


def _fold(value):
    return str(value or '').strip().casefold()


def _matches_list_exact(actual, allowed):
    if not allowed:
        return True
    norm = _fold(actual)
    return bool(norm) and norm in {_fold(item) for item in allowed}


def _matches_prefix(actual, prefixes):
    if not prefixes:
        return True
    norm = _fold(actual)
    return bool(norm) and any(norm.startswith(_fold(prefix)) for prefix in prefixes if str(prefix or '').strip())


def match_profile(smbios, target_dgpu=None, igpu=None, *, profiles=None, allow_missing_dgpu=False):
    """Return matching verified profile or None (conservative fallback -> release only)."""
    if not isinstance(smbios, dict):
        return None
    if profiles is None:
        try:
            profiles = load_profiles()
        except Exception:
            return None
    system = smbios.get('system') or {}
    board = smbios.get('board') or {}
    bios = smbios.get('bios') or {}

    for profile in profiles:
        rule = profile.get('match') or {}
        if not _matches_list_exact(system.get('manufacturer'), rule.get('manufacturer')):
            continue
        if not _matches_prefix(system.get('product'), rule.get('product_prefix')):
            continue
        if not _matches_prefix(system.get('sku'), rule.get('system_sku_prefix')):
            continue
        if not _matches_list_exact(board.get('product'), rule.get('baseboard_product')):
            continue
        bios_range = rule.get('bios_version_range')
        if bios_range:
            if not isinstance(bios_range, (list, tuple)) or len(bios_range) != 2:
                continue
            lo = parse_bios_version(bios_range[0])
            hi = parse_bios_version(bios_range[1])
            cur = parse_bios_version(bios.get('version'))
            if lo is None or hi is None or cur is None or not (lo <= cur <= hi):
                continue
        igpu_vendor = str(rule.get('igpu_vendor') or '').strip().upper()
        if igpu_vendor:
            if not isinstance(igpu, dict) or str(igpu.get('vendor_id') or '').upper() != igpu_vendor:
                continue
        if target_dgpu is None:
            if not allow_missing_dgpu:
                continue
        else:
            dgpu_vendor = str(rule.get('dgpu_vendor') or '').strip().upper()
            if dgpu_vendor and str(target_dgpu.get('vendor_id') or '').upper() != dgpu_vendor:
                continue
            dev_ids = {str(x).strip().upper() for x in (rule.get('dgpu_device_ids') or []) if str(x).strip()}
            if dev_ids and str(target_dgpu.get('device_id') or '').upper() not in dev_ids:
                continue
            subsys_ids = {str(x).strip().upper() for x in (rule.get('dgpu_subsys_ids') or []) if str(x).strip()}
            if subsys_ids and str(target_dgpu.get('subsys_id') or '').upper() not in subsys_ids:
                continue
            loc_any = {str(x).strip().upper() for x in (rule.get('dgpu_location_paths_any') or []) if str(x).strip()}
            if loc_any:
                actual_locs = {str(x).strip().upper() for x in (target_dgpu.get('location_paths') or []) if str(x).strip()}
                if not (actual_locs & loc_any):
                    continue
        return profile
    return None


def approved_services_for(profile):
    """Return profile-configured approved services list, or None if unspecified."""
    if not isinstance(profile, dict):
        return None
    svc = profile.get('services')
    if not isinstance(svc, dict) or 'approved_stop' not in svc:
        return None
    raw = svc.get('approved_stop')
    if not isinstance(raw, list):
        return None
    return [str(name).strip() for name in raw if isinstance(name, str) and name.strip()]


def summarize_profile(profile):
    """Return JSON-safe summary of a matched profile."""
    if not isinstance(profile, dict):
        return None
    caps = profile.get('capabilities') or {}
    summary = {
        'profile_id': profile.get('profile_id'),
        'display_name': profile.get('display_name') or profile.get('profile_id'),
        'pnp_verified': caps.get('pnp_verified') is True,
        'cut_verified': caps.get('cut_verified') is True,
        'power_backend': caps.get('power_backend'),
        'approved_services': approved_services_for(profile),
    }
    if caps.get('cut_probe_status'):
        summary['cut_probe_status'] = caps.get('cut_probe_status')
    if isinstance(profile.get('acpi_probe'), dict):
        summary['acpi_probe'] = profile['acpi_probe']
    return summary
