"""SCM stop/restart for GPU-owning standalone services; never kill service hosts."""
import ctypes as C
from ctypes import wintypes as W
import json
import time
from pathlib import Path
from datetime import datetime, timezone
import service_manager as S

JOURNAL = Path(__file__).with_name('gpu_stopped_services.json')
NVIDIA_DISPLAY_CONTAINER = 'NVDisplay.ContainerLocalSystem'
NVIDIA_LOCAL_CONTAINER = 'NvContainerLocalSystem'
GPU_OFF_NVIDIA_SERVICES = (
    NVIDIA_DISPLAY_CONTAINER,
    NVIDIA_LOCAL_CONTAINER,
    'NvContainerNetworkService',
    'NvTelemetryContainer',
)
# Cold-boot start order: display container (Advanced Optimus / UXD session)
# must start before local container (tray / user plugins) and auxiliary
# services. Stop order stops local/auxiliary services before the display
# container so sessions tear down cleanly.
_NVIDIA_START_ORDER = {
    name.casefold(): index for index, name in enumerate(GPU_OFF_NVIDIA_SERVICES)
}
DISPLAY_CONTAINER_SETTLE_S = 1.0
NVIDIA_AUDIO_HELPER_EXES = frozenset({
    'nvsphelper64.exe',
    'nvidia overlay.exe',
    'nvidia share.exe',
    'nvidia app.exe',
    'nvbroadcast.exe',
    'nvidia broadcast.exe',
    'nvidia broadcast ui.exe',
})
NVIDIA_CONTAINER_SERVICE_BY_EXE = {
    'nvdisplay.container.exe': NVIDIA_DISPLAY_CONTAINER,
    'nvcontainer.exe': NVIDIA_LOCAL_CONTAINER,
}


def _start_order_key(name):
    return _NVIDIA_START_ORDER.get(str(name or '').casefold(), len(_NVIDIA_START_ORDER))


def _stop_order_key(name):
    return 1 if str(name or '').casefold() == NVIDIA_DISPLAY_CONTAINER.casefold() else 0


class Entry(C.Structure):
    _fields_ = [('name', W.LPWSTR), ('display', W.LPWSTR), ('status', S._Status)]


class Controller(S._Native):
    def running(self):
        fn = self.dll.EnumServicesStatusExW
        fn.argtypes = [W.HANDLE, C.c_int, W.DWORD, W.DWORD, C.c_void_p,
                       W.DWORD, C.POINTER(W.DWORD), C.POINTER(W.DWORD),
                       C.POINTER(W.DWORD), W.LPCWSTR]
        fn.restype = W.BOOL
        manager = self.dll.OpenSCManagerW(None, None, 4)
        self._check(manager)
        try:
            buffer = C.create_string_buffer(256 * 1024)
            result = {}
            needed, count, resume = W.DWORD(), W.DWORD(), W.DWORD()
            # EnumServicesStatusEx has a 256 KiB per-call buffer limit. Hosts
            # with many per-user services need continuation, not a failed plan.
            for _ in range(64):
                previous = resume.value
                ok = fn(manager, 0, 0x30, 1, buffer, len(buffer),
                        C.byref(needed), C.byref(count), C.byref(resume), None)
                if not ok and C.get_last_error() != 234:  # ERROR_MORE_DATA
                    self._check(ok)
                if count.value * C.sizeof(Entry) > len(buffer):
                    raise ValueError('服务枚举长度无效。')
                entries = C.cast(buffer, C.POINTER(Entry))
                for index in range(count.value):
                    entry = entries[index]
                    # Keep ownership even for protected services: callers must
                    # never mistake their hosts for ordinary processes to kill.
                    if entry.status.pid:
                        result.setdefault(entry.status.pid, []).append({
                            'name': entry.name, 'type': entry.status.type,
                            'state': entry.status.state, 'accepted': entry.status.accepted})
                if ok:
                    return result
                if resume.value == previous:
                    raise ValueError('服务枚举没有进展，请重新检查。')
            raise ValueError('服务列表过大，请重新检查。')
        finally:
            self.dll.CloseServiceHandle(manager)

    def stop_exact(self, name, pid, path=JOURNAL, *, op_id=None):
        S._ensure_cleanup_allowed(name)
        with self._service(name, 4 | 0x20) as handle:
            before = self.get(name)
            status, needed = S._Status(), W.DWORD()
            self._check(self.dll.QueryServiceStatusEx(handle, 0, C.byref(status),
                        C.sizeof(status), C.byref(needed)))
            if (status.pid != pid or status.state not in (3, 4) or
                    (status.state == 4 and not status.accepted & 1) or status.type & 0x30 != 0x10):
                raise ValueError('服务身份或可停止状态已变化。')
            saved = load(path)
            entry = {'pid': pid, 'status': 'pending', 'pending': True,
                     'original_state': before.get('state'),
                     'original_start_type': before.get('start_type')}
            if op_id:
                entry['op_id'] = op_id
            saved[name] = entry
            S._save(Path(path), saved)
            # No force and no recursive stopping of dependent services.
            if status.state == 4:
                self._check(self.dll.ControlService(handle, 1, C.byref(status)))
            self._wait(handle, 1)
            if self.get(name).get('state') != 1:
                raise ValueError('服务停止后读回不一致。')
            saved[name].update(status='stopped', pending=False)
            S._save(Path(path), saved)
            return '服务已停止（可恢复）'


def _session(pid):
    import ctypes as _C
    from ctypes import wintypes as _W
    k = _C.WinDLL('kernel32', use_last_error=True)
    k.ProcessIdToSessionId.argtypes = [_W.DWORD, _C.POINTER(_W.DWORD)]
    k.ProcessIdToSessionId.restype = _W.BOOL
    value = _W.DWORD()
    if not k.ProcessIdToSessionId(pid, _C.byref(value)):
        raise OSError('无法确认进程会话。')
    return value.value


def discover_services_for_gpu_off(api=None, path=JOURNAL, *, approved_names=None):
    """Read-only discovery of running NVIDIA container/telemetry services to pause."""
    api = api or Controller()
    _ = path
    items, warnings = [], []
    if approved_names is not None:
        stop_names = [str(name).strip() for name in approved_names if isinstance(name, str) and name.strip()]
    else:
        stop_names = list(GPU_OFF_NVIDIA_SERVICES) + [
            mapped for mapped in NVIDIA_CONTAINER_SERVICE_BY_EXE.values()
            if mapped not in GPU_OFF_NVIDIA_SERVICES]
    running_by_name = {}
    try:
        for pid, rows in api.running().items():
            for item in rows:
                running_by_name.setdefault(str(item.get('name') or '').casefold(),
                                          (item['name'], pid, item))
    except Exception as exc:
        warnings.append('枚举运行中服务未完成：' + str(exc))
    seen_services = set()
    for target in dict.fromkeys(stop_names):
        if S.is_protected(target):
            continue
        match = running_by_name.get(target.casefold())
        if match:
            name, pid, item = match
            if name.casefold() in seen_services:
                continue
            if (item.get('state') != 4 or not item.get('accepted', 0) & 1):
                continue
            seen_services.add(name.casefold())
            items.append({'id': 'svc:' + name.casefold(), 'kind': 'service', 'name': name,
                          'pid': pid, 'action': 'stop_service', 'service_name': name})
            continue
        try:
            state = api.get(target)
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 1060:
                continue
            warnings.append(f'{target}：{exc}')
            continue
        except Exception as exc:
            warnings.append(f'{target}：{exc}')
            continue
        if state.get('state') == 4:
            seen_services.add(target.casefold())
            items.append({'id': 'svc:' + target.casefold(), 'kind': 'service', 'name': target,
                          'pid': 0, 'action': 'stop_service', 'service_name': target})
    return {'items': items, 'warnings': warnings}


def discover_helpers_for_gpu_off():
    """Optional discovery of session NVIDIA helper processes when explicitly requested."""
    import ntpath
    import os
    items = []
    try:
        import psutil
    except Exception:
        return items
    try:
        session = _session(os.getpid())
    except Exception:
        session = None
    for proc in psutil.process_iter(['pid', 'name', 'exe', 'create_time']):
        try:
            info = proc.info
            pid = info.get('pid')
            exe = str(info.get('exe') or '')
            name = str(info.get('name') or ntpath.basename(exe)).strip()
            lowered = name.lower()
            if (not pid or pid <= 4 or pid == os.getpid()
                    or lowered not in NVIDIA_AUDIO_HELPER_EXES
                    or ntpath.basename(exe).lower() not in NVIDIA_AUDIO_HELPER_EXES
                    or S.is_protected(lowered, exe)):
                continue
            created = info.get('create_time')
            if not isinstance(created, (int, float)):
                continue
            if session is not None and _session(pid) != session:
                continue
            items.append({'id': f'pid:{pid}', 'kind': 'helper', 'name': name,
                          'pid': pid, 'action': 'close', 'exe': exe,
                          'create_time': created})
        except Exception:
            continue
    return items


def discover_for_gpu_off(api=None, path=JOURNAL, *, include_helpers=False, approved_names=None):
    """Read-only candidate discovery for GPU off.

    Non-occupying helper processes are not scanned or closed by default; any
    helper actually holding dGPU memory is handled by ``gpu_cleanup.Plan``.
    """
    found = discover_services_for_gpu_off(api=api, path=path, approved_names=approved_names)
    items = list(found.get('items') or [])
    if include_helpers:
        seen = {item.get('id') for item in items}
        for helper in discover_helpers_for_gpu_off():
            if helper.get('id') not in seen:
                items.append(helper)
                seen.add(helper.get('id'))
    return {'items': items, 'warnings': list(found.get('warnings') or [])}


def _close_helper_items(helper_items):
    """Terminate explicitly supplied helper items after verifying process identity."""
    import ntpath
    closed_helpers, helper_errors, warnings = [], [], []
    if not helper_items:
        return closed_helpers, helper_errors, warnings
    try:
        import psutil
    except Exception:
        return closed_helpers, ['psutil 不可用，未结束辅助程序。'], warnings
    helpers = []
    for item in helper_items:
        pid, name = item.get('pid'), item.get('name')
        try:
            proc = psutil.Process(pid)
            if (abs(proc.create_time() - item.get('create_time', 0)) > 0.01
                    or (proc.name() or '').lower() != str(name).lower()
                    or ntpath.normcase(proc.exe() or '') != ntpath.normcase(item.get('exe') or '')):
                helper_errors.append(f'{name} (PID {pid})：进程身份已变化，未结束。')
                continue
            proc.terminate()
            helpers.append((proc, name, pid))
        except psutil.NoSuchProcess:
            warnings.append(f'{name} (PID {pid})：已退出。')
        except Exception as exc:
            helper_errors.append(f'{name} (PID {pid})：{exc}')
    if helpers:
        gone, alive = psutil.wait_procs([p for p, _, _ in helpers], timeout=1.0)
        for proc in alive:
            try:
                proc.kill()
            except Exception:
                pass
        if alive:
            psutil.wait_procs(alive, timeout=0.6)
        gone_pids = {p.pid for p in gone}
        for proc, label, pid in helpers:
            if proc.pid in gone_pids or not proc.is_running():
                closed_helpers.append(f'{label} (PID {pid})')
            else:
                helper_errors.append(f'{label} (PID {pid})：结束后仍存在。')
    return closed_helpers, helper_errors, warnings


def execute_for_gpu_off(items, *, op_id=None, api=None, path=JOURNAL):
    """Execute only confirmed preview items; journal each service before stopping it."""
    api = api or Controller()
    path = Path(path)
    stopped_services, service_errors = [], []
    service_items = [dict(item) for item in items if item.get('kind') == 'service']
    helper_items = [dict(item) for item in items if item.get('kind') == 'helper']
    closed_helpers, helper_errors, warnings = _close_helper_items(helper_items)

    # Services via SCM with a durable pre-stop record carrying op_id.
    # Stop local/auxiliary services in phase 1 before the display container in
    # phase 2 so UXD / DisplaySessionContainer tears down cleanly.
    saved = load(path)
    phases = [
        [item for item in service_items if _stop_order_key(item.get('service_name') or item.get('name')) == 0],
        [item for item in service_items if _stop_order_key(item.get('service_name') or item.get('name')) == 1],
    ]
    for phase_items in phases:
        if not phase_items:
            continue
        prepared = []
        for item in phase_items:
            name = item.get('service_name') or item.get('name')
            pid = item.get('pid') or 0
            if not isinstance(name, str) or not name or S.is_protected(name):
                continue
            try:
                before = api.get(name)
                if before.get('state') != 4:
                    warnings.append(f'{name}：已不在运行，跳过。')
                    continue
                entry = {'pid': pid, 'status': 'pending', 'pending': True,
                         'original_state': before.get('state'),
                         'original_start_type': before.get('start_type')}
                if op_id:
                    entry['op_id'] = op_id
                saved[name] = entry
                S._save(path, saved)
                prepared.append(name)
            except OSError as exc:
                if getattr(exc, 'winerror', None) == 1060:
                    warnings.append(f'{name}：未安装，跳过。')
                else:
                    service_errors.append(f'{name}：{exc}')
            except Exception as exc:
                service_errors.append(f'{name}：{exc}')
        if prepared:
            if hasattr(api, 'dll') and hasattr(api, '_service'):
                waiting = []
                for name in prepared:
                    try:
                        with api._service(name, 4 | 0x20) as handle:
                            state = api._state(handle)
                            if state == 1:
                                saved[name].update(status='stopped', pending=False)
                                stopped_services.append(name)
                                continue
                            if state == 4:
                                status = S._Status()
                                api._check(api.dll.ControlService(handle, 1, C.byref(status)))
                            waiting.append(name)
                    except Exception as exc:
                        saved[name].update(status='pending', pending=True, error=str(exc))
                        service_errors.append(f'{name}：{exc}')
                deadline = time.monotonic() + 10.0
                while waiting:
                    still = []
                    for name in waiting:
                        try:
                            if api.get(name).get('state') == 1:
                                saved[name].update(status='stopped', pending=False)
                                stopped_services.append(name)
                            else:
                                still.append(name)
                        except Exception as exc:
                            service_errors.append(f'{name}：{exc}')
                    waiting = still
                    if not waiting or time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
                for name in waiting:
                    service_errors.append(f'{name}：服务停止等待超时。')
            else:
                for name in prepared:
                    try:
                        api.stop(name)
                        if api.get(name).get('state') != 1:
                            raise ValueError('服务停止后读回不一致。')
                        saved[name].update(status='stopped', pending=False)
                        stopped_services.append(name)
                    except Exception as exc:
                        service_errors.append(f'{name}：{exc}')
            S._save(path, saved)
        if service_errors:
            break
    return {'stopped_services': stopped_services, 'closed_helpers': closed_helpers,
            'warnings': warnings + helper_errors + service_errors,
            'helper_errors': helper_errors, 'service_errors': service_errors,
            'op_id': op_id}


def restore_stopped(names, *, api=None, path=JOURNAL, op_id=None):
    """Start only the listed journaled services; returns per-service results."""
    api = api or Controller()
    path = Path(path)
    with S.LOCK:
        saved = load(path)
        results, started = [], []
        ordered = sorted(dict.fromkeys(names), key=_start_order_key)
        for index, name in enumerate(ordered):
            entry = saved.get(name)
            if entry is None:
                results.append({'name': name, 'success': True, 'skipped': True,
                                'reason': '没有本次服务记录。'})
                continue
            if op_id is not None and entry.get('op_id') != op_id:
                results.append({'name': name, 'success': False, 'skipped': True,
                                'error': '服务记录归属不匹配，未改动。'})
                continue
            try:
                state = api.get(name).get('state')
                # An aborted shutdown can race SCM. Do not start a second
                # instance while a start or stop is still pending.
                for _ in range(20):
                    if state not in (2, 3):
                        break
                    time.sleep(0.15)
                    state = api.get(name).get('state')
                if state == 1:
                    api.start(name)
                    started.append(name)
                elif state != 4:
                    raise ValueError('服务仍在切换，保留记录以便重试。')
                if api.get(name).get('state') != 4:
                    raise ValueError('服务未恢复到运行状态。')
                del saved[name]
                S._save(path, saved)
                results.append({'name': name, 'success': True})
                if (name.casefold() == NVIDIA_DISPLAY_CONTAINER.casefold()
                        and name in started and DISPLAY_CONTAINER_SETTLE_S > 0):
                    has_more = any(
                        saved.get(nxt) is not None
                        and (op_id is None or saved[nxt].get('op_id') == op_id)
                        for nxt in ordered[index + 1:]
                    )
                    if has_more:
                        time.sleep(DISPLAY_CONTAINER_SETTLE_S)
            except Exception as exc:
                results.append({'name': name, 'success': False, 'error': str(exc)})
        return {'results': results, 'success': all(row['success'] for row in results),
                'started': started}


def restore_op(op_id, *, api=None, path=JOURNAL):
    """Restore only services recorded for one GPU-off operation."""
    with S.LOCK:
        saved = load(path)
        names = [name for name, entry in saved.items()
                 if op_id and entry.get('op_id') == op_id]
        historical = [name for name in saved if name not in names]
        result = (restore_stopped(names, api=api, path=path, op_id=op_id)
                  if names else {'results': [], 'success': True, 'started': []})
        failed = [row for row in result['results'] if not row['success']]
        parts = []
        if names:
            parts.append(f'已恢复本轮停止的 {len(names) - len(failed)} 个服务。')
        elif not op_id or historical:
            parts.append('没有本轮停止的服务记录。')
        if failed:
            parts.append('恢复失败：' + '；'.join(row['name'] + '：' + str(row.get('error')) for row in failed))
        if historical:
            parts.append(f'另有 {len(historical)} 条其他操作或缺少归属的记录，请在“修复 NVIDIA 服务”中核对。')
            if not names:
                result['success'] = False
        result.update(historical=historical, summary=' '.join(parts))
        return result


def platform_snapshot(api=None):
    """One read-only sample after a GPIO restore. Unowned services stay untouched."""
    states = {}
    try:
        api = api or Controller()
    except Exception as exc:
        return {'error': str(exc)}
    for name in ('nvpcf', *NVIDIA_CONTAINER_SERVICE_BY_EXE.values()):
        try:
            states[name] = api.get(name)['state']
        except Exception:
            states[name] = None
    return states


def load(path=JOURNAL):
    path = Path(path)
    data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    if not isinstance(data, dict) or any(
            not isinstance(name, str) or not name or '/' in name or '\\' in name or
            not isinstance(value, dict) or value.get('status') not in ('pending', 'stopped')
            for name, value in data.items()):
        raise ValueError('服务恢复记录无效。')
    return data


def stop_for_gpu_off(api=None, path=JOURNAL, *, op_id=None, include_helpers=False):
    with S.LOCK:
        found = discover_for_gpu_off(api=api, path=path, include_helpers=include_helpers)
        result = execute_for_gpu_off(found.get('items') or [], op_id=op_id, api=api, path=path)
        result['warnings'] = list(found.get('warnings') or []) + list(result.get('warnings') or [])
        return result


def recycle_audio_graph(api=None):
    """Gracefully restart Audiosrv so audiodg.exe drops stale NVIDIA audio/APO handles."""
    api = api or Controller()
    state = api.get('Audiosrv')
    if state.get('state') != 4:
        api.start('Audiosrv')
        return {'restarted': False, 'started': True}
    with api._service('Audiosrv', 4 | 0x10 | 0x20) as handle:
        status = S._Status()
        api._check(api.dll.ControlService(handle, 1, C.byref(status)))
        api._wait(handle, 1, timeout=6)
        api._check(api.dll.StartServiceW(handle, 0, None))
        api._wait(handle, 4, timeout=8)
    return {'restarted': True, 'started': True}


def restore(api=None, path=JOURNAL):
    with S.LOCK:
        api = api or Controller()
        saved, results = load(path), []
        for name in sorted(list(saved), key=_start_order_key):
            try:
                api.start(name)
                del saved[name]
                S._save(Path(path), saved)
                results.append(name + '：已恢复运行')
            except Exception as exc:
                results.append(name + '：恢复失败：' + str(exc))
        return {'summary': '\n'.join(results) or '没有需要恢复的服务记录。'}


def restore_for_gpu(api=None, path=JOURNAL, background_path=S.BACKUP):
    with S.LOCK:
        return _restore_for_gpu(api, path, background_path)


def _restore_for_gpu(api=None, path=JOURNAL, background_path=S.BACKUP):
    """Restore both cleanup journals and the installed NVIDIA service set."""
    api = api or Controller()
    saved = load(path)
    background_path = Path(background_path)
    background = S._load(background_path)
    trace_path = background_path.with_name('gpu_restore_latest.json')
    trace = {'started_utc': datetime.now(timezone.utc).isoformat(), 'status': 'restoring', 'steps': []}
    S._save(trace_path, trace)
    results = []
    for name, default_start in S.NVIDIA_RECOVERY_START_TYPES.items():
        step = None
        try:
            current = api.get(name)
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 1060:  # Not installed.
                continue
            results.append({'name': name, 'success': False, 'error': str(exc)})
            continue
        except Exception as exc:
            results.append({'name': name, 'success': False, 'error': str(exc)})
            continue
        try:
            backup_names = [key for key in background['services']
                            if S.nvidia_service_name(key) == name]
            entry = background['services'].get(backup_names[0], {}) if backup_names else {}
            # Prefer the original startup policy; otherwise retain a valid
            # installed policy. Disabled services need an enabled fallback.
            start_type = entry.get('start_type', current['start_type'])
            if start_type not in (2, 3):
                start_type = default_start
            action = 'verify' if current == {'state': 4, 'start_type': start_type} else 'recover'
            step = {'name': name, 'before': current, 'start_type': start_type, 'action': action, 'status': 'pending'}
            trace['steps'].append(step)
            S._save(trace_path, trace)
            # A healthy display container owns the Advanced Optimus session.
            # Service repair must not tear that session down.
            recovery = ({'action': 'already_running', 'before': current, 'after': current}
                        if action == 'verify' else api.recover_nvidia(name, start_type))
            if api.get(name) != {'state': 4, 'start_type': start_type}:
                raise S.ServiceError('服务未恢复到运行状态，恢复记录已保留。')
            step.update(status='running', recovery=recovery)
            S._save(trace_path, trace)
            if backup_names:
                updated = {**background, 'services': {key: value
                    for key, value in background['services'].items() if key not in backup_names}}
                S._save(background_path, updated)
                background = updated
            stopped_names = [key for key in saved if S.nvidia_service_name(key) == name]
            if stopped_names:
                updated = {key: value for key, value in saved.items() if key not in stopped_names}
                S._save(Path(path), updated)
                saved = updated
            results.append({'name': name, 'success': True, 'recovery': recovery})
        except Exception as exc:
            if step is not None:
                step.update(status='failed', error=str(exc))
                S._save(trace_path, trace)
            results.append({'name': name, 'success': False, 'error': str(exc)})
    # GPU cleanup can stop a service belonging to another vendor. Restore only
    # those recorded here; retain unrelated background-cleanup choices.
    for name in list(saved):
        if S.nvidia_service_name(name):
            continue
        try:
            api.start(name)
            if api.get(name)['state'] != 4:
                raise S.ServiceError('服务尚未恢复运行。')
            updated = {key: value for key, value in saved.items() if key != name}
            S._save(Path(path), updated)
            saved = updated
            results.append({'name': name, 'success': True})
        except Exception as exc:
            results.append({'name': name, 'success': False, 'error': str(exc)})
    frameview = None
    frameview_installed = True
    try:
        frameview = api.get('FvSvc')
        if frameview.get('state') != 4 and not any(row['name'] == 'FvSvc' and not row['success'] for row in results):
            results.append({'name': 'FvSvc', 'success': False, 'error': 'FrameView SDK 未保持运行，请重试恢复 NVIDIA 服务。'})
    except Exception as exc:
        if getattr(exc, 'winerror', None) == 1060:
            frameview_installed = False
        else:
            results.append({'name': 'FvSvc', 'success': False, 'error': str(exc)})
    failed = [row for row in results if not row['success']]
    frameview_running = bool(frameview and frameview.get('state') == 4)
    summary = ('NVIDIA 服务已恢复。' +
               (' FrameView SDK 已启动并确认运行。' if frameview_running else
                '' if frameview_installed else ' FrameView SDK 未安装（已跳过）。') if not failed else
               '部分服务恢复未完成：' + '；'.join(row['name'] + '：' + row['error'] for row in failed))
    trace.update(status='complete' if not failed else 'incomplete', results=results,
                 frameview=frameview, finished_utc=datetime.now(timezone.utc).isoformat())
    S._save(trace_path, trace)
    return {'success': not failed, 'results': results, 'summary': summary,
            'frameview_running': frameview_running, 'log_path': str(trace_path)}
