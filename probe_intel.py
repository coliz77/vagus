"""Blade Intel diagnostics. No PnP changes, PCI config access or ACPI calls.

Live reads are confined to the recognized DSDT fields and the two pads on the
observed direct root port. Nothing here is a GPU power-control backend.
"""
import ctypes as C
from ctypes import wintypes as W
from contextlib import ExitStack

import gpio_signed
import gpu_profiles
import probe_acpi
import probe_devices
import probe_resources


# Root addresses come from _ADR in the two reviewed DSDTs, not enumeration order.
_ROUTES = {
    'SO6100': {
        '00:01.0': ('PEG1', 'GNVS', ('P1PE', 'P1PP'), ('P1RE', 'P1RP')),
        '00:1C.0': ('RP01', 'SANV', ('PWG0', 'PWA0'), ('HRG0', 'HRA0')),
    },
    'SO6120': {
        '00:06.2': ('RP11', 'TPNV', ('TPWG', 'TPWP'), ('TRSG', 'TRSP')),
    },
}
_PROFILES = {'SO6100': ('RZ09-0510', 'razer_blade16_2024_so6100'),
             'SO6120': ('RZ09-0581', 'razer_blade16_2026_so6120')}


def select_target(smbios, devices):
    """Match the registry and independently constrain the physical read path."""
    board = smbios.get('board', {}).get('product', '').strip().upper()
    if board not in _PROFILES:
        return None, 'not_intel_blade'
    sku, profile_id = _PROFILES[board]
    system = smbios.get('system', {})
    if (system.get('manufacturer', '').strip().casefold() != 'razer'
            or not system.get('sku', '').strip().upper().startswith(sku)):
        return None, 'smbios_mismatch'
    intel = [g for g in devices if g['vendor_id'] == '8086']
    nvidia = [g for g in devices if g['vendor_id'] == '10DE']
    if len(intel) != 1 or len(nvidia) != 1:
        return None, 'gpu_identity_ambiguous_or_missing'
    gpu = nvidia[0]
    profile = gpu_profiles.match_profile(smbios, gpu, intel[0]) or {}
    if profile.get('profile_id') != profile_id or not profile.get('acpi_probe'):
        return None, 'profile_mismatch'
    root = gpu.get('root_port') or {}
    if (root.get('vendor_id') != '8086' or root.get('hops') != 1
            or root.get('bdf') not in _ROUTES[board]):
        return None, 'unsupported_root_port'
    return gpu, None


def _decode(board, groups, sbrg, pad):
    """Use GPCS (GDSC returns GPCS on PTL). Do not index malformed IDs."""
    if not pad or pad in (0xFFFF, 0xFFFFFFFF):
        raise ValueError('unassigned_pad')
    if board == 'SO6100':
        group, pin = (pad >> 16) & 255, pad & 0xFFFF
        community = None
        if group >= len(groups):
            raise ValueError('invalid_group')
        offset, count, dw0, host, own, _, lock, txlock, _ = groups[group]
    else:
        community, group, pin = (pad >> 10) & 7, (pad >> 7) & 7, pad & 127
        if community >= len(groups) or group >= len(groups[community][1]):
            raise ValueError('invalid_community_or_group')
        offset, rows = groups[community]
        count, dw0, host, own, _, lock, txlock, _, _ = rows[group]
    if pin >= count or count > 32:  # GLOC/GLOT only describe a single DWORD
        raise ValueError('invalid_or_virtual_pad')
    base = sbrg + offset
    return {'community': community, 'group': group, 'pin': pin,
            'community_base': base, 'pad_own_offset': own,
            'addresses': {'PADCFG_DW0': base + dw0 + pin * 16,
                          'PADCFG_LOCK': base + lock, 'PADCFG_LOCK_TX': base + txlock,
                          'HOSTSW_OWN': base + host}}


def _resource_hint(board, groups, windows):
    """Diagnostic only. Never use an inferred base for a physical read."""
    if not groups:
        return None
    offsets = {row[0] for row in groups}
    if board == 'SO6100':
        offsets.discard(0x6C0000)  # GPI0._CRS omits community 2
    if len(windows) != len(offsets):
        return None
    candidate = min(windows) - min(offsets)
    if candidate > 0 and {candidate + off for off in offsets} == windows:
        return candidate
    return None


def _describe(board, groups, nvs, active):
    """Compute both SO6100 alternatives, including the inactive path for review."""
    pads = {}
    sbrg = nvs.get('SBRG')
    for port, region, power, reset in _ROUTES[board].values():
        if region not in nvs['regions_read']:
            continue
        for role, (field, polarity) in (('power', power), ('reset', reset)):
            pad = pads[field] = dict(port=port, active=port == active, role=role,
                                     pad_id=nvs[field], polarity=nvs[polarity],
                                     status='inactive' if port != active else 'not_read')
            try:
                if groups is None:
                    raise ValueError('unverified_gpio_table')
                if (not sbrg or sbrg & 0xFFFF or sbrg < 0x100000
                        or sbrg + 0x700000 > (1 << (32 if board == 'SO6100' else 52))):
                    raise ValueError('invalid_sbrg')
                pad.update(_decode(board, groups, sbrg, nvs[field]))
                if nvs[polarity] not in (0, 1):
                    raise ValueError('invalid_polarity')
                pad['online_tx_expected'] = nvs[polarity] ^ int(role == 'reset')
            except ValueError as exc:
                pad['status'] = str(exc)
    return pads


def _observe_pad(board, pad, read):
    """Use the same revision-dependent PAD_OWN format as GGPO in the DSDT."""
    base, pin = pad['community_base'], pad['pin']
    rev, bar = read(base, 4), read(base + 0x0C, 4)
    pad.update(revid=rev, padbar=bar)
    if not 0 < rev >> 16 < 0xFFFF or bar != (0x700 if board == 'SO6100' else 0x800):
        pad['status'] = 'community_identity_unconfirmed'
        return
    own = base + pad['pad_own_offset']
    if board == 'SO6120' and rev >> 16 >= 0x110:
        own, shift, mask = own + pin * 4, 0, 7
    else:
        own, shift, mask = own + (pin >> 3) * 4, (pin & 7) * 4, 3
    pad['addresses']['PAD_OWN'] = own
    invalid = {}
    for name, address in pad['addresses'].items():
        try:
            value = read(address, 4)
        except OSError:
            invalid[name] = 'read_failed'
            pad[name] = None
            continue
        if value == 0xFFFFFFFF:
            invalid[name] = 'all_ones'
            pad[name] = None
        elif name == 'PADCFG_DW0':
            pad[name] = value
            pad['tx_state'] = value & 1
            pad['tx_enabled'] = not bool(value & 0x100)
            # GPMV in both DSDTs returns bits 12:10. Do not assert GPIO
            # mode if the fourth PMODE bit is set on a newer controller.
            pad['gpmv'] = (value >> 10) & 7
            pad['gpio_mode'] = None if value & (1 << 13) else pad['gpmv'] == 0
            pad['matches_online_pattern'] = (value & 1) == pad['online_tx_expected']
        elif name == 'PAD_OWN':
            pad[name] = (value >> shift) & mask
        else:
            pad[name] = (value >> pin) & 1
    if invalid:
        pad.update(status='partial', unknown=invalid)
    else:
        pad['status'] = 'observed'


def _measure(board, meta, groups, gpu, windows, read):
    """Read exactly the approved fields, then only the selected signal pair."""
    bdf = gpu['root_port']['bdf']
    port, region, power, reset = _ROUTES[board][bdf]
    nvs = {'regions_read': []}
    result = dict(port=port, nvs=nvs, status='partial', errors=[],
                  p2sb_mmio_readable=None, high_mmio_observed=None,
                  both_locks_clear=None, matches_d0=None)
    for name, (_, fields) in probe_acpi._LAYOUT[board].items():
        info = meta['regions'][name]
        if info['status'] != 'verified':
            result['errors'].append(name + '_' + info['status'])
            continue
        try:
            values = {key: read(info['base'] + off, size)
                      for key, (off, size) in fields.items()}
        except OSError:
            result['errors'].append(name + '_read_failed')
            continue
        nvs.update(values)
        nvs['regions_read'].append(name)
    pads = result['pads'] = _describe(board, groups, nvs, port)
    if region not in nvs['regions_read']:
        return result
    if board == 'SO6120' and (nvs['DRPD'], nvs['DRPF']) != (6, 2):
        result['errors'].append('tpnv_root_mismatch')
        return result
    pair = [pads[power[0]], pads[reset[0]]]
    if any(p['status'] != 'not_read' for p in pair):
        result['errors'].append('incomplete_signal_pair')
        return result
    if pair[0]['addresses']['PADCFG_DW0'] == pair[1]['addresses']['PADCFG_DW0']:
        result['errors'].append('duplicate_signal')
        return result
    hint = _resource_hint(board, groups, windows)
    if ((hint is not None and hint != nvs['SBRG'])
            or any(p['community_base'] not in windows for p in pair)):
        result['errors'].append('gpio_resource_mismatch' if windows else 'gpio_resources_unavailable')
        return result
    # Only touch aligned DWORDs in the first page of the assigned communities.
    cache = {}

    def dword(address, size):
        if address & 3 or (address & ~0xFFF) not in windows or size != 4:
            raise OSError('outside_gpio_page')
        if address not in cache:
            cache[address] = read(address, 4)
        return cache[address]

    for pad in pair:
        try:
            _observe_pad(board, pad, dword)
        except OSError:
            pad['status'] = 'mmio_read_failed'
        if pad['status'] != 'observed':
            result['errors'].append(pad['role'] + '_' + pad['status'])
    if all(p.get('PADCFG_DW0') is not None for p in pair):
        result['p2sb_mmio_readable'] = True
        if nvs['SBRG'] > 0xFFFFFFFF:
            result['high_mmio_observed'] = True
    elif any(p.get('revid') == 0xFFFFFFFF or
             p.get('unknown', {}).get('PADCFG_DW0') == 'all_ones' for p in pair):
        result['p2sb_mmio_readable'] = False
    if not result['p2sb_mmio_readable']:
        return result
    locks = [p.get(key) for p in pair for key in ('PADCFG_LOCK', 'PADCFG_LOCK_TX')]
    if None not in locks:
        result['both_locks_clear'] = not any(locks)
    # A disabled devnode or D3 cannot prove power loss. Only compare against
    # a positive Windows D0 indication, keeping TXState separate from voltage.
    if gpu.get('dn_started') is not True or gpu.get('last_power_state') != 'D0':
        result['d0_check_skipped'] = 'no_started_d0_observation'
    elif not all(p['tx_enabled'] and p['gpio_mode'] for p in pair):
        result['d0_check_skipped'] = 'gpio_output_unconfirmed'
    elif any(p.get('PAD_OWN') != 0 for p in pair):
        result['d0_check_skipped'] = 'host_ownership_unconfirmed'
    else:
        result['matches_d0'] = all(p['matches_online_pattern'] for p in pair)
    if not result['errors']:
        result['status'] = 'observed'
    return result


def collect(*, basic=False):
    """One live snapshot. No caller-supplied metadata reaches the driver."""
    smbios = gpu_profiles.read_smbios()
    board = smbios.get('board', {}).get('product', '').strip().upper()
    inventory = probe_devices.collect_devices()
    report = {
        'schema_version': 1, 'probe': 'vagus-probe', 'read_only': True,
        'baseboard': board or None,
        'bios_version': smbios.get('bios', {}).get('version') or None,
        'devices': inventory, 'dsdt': None,
    }
    intel = report['intel'] = {'status': 'skipped', 'p2sb_mmio_readable': None,
                               'high_mmio_observed': None, 'both_locks_clear': None,
                               'matches_d0': None}
    try:
        meta, groups = probe_acpi.inspect_dsdt(probe_acpi.read_dsdt(), board)
        report['dsdt'] = meta
    except (AttributeError, OSError, ValueError) as exc:
        intel['status'] = str(exc) if type(exc) is ValueError else 'dsdt_unavailable'
        return report
    gpu, reason = select_target(smbios, inventory['gpus'])
    if reason:
        intel['status'] = reason
        return report
    intel['profile_id'] = _PROFILES[board][1]
    port, region, _, _ = _ROUTES[board][gpu['root_port']['bdf']]
    intel['port'] = port
    windows = probe_resources.gpio_windows(board)
    intel['gpio_windows'] = sorted(windows)
    intel['sbrg_resource_hint'] = _resource_hint(board, groups, windows)
    if basic:
        intel['status'] = 'basic_only'
        return report
    if meta['regions'][region]['status'] != 'verified':
        intel['status'] = 'unverified_primary_region'
        return report

    def measure():
        """Use the existing, already running and pinned InpOutx64 transport.

        Never expose a map, an address parameter or an offline-to-live replay API.
        The handle carries no write access. Only MAP and UNMAP are used. No install,
        service startup, hidden device enable, EC transaction or write fallback.
        """
        if C.sizeof(C.c_void_p) != 8 or C.sizeof(gpio_signed._Map) != 32:
            return {'status': 'requires_x64'}
        if not C.WinDLL('shell32').IsUserAnAdmin():
            return {'status': 'requires_admin'}
        if gpio_signed.inpout_problem():
            return {'status': 'trusted_driver_unavailable'}
        k = C.WinDLL('kernel32', use_last_error=True)
        create = k.CreateFileW
        create.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p, W.DWORD, W.DWORD, W.HANDLE]
        create.restype = W.HANDLE
        ioctl = k.DeviceIoControl
        ioctl.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD, C.c_void_p, W.DWORD,
                          C.POINTER(W.DWORD), C.c_void_p]
        ioctl.restype = W.BOOL
        close = k.CloseHandle
        close.argtypes, close.restype = [W.HANDLE], W.BOOL
        copy = k.ReadProcessMemory
        copy.argtypes = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
        copy.restype = W.BOOL

        allowed = {(meta['regions'][name]['base'] + off, width)
                   for name, (_, fields) in probe_acpi._LAYOUT[board].items()
                   if meta['regions'][name]['status'] == 'verified'
                   for off, width in fields.values()}
        with ExitStack() as cleanup:
            handle = create(gpio_signed.DEVICE, 0x80000000, 3, None, 3, 0, None)
            if not handle or handle == C.c_void_p(-1).value:
                return {'status': 'driver_open_failed'}
            cleanup.callback(close, handle)
            mapped = {}

            def unmap(request):
                release = gpio_signed._Map(section=request.section, address=request.address)
                if not ioctl(handle, gpio_signed.IOCTL_UNMAP, C.byref(release), C.sizeof(release),
                             None, 0, C.byref(W.DWORD()), None):
                    raise OSError('unmap_failed')

            def sample(address, width):
                if (address, width) not in allowed and not (
                        width == 4 and address % 4 == 0 and (address & ~0xFFF) in windows):
                    raise OSError('outside_verified_regions')
                # Align to a Windows section offset (64 KiB). On MMIO this
                # maps only the first 4 KiB of the matched GPIO community.
                base = address & ~0xFFFF
                span = (address - base + width + 4095) & ~4095
                if (base, span) not in mapped:
                    req = gpio_signed._Map(physical=base, length=span)
                    done = W.DWORD()
                    ok = ioctl(handle, gpio_signed.IOCTL_MAP, C.byref(req), C.sizeof(req),
                               C.byref(req), C.sizeof(req), C.byref(done), None)
                    if not ok or not req.address:
                        raise OSError('map_failed')
                    cleanup.callback(unmap, req)
                    if done.value != C.sizeof(req) or req.physical != base or req.length < span:
                        raise OSError('invalid_view')
                    mapped[base, span] = req.address
                ptr = mapped[base, span] + (address - base)
                value, count = C.c_uint64(), C.c_size_t()
                if not copy(-1, ptr, C.byref(value), width, C.byref(count)) or count.value != width:
                    raise OSError('short_read')
                return value.value

            result = _measure(board, meta, groups, gpu, windows, sample)
            result.update(backend='inpoutx64', address_bits=64)
            return result

    try:
        intel.update(measure())
    except (AttributeError, OSError, ValueError):
        intel['status'] = 'telemetry_unavailable'
    return report
