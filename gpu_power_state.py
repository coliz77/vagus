"""Read Windows' last reported device D-state; never change device power.

CM_DRP_DEVICE_POWER_DATA is 0x1F (SPDRP's corresponding value is 0x1E).
CM_POWER_DATA cannot distinguish D3hot from D3cold and is not a rail or
PCIe-link measurement.  No device/driver reinitialization is requested.
"""
import ctypes as C

U32 = C.c_uint32
CM_DRP_DEVICE_POWER_DATA = 0x1F
REG_BINARY = 3
STATES = {1: 'D0', 2: 'D1', 3: 'D2', 4: 'D3'}
LIMITATIONS = [
    '来自 Windows CM_POWER_DATA 的最近报告状态，可能滞后于硬件实际状态。',
    'D3 不区分 D3hot/D3cold；此读数不表示 PCIe 链路状态或物理电源轨。',
]


class PowerData(C.Structure):
    _fields_ = [('size', U32), ('most_recent', U32), ('capabilities', U32),
                ('d1_latency', U32), ('d2_latency', U32), ('d3_latency', U32),
                ('mapping', U32 * 7), ('deepest_system_wake', U32)]


class WindowsPowerData:
    def __init__(self):
        if C.sizeof(PowerData) != 56:
            raise RuntimeError('CM_POWER_DATA 结构长度不匹配。')
        self.cm = C.WinDLL('cfgmgr32', use_last_error=True)
        specs = {
            'CM_Locate_DevNodeW': [C.POINTER(U32), C.c_wchar_p, U32],
            'CM_Get_Device_IDW': [U32, C.c_wchar_p, U32, U32],
            'CM_Get_DevNode_Registry_PropertyW':
                [U32, U32, C.POINTER(U32), C.c_void_p, C.POINTER(U32), U32],
        }
        for name, args in specs.items():
            function = getattr(self.cm, name)
            function.argtypes, function.restype = args, U32

    @staticmethod
    def _check(code, action):
        if code:
            raise RuntimeError(f'{action}失败，CONFIGRET=0x{code:08X}。')

    def read(self, instance):
        dev = U32()
        self._check(self.cm.CM_Locate_DevNodeW(C.byref(dev), instance, 0), '定位电源状态设备')
        actual = C.create_unicode_buffer(1024)
        self._check(self.cm.CM_Get_Device_IDW(dev, actual, len(actual), 0), '核对电源状态设备')
        if actual.value.upper() != instance.upper():
            raise RuntimeError('设备实例已改变，未读取其电源属性。')
        value, size, kind = PowerData(), U32(C.sizeof(PowerData)), U32()
        self._check(self.cm.CM_Get_DevNode_Registry_PropertyW(
            dev, CM_DRP_DEVICE_POWER_DATA, C.byref(kind), C.byref(value), C.byref(size), 0),
            '读取设备电源属性')
        if kind.value != REG_BINARY or size.value != C.sizeof(PowerData) or value.size != C.sizeof(PowerData):
            raise RuntimeError('设备电源属性的类型或长度不匹配。')
        state = STATES.get(value.most_recent)
        result = {'known': state is not None, 'most_recent': state,
                  'most_recent_value': int(value.most_recent),
                  'capabilities': int(value.capabilities), 'd3cold_known': False}
        if state is None:
            result['error'] = 'Windows 尚未报告可解释的设备 D 状态。'
        return result


def snapshot(identity, pci_functions, reader=None):
    """Read only the confirmed GPP9 root and its supplied PCI function rows."""
    result = {'root': {'known': False, 'most_recent': None, 'd3cold_known': False},
              'functions': [], 'read_only': True, 'limitations': list(LIMITATIONS)}
    roots = identity.get('target_root') or []
    if identity.get('target_root_identity') != 'CONFIRMED' or len(roots) != 1:
        result['root']['error'] = 'GPP9 身份未确认，未读取设备电源属性。'
        return result
    root_id = roots[0].get('InstanceId')
    if not isinstance(root_id, str) or not root_id.upper().startswith('PCI\\') or '\0' in root_id:
        result['root']['error'] = 'GPP9 实例无效，未读取设备电源属性。'
        return result
    targets = [(root_id, 'GPP9 根端口')]
    seen = {root_id.upper()}
    for row in pci_functions:
        instance = row.get('instance_id')
        if (isinstance(instance, str) and instance.upper().startswith('PCI\\')
                and '\0' not in instance and instance.upper() not in seen):
            targets.append((instance, row.get('name') or instance))
            seen.add(instance.upper())
    api_error = None
    try:
        api = reader if reader is not None else WindowsPowerData()
    except Exception as exc:
        api, api_error = None, str(exc)
    for index, (instance, name) in enumerate(targets):
        row = {'instance_id': instance, 'name': name, 'known': False,
               'most_recent': None, 'd3cold_known': False}
        try:
            if api is None:
                raise RuntimeError(api_error or 'Windows 设备电源属性接口不可用。')
            row.update(api.read(instance))
        except Exception as exc:
            row['error'] = str(exc)
        if index == 0:
            result['root'] = row
        else:
            result['functions'].append(row)
    return result
