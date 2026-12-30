"""On-demand controls for curated optional Windows services; no resident worker."""
import ctypes as C
from ctypes import wintypes as W
from contextlib import contextmanager
import json
from pathlib import Path
import threading
import time

from cleanup_protection import is_protected


ROOT = Path(__file__).resolve().parent
BACKUP = ROOT / 'service_backups' / 'original.json'
FAN_OWNER_PATH = ROOT / 'fan_control' / 'owner.json'
FAN_SERVICE = 'Razer Game Manager Service 3'
LOCK = threading.RLock()
SERVICES = {
    'WSearch': ('文件内容索引', '停止后文件、邮件内容搜索可能变慢或不完整。'),
    'SysMain': ('应用预加载', '停止后常用应用的首次打开可能变慢。'),
    'DiagTrack': ('诊断数据收集', '停止后部分诊断数据收集和上传不可用。'),
    'RzActionSvc': ('Razer Central 服务', '停止后 Razer Central/Synapse 功能暂停；硬件 HID 控制可继续。'),
    'Razer Game Manager Service 3': ('Razer 游戏管理', '停止后 Razer 游戏配置和启动器集成不可用。'),
    'CortexLauncherService': ('Razer Cortex 启动器', '停止后 Cortex 游戏加速和启动器功能不可用。'),
    'RazerExperienceService': ('Razer Experience', '停止后 Razer 体验和推荐功能不可用。'),
    'Razer Chroma SDK Service': ('Razer Chroma SDK', '停止后 Chroma 灯效 SDK 不可用。'),
    'Razer Chroma SDK Server': ('Razer Chroma 服务端', '停止后 Chroma 灯效服务端不可用。'),
    'Razer Chroma SDK Diagnostic Service': ('Razer Chroma 诊断', '停止后 Chroma 诊断不可用。'),
    'Razer Chroma Stream Server': ('Razer Chroma 串流', '停止后 Chroma 串流不可用。'),
    'Razer Elevation Service': ('Razer 提权服务', '停止后 Synapse 提权功能不可用。'),
    'RGS': ('Razer 游戏服务更新器', '停止后 Razer 游戏服务更新不可用。'),
    'thx_rznb11_service': ('THX 空间音频', '停止后 THX 音效不可用；不建议日常停。'),
    'AMD Crash Defender Service': ('AMD 崩溃防护', '停止后驱动崩溃转储/恢复能力降低；不建议日常停。'),
    'AMD External Events Utility': ('AMD 外部事件', '停止后部分显示热键和事件可能不可用。'),
    'AUEPLauncher': ('AMD 用户体验数据上传', '停止后 AMD 遥测上传停止。'),
    'amdacphpdsvc': ('AMD 音频传感器', '停止后 AMD 音频传感功能不可用；不建议停。'),
    'AmdPpkgSvc': ('AMD 驱动配置包', '停止后驱动配置和更新可能受影响；不建议停。'),
    'NVDisplay.ContainerLocalSystem': ('NVIDIA 显示容器', '独显关闭时通常可停；独显显示和控制面板可能不可用。'),
    'NvContainerLocalSystem': ('NVIDIA 本地容器', '独显关闭时通常可停；NVIDIA 服务和控制面板不可用。'),
    'NvTelemetryContainer': ('NVIDIA 遥测', '停止后 NVIDIA 遥测上传停止。'),
    'FvSvc': ('NVIDIA FrameView', '停止后 FrameView 性能采集不可用。'),
    'InventorySvc': ('Windows 清单评估', '停止后兼容性评估和清单服务不可用。'),
    'RetailDemo': ('零售演示', '停止后零售演示模式不可用。'),
    'MapsBroker': ('离线地图', '停止后离线地图更新和管理不可用。'),
    'Spooler': ('打印后台', '停止后无法打印；没有打印机时可停。'),
    'XboxGipSvc': ('Xbox 配件管理', '停止后 Xbox 手柄和配件可能不可用。'),
    'XblAuthManager': ('Xbox Live 认证', '停止后 Xbox Live 登录不可用。'),
    'XblGameSave': ('Xbox 云存档', '停止后 Xbox 云存档不可用。'),
    'XboxNetApiSvc': ('Xbox 网络', '停止后 Xbox 网络功能不可用。'),
}
SERVICE_META = {
    'WSearch': {'category': '系统', 'recommended': False},
    'SysMain': {'category': '系统', 'recommended': False},
    'DiagTrack': {'category': '诊断', 'recommended': True},
    'RzActionSvc': {'category': 'Razer', 'recommended': True},
    'Razer Game Manager Service 3': {'category': 'Razer', 'recommended': True},
    'CortexLauncherService': {'category': 'Razer', 'recommended': True},
    'RazerExperienceService': {'category': 'Razer', 'recommended': True},
    'Razer Chroma SDK Service': {'category': 'Razer', 'recommended': True},
    'Razer Chroma SDK Server': {'category': 'Razer', 'recommended': True},
    'Razer Chroma SDK Diagnostic Service': {'category': 'Razer', 'recommended': True},
    'Razer Chroma Stream Server': {'category': 'Razer', 'recommended': True},
    'Razer Elevation Service': {'category': 'Razer', 'recommended': True},
    'RGS': {'category': 'Razer', 'recommended': True},
    'thx_rznb11_service': {'category': 'Razer', 'recommended': False},
    'AMD Crash Defender Service': {'category': 'AMD', 'recommended': False},
    'AMD External Events Utility': {'category': 'AMD', 'recommended': False},
    'AUEPLauncher': {'category': 'AMD', 'recommended': True},
    'amdacphpdsvc': {'category': 'AMD', 'recommended': False},
    'AmdPpkgSvc': {'category': 'AMD', 'recommended': False},
    'NVDisplay.ContainerLocalSystem': {'category': 'NVIDIA', 'recommended': False},
    'NvContainerLocalSystem': {'category': 'NVIDIA', 'recommended': False},
    'NvTelemetryContainer': {'category': 'NVIDIA', 'recommended': True},
    'FvSvc': {'category': 'NVIDIA', 'recommended': False},
    'InventorySvc': {'category': 'Windows', 'recommended': True},
    'RetailDemo': {'category': 'Windows', 'recommended': True},
    'MapsBroker': {'category': 'Windows', 'recommended': True},
    'Spooler': {'category': 'Windows', 'recommended': False},
    'XboxGipSvc': {'category': 'Xbox', 'recommended': True},
    'XblAuthManager': {'category': 'Xbox', 'recommended': True},
    'XblGameSave': {'category': 'Xbox', 'recommended': True},
    'XboxNetApiSvc': {'category': 'Xbox', 'recommended': True},
}


# Explicit recovery targets. Windows storage drivers also use an "nv" prefix.
# PnP handles the actual GPU driver separately.
NVIDIA_RECOVERY_START_TYPES = {
    'nvpcf': 3,
    'NVDisplay.ContainerLocalSystem': 2,
    'NvContainerLocalSystem': 2,
    'NvContainerNetworkService': 3,
    'NvTelemetryContainer': 3,
    'FvSvc': 3,
}
NVIDIA_RESTART_SERVICES = frozenset({
    'NVDisplay.ContainerLocalSystem', 'NvContainerLocalSystem',
    'NvContainerNetworkService', 'NvTelemetryContainer',
})


def nvidia_service_name(name):
    return next((item for item in NVIDIA_RECOVERY_START_TYPES
                 if isinstance(name, str) and item.casefold() == name.casefold()), None)


def recommended_names():
    return [name for name in SERVICES
            if not is_protected(name) and SERVICE_META.get(name, {}).get('recommended')]

STATES = {1: '已停止', 2: '正在启动', 3: '正在停止', 4: '运行中',
          5: '正在继续', 6: '正在暂停', 7: '已暂停'}
START_TYPES = {2: '自动', 3: '手动', 4: '禁用'}


class ServiceError(RuntimeError):
    pass


def _ensure_cleanup_allowed(name):
    if is_protected(name):
        raise ServiceError('NVIDIA Framework / FrameView 组件受保护，禁止后台清理停止或禁用。')


class _Status(C.Structure):
    _fields_ = [(key, W.DWORD) for key in (
        'type', 'state', 'accepted', 'win32_exit', 'service_exit',
        'checkpoint', 'wait_hint', 'pid', 'flags')]


class _Config(C.Structure):
    _fields_ = [('type', W.DWORD), ('start_type', W.DWORD), ('error', W.DWORD),
                ('binary', W.LPWSTR), ('group', W.LPWSTR), ('tag', W.DWORD),
                ('dependencies', W.LPWSTR), ('account', W.LPWSTR), ('display', W.LPWSTR)]


class _Native:
    def __init__(self):
        self.dll = C.WinDLL('advapi32', use_last_error=True)
        definitions = {
            'OpenSCManagerW': ([W.LPCWSTR, W.LPCWSTR, W.DWORD], W.HANDLE),
            'OpenServiceW': ([W.HANDLE, W.LPCWSTR, W.DWORD], W.HANDLE),
            'CloseServiceHandle': ([W.HANDLE], W.BOOL),
            'QueryServiceStatusEx': ([W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.POINTER(W.DWORD)], W.BOOL),
            'QueryServiceConfigW': ([W.HANDLE, C.c_void_p, W.DWORD, C.POINTER(W.DWORD)], W.BOOL),
            'ChangeServiceConfigW': ([W.HANDLE, W.DWORD, W.DWORD, W.DWORD,
                W.LPCWSTR, W.LPCWSTR, C.POINTER(W.DWORD), W.LPCWSTR,
                W.LPCWSTR, W.LPCWSTR, W.LPCWSTR], W.BOOL),
            'ControlService': ([W.HANDLE, W.DWORD, C.c_void_p], W.BOOL),
            'StartServiceW': ([W.HANDLE, W.DWORD, C.c_void_p], W.BOOL),
        }
        for name, (args, result) in definitions.items():
            fn = getattr(self.dll, name)
            fn.argtypes, fn.restype = args, result

    @staticmethod
    def _check(ok):
        if not ok:
            raise C.WinError(C.get_last_error())

    @contextmanager
    def _service(self, name, access, *, recovery=False):
        # Allow only explicit read/query rights for protected platform services.
        # Generic/maximum rights may grant writes even without SERVICE_STOP.
        readonly = 1 | 4 | 8 | 0x80 | 0x20000
        if recovery and (not nvidia_service_name(name) or access & ~(1 | 2 | 4 | 0x10)):
            raise ServiceError('无效的 NVIDIA 服务恢复权限。')
        if is_protected(name) and access & ~readonly and not recovery:
            _ensure_cleanup_allowed(name)
        manager = self.dll.OpenSCManagerW(None, None, 1)
        self._check(manager)
        service = None
        try:
            service = self.dll.OpenServiceW(manager, name, access)
            self._check(service)
            yield service
        finally:
            if service:
                self.dll.CloseServiceHandle(service)
            self.dll.CloseServiceHandle(manager)

    def _state(self, handle):
        status, needed = _Status(), W.DWORD()
        self._check(self.dll.QueryServiceStatusEx(handle, 0, C.byref(status), C.sizeof(status), C.byref(needed)))
        return status.state

    def get(self, name):
        with self._service(name, 1 | 4) as handle:
            needed = W.DWORD()
            ok = self.dll.QueryServiceConfigW(handle, None, 0, C.byref(needed))
            if ok or C.get_last_error() != 122 or not 1 <= needed.value <= 65536:
                raise ServiceError('无法取得服务配置长度。')
            buffer = C.create_string_buffer(needed.value)
            self._check(self.dll.QueryServiceConfigW(handle, buffer, len(buffer), C.byref(needed)))
            config = C.cast(buffer, C.POINTER(_Config)).contents
            return {'state': self._state(handle), 'start_type': config.start_type}

    def set_start(self, name, value):
        _ensure_cleanup_allowed(name)
        with self._service(name, 2) as handle:
            self._check(self.dll.ChangeServiceConfigW(handle, 0xffffffff, value,
                0xffffffff, None, None, None, None, None, None, None))

    def _wait(self, handle, target, *, timeout=8):
        deadline = time.monotonic() + timeout
        while self._state(handle) != target:
            if time.monotonic() >= deadline:
                raise ServiceError('服务状态等待超时；原状态备份已保留。')
            time.sleep(0.15)

    def stop(self, name):
        _ensure_cleanup_allowed(name)
        with self._service(name, 4 | 0x20) as handle:
            state = self._state(handle)
            if state == 1:
                return
            if state != 4:
                raise ServiceError('服务正在切换状态，请稍后重试。')
            status = _Status()
            self._check(self.dll.ControlService(handle, 1, C.byref(status)))
            self._wait(handle, 1)

    def start(self, name):
        with self._service(name, 4 | 0x10) as handle:
            state = self._state(handle)
            if state == 4:
                return
            if state != 1:
                raise ServiceError('服务正在切换状态，请稍后重试。')
            self._check(self.dll.StartServiceW(handle, 0, None))
            self._wait(handle, 4)

    def recover_nvidia(self, name, start_type, *, running=True):
        """Enable/start an explicit NVIDIA target; never grant STOP access."""
        name = nvidia_service_name(name)
        if (not name or type(start_type) is not int or start_type not in (2, 3)
                or type(running) is not bool):
            raise ServiceError('NVIDIA 服务恢复只允许自动或手动启动，不能停止或禁用。')
        before = self.get(name)
        if not running and before['state'] not in (1, 4):
            raise ServiceError('服务正在切换状态，请稍后重试恢复。')
        with self._service(name, 1 | 2 | 4 | 0x10, recovery=True) as handle:
            if before['start_type'] != start_type:
                self._check(self.dll.ChangeServiceConfigW(handle, 0xffffffff, start_type,
                    0xffffffff, None, None, None, None, None, None, None))
            if running:
                state = self._state(handle)
                if state == 3:
                    self._wait(handle, 1)
                    state = 1
                if state == 1:
                    self._check(self.dll.StartServiceW(handle, 0, None))
                elif state not in (2, 4):
                    raise ServiceError('服务正在切换状态，请稍后重试恢复。')
                self._wait(handle, 4, timeout=60 if name == 'FvSvc' else 15)
        after = self.get(name)
        if after != {'state': 4 if running else before['state'], 'start_type': start_type}:
            raise ServiceError('NVIDIA 服务恢复后读回不一致。')
        return {'before': before, 'after': after,
                'action': 'started' if running and before['state'] != 4 else 'already_running' if running else 'configured'}

    def restart_nvidia(self, name, start_type):
        """Explicit GPU recovery restart for NVIDIA user-mode containers only."""
        name = nvidia_service_name(name)
        if name not in NVIDIA_RESTART_SERVICES or type(start_type) is not int or start_type not in (2, 3):
            raise ServiceError('只允许重启已确认的 NVIDIA 用户态容器服务。')
        before = self.get(name)
        if before['state'] == 3:
            with self._service(name, 4) as handle:
                self._wait(handle, 1)
        elif before['state'] == 4:
            self.stop(name)
        elif before['state'] not in (1, 2):
            raise ServiceError('服务当前状态不支持重启，请稍后重试。')
        result = self.recover_nvidia(name, start_type)
        return {**result, 'before': before,
                'action': 'restarted' if before['state'] in (3, 4) else result['action']}


def _load(path):
    if not path.exists():
        return {'version': 1, 'services': {}}
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('version') != 1 or not isinstance(data.get('services'), dict):
        raise ServiceError('服务备份格式不正确，未执行任何服务操作。')
    for name, entry in data['services'].items():
        if ((name not in SERVICES and not nvidia_service_name(name)) or not isinstance(entry, dict)
                or entry.get('start_type') not in START_TYPES
                or entry.get('state') not in (1, 4)
                or entry.get('expected_start_type') not in START_TYPES):
            raise ServiceError('服务备份内容不正确，未执行任何服务操作。')
    return data


def fan_owner_managed(path=None):
    """True when the fan takeover owns the Game Manager service (corrupt record blocks edits)."""
    target = Path(path or FAN_OWNER_PATH)
    try:
        value = json.loads(target.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    if not isinstance(value, dict):
        return True
    if not value:
        return False
    return value.get('service') == FAN_SERVICE and value.get('original_state') in (1, 4)


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        import os
        os.fsync(stream.fileno())
    temporary.replace(path)


def snapshot(*, _api=None, _path=BACKUP):
    api, path = _api or _Native(), Path(_path)
    saved = _load(path)['services']
    fan_managed = fan_owner_managed()
    rows = []
    for name, (label, effect) in SERVICES.items():
        if is_protected(name):
            continue
        row = {'name': name, 'label': label, 'effect': effect, 'backed_up': name in saved,
               'fan_owned': name == FAN_SERVICE and fan_managed,
               **SERVICE_META.get(name, {'category': '其它', 'recommended': False})}
        try:
            row.update(api.get(name))
            row['available'] = True
        except Exception as error:
            row.update(available=False, error=str(error))
        rows.append(row)
    return {'services': rows, 'can_restore': bool(saved)}


def _restore_one(api, name, entry):
    if is_protected(name) and nvidia_service_name(name) and entry['start_type'] in (2, 3):
        # Legacy cleanup records may contain FrameView. Recovery may only
        # enable it, even though all cleanup/disable paths remain blocked.
        current = api.get(name)
        if (current['start_type'] not in (entry['start_type'], entry['expected_start_type'])
                or current['state'] not in (1, 4)
                or entry['state'] == 1 and current['state'] == 4):
            raise ServiceError('受保护服务的配置或状态已变化，保留现状和备份。')
        api.recover_nvidia(name, entry['start_type'], running=entry['state'] == 4)
        return
    _ensure_cleanup_allowed(name)
    current = api.get(name)
    # Prepared intent also covers a crash between changing StartType and saving feedback.
    allowed = {entry['start_type'], entry['expected_start_type']}
    if current['start_type'] not in allowed:
        raise ServiceError('启动类型已被其它程序修改，保留现状和备份。')
    if current['state'] not in (1, 4):
        raise ServiceError('服务正在切换状态，请稍后重试恢复。')
    if entry['state'] == 1 and current['state'] == 4:
        raise ServiceError('原来停止的服务现已运行，保留现状和备份。')
    if current['start_type'] != entry['start_type']:
        api.set_start(name, entry['start_type'])
    if entry['state'] == 4 and current['state'] == 1:
        api.start(name)
    check = api.get(name)
    if check['start_type'] != entry['start_type'] or (entry['state'] == 4 and check['state'] != 4):
        raise ServiceError('恢复后读回不一致，原状态备份已保留。')


def stop_selected(names, persistent=False, *, _api=None, _path=BACKUP):
    names = list(dict.fromkeys(names))
    for name in names:
        _ensure_cleanup_allowed(name)
    if not names or any(name not in SERVICES for name in names):
        raise ServiceError('请只选择列表中的服务。')
    if not isinstance(persistent, bool):
        raise ServiceError('无效的启动设置。')
    with LOCK:
        api, path = _api or _Native(), Path(_path)
        data, results = _load(path), []
        fan_owned = fan_owner_managed()
        for name in names:
            if name == FAN_SERVICE and fan_owned:
                results.append({'name': name, 'success': True, 'skipped': True,
                                'reason': '风扇接管中，已跳过'})
                continue
            entry, journaled = None, False
            previous = data['services'].get(name)
            try:
                current = api.get(name)
                if current['state'] not in (1, 4) or current['start_type'] not in START_TYPES:
                    raise ServiceError('当前服务状态不支持修改，请稍后重试。')
                if previous is None and current == {'state': 4, 'start_type': 4}:
                    raise ServiceError('服务已禁用但仍在运行，无法直接恢复该组合，未操作。')
                entry = data['services'].get(name)
                if entry and current['start_type'] != entry['expected_start_type']:
                    raise ServiceError('启动类型已变化，请先恢复原状态。')
                if entry is None:
                    entry = dict(current)
                entry = dict(entry, expected_start_type=4 if persistent else current['start_type'])
                data['services'][name] = entry
                _save(path, data)
                journaled = True
                if persistent and current['start_type'] != 4:
                    api.set_start(name, 4)
                api.stop(name)
                check = api.get(name)
                if check['state'] != 1 or check['start_type'] != entry['expected_start_type']:
                    raise ServiceError('操作后读回不一致。')
                results.append({'name': name, 'success': True})
            except Exception as error:
                rollback_error = None
                if not journaled:
                    if previous is None:
                        data['services'].pop(name, None)
                    else:
                        data['services'][name] = previous
                elif entry is not None and name in data['services']:
                    try:
                        rollback = dict(current, expected_start_type=entry['expected_start_type'])
                        _restore_one(api, name, rollback)
                        if previous is None:
                            data['services'].pop(name)
                        else:
                            data['services'][name] = previous
                        _save(path, data)
                    except Exception as rollback:
                        rollback_error = str(rollback)
                results.append({'name': name, 'success': False, 'error': str(error),
                                'restore_error': rollback_error})
        return {'results': results, 'success': all(row['success'] for row in results)}


def restore(*, _api=None, _path=BACKUP):
    return restore_selected(None, _api=_api, _path=_path)


def restore_selected(names=None, *, _api=None, _path=BACKUP):
    with LOCK:
        api, path = _api or _Native(), Path(_path)
        data, results = _load(path), []
        targets = list(data['services'].items())
        if names is not None:
            allow = set(names)
            targets = [(n, e) for n, e in targets if n in allow]
        fan_owned = fan_owner_managed()
        for name, entry in targets:
            if name == FAN_SERVICE and fan_owned:
                results.append({'name': name, 'success': True, 'skipped': True,
                                'reason': '风扇接管中，已跳过'})
                continue
            try:
                _restore_one(api, name, entry)
                del data['services'][name]
                _save(path, data)
                results.append({'name': name, 'success': True})
            except Exception as error:
                results.append({'name': name, 'success': False, 'error': str(error)})
        return {'results': results, 'success': all(row['success'] for row in results)}
