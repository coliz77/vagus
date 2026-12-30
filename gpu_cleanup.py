"""Confirmed dGPU process cleanup; services use SCM stop, never TerminateProcess.

Held process handles prevent PID reuse between preview and confirmation.
TerminateProcess is asynchronous; success requires a signaled process handle.
https://learn.microsoft.com/windows/win32/api/processthreadsapi/nf-processthreadsapi-terminateprocess
"""
import ctypes as C
from ctypes import wintypes as W
import ntpath
import os
import time

import gpu_activity
from cleanup_protection import is_protected


# Advice only. Executable names and window visibility never grant termination.
APP_WARNINGS = {
    'clash-verge.exe': '关闭可能仅缩到托盘；强制结束会断网。',
    'v2rayn.exe': '关闭可能仅缩到托盘；强制结束会断开代理。',
    'radeonsoftware.exe': '可能驻留后台；需要时可强制结束。',
    'amdrssrcext.exe': 'AMD 录屏/叠加后台组件，无窗口；强制结束会中断 AMD 叠加或录制。',
    'amdrsserv.exe': 'AMD 录屏/叠加宿主；强制结束会关闭 AMD 叠加与录制。',
}


def set_gpu_power_saving(executable):
    import gpu_preferences
    return gpu_preferences.set_power_saving(executable)


def restore_transient_preferences(preferences):
    keys = []
    for entry in preferences or []:
        if isinstance(entry, dict) and entry.get('shared') and entry.get('changed') and entry.get('exe'):
            key = entry['exe']
            if ntpath.normcase(key) not in {ntpath.normcase(k) for k in keys}:
                keys.append(key)
    if not keys:
        return []
    try:
        import gpu_preferences
    except Exception as exc:
        return [str(exc)]
    errors = []
    for key in keys:
        try:
            result = gpu_preferences.restore(keys=[key])
            if result.get('conflicts', 0):
                errors.append(result.get('summary') or (ntpath.basename(key) + '：图形偏好未完全恢复'))
        except Exception as exc:
            errors.append(str(exc))
    return errors

SHELL_AND_CORE_PROTECTED = frozenset({
    'dwm.exe', 'csrss.exe', 'explorer.exe', 'sihost.exe', 'shellhost.exe',
    'wininit.exe', 'winlogon.exe', 'services.exe', 'lsass.exe', 'smss.exe',
    'fontdrvhost.exe', 'ctfmon.exe', 'svchost.exe', 'wudfhost.exe',
    'runtimebroker.exe', 'dllhost.exe', 'applicationframehost.exe',
    'shellexperiencehost.exe', 'startmenuexperiencehost.exe',
    'searchhost.exe', 'searchapp.exe', 'textinputhost.exe', 'lockapp.exe',
    'systemsettings.exe', 'securityhealthsystray.exe', 'smartscreen.exe',
    'crossdeviceresume.exe', 'clicktodo.exe', 'aixhost.exe', 'useroobebroker.exe',
})
CLOSEABLE_WINDOWS_TOOLS = frozenset({
    'taskmgr.exe', 'perfmon.exe', 'resmon.exe', 'dxdiag.exe',
})
NVIDIA_CONTAINER_BY_EXE = {
    'nvdisplay.container.exe': 'NVDisplay.ContainerLocalSystem',
    'nvcontainer.exe': 'NvContainerLocalSystem',
}


class Windows:
    def __init__(self, include_system=False):
        self.include_system = include_system
        self.rights = {}
        self.identities = {}
        self.service_handles = {}
        self.audio_recycle_handles = set()
        self.services = None
        self.service_pids = {}
        self.service_by_name = {}
        if include_system:
            import gpu_services
            self.services = gpu_services.Controller()
            self.service_pids = self.services.running()
            for spid, items in self.service_pids.items():
                for item in items:
                    self.service_by_name[str(item.get('name') or '').casefold()] = (item['name'], spid, item)
        self.k = C.WinDLL('kernel32', use_last_error=True)
        signatures = {
            'OpenProcess': ([W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
            'CloseHandle': ([W.HANDLE], W.BOOL),
            'QueryFullProcessImageNameW': ([W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)], W.BOOL),
            'IsProcessCritical': ([W.HANDLE, C.POINTER(W.BOOL)], W.BOOL),
            'ProcessIdToSessionId': ([W.DWORD, C.POINTER(W.DWORD)], W.BOOL),
            'WaitForSingleObject': ([W.HANDLE, W.DWORD], W.DWORD),
            'TerminateProcess': ([W.HANDLE, W.UINT], W.BOOL),
            'GetProcessId': ([W.HANDLE], W.DWORD),
            'GetProcessTimes': ([W.HANDLE] + [C.POINTER(W.FILETIME)] * 4, W.BOOL),
            'GetWindowsDirectoryW': ([W.LPWSTR, W.UINT], W.UINT),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(self.k, name)
            fn.argtypes, fn.restype = args, result
        buf = C.create_unicode_buffer(32768)
        length = self.k.GetWindowsDirectoryW(buf, len(buf))
        if not 0 < length < len(buf):
            raise OSError('无法识别系统目录。')
        self.windows = ntpath.normcase(buf.value).rstrip('\\') + '\\'
        self.session = self.session_of(os.getpid())

    def has_visible_window(self, pid):
        """Return True when the process owns a visible top-level window."""
        if not isinstance(pid, int) or pid <= 4:
            return False
        user = C.WinDLL('user32', use_last_error=True)
        callback_type = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        user.EnumWindows.argtypes, user.EnumWindows.restype = [callback_type, W.LPARAM], W.BOOL
        user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
        user.GetWindowThreadProcessId.restype = W.DWORD
        user.IsWindowVisible.argtypes, user.IsWindowVisible.restype = [W.HWND], W.BOOL
        found = []

        @callback_type
        def visit(window, unused):
            owner = W.DWORD()
            user.GetWindowThreadProcessId(window, C.byref(owner))
            if owner.value == pid and user.IsWindowVisible(window):
                found.append(window)
                return False
            return True

        enumerated = user.EnumWindows(visit, 0)
        if found:
            return True
        return not bool(enumerated)

    @staticmethod
    def is_suspended(pid):
        import psutil
        try:
            return psutil.Process(pid).status() == psutil.STATUS_STOPPED
        except (psutil.Error, OSError):
            return False  # Unknown status: try an ordinary close.

    def request_close_many(self, handles):
        """Post WM_CLOSE to visible top-level windows for multiple handles in one EnumWindows pass."""
        sent_by_handle = {}
        errors_by_handle = {}
        pid_to_handles = {}
        for handle in handles:
            if (handle in self.service_handles or handle in self.audio_recycle_handles
                    or self.is_exited(handle)):
                sent_by_handle[handle] = 0
                continue
            try:
                critical = W.BOOL()
                if not self.k.IsProcessCritical(handle, C.byref(critical)) or critical.value:
                    raise ValueError('关键进程检查未通过')
                pid = self.k.GetProcessId(handle)
                if not pid or pid <= 4 or pid == os.getpid():
                    raise ValueError('进程身份已失效，未发送关闭消息。')
                sent_by_handle[handle] = 0
                pid_to_handles.setdefault(pid, []).append(handle)
            except Exception as exc:
                errors_by_handle[handle] = exc
        if not pid_to_handles:
            return sent_by_handle, errors_by_handle
        user = C.WinDLL('user32', use_last_error=True)
        callback_type = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        user.EnumWindows.argtypes, user.EnumWindows.restype = [callback_type, W.LPARAM], W.BOOL
        user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
        user.GetWindowThreadProcessId.restype = W.DWORD
        user.IsWindowVisible.argtypes, user.IsWindowVisible.restype = [W.HWND], W.BOOL
        user.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
        user.PostMessageW.restype = W.BOOL
        post_errors = {}

        @callback_type
        def visit(window, unused):
            owner = W.DWORD()
            user.GetWindowThreadProcessId(window, C.byref(owner))
            matched = pid_to_handles.get(owner.value)
            # Skip hidden tray/message/GPU-helper windows that ignore WM_CLOSE.
            if matched and user.IsWindowVisible(window):
                current_owner = W.DWORD()
                user.GetWindowThreadProcessId(window, C.byref(current_owner))
                if current_owner.value != owner.value:
                    return True
                if user.PostMessageW(window, 0x0010, 0, 0):  # WM_CLOSE
                    for h in matched:
                        sent_by_handle[h] = sent_by_handle.get(h, 0) + 1
                else:
                    err_code = C.get_last_error()
                    for h in matched:
                        post_errors.setdefault(h, err_code)
            return True

        if not user.EnumWindows(visit, 0):
            enum_err = C.WinError(C.get_last_error())
            for hs in pid_to_handles.values():
                for h in hs:
                    errors_by_handle.setdefault(h, enum_err)
            return sent_by_handle, errors_by_handle
        for h, err_code in post_errors.items():
            if not sent_by_handle.get(h):
                errors_by_handle.setdefault(h, C.WinError(err_code))
        return sent_by_handle, errors_by_handle

    def request_close(self, handle):
        """Ask an application's own windows to close; service hosts use SCM."""
        sent_map, err_map = self.request_close_many([handle])
        if handle in err_map:
            raise err_map[handle]
        return sent_map.get(handle, 0)

    def wait_graceful(self, handles, timeout=1.5):
        """Wait once for all requested closes, rather than waiting per PID."""
        deadline = time.monotonic() + timeout
        pending = set(handles)
        while pending:
            pending = {handle for handle in pending if not self.is_exited(handle)}
            if not pending or time.monotonic() >= deadline:
                return
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))

    def kind_of(self, handle):
        if handle in self.audio_recycle_handles:
            return 'audio', None
        if handle in self.service_handles:
            return 'service', self.service_handles[handle][0]
        return 'app', None

    def is_exited(self, handle):
        if handle in self.service_handles or handle in self.audio_recycle_handles:
            return False
        if self.rights[handle]['can_wait']:
            result = self.k.WaitForSingleObject(handle, 0)
            if result not in (0, 258):  # WAIT_OBJECT_0 / WAIT_TIMEOUT
                raise C.WinError(C.get_last_error())
            return result == 0
        import psutil
        pid, created, _ = self.identities[handle]
        try:
            return abs(psutil.Process(pid).create_time() - created) > 0.00001
        except psutil.NoSuchProcess:
            return True

    def _identity(self, handle):
        times = [W.FILETIME() for _ in range(4)]
        if not self.k.GetProcessTimes(handle, *(C.byref(t) for t in times)):
            raise C.WinError(C.get_last_error())
        ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        size = W.DWORD(32768)
        path = C.create_unicode_buffer(size.value)
        if not self.k.QueryFullProcessImageNameW(handle, 0, path, C.byref(size)):
            raise C.WinError(C.get_last_error())
        return self.k.GetProcessId(handle), (ticks - 116444736000000000) / 1e7, path.value

    def verify(self, handle, host):
        import psutil
        pid, created, path = self._identity(handle)
        critical = W.BOOL()
        if (pid != host['pid'] or abs(created - host['created']) > 0.00001
                or ntpath.normcase(path) != ntpath.normcase(host['exe'])
                or self.session_of(pid) != self.session or self.is_exited(handle)
                or not self.k.IsProcessCritical(handle, C.byref(critical)) or critical.value
                or is_protected(path)):
            raise ValueError('应用身份已变化，请重新检查占用。')
        user = psutil.Process(pid).username()
        if not user or user.casefold() != psutil.Process().username().casefold():
            raise ValueError('其他用户的进程，已保护。')

    def terminate_many(self, handles, timeout=2.0, op_id=None):
        """Terminate ordinary process handles in parallel and wait once."""
        statuses = {}
        waiting = []
        for handle in handles:
            try:
                if (self.kind_of(handle)[0] != 'app' or not self.rights[handle]['can_terminate']
                        or not self.rights[handle]['can_wait']):
                    raise ValueError('没有结束该应用的权限。')
                if self.is_exited(handle):
                    statuses[handle] = ('已自行退出', False)
                    continue
                critical = W.BOOL()
                if not self.k.IsProcessCritical(handle, C.byref(critical)) or critical.value:
                    raise ValueError('关键进程检查未通过')
                if not self.k.TerminateProcess(handle, 1):
                    raise C.WinError(C.get_last_error())
                waiting.append(handle)
            except Exception as exc:
                statuses[handle] = ('未完成：' + str(exc), False)
        if waiting:
            self.wait_graceful(waiting, timeout=timeout)
            for handle in waiting:
                if self.k.WaitForSingleObject(handle, 0) == 0:
                    statuses[handle] = ('已结束', True)
                else:
                    statuses[handle] = ('未完成：已请求结束，但尚未确认退出', True)
        return statuses

    def session_of(self, pid):
        value = W.DWORD()
        if not self.k.ProcessIdToSessionId(pid, C.byref(value)):
            raise C.WinError(C.get_last_error())
        return value.value

    def open(self, pid):
        if type(pid) is not int or pid <= 4 or pid == os.getpid():
            raise ValueError('系统进程或 Vagus 自身，已保护。')
        services = self.service_pids.get(pid, [])
        service = None
        service_pid = pid
        if services:
            if (len(services) != 1 or services[0]['type'] & 0x30 != 0x10 or
                    services[0]['state'] != 4 or not services[0]['accepted'] & 1):
                raise ValueError('共享服务宿主或不接受停止请求，不能按进程结束。')
            service = services[0]['name']
        for access in ([0x101000] if service else [0x101001, 0x101000, 0x1000]):
            handle = self.k.OpenProcess(access, False, pid)
            if handle or C.get_last_error() != 5:
                break
        if not handle:
            raise C.WinError(C.get_last_error())
        try:
            critical = W.BOOL()
            if not self.k.IsProcessCritical(handle, C.byref(critical)) or critical.value:
                raise ValueError('关键进程或无法确认关键状态，已保护。')
            self.rights[handle] = {'can_wait': bool(access & 0x100000),
                                   'can_terminate': bool(access & 1)}
            self.identities[handle] = self._identity(handle)
            if self.identities[handle][0] != pid:
                raise ValueError('进程身份不一致。')
            path = self.identities[handle][2]
            norm_path = ntpath.normcase(path)
            base_name = ntpath.basename(norm_path)
            if is_protected(service or '', base_name, path):
                raise ValueError('受保护的 NVIDIA 平台或 FrameView 组件，已保护。')
            # Map NVIDIA child containers (e.g. Session 1 NVDisplay.Container.exe) to SCM service.
            if not service and self.include_system and base_name in NVIDIA_CONTAINER_BY_EXE:
                mapped = self.service_by_name.get(NVIDIA_CONTAINER_BY_EXE[base_name].casefold())
                if mapped and mapped[2]['state'] == 4 and mapped[2]['accepted'] & 1:
                    service, service_pid = mapped[0], mapped[1]
            # Map Session 0 Windows Audio Graph Isolation (audiodg.exe) to clean Audiosrv recycle.
            session = self.session_of(pid)
            if (not service and self.include_system and session == 0
                    and norm_path == self.windows + r'system32\audiodg.exe'):
                self.audio_recycle_handles.add(handle)
                return handle, path + ' [重启音频服务释放独显音频句柄：Audiosrv]'
            if not service and (session != self.session or self.session == 0):
                raise ValueError('后台服务或其他登录会话，已保护。')
            # Never terminate Windows desktop shell or core session hosts, even in include_system mode!
            if not service and norm_path.startswith(self.windows):
                if (base_name in SHELL_AND_CORE_PROTECTED
                        or norm_path.startswith(self.windows + 'systemapps\\')):
                    raise ValueError('Windows 桌面与系统显示组件，由系统平滑迁移，不强制结束进程。')
                if not self.include_system or base_name not in CLOSEABLE_WINDOWS_TOOLS:
                    raise ValueError('Windows 系统组件，已保护。')
            if service:
                self.service_handles[handle] = (service, service_pid)
            suffix = (f' [停止服务：{service}]' if service else
                      ' [关闭诊断工具释放监控句柄]' if base_name == 'taskmgr.exe' else '')
            return handle, path + suffix
        except Exception:
            self.close(handle)
            raise

    def close(self, handle):
        self.rights.pop(handle, None)
        self.identities.pop(handle, None)
        self.service_handles.pop(handle, None)
        self.audio_recycle_handles.discard(handle)
        self.k.CloseHandle(handle)

    def terminate(self, handle, op_id=None):
        if self.is_exited(handle):
            return '已自行退出'
        critical = W.BOOL()
        if not self.k.IsProcessCritical(handle, C.byref(critical)) or critical.value:
            raise ValueError('关键进程检查未通过')
        if handle in self.audio_recycle_handles:
            import gpu_services
            gpu_services.recycle_audio_graph(self.services)
            return '已重启 Windows 音频服务释放句柄'
        if handle in self.service_handles:
            name, pid = self.service_handles[handle]
            try:
                return self.services.stop_exact(name, pid, op_id=op_id)
            except ValueError:
                # Another child of the same container service may already have stopped it.
                if self.services.get(name).get('state') == 1:
                    return '服务已停止（可恢复）'
                raise
        raise ValueError('普通应用只能按确认名单批量结束。')


def rows(snapshot, luid):
    activity = snapshot.get('activity') or {}
    if (snapshot.get('nvidia_state') != 'enabled' or not luid or
            snapshot.get('nvidia_adapter_luid') != luid or activity.get('known') is not True):
        raise ValueError('独显身份或占用读数未确认，请重新检查。')
    target = gpu_activity.normalize_luid(luid)
    system_display = {row.get('pid') for row in snapshot.get('system_display_processes', [])
                      if row.get('identity_confirmed') is True and row.get('system_display_context') is True}
    return {row['pid']: row for row in activity.get('processes', [])
            if row.get('pid') != 4 and row.get('pid') not in system_display and row.get('luid') == target and
            (row.get('dedicated_bytes', 0) or row.get('shared_bytes', 0))}


def inspect_process(pid, cache, native):
    if pid not in cache:
        import psutil
        try:
            p = psutil.Process(pid)
            with p.oneshot():
                exe, created, parent = p.exe(), p.create_time(), p.ppid()
                session = native.session_of(pid)
                base = ntpath.basename(exe).lower()
                protected = (ntpath.normcase(exe).startswith(native.windows)
                             or base in SHELL_AND_CORE_PROTECTED or is_protected(exe))
                role = '' if protected else next(
                    (s[7:] for s in p.cmdline() if s.startswith('--type=')), '')
                if not created or not ntpath.isabs(exe):
                    raise ValueError('进程身份不完整。')
                cache[pid] = dict(pid=pid, ppid=parent, exe=exe, created=created,
                                  role=role, session=session, protected=protected)
        except (psutil.Error, OSError, ValueError):
            cache[pid] = None
    return cache[pid]


def resolve_owner(pid, read, session, ui_tree_pids, all_self_pids):
    seen = set()
    for _ in range(6):
        if pid <= 4 or pid in seen:
            break
        seen.add(pid)
        p = read(pid)
        if not p or p['session'] != session:
            break
        if pid in ui_tree_pids:
            return 'self_ui', p
        if pid in all_self_pids or p['protected']:
            return 'protected', p
        exe = ntpath.normcase(p['exe'])
        webview = ntpath.basename(exe) == 'msedgewebview2.exe'
        if not webview and not p['role']:
            return 'app', p
        if p['role'] not in ('', 'gpu-process', 'renderer', 'utility'):
            break
        parent = read(p['ppid'])
        if not parent or parent['created'] > p['created']:
            break
        if not webview and ntpath.normcase(parent['exe']) != exe:
            # Only cross a known helper boundary, never climb to a launcher.
            if not (ntpath.basename(exe) == 'steamwebhelper.exe'
                    and ntpath.basename(parent['exe']).lower() == 'steam.exe'
                    and exe.startswith(ntpath.dirname(ntpath.normcase(parent['exe'])) + '\\')):
                break
        pid = parent['pid']
    return 'unknown', None


def validate_choices(items, choices):
    keys = {'close_ids', 'force_ids', 'restart_ids'}
    if (not isinstance(choices, dict) or set(choices) != keys
            or any(not isinstance(v, list) or any(type(x) is not str for x in v)
                   for v in choices.values())):
        raise ValueError('关闭授权格式无效，请重新预览。')
    apps = {i['id']: i for i in items if i['kind'] == 'app'}
    close, force, restart = (set(choices[k]) for k in ('close_ids', 'force_ids', 'restart_ids'))
    if (not close <= apps.keys() or not (force | restart) <= close
            or any(not apps[i].get('can_force') for i in force)
            or any(not apps[i].get('can_restart') for i in restart)):
        raise ValueError('名单包含未授权的应用或操作，请重新确认。')
    return close, force


def _identity(p):
    return p['pid'], p['created'], ntpath.normcase(p['exe'])


class Plan:
    def __init__(self, backend, native=None, include_system=False, *, record=None, self_tree=None, approved_services=None):
        self.backend = backend
        self.self_tree = self_tree or (lambda: (set(), {os.getpid()}))
        self.approved_services = approved_services
        self.targets, self.skipped = [], []
        self.live_groups = {}
        self.record = record if record is not None else backend.snapshot()
        self.luid = self.record.get('nvidia_adapter_luid')
        # An empty preview cannot authorize later arrivals. Skip the SCM
        # enumeration on this common path and let check() reject new owners.
        self.native = native or Windows(include_system=include_system and bool(rows(self.record, self.luid)))
        self.system_contexts = list(self.record.get('system_display_processes') or [])
        self.closed = False
        try:
            for item in self.group(self.record).values():
                self.targets.append(item)
                if item['kind'] in ('protected', 'unknown', 'self_ui'):
                    continue
                try:
                    h, path = self.native.open(item['pid'])
                    item.update(handle=h, path=path)
                    kind, service = self.native.kind_of(h)
                    if kind != item['kind'] or service != item.get('service_name'):
                        raise ValueError('服务身份已变化。')
                    if kind == 'app':
                        self.native.verify(h, item['host'])
                        if self._pin_gpu_children(item):
                            continue
                        item['can_force'] = self._can_force(item)
                        item['reason'] = self._app_hint(item)
                except Exception as exc:
                    item.update(kind='protected', reason=str(exc), action='keep', close=False)
        except Exception:
            self.close()
            raise

    def _can_force(self, item):
        # Called only for a verified, pinned app or the host of its GPU child.
        return self.native.rights.get(item.get('handle'), {}).get('can_terminate') is True

    def _app_hint(self, item):
        hints = []
        if self.native.is_suspended(item['pid']) is True:
            hints.append('应用已挂起，无法响应普通关闭。')
        else:
            try:
                if not self.native.has_visible_window(item['pid']):
                    hints.append('无可见窗口，可能无法正常退出。')
            except OSError:
                pass
        if not item['can_force']:
            hints.append('权限不足，仅可请求正常关闭。')
        else:
            warning = APP_WARNINGS.get(item['name'].lower())
            if warning:
                hints.append(warning)
            if hints:
                hints.append('如需强制退出，请先保存工作并勾选“允许强制结束”。')
        return ''.join(hints)

    def _pin_gpu_children(self, item):
        infos = item.get('member_infos') or []
        gpu_infos = [info for info in infos if info and info.get('role') == 'gpu-process']
        if (not gpu_infos or len(infos) != len(item['members'])
                or any(not info or not info.get('created') or info.get('pid') == item['pid'] for info in infos)):
            return False
        exes = {ntpath.normcase(str(info.get('exe') or '')) for info in gpu_infos}
        if len(exes) != 1 or '' in exes:
            return False
        pinned = []
        try:
            for info in gpu_infos:
                child, _ = self.native.open(info['pid'])
                pinned.append({'info': info, 'handle': child})
                self.native.verify(child, info)
                if not self.native.rights.get(child, {}).get('can_terminate'):
                    raise ValueError('无法结束 GPU 子进程。')
        except Exception:
            for entry in pinned:
                self.native.close(entry['handle'])
            return False
        exe = gpu_infos[0]['exe']
        item.update(kind='gpu_child', id=f'gpu:{item["pid"]}', action='restart_gpu',
                    close=False, can_force=False, gpu_children=pinned, pref_exe=exe,
                    shared_pref=ntpath.normcase(exe) != ntpath.normcase(item['host']['exe']),
                    reason='重启 GPU 子进程并迁到核显，不关闭应用。')
        return True

    def group(self, record):
        import gpu_services
        current = rows(record, self.luid)
        ui, own = self.self_tree() if current else (set(), set())
        cache, grouped = {}, {}
        native = self.native
        approved_source = (self.approved_services if self.approved_services is not None
                           else gpu_services.GPU_OFF_NVIDIA_SERVICES)
        approved = {str(s).casefold() for s in approved_source if isinstance(s, str) and s.strip()}

        def read(pid):
            return inspect_process(pid, cache, native)

        for pid, row in current.items():
            base = str(row.get('name') or '').lower()
            service = None
            direct = native.service_pids.get(pid, [])
            if len(direct) == 1:
                service = direct[0]['name']
            elif base in NVIDIA_CONTAINER_BY_EXE:
                entry = native.service_by_name.get(NVIDIA_CONTAINER_BY_EXE[base].casefold())
                if entry:
                    service = entry[0]
            if native.include_system and service and service.casefold() in approved:
                kind, host = 'service', None
            elif native.include_system and base == 'audiodg.exe':
                kind, host = 'audio', None
            else:
                service = None
                kind, host = resolve_owner(pid, read, native.session, ui, own)
            name = ntpath.basename(host['exe']) if host else (row.get('name') or f'PID {pid}')
            host_pid = host['pid'] if host else pid
            key = (('service', service.casefold()) if service else ('self_ui',) if kind == 'self_ui'
                   else (kind, _identity(host) if host else pid))
            member = read(pid) if host or kind == 'unknown' else None
            if key not in grouped:
                action = {'service': 'stop_service', 'audio': 'restart_audio', 'self_ui': 'release_ui',
                          'app': 'close'}.get(kind, 'keep')
                reason = {'unknown': '请退出对应程序后重试。',
                          'protected': '受保护组件，请先关闭系统搜索等窗口。',
                          'self_ui': '将暂时关闭界面，完成后从托盘打开。'}.get(kind, '')
                if kind == 'self_ui':
                    name = 'Vagus 界面'
                item = dict(id=f'svc:{service.casefold()}' if service else f'{kind}:{host_pid}',
                            kind=kind, name=name, pid=host_pid, host_pid=host_pid,
                            key=key, host=host, members=[], member_infos=[], path=host['exe'] if host else name,
                            action=action, close=kind == 'app', can_force=False, can_restart=False,
                            reason=reason)
                if service:
                    item['service_name'] = service
                grouped[key] = item
            grouped[key]['members'].append((pid, member['created'] if member else None))
            grouped[key]['member_infos'].append(dict(
                pid=pid, created=member['created'] if member else None,
                role=member.get('role', '') if member else '',
                exe=member['exe'] if member else ''))
        return grouped

    def preview(self):
        fields = ('id', 'kind', 'name', 'pid', 'host_pid', 'action', 'service_name',
                  'close', 'can_force', 'can_restart', 'reason')
        return [dict({k: t[k] for k in fields if k in t}, member_count=len(t['members']))
                for t in self.targets]

    def close(self):
        if self.closed:
            return
        self.closed = True
        for t in self.targets:
            for entry in t.pop('gpu_children', None) or []:
                if entry.get('handle') is not None:
                    self.native.close(entry['handle'])
            for h in t.pop('_temp_handles', None) or []:
                self.native.close(h)
            if 'handle' in t:
                self.native.close(t.pop('handle'))

    def check(self, record, close, allow_ui=False, allow_unselected=False):
        groups = self.group(record)
        self.live_groups = groups
        if allow_unselected:
            allowed = {t['key']: t for t in self.targets if
                       t['kind'] == 'gpu_child' or (t['kind'] == 'app' and t['id'] in close)
                       or (allow_ui and t['kind'] == 'self_ui')}
            active = [allowed[k] for k in groups if k in allowed]
        else:
            allowed = {t['key']: t for t in self.targets if
                       t['kind'] in ('service', 'audio', 'gpu_child') or (t['kind'] == 'app' and t['id'] in close)
                       or (allow_ui and t['kind'] == 'self_ui')}
            blockers = [item for k, item in groups.items() if k not in allowed]
            if blockers:
                names = '、'.join(t['name'] for t in blockers[:6])
                reason = next((t['reason'] for t in blockers if t['reason']), '')
                raise ValueError(f'保留、受保护或新增的应用仍在使用独显（{names}）。{reason}')
            active = [allowed[k] for k in groups]
        for t in active:
            if t['kind'] == 'app':
                self.native.verify(t['handle'], t['host'])
            elif t['kind'] == 'gpu_child':
                self.native.verify(t['handle'], t['host'])
        return active

    def _child_handles_for(self, target, group):
        infos = [info for info in (group.get('member_infos') or [])
                 if info.get('role') == 'gpu-process' and info.get('created')
                 and info.get('pid') != target['pid']]
        if not infos:
            return None, '没有可重启的 Chromium GPU 子进程'
        pinned = {entry['info']['pid']: entry for entry in target.get('gpu_children') or []
                  if entry.get('handle') is not None}
        live, opened = [], []
        try:
            for info in infos:
                if ntpath.normcase(str(info.get('exe') or '')) != ntpath.normcase(str(target.get('pref_exe') or '')):
                    raise ValueError('GPU 子进程程序已变化')
                entry = pinned.get(info['pid'])
                handle = None
                if entry and entry['info'].get('created') == info.get('created'):
                    try:
                        if not self.native.is_exited(entry['handle']):
                            self.native.verify(entry['handle'], info)
                            handle = entry['handle']
                    except Exception:
                        handle = None
                if handle is None:
                    handle, _ = self.native.open(info['pid'])
                    opened.append(handle)
                    self.native.verify(handle, info)
                    if not self.native.rights.get(handle, {}).get('can_terminate'):
                        raise ValueError('没有结束 GPU 子进程的权限')
                live.append({'info': info, 'handle': handle})
            target.setdefault('_temp_handles', []).extend(opened)
            return live, ''
        except Exception as exc:
            target.setdefault('_temp_handles', []).extend(opened)
            return None, str(exc)

    def _ensure_preference(self, target, preferences):
        exe = str(target.get('pref_exe') or '')
        key = ntpath.normcase(exe)
        if any(ntpath.normcase(str(p.get('exe') or '')) == key for p in preferences):
            return True, ''
        try:
            result = set_gpu_power_saving(exe)
        except Exception as exc:
            return False, '写入核显偏好失败：' + str(exc)
        preferences.append({'exe': exe, 'shared': bool(target.get('shared_pref')),
                            'changed': bool((result or {}).get('changed'))})
        return True, ''

    def _settle_migration(self, targets, old_pids, timeout, interval=0.3):
        resolved, resolved_ids = [], set()
        deadline = time.monotonic() + timeout
        fresh, groups = None, {}
        while True:
            fresh = self.backend.snapshot()
            groups = self.group(fresh)
            still = []
            for t in targets:
                if t['id'] in resolved_ids:
                    continue
                if t['key'] not in groups:
                    resolved.append(t)
                    resolved_ids.add(t['id'])
                else:
                    still.append(t)
            if not still:
                return fresh, groups, resolved, []
            respawned = any(any(info['pid'] not in old_pids.get(t['key'], set())
                                for info in (groups[t['key']].get('member_infos') or []))
                            for t in still)
            if respawned or time.monotonic() >= deadline:
                return fresh, groups, resolved, still
            time.sleep(min(interval, max(0.01, deadline - time.monotonic())))

    def _run_migration_pass(self, candidates, groups, states, preferences, write_pref, timeout):
        live_map, failed, known_pids = {}, [], {}
        for t in candidates:
            g = groups.get(t['key'])
            if g is None:
                states[t['id']].update(status='已无独显占用', success=True, migrated=False, closed_by_us=False)
                continue
            known_pids[t['id']] = {info['pid'] for info in (g.get('member_infos') or [])}
            if write_pref:
                ok, err = self._ensure_preference(t, preferences)
                if not ok:
                    states[t['id']].update(status='GPU 子进程迁移未生效：' + err, success=False,
                                           migrated=False, closed_by_us=False)
                    failed.append((t, err))
                    continue
            live, err = self._child_handles_for(t, g)
            if not live:
                states[t['id']].update(status='GPU 子进程迁移未生效：' + err, success=False,
                                       migrated=False, closed_by_us=False)
                failed.append((t, err))
                continue
            live_map[t['id']] = (t, live)
        handles = [entry['handle'] for _, live in live_map.values() for entry in live]
        if handles:
            outcomes = self.native.terminate_many(handles, timeout=1.5) or {}
            for tid, (t, live) in list(live_map.items()):
                bad = None
                for entry in live:
                    message, requested = outcomes.get(entry['handle'], ('未确认 GPU 子进程结束', False))
                    if not requested and not self.native.is_exited(entry['handle']):
                        bad = message
                        break
                if bad:
                    states[t['id']].update(status='GPU 子进程迁移未生效：' + bad, success=False,
                                           migrated=False, closed_by_us=False)
                    failed.append((t, bad))
                    live_map.pop(tid, None)
        targets = [t for t, _ in live_map.values()]
        if not targets:
            return failed, groups
        old_pids = {t['key']: known_pids.get(t['id'], set()) | {entry['info']['pid'] for entry in live}
                    for t, live in live_map.values()}
        _, settled, resolved, still = self._settle_migration(targets, old_pids, timeout)
        for t in resolved:
            if self.native.is_exited(t['handle']):
                states[t['id']].update(status='应用已退出，独显占用已释放', success=True,
                                       migrated=False, closed_by_us=False)
            else:
                states[t['id']].update(status='GPU 子进程已迁移到核显', success=True,
                                       migrated=True, closed_by_us=False)
        for t in still:
            states[t['id']].update(status='GPU 子进程迁移未生效：仍占用独显', success=False,
                                   migrated=False, closed_by_us=False)
            failed.append((t, 'GPU 子进程仍占用独显'))
        return failed, settled

    def _retry_item(self, target, group, reason):
        children = [{'pid': info['pid'], 'created': info['created'], 'exe': info['exe']}
                    for info in (group or {}).get('member_infos') or []
                    if info.get('role') == 'gpu-process' and info.get('created')
                    and info['pid'] != target['pid']]
        return {'id': target['id'], 'name': target['name'], 'host_pid': target['pid'],
                'action': 'close', 'can_force': self._can_force(target),
                'gpu_children': children, 'reason': reason}

    def _migrate_gpu_children(self, targets, states, preferences):
        if not targets:
            return None
        fresh = self.backend.snapshot()
        groups = self.group(fresh)
        failed, groups = self._run_migration_pass(targets, groups, states, preferences, True, 1.6)
        if not failed:
            return None
        retry_plan = {'attempted': False, 'resolved': [], 'items': [],
                      'reason': '首次 GPU 子进程迁移未完成'}
        retry_candidates = []
        written = {ntpath.normcase(str(p.get('exe') or '')) for p in preferences}
        for target, err in failed:
            key = ntpath.normcase(str(target.get('pref_exe') or ''))
            group = groups.get(target['key'])
            children = [info for info in (group or {}).get('member_infos') or []
                        if info.get('role') == 'gpu-process' and info.get('created')
                        and info['pid'] != target['pid']]
            if group is not None and children and key in written:
                retry_candidates.append(target)
            else:
                retry_plan['items'].append(self._retry_item(target, group, err))
        if retry_candidates:
            retry_plan['attempted'] = True
            second_failed, groups = self._run_migration_pass(
                retry_candidates, groups, states, preferences, False, 1.2)
            failed_ids = {t['id'] for t, _ in second_failed}
            retry_plan['resolved'] = [t['id'] for t in retry_candidates if t['id'] not in failed_ids]
            for target, err in second_failed:
                retry_plan['items'].append(self._retry_item(target, groups.get(target['key']), err))
        return retry_plan

    def execute(self, acknowledged=False, choices=None, *, record=None, check_after=True, op_id=None,
                keep_transient_prefs=False, allow_unselected=False, select_system=None):
        if acknowledged is not True or self.closed:
            raise ValueError('必须重新确认待处理名单。')
        preferences = []
        try:
            close, force = validate_choices(self.targets, choices)
            active = self.check(record if record is not None else self.backend.snapshot(),
                                close, allow_unselected=allow_unselected)
            apps = [t for t in active if t['kind'] == 'app']
            gpu_targets = [t for t in active if t['kind'] == 'gpu_child']
            states = {}
            for t in active:
                state = {k: t[k] for k in ('id', 'pid', 'name', 'kind', 'action', 'service_name') if k in t}
                if t['kind'] == 'gpu_child':
                    state.update(status='等待迁移 GPU 子进程', success=False, migrated=False, closed_by_us=False)
                states[t['id']] = state
            native = self.native
            # Visible windows can belong to suspended applications. Do not leave
            # a stale WM_CLOSE queued for when the user next resumes one.
            suspended = {t['handle'] for t in apps if native.is_suspended(t['pid']) is True}
            handles = [t['handle'] for t in apps if t['handle'] not in suspended]
            sent, errors = native.request_close_many(handles) if handles else ({}, {})
            pending = [h for h in handles if sent.get(h)]
            if pending:
                native.wait_graceful(pending, 3.0 if force else 1.5)
            force_now = []
            for t in apps:
                h = t['handle']
                exited = native.is_exited(h)
                if exited:
                    status = '已退出'
                else:
                    status = ('应用已挂起' if h in suspended else '关闭请求失败' if h in errors
                              else '无可见窗口' if not sent.get(h) else '应用未退出')
                    status += ('，请保存工作后退出或勾选“允许强制结束”' if t['can_force']
                               else '，无强制结束权限，请手动退出')
                states[t['id']].update(status=status, success=exited, closed_by_us=bool(exited and sent.get(h)))
                if not exited and t['id'] in force:
                    force_now.append(t)
            if force_now:
                live = self.group(self.backend.snapshot())
                still = [t for t in force_now if t['key'] in live]
                for t in force_now:
                    if t['key'] not in live:
                        states[t['id']].update(status='已释放独显占用，未强制结束', success=True)
                for t in still:
                    native.verify(t['handle'], t['host'])
                outcome = native.terminate_many([t['handle'] for t in still]) if still else {}
                for t in still:
                    h = t['handle']
                    exited = native.is_exited(h)
                    states[t['id']].update(status=outcome[h][0], success=exited,
                                           closed_by_us=exited and outcome[h][1])
            retry_plan = self._migrate_gpu_children(gpu_targets, states, preferences)
            system = [t for t in active if t['kind'] in ('service', 'audio')]
            selected_ids = (select_system(system, bool(apps or gpu_targets))
                            if system and select_system is not None else None)
            for t in system:
                if selected_ids is not None and t['id'] not in selected_ids:
                    del states[t['id']]
                    continue
                status = native.terminate(t['handle'], op_id=op_id)
                states[t['id']].update(status=status, success=True)
            remaining = list(rows(self.backend.snapshot(), self.luid).values()) if check_after else []
            result = dict(items=list(states.values()), remaining_processes=remaining,
                          summary='\n'.join(f"{r['name']}：{r['status']}" for r in states.values()),
                          activity_known=check_after, complete=not remaining and all(
                              r['success'] for r in states.values()), preferences=preferences)
            if retry_plan is not None:
                result['retry_plan'] = retry_plan
            if not keep_transient_prefs:
                result['preference_restore'] = restore_transient_preferences(preferences)
            return result
        except Exception:
            if preferences:
                restore_transient_preferences(preferences)
            raise
        finally:
            self.close()
