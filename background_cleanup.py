"""Curated background-process scan and cleanup for the current user session.

Only user-session, non-shell processes are listed. Service hosts (session 0)
belong to the service page and are never terminated here. Known shell, input,
audio, security, touchpad and this application are protected by name and by
the current-process/session checks.
"""
import copy
import ctypes as C
from ctypes import wintypes as W
import ntpath
import os
import threading
import time

from cleanup_protection import is_protected

try:
    import psutil
except Exception as exc:  # The service page remains usable without psutil.
    psutil = None
    _IMPORT_ERROR = str(exc)
else:
    _IMPORT_ERROR = None

KEEP = {
    'system', 'registry', 'smss', 'csrss', 'wininit', 'winlogon', 'services',
    'lsass', 'svchost', 'fontdrvhost', 'dwm', 'sihost', 'ctfmon', 'explorer',
    'textinputhost', 'shellexperiencehost', 'startmenuexperiencehost',
    'searchhost', 'searchapp', 'runtimebroker', 'dllhost', 'wmiprvse',
    'securityhealth', 'msmpeng', 'nissrv',
    'audiodg', 'rtkauduservice', 'ravcpl64', 'realtek', 'syntp', 'syntpenh',
    'elantech', 'elan', 'etd', 'touchpad', 'python', 'pythonw', 'so6110eco',
    'so6110', 'vagus', 'taskmgr', 'applicationframehost', 'lockapp', 'useroobebroker',
    'wudfhost', 'memory compression', 'memcompression', 'conhost', 'cmd',
    'powershell', 'pwsh', 'wsl', 'bash', 'windowsterminal', 'terminal',
    'code', 'msedge', 'msedgewebview2', 'chrome', 'firefox', 'copilot',
    'microsoftstart', 'crossdevice', 'defendersession', 'aimgr', 'chsime',
    'microsoft.visualstudio', 'textinput', 'windowsinternal', 'tabtip',
    'inputapp', 'taskhostw', 'backgroundtaskhost', 'smartscreen',
    'nahimic', 'sonicstudio', 'waves', 'dolby', 'thx', 'dts',
    'searchprotocolhost', 'searchfilterhost', 'searchindexer', 'shellhost',
    'openconsole', 'kilo',
}

RULES = (
    ('Razer', ('razer', 'rzaction', 'rzdevice', 'synapse', 'chroma', 'cortex')),
    ('AMD', ('radeon', 'amdow', 'amdrss', 'amdfend', 'amdacphp', 'amdpkg',
             'auep', 'atie', 'cnext', 'amdlog')),
    ('NVIDIA', ('nvidia', 'nvcontainer', 'nvdisplay', 'nvtelemetry', 'geforce',
                'nvsp', 'nvoverlay')),
    ('Xbox', ('gamebar', 'xbox', 'gamingservices')),
    ('启动器/常驻', ('steam', 'epicgames', 'battle.net', 'battlenet', 'ubisoft',
                    'eaapp', 'origin', 'gog', 'riotclient', 'onedrive', 'teams',
                    'ms-teams', 'discord', 'spotify', 'adobe', 'ccxprocess',
                    'dropbox', 'megasync')),
)
RECOMMENDED_CATEGORIES = {'Razer', 'AMD', 'Xbox'}
RAZER_TARGET_NAMES = frozenset({
    'razercentral.exe', 'razersynapse.exe', 'razersynapse3.exe', 'rzaction.exe',
    'rzsdkserver.exe', 'rzchromasdk.exe', 'chromastudio.exe', 'razercortex.exe',
    'cortexlauncher.exe', 'cortexlauncherservice.exe', 'razercortexlauncher.exe',
    'razerexperienceservice.exe', 'gamemanagerservice3.exe', 'razerelevation.exe',
    'razerservice.exe', 'razerchromaservice.exe', 'razerappengine.exe',
})
_SCAN_LOCK = threading.Lock()
_last_scan = {'id': 0, 'rows': {}}
_scan_counter = 0


def _razer_dirs():
    dirs = []
    for key in ('ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432'):
        base = os.environ.get(key)
        if base:
            dirs.append(ntpath.normcase(ntpath.join(base, 'Razer')))
    local = os.environ.get('LOCALAPPDATA')
    if local:
        dirs.append(ntpath.normcase(ntpath.join(local, 'Razer')))
    return tuple(dict.fromkeys(dirs))


def is_confirmed_razer(name, exe, dirs=None):
    base = str(name or ntpath.basename(str(exe or ''))).strip().lower()
    if base not in RAZER_TARGET_NAMES:
        return False
    path = ntpath.normcase(ntpath.normpath(os.path.expandvars(str(exe or ''))))
    if not path or not ntpath.isabs(path):
        return False
    allowed = _razer_dirs() if dirs is None else tuple(
        ntpath.normcase(ntpath.normpath(os.path.expandvars(str(d)))) for d in dirs)
    return any(path == d or path.startswith(d.rstrip('\\') + '\\') for d in allowed)


def _visible_pids():
    user32 = C.WinDLL('user32', use_last_error=True)
    callback_type = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, W.LPARAM]
    user32.EnumWindows.restype = W.BOOL
    user32.IsWindowVisible.argtypes = [W.HWND]
    user32.IsWindowVisible.restype = W.BOOL
    user32.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    user32.GetWindowThreadProcessId.restype = W.DWORD
    result = set()

    @callback_type
    def visit(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = W.DWORD()
        user32.GetWindowThreadProcessId(hwnd, C.byref(pid))
        if pid.value:
            result.add(pid.value)
        return True

    user32.EnumWindows(visit, 0)
    return result


def _session(pid):
    value = W.DWORD()
    kernel32 = C.WinDLL('kernel32', use_last_error=True)
    kernel32.ProcessIdToSessionId.argtypes = [W.DWORD, C.POINTER(W.DWORD)]
    kernel32.ProcessIdToSessionId.restype = W.BOOL
    if not kernel32.ProcessIdToSessionId(pid, C.byref(value)):
        return None
    return value.value


def _category(name, path=''):
    text = (str(name) + ' ' + str(path or '')).lower()
    for label, tokens in RULES:
        if any(token in text for token in tokens):
            return label
    return None


def _kept(name, path=''):
    if is_protected(name, path):
        return True
    lower = str(name).lower()
    return any(lower == item or lower.startswith(item) for item in KEEP)


def scan():
    global _scan_counter
    if psutil is None:
        return {'processes': [], 'recommended': [], 'error': 'psutil 不可用：' + str(_IMPORT_ERROR)}
    current, session, visible = os.getpid(), _session(os.getpid()), _visible_pids()
    rows = []
    for process in psutil.process_iter(['pid', 'name', 'exe', 'create_time', 'memory_info']):
        info = process.info
        pid = info.get('pid')
        name = (info.get('name') or '').strip()
        if type(pid) is not int or pid <= 4 or pid == current or not name:
            continue
        if _kept(name, info.get('exe')) or _session(pid) != session:
            continue
        category = _category(name, info.get('exe'))
        shown = pid in visible
        if category is None:
            if shown or len(rows) >= 60:
                continue
            category = '其它'
        exact_target = is_confirmed_razer(name, info.get('exe'))
        identity_complete = bool(info.get('exe')) and isinstance(info.get('create_time'), (int, float))
        recommended = (category in RECOMMENDED_CATEGORIES and not shown
                       and identity_complete
                       and (category != 'Razer' or exact_target))
        mem = info.get('memory_info')
        memory_mb = round((mem.rss if mem is not None else 0) / 1048576, 1)
        rows.append({
            'pid': pid, 'name': name, 'exe': info.get('exe') or '',
            'create_time': info.get('create_time'), 'category': category,
            'memory_mb': memory_mb,
            'recommended': recommended, 'visible': shown,
            'exact_target': exact_target, 'identity_complete': identity_complete,
            'note': '推荐 · 无窗口' if recommended else '有窗口' if shown else '后台',
        })
    rows.sort(key=lambda row: (not row['recommended'], -row.get('memory_mb', 0),
                               row['category'], row['name'].lower(), row['pid']))
    with _SCAN_LOCK:
        _scan_counter += 1
        scan_id = _scan_counter
        _last_scan.clear()
        _last_scan.update(id=scan_id, rows={row['pid']: copy.deepcopy(row) for row in rows})
    return {'processes': rows, 'recommended': [row for row in rows if row['recommended']],
            'session': session, 'scan_id': scan_id, 'error': None}


def stop(rows, *, exact=False):
    if psutil is None:
        raise RuntimeError('psutil 不可用：' + str(_IMPORT_ERROR))
    current, session = os.getpid(), _session(os.getpid())
    visible = None
    if exact:
        try:
            visible = _visible_pids()
        except Exception as exc:
            raise RuntimeError('无法核对窗口状态，未自动清理：' + str(exc)) from exc
    results = []
    for row in rows:
        pid, name = row.get('pid'), row.get('name')
        created = row.get('create_time')
        if type(pid) is not int or pid <= 4 or pid == current or not name:
            continue
        if not isinstance(created, (int, float)) or not row.get('exe'):
            results.append({'name': name, 'pid': pid, 'success': False, 'skipped': True,
                            'error': '身份信息不完整，未结束。'})
            continue
        if _kept(name, row.get('exe')) or _session(pid) != session:
            results.append({'name': name, 'pid': pid, 'success': False,
                            'error': '受保护或不在当前用户会话。'})
            continue
        try:
            process = psutil.Process(pid)
            if abs(process.create_time() - created) > 0.01:
                results.append({'name': name, 'pid': pid, 'success': False, 'skipped': True,
                                'error': '进程身份已变化，未结束。'})
                continue
            actual_name = process.name() or ''
            actual_exe = process.exe() or ''
            if (actual_name.lower() != name.lower()
                    or ntpath.normcase(actual_exe) != ntpath.normcase(str(row.get('exe') or ''))):
                results.append({'name': name, 'pid': pid, 'success': False, 'skipped': True,
                                'error': '进程身份已变化，未结束。'})
                continue
            if _kept(actual_name, actual_exe):
                results.append({'name': name, 'pid': pid, 'success': False,
                                'error': '受保护的平台组件，未结束。'})
                continue
            if exact:
                if pid in visible:
                    results.append({'name': name, 'pid': pid, 'success': False, 'skipped': True,
                                    'error': '已出现可见窗口，未自动结束。'})
                    continue
                if not is_confirmed_razer(actual_name, actual_exe):
                    results.append({'name': name, 'pid': pid, 'success': False, 'skipped': True,
                                    'error': '非已确认的伴随程序，未自动结束。'})
                    continue
            process.terminate()
            try:
                process.wait(1.5)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(1.0)
            alive = process.is_running()
            results.append({'name': name, 'pid': pid, 'success': not alive,
                            'error': None if not alive else '结束后仍存在。'})
        except psutil.NoSuchProcess:
            results.append({'name': name, 'pid': pid, 'success': False, 'skipped': True,
                            'error': '进程已退出。'})
        except Exception as exc:
            results.append({'name': name, 'pid': pid, 'success': False, 'error': str(exc)})
    success = sum(1 for row in results if row['success'])
    skipped = [row for row in results if row.get('skipped')]
    failures = [row for row in results if not row['success'] and not row.get('skipped')]
    summary = f'已结束 {success} 个进程。'
    if skipped:
        summary += f' 跳过 {len(skipped)} 个。'
    if failures:
        summary += ' 未完成：' + '；'.join(
            f'{row["name"]} (PID {row["pid"]})：{row["error"]}' for row in failures[:8])
    return {'summary': summary, 'results': results, 'success': success,
            'skipped': len(skipped), 'failed': len(failures)}


def stop_processes(scan_id, pids, *, exact=False):
    if psutil is None:
        raise RuntimeError('psutil 不可用：' + str(_IMPORT_ERROR))
    wanted = {int(p) for p in pids}
    with _SCAN_LOCK:
        if scan_id != _last_scan['id']:
            raise RuntimeError('扫描结果已过期，请刷新进程列表后重试。')
        rows = [copy.deepcopy(_last_scan['rows'][pid]) for pid in wanted if pid in _last_scan['rows']]
    return stop(rows, exact=exact)
