"""Read-only PnP and HID inventory for vagus-probe, without device instance paths."""
import ctypes as C
import re

import blade_models
from device_identity import U32, key
from gpu_capabilities import parse_pnp_pci
from gpu_performance import PCI_LINK_GUID, PCI_LINK_PIDS
from gpu_runtime import GpuError, WindowsDevices
from razer_hid import _Native


def _number(api, dev, prop):
    value, kind, size = U32(), U32(), U32(4)
    code = api.cm.CM_Get_DevNode_PropertyW(
        dev, C.byref(prop), C.byref(kind), C.byref(value), C.byref(size), 0)
    if code or size.value != 4 or kind.value not in (6, 7):
        return None
    return value.value


def _last_power_state(api, dev):
    """Read the PnP manager's last state. D3 says nothing about D3hot vs D3cold."""
    # winnt.h CM_POWER_DATA is 14 DWORDs, starting with PD_Size and
    # PD_MostRecentPowerState. Reject missing, truncated or unknown formats.
    data = (U32 * 14)()
    prop, kind, size = key(32), U32(), U32(C.sizeof(data))
    code = api.cm.CM_Get_DevNode_PropertyW(
        dev, C.byref(prop), C.byref(kind), C.byref(data), C.byref(size), 0)
    if (code or kind.value != 0x1003 or size.value != C.sizeof(data)
            or data[0] != size.value or not 1 <= data[1] <= 4):
        return None
    return f'D{data[1] - 1}'


def _bdf(api, dev):
    bus = _number(api, dev, key(23))  # DEVPKEY_Device_BusNumber
    address = _number(api, dev, key(30))  # DEVPKEY_Device_Address
    if address is None or bus is None or bus > 255:
        return None
    device, function = address >> 16, address & 0xFFFF
    if device > 31 or function > 7:
        return None
    return f'{bus:02X}:{device:02X}.{function:X}'


def _link_cap(api, dev):
    # Windows often exports these only on the endpoint. Its limits cannot
    # substitute for the root port's limits (e.g. x16 endpoint on x8 root).
    speed = _number(api, dev, key(PCI_LINK_PIDS['max_gen'], PCI_LINK_GUID))
    width = _number(api, dev, key(PCI_LINK_PIDS['max_width'], PCI_LINK_GUID))
    return {
        'source': 'DEVPKEY_PciDevice_MaxLinkSpeed/MaxLinkWidth',
        'max_link_speed': speed if speed and speed <= 15 else None,
        'max_link_width': width if width in (1, 2, 4, 8, 12, 16, 32) else None,
    }


def _root_port(api, dev):
    # An intermediate switch must not be mistaken for the upstream root port.
    for hops in range(1, 17):
        parent, instance = U32(), C.create_unicode_buffer(1024)
        if (api.cm.CM_Get_Parent(C.byref(parent), dev, 0)
                or api.cm.CM_Get_Device_IDW(parent, instance, len(instance), 0)):
            return None
        identity = parse_pnp_pci(instance.value)
        if not identity:
            return None
        dev = parent
        # pciprop.h DEVPKEY_PciDevice_DeviceType == PciExpressRootPort
        if _number(api, dev, key(1, PCI_LINK_GUID)) != 8:
            continue
        return {
            'vendor_id': identity['vendor_id'], 'device_id': identity['device_id'],
            'hops': hops, 'bdf': _bdf(api, dev),
            'link_cap': _link_cap(api, dev),
        }
    return None


def _gpus(api, errors):
    gpus = []
    for row in api.snapshot()['devices']:
        instance = row.get('instance_id')
        identity = parse_pnp_pci(instance)
        if not identity:
            continue
        gpu = {
            'vendor_id': identity['vendor_id'], 'device_id': identity['device_id'],
            'dn_started': row.get('started') if row.get('status_known') else None,
            'last_power_state': None, 'bdf': None, 'link_cap': None, 'root_port': None,
        }
        try:
            dev = api._locate(instance)
            gpu['bdf'] = _bdf(api, dev)
            gpu['link_cap'] = _link_cap(api, dev)
            gpu['root_port'] = _root_port(api, dev)
            gpu['last_power_state'] = _last_power_state(api, dev)
        except (GpuError, OSError):
            errors.append('pci_topology_unavailable')
        gpus.append(gpu)
    return gpus


def _hid(api, errors):
    # Keep the VID:PID even when a HID collection is exclusively owned. A
    # descriptor match is a candidate only. Never send feature reports or bind.
    ids, candidates = set(), set()
    for path in api.paths():
        pid = re.search(r'#vid_1532&pid_([0-9a-f]{4})(?=[&#])', path, re.I)
        if not pid:
            continue
        product = int(pid[1], 16)
        if not product:
            continue
        ident = blade_models.format_device_id(blade_models.RAZER_VID, product)
        ids.add(ident)
        if product == blade_models.COOLING_PAD_PID or ident in candidates:
            continue
        try:
            handle = api.open(path, write=False)
            try:
                meta = api.metadata(handle)
            finally:
                api.close(handle)
        except OSError:
            if 'hid_descriptor_unavailable' not in errors:
                errors.append('hid_descriptor_unavailable')
            continue
        if (meta.get('vendor_id') == blade_models.RAZER_VID
                and meta.get('product_id') == product
                and meta.get('usage_page') == blade_models.BLADE_USAGE_PAGE
                and meta.get('usage') == blade_models.BLADE_USAGE
                and meta.get('feature_report_length') == blade_models.FEATURE_REPORT_LENGTH):
            candidates.add(ident)
    return sorted(ids), sorted(candidates)


def collect_devices():
    """Collect plain PCI IDs, root LinkCap fields and HID IDs. No NVML or rescan."""
    errors = []
    data = {'gpus': [], 'razer_hid': [], 'blade_hid_candidates': [], 'errors': errors}
    try:
        data['gpus'] = _gpus(WindowsDevices(), errors)
    except (GpuError, OSError, AttributeError):
        errors.append('display_inventory_unavailable')
    try:
        data['razer_hid'], data['blade_hid_candidates'] = _hid(_Native(), errors)
    except (OSError, AttributeError):
        errors.append('hid_inventory_unavailable')
    return data
