"""Read-only SO6110 rail and GPP9 link telemetry.

Reads the firmware TPNV block (PTOF, TM timings, EBAS) and the GPP9 root-port
PCI configuration space through the verified InpOutx64 driver. The probe
is strictly read-only, requires SO6110 GPP9 identity confirmation and
returns a JSON-safe summary.
"""
import struct
import time

import gpio_signed
import gpu_runtime

TPNV_BASE, TPNV_SIZE = gpio_signed.TPNV_BASE, gpio_signed.TPNV_SIZE
GPP9_VENDOR_DEVICE = 0x150B1022  # 1022:150B, little-endian bus 0 device 3 function 1
GPP9_BASE, GPP9_SIZE = gpio_signed.GPP9_BASE, gpio_signed.GPP9_SIZE


def decode_tpnv(raw):
    if len(raw) < TPNV_SIZE:
        raise ValueError(f'TPNV 数据长度不足：{len(raw)}。')
    raw = bytes(raw[:TPNV_SIZE])
    timings = {
        'TM00': raw[0x45], 'TM01': raw[0x46], 'TM02': raw[0x47],
        'TM03': raw[0x48], 'TM04': struct.unpack_from('<I', raw, 0x49)[0],
    }
    return {
        'ebas': f'0x{struct.unpack_from("<I", raw, 0x20)[0]:08X}',
        'hyss': f'0x{struct.unpack_from("<I", raw, 0x2C)[0]:08X}',
        'ptof': raw[0x44],
        'timings': timings,
        'effective_ms': {
            'TM02': timings['TM02'] or 10,
            'TM03': timings['TM03'] or 100,
            'TM04': timings['TM04'] or 10,
        },
        'raw_hex': raw.hex(),
    }


def decode_gpp9(raw):
    if len(raw) < GPP9_SIZE:
        raise ValueError(f'GPP9 配置空间数据长度不足：{len(raw)}。')
    raw = bytes(raw[:GPP9_SIZE])
    vendor_device = struct.unpack_from('<I', raw, 0x00)[0]
    info = {
        'vendor_device': f'{vendor_device & 0xFFFF:04X}:{(vendor_device >> 16) & 0xFFFF:04X}',
        'identity_ok': vendor_device == GPP9_VENDOR_DEVICE,
    }
    if not info['identity_ok']:
        info['raw_hex'] = raw.hex()
        return info
    command = struct.unpack_from('<H', raw, 0x04)[0]
    pmcsr = struct.unpack_from('<H', raw, 0x54)[0]
    dev_status = struct.unpack_from('<H', raw, 0x62)[0]
    # SO6110 PCIe capability at 0x58. Link Cap at 0x64, Link Ctl/Sta at 0x68.
    link_cap = struct.unpack_from('<I', raw, 0x64)[0]
    link_control, link_status = struct.unpack_from('<HH', raw, 0x68)
    slot_control = struct.unpack_from('<H', raw, 0x70)[0]
    dev_control2 = struct.unpack_from('<I', raw, 0x80)[0]
    training = bool(link_status & 0x0800)
    dllla = bool(link_status & 0x2000)
    info.update({
        'command': command,
        'pmcsr': pmcsr,
        'power_state': f'D{pmcsr & 0x03}',
        'correctable_error': bool(dev_status & 0x0001),
        'link_capabilities': {
            'raw': link_cap,
            'max_speed_code': link_cap & 0x0F,
            'max_width': (link_cap >> 4) & 0x3F,
            'port_number': (link_cap >> 24) & 0xFF,
        },
        'link_status': {
            'raw': link_status,
            'speed_code': link_status & 0x0F,
            'width_code': (link_status >> 4) & 0x3F,
            'link_training': training,
            'dllla': dllla,
            'link_up': dllla and not training,
            'link_down': not dllla and not training,
        },
        'link_control': {
            'raw': link_control,
            'aspm': link_control & 0x0003,
            'rcb': bool(link_control & 0x0008),
            'link_disable': bool(link_control & 0x0010),
            'retrain': bool(link_control & 0x0020),
            'common_clock': bool(link_control & 0x0040),
            'extended_sync': bool(link_control & 0x0080),
            'clock_pm': bool(link_control & 0x0100),
            'hw_autonomous_width_disable': bool(link_control & 0x0200),
        },
        'slot_control': {
            'raw': slot_control,
            # OEM PG00 DL23 clears this bit around dGPU power-off when PTOF=1.
            'dll_state_changed_enable': bool(slot_control & 0x1000),
        },
        'devctl2': {
            'raw': dev_control2,
            'ltr_enable': bool(dev_control2 & 0x0400),
        },
    })
    return info


def _confirmed(identity, root_instance, reader):
    if isinstance(identity, dict):
        if identity.get('target_root_identity') != 'CONFIRMED':
            return False
    elif not root_instance or gpu_runtime.pci_identity(root_instance) != gpu_runtime.GPP9:
        return False
    # Injected byte fixtures need no local hardware. All real readers are gated.
    return reader is not None or gpio_signed.supported(identity, root_instance)


def _source(reader):
    if reader is not None:
        return reader, 'injected'
    return gpio_signed.read_physical, 'inpoutx64'


def _skipped():
    return {'available': False, 'read_only': True, 'skipped': 'so6110_identity_unconfirmed'}


def read_gpp9(identity=None, root_instance=None, reader=None):
    """Read and validate GPP9 link configuration only (read-only)."""
    if not _confirmed(identity, root_instance, reader):
        return _skipped()
    return _link_sample(*_source(reader))


def _link_sample(read, backend):
    try:
        info = decode_gpp9(read(GPP9_BASE, GPP9_SIZE))
    except Exception as exc:
        return {'available': False, 'read_only': True, 'backend': backend, 'error': str(exc)}
    if not info.get('identity_ok'):
        return {'available': False, 'read_only': True, 'backend': backend,
                'error': 'GPP9 身份不匹配 ' + str(info.get('vendor_device')), 'gpp9': info}
    link = info['link_status']
    if (link['raw'] == 0xFFFF or info['link_control']['raw'] == 0xFFFF
            or info['link_capabilities']['raw'] == 0xFFFFFFFF):
        return {'available': False, 'read_only': True, 'backend': backend,
                'error': 'GPP9 配置读数无效', 'gpp9': info}
    return {'available': True, 'read_only': True, 'backend': backend, 'gpp9': info,
            'link_up': link['link_up'], 'link_down': link['link_down']}


def wait_link_down(identity=None, root_instance=None, reader=None, timeout=0.5,
                   interval=0.05, sleep=time.sleep, clock=time.monotonic):
    """Bounded read-only poll until GPP9 LT=0 and DLLLA=0."""
    if not _confirmed(identity, root_instance, reader):
        return dict(_skipped(), samples=0)
    deadline = clock() + timeout
    read, backend = _source(reader)
    samples = 0
    while True:
        sample = _link_sample(read, backend)
        if not sample['available']:
            sample['samples'] = samples
            return sample
        samples += 1
        sample['samples'] = samples
        if sample['link_down']:
            return sample
        remaining = deadline - clock()
        if remaining <= 1e-9 or interval <= 0:
            sample['timed_out'] = True
            return sample
        sleep(min(interval, remaining))


def snapshot(identity=None, root_instance=None, reader=None):
    """Read TPNV and GPP9 config only after SO6110 identity confirmation."""
    if not _confirmed(identity, root_instance, reader):
        return _skipped()
    read, backend = _source(reader)
    result = _link_sample(read, backend)
    if not result['available']:
        result['errors'] = [result['error']]
        return result
    try:
        result['tpnv'] = decode_tpnv(read(TPNV_BASE, TPNV_SIZE))
        result['tpnv_available'] = True
    except Exception as exc:
        result.update(tpnv_available=False, errors=['tpnv: ' + str(exc)])
    return result
