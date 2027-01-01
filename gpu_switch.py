"""Capability-tiered GPU switch orchestrator (release / PnP disable / SO6110 cut).

Strict isolation rules:
- release: releases/migrates user-app GPU usage only; zero services/driver/GPIO writes.
- disable (PnpDisplayAdapter): standard CM_Disable_DevNode + readback code 22 + profile
  approved services; never invokes gpu_power, gpio_signed, Eco gate, or Explorer recycle.
- cut (So6110CutAdapter): verified SO6110 path -> PnP disable -> GPIO40/9 power cut.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import ntpath
from pathlib import Path
import threading
import time
import uuid

import gpu_capabilities
import gpu_cleanup
import gpu_modes
import gpu_performance
import gpu_power
import gpu_runtime
import gpu_services

_LOCK = threading.RLock()
PRE_CUT_POWER_SETTLE_W = 35.0
PRE_CUT_POWER_SETTLE_TIMEOUT_S = 3.0
PRE_CUT_POWER_SETTLE_INTERVAL_S = 0.3
RAPID_CYCLE_COOLDOWN_S = 40.0


def _recent_restore_elapsed_s(folder=None, now_utc=None):
    """Return elapsed seconds since the newest restore log timestamp, or None."""
    backup_dir = Path(folder) if folder is not None else Path(__file__).with_name('gpio_backups')
    try:
        paths = sorted(backup_dir.glob('*_restore.json'))
    except OSError:
        return None
    if not paths:
        return None
    try:
        data = json.loads(paths[-1].read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    stamp = ((data.get('windows_restore') or {}).get('finished_utc')
             or data.get('time_utc'))
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        when = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return (ref - when).total_seconds()


def _power_watts(sample):
    if not isinstance(sample, dict):
        return None
    val = sample.get('power_draw_w')
    return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None


def _wait_power_idle(instance, *, baseline=None, threshold_w=PRE_CUT_POWER_SETTLE_W,
                     max_wait_s=PRE_CUT_POWER_SETTLE_TIMEOUT_S,
                     interval_s=PRE_CUT_POWER_SETTLE_INTERVAL_S,
                     read_power=None, sleep=time.sleep, clock=time.monotonic):
    """Bounded wait after cleanup if dGPU draw is still elevated before cut."""
    initial_w = _power_watts((baseline or {}).get('nvml'))
    if initial_w is None and instance:
        reader = read_power or gpu_performance.read_nvml_power
        try:
            initial_w = _power_watts(reader(instance))
        except Exception:
            initial_w = None
    if initial_w is None or initial_w < threshold_w:
        return {'settled': True, 'waited_s': 0.0, 'samples': 0,
                'initial_w': initial_w, 'final_w': initial_w}
    reader = read_power or gpu_performance.read_nvml_power
    start = clock()
    deadline = start + max(0.0, float(max_wait_s))
    samples = 0
    final_w = initial_w
    while True:
        now = clock()
        remaining = deadline - now
        if remaining <= 1e-9 or interval_s <= 0:
            return {'settled': False, 'waited_s': round(max(0.0, now - start), 2),
                    'samples': samples, 'initial_w': initial_w, 'final_w': final_w}
        sleep(min(interval_s, remaining))
        samples += 1
        try:
            sample = reader(instance) if instance else None
            final_w = _power_watts(sample)
        except Exception:
            final_w = None
        if final_w is None or final_w < threshold_w:
            return {'settled': True, 'waited_s': round(max(0.0, clock() - start), 2),
                    'samples': samples, 'initial_w': initial_w, 'final_w': final_w}


def _access(record):
    gate = record.get('eco_gate') or {}
    if gate.get('allowed') is not True:
        raise RuntimeError(gate.get('reason') or 'Eco/混合模式状态未确认，请先刷新状态。')
    if record.get('admin') is not True:
        raise RuntimeError('请以管理员身份运行 Vagus。')


def _reason(record):
    return '；'.join((record.get('reasons') or {}).get('disable') or ['显卡状态未确认，请刷新状态。'])


def _dgpu_state(record):
    return record.get('target_state') or record.get('nvidia_state') or 'unknown'


def _resolve_op_store(backend, op_store=None):
    if op_store is not None:
        return op_store
    if getattr(backend, '_supports_op_store', False) is True:
        return backend._op_store()
    if getattr(backend, '__name__', '') == 'gpu_runtime' and hasattr(backend, '_op_store'):
        return backend._op_store()
    return None


def _blocking_processes(record, plan=None, cleanup=None):
    """Extract real remaining blocking processes from a fresh runtime snapshot."""
    if not isinstance(record, dict):
        return []
    raw = record.get('blocking_gpu_processes')
    if not isinstance(raw, list):
        try:
            luid = record.get('nvidia_adapter_luid') or record.get('adapter_luid')
            raw = list(gpu_cleanup.rows(record, luid).values()) if luid else []
        except Exception:
            raw = []
    hosts, failures = {}, {}
    if plan is not None:
        try:
            statuses = {r['id']: r['status'] for r in (cleanup or {}).get('items', [])
                        if r.get('kind') == 'app' and not r.get('success') and r.get('status')}
            by_identity = {t['key']: statuses[t['id']] for t in plan.targets if t['id'] in statuses}
            for key, t in plan.group(record).items():
                for pid, _ in t['members']:
                    hosts[pid] = t['name']
                    if key in by_identity:
                        failures[pid] = by_identity[key]
        except Exception:
            pass
    out = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        pid = row.get('pid')
        if pid == 4:
            continue
        out.append({
            'pid': pid,
            'name': str(row.get('name') or f'PID {pid}'),
            'host_name': hosts.get(pid) or row.get('name'),
            **({'close_status': failures[pid]} if pid in failures else {}),
            'dedicated_bytes': int(row.get('dedicated_bytes') or 0),
            'shared_bytes': int(row.get('shared_bytes') or 0),
        })
    return out


def _preview(plan):
    if hasattr(plan, 'preview'):
        return list(plan.preview())
    out = []
    for target in getattr(plan, 'targets', []):
        pid = target.get('pid')
        path = str(target.get('path') or target.get('exe') or '')
        exe = str(target.get('exe') or path.partition(' [')[0]).strip()
        out.append({'id': target.get('id') or f'pid:{pid}',
                    'kind': target.get('kind', 'app'),
                    'name': str(target.get('name') or ntpath.basename(exe) or '进程'),
                    'pid': pid, 'action': target.get('action', 'close')})
    return out


def _discover_services(services_backend, approved_services, *, on_demand=()):
    excluded = {s.casefold() for s in on_demand}
    if approved_services is not None and excluded:
        approved_services = [s for s in approved_services if s.casefold() not in excluded]
    if approved_services is not None and len(approved_services) == 0:
        return {'items': [], 'warnings': []}
    default_set = {s.casefold() for s in gpu_services.GPU_OFF_NVIDIA_SERVICES}
    if (approved_services is not None
            and services_backend is gpu_services
            and any(s.casefold() not in default_set for s in approved_services)):
        found = services_backend.discover_for_gpu_off(approved_names=approved_services)
    else:
        found = services_backend.discover_for_gpu_off()
    if approved_services is None and not excluded:
        return found
    allowed = None if approved_services is None else {s.casefold() for s in approved_services}

    def include(item):
        name = str(item.get('service_name') or item.get('name') or '').casefold()
        return name not in excluded and (allowed is None or name in allowed)

    filtered = [
        item for item in (found.get('items') or [])
        if item.get('kind') != 'service' or include(item)
    ]
    return {'items': filtered, 'warnings': list(found.get('warnings') or [])}


def _restore_services(services_backend, op):
    backend = services_backend or gpu_services
    try:
        if hasattr(backend, 'restore_op'):
            result = backend.restore_op(op['op_id'])
        else:
            result = backend.restore_stopped(op['services_stopped'], op_id=op['op_id'])
        op['services_started'] = result.get('started') or []
        ok = result.get('success') is True and all(
            r.get('success') for r in result.get('results', []))
        return {'ok': ok, 'summary': result.get('summary') or (
            '本轮服务已恢复。' if ok else '服务未全部恢复，请重试。')}
    except Exception as exc:
        return {'ok': False, 'summary': '本轮服务恢复未完成：' + str(exc)}


def _make_cleanup(owner):
    kwargs = {'self_tree': owner.self_tree} if owner.self_tree else {}
    if owner.approved_services is not None and owner._custom_cleanup_factory is False:
        kwargs['approved_services'] = owner.approved_services
    return owner.cleanup_factory(owner.backend, include_system=owner.include_system,
                                 record=owner.record, **kwargs)


def _populate_services(owner, found):
    owner.warnings.extend(found.get('warnings') or [])
    known_ids = {item['id'] for item in owner.items}
    for item in found.get('items') or []:
        if item.get('id') in known_ids or item.get('kind') != 'service':
            continue
        owner.service_items.append(item)
        preview = {key: item[key] for key in ('id', 'kind', 'name', 'pid', 'action') if key in item}
        if item.get('service_name'):
            preview['service_name'] = item['service_name']
        owner.items.append(preview)
        svc_name = item.get('service_name') or item.get('name')
        owner.targets.append({
            'id': item['id'], 'kind': 'service',
            'pid': item.get('pid') or 0, 'name': item.get('name'),
            'action': item.get('action', 'stop_service'),
            'service_name': svc_name,
            'path': f"{item.get('name')} [服务：{svc_name}]",
        })
        known_ids.add(item['id'])


def _ui_occupies(plan, record):
    current = gpu_cleanup.rows(record, plan.cleanup.luid)
    cache = {}
    for item in plan.cleanup.targets:
        if item['kind'] != 'self_ui':
            continue
        for pid, created in item['members']:
            if pid in current:
                p = gpu_cleanup.inspect_process(pid, cache, plan.cleanup.native)
                if not p or p['created'] == created:
                    return True
    return False


class _BaseAdapter:
    action = 'blocked'
    include_system = True

    def prepare(self, owner):
        raise NotImplementedError

    def lock_context(self, owner):
        return gpu_modes.operation_lock()

    def run(self, owner, op, choices, close, release_ui):
        raise NotImplementedError

    @staticmethod
    def _in_flight(owner, op):
        store = getattr(owner, 'op_store', None)
        if store is not None and hasattr(store, 'in_flight'):
            return store.in_flight(op.get('op_id'))
        return nullcontext()

    @staticmethod
    def _write_op(owner, op, *, status, driver_disabled, power_backend, restore_stage=None):
        if owner.op_store is None:
            return
        try:
            entry = {
                'op_id': op['op_id'],
                'action': op['action'],
                'profile_id': owner.profile_id,
                'target_instance_id': op['initial_instance'],
                'location_paths': list(op.get('location_paths') or []),
                'initial_state': op['initial_state'],
                'driver_disabled_by_op': bool(driver_disabled),
                'power_backend': power_backend,
                'services_stopped': list(op.get('services_stopped') or []),
                'pending_restore': True,
                'status': status,
            }
            if restore_stage:
                entry['restore_stage'] = restore_stage
            owner.op_store.write(entry)
        except Exception as exc:
            raise RuntimeError('独显操作记录保存失败，已停止后续操作：' + str(exc)) from exc

    @staticmethod
    def _clear_op(owner):
        if owner.op_store is not None:
            owner.op_store.clear()


class ReleaseAdapter(_BaseAdapter):
    """Tier 1: release/migrate user apps occupying dGPU without driver or power writes."""
    action = 'release'
    include_system = False

    def prepare(self, owner):
        record = owner.record
        if _dgpu_state(record) != 'enabled':
            raise RuntimeError(owner.action_reason or '独显当前未启用，无需释放占用。')
        owner.power = None
        owner.desktop_guard = None
        owner.cleanup = _make_cleanup(owner)
        owner.targets = list(owner.cleanup.targets)
        owner.skipped = list(getattr(owner.cleanup, 'skipped', []))
        owner.system_contexts = list(getattr(owner.cleanup, 'system_contexts', owner.system_contexts))
        owner.items = _preview(owner.cleanup)

    def lock_context(self, owner):
        return nullcontext()

    def _preflight(self, owner, op):
        current = owner.backend.snapshot()
        if (not op['initial_instance']
                or current.get('target_instance_id') != op['initial_instance']
                or _dgpu_state(current) != 'enabled'):
            raise RuntimeError('设备或驱动状态已变化，请重新检查。')
        return current

    def run(self, owner, op, choices, close, release_ui):
        current, cleanup = owner.record, None
        try:
            current = self._preflight(owner, op)
            if owner.cleanup:
                if release_ui:
                    owner.cleanup.check(current, close, allow_ui=True, allow_unselected=True)
                    op['stage'] = 'ui_release'
                    release_ui()
                    current = self._preflight(owner, op)
                    if _ui_occupies(owner, current):
                        time.sleep(0.3)
                        current = self._preflight(owner, op)
                        if _ui_occupies(owner, current):
                            raise RuntimeError('Vagus 界面仍在使用独显，未释放其他应用。')
                    op['stages'].append('ui_release')
                op['stage'] = 'cleanup'
                cleanup = owner.cleanup.execute(
                    acknowledged=True, choices=choices, record=current,
                    check_after=False, op_id=op['op_id'],
                    keep_transient_prefs=False, allow_unselected=True,
                )
                op['stages'].append('cleanup')
            op['stage'] = 'recheck'
            current = owner.backend.snapshot()
            op['stages'].append('recheck')
            remaining = _blocking_processes(current, owner.cleanup)
            if not remaining:
                tail = '已释放所选应用的独显占用（独显仍保持启用，可被其他程序唤醒）。'
            else:
                tail = f'已执行所选释放操作；仍有 {len(remaining)} 个占用进程未退出（独显保持启用）。'
            parts = [(cleanup or {}).get('summary', ''), '\n'.join(owner.warnings), tail]
            return owner._result(True, '\n\n'.join(p for p in parts if p).strip(), op, current,
                                 cleanup=cleanup, items=(cleanup or {}).get('items'),
                                 remaining=remaining, driver_off_verified=False)
        except Exception as exc:
            return owner._abort(op, current, op['stage'], '释放独显占用未完成：' + str(exc), cleanup)


class PnpDisplayAdapter(_BaseAdapter):
    """Tier 2: standard cross-model CM_Disable_DevNode (no GPIO / Eco / Explorer recycle)."""
    action = 'disable'
    include_system = True

    def prepare(self, owner):
        record = owner.record
        if record.get('admin') is not True:
            raise RuntimeError('需要管理员权限；请以管理员身份运行 Vagus。')
        if _dgpu_state(record) != 'enabled':
            raise RuntimeError(owner.action_reason or '独显驱动尚未正常启动，不能执行标准停用。')
        facts = record.get('facts') or {}
        if facts and (facts.get('igpu_ready') is not True or facts.get('outputs_on_igpu') is not True):
            raise RuntimeError(facts.get('display_reason') or facts.get('igpu_reason')
                               or '活动屏幕未确认均由核显输出，禁止停用独显。')
        owner.power = None
        owner.desktop_guard = None
        owner.cleanup = _make_cleanup(owner)
        owner.targets = list(owner.cleanup.targets)
        owner.skipped = list(getattr(owner.cleanup, 'skipped', []))
        owner.system_contexts = list(getattr(owner.cleanup, 'system_contexts', owner.system_contexts))
        owner.items = _preview(owner.cleanup)
        if owner.services_backend is not None:
            try:
                found = _discover_services(owner.services_backend, owner.approved_services)
            except Exception:
                owner.close()
                raise
            _populate_services(owner, found)

    def _preflight(self, owner, op):
        current = owner.backend.snapshot()
        if current.get('admin') is not True:
            raise RuntimeError('需要管理员权限；请以管理员身份运行 Vagus。')
        if (not op['initial_instance']
                or current.get('target_instance_id') != op['initial_instance']
                or _dgpu_state(current) != 'enabled'):
            raise RuntimeError('设备或驱动状态已变化，请重新检查。')
        facts = current.get('facts') or {}
        if facts:
            if facts.get('igpu_ready') is not True or facts.get('outputs_on_igpu') is not True:
                raise RuntimeError(facts.get('display_reason') or facts.get('igpu_reason') or '显示输出不在核显上。')
            if facts.get('pnp_ready') is not True:
                raise RuntimeError(facts.get('pnp_reason') or '当前设备条件不允许停用。')
        return current

    def run(self, owner, op, choices, close, release_ui):
        current, cleanup = owner.record, None
        try:
            current = self._preflight(owner, op)
            self._write_op(owner, op, status='in_progress', driver_disabled=False,
                           power_backend=None)
            op['intent_saved'] = True
            if owner.cleanup:
                if release_ui:
                    owner.cleanup.check(current, close, allow_ui=True)
                    op['stage'] = 'ui_release'
                    release_ui()
                    current = self._preflight(owner, op)
                    if _ui_occupies(owner, current):
                        time.sleep(0.3)
                        current = self._preflight(owner, op)
                        if _ui_occupies(owner, current):
                            raise RuntimeError('Vagus 界面仍在使用独显，未关闭其他应用。')
                    op['stages'].append('ui_release')
                op['stage'] = 'cleanup'
                op['service_attempted'] = any(t['kind'] == 'service' for t in owner.cleanup.targets)
                cleanup = owner.cleanup.execute(
                    acknowledged=True, choices=choices, record=current,
                    check_after=False, op_id=op['op_id'], keep_transient_prefs=True,
                )
                op['stages'].append('cleanup')
                op['services_stopped'] = [r['service_name'] for r in cleanup['items']
                                          if r.get('service_name') and r['success']]
            op['stage'] = 'services'
            if owner.service_items and owner.services_backend:
                op['service_attempted'] = True
                prep = owner.services_backend.execute_for_gpu_off(owner.service_items, op_id=op['op_id'])
                op['stages'].append('services')
                op['services_stopped'].extend(prep.get('stopped_services') or [])
                if prep.get('service_errors'):
                    raise RuntimeError('；'.join(prep['service_errors']))
                owner.warnings.extend(prep.get('warnings') or [])
            op['stage'] = 'recheck'
            current = owner.backend.snapshot()
            op['stages'].append('recheck')
            if current.get('admin') is not True:
                raise RuntimeError('需要管理员权限。')
            if (current.get('target_instance_id') != op['initial_instance']
                    or _dgpu_state(current) != 'enabled'):
                raise RuntimeError('设备或驱动状态已变化，未继续操作。')
            facts = current.get('facts') or {}
            if facts and (facts.get('igpu_ready') is not True or facts.get('outputs_on_igpu') is not True):
                raise RuntimeError(facts.get('display_reason') or '显示输出已变更，未继续操作。')
            remaining = current.get('blocking_gpu_processes')
            if ((current.get('activity') or {}).get('known') is not True
                    or current.get('activity_deferred') or not isinstance(remaining, list)):
                raise RuntimeError('无法确认最新独显占用，请重新检查。')
            if remaining:
                retry = (cleanup or {}).get('retry_plan') or {}
                if retry.get('items'):
                    raise RuntimeError(_reason(current) + '（GPU 子进程迁核显重试仍未生效）')
                raise RuntimeError(_reason(current))
        except Exception as exc:
            return owner._abort(op, current, op['stage'], '独显未停用：' + str(exc), cleanup)

        op['stage'] = 'driver'
        try:
            igpu_id = (owner.record or {}).get('igpu_instance_id')
            if hasattr(owner.backend, 'pnp_set_enabled'):
                report = owner.backend.pnp_set_enabled(
                    op['initial_instance'], False, igpu_instance_id=igpu_id)
            else:
                report = owner.backend.set_enabled(False, acknowledged=True)
            live = report.get('after_snapshot') if isinstance(report, dict) else None
            if not isinstance(live, dict):
                live = _snapshot_fast(owner.backend)
            if (live.get('target_instance_id') != op['initial_instance']
                    or _dgpu_state(live) != 'disabled'):
                raise RuntimeError('标准停用读回未确认代码 22。')
            current = live
            op['driver_disabled_by_op'] = True
            op['stages'].append('driver')
            self._write_op(owner, op, status='completed', driver_disabled=True, power_backend=None)
            parts = [(cleanup or {}).get('summary', ''), '\n'.join(owner.warnings),
                     '独显驱动已停用（标准停用不保证物理供电轨完全断电）。']
            return owner._result(
                True, '\n\n'.join(p for p in parts if p).strip(), op, current,
                cleanup=cleanup, items=(cleanup or {}).get('items'), driver_off_verified=True,
            )
        except Exception as exc:
            detail = '停用独显驱动失败：' + str(exc)
            try:
                live = _snapshot_fast(owner.backend)
                if (live.get('target_instance_id') == op['initial_instance']
                        and _dgpu_state(live) == 'enabled'):
                    res = owner._abort(op, live, 'driver', detail, cleanup)
                    if not res.get('recovery_needed'):
                        self._clear_op(owner)
                    else:
                        self._write_op(owner, op, status='recovery_needed',
                                       driver_disabled=False, power_backend=None)
                    return res
            except Exception as check_err:
                detail += '\n' + str(check_err)
            self._write_op(owner, op, status='recovery_needed',
                           driver_disabled=True, power_backend=None)
            return owner._result(False, detail + '\n请使用“恢复独显”恢复设备与服务。',
                                 op, current, cleanup=cleanup, recovery_needed=True, failed_stage='driver')


class So6110CutAdapter(_BaseAdapter):
    """Tier 3: SO6110 verified cut path (cleanup -> PnP disable -> GPIO40/9 power cut)."""
    action = 'cut'
    include_system = True

    @staticmethod
    def _check_power(owner, current):
        if current.get('cut_supported') is False:
            raise RuntimeError(current.get('cut_driver_reason') or '当前设备不支持 GPIO 断电。')
        # The production activity snapshot already checked policy, GPIO
        # and the domain journal. Reuse only this exact snapshot's result.
        check = current.get('cut_preflight') if owner.power is gpu_power else None
        if check is None:
            preflight = getattr(owner.power, 'preflight', None)
            if preflight is None:
                return
            check = preflight(current)
        if not check.get('ok'):
            raise RuntimeError('；'.join(check.get('blockers') or ['当前状态不允许关闭独显。']))

    def prepare(self, owner):
        record = owner.record
        _access(record)
        state = _dgpu_state(record)
        if state in ('enabled', 'disabled'):
            self._check_power(owner, record)
            if getattr(owner.power, '__name__', '') == 'gpu_power':
                elapsed = _recent_restore_elapsed_s()
                if elapsed is not None and 0 <= elapsed < RAPID_CYCLE_COOLDOWN_S:
                    owner.warnings.append(
                        f'距离上次恢复独显仅 {elapsed:.0f} 秒（建议间隔 ≥{int(RAPID_CYCLE_COOLDOWN_S)} 秒），'
                        '连续快切可能引起瞬态限功。')
        if state == 'enabled':
            owner.cleanup = _make_cleanup(owner)
            owner.targets = list(owner.cleanup.targets)
            owner.skipped = list(getattr(owner.cleanup, 'skipped', []))
            owner.system_contexts = list(getattr(owner.cleanup, 'system_contexts', owner.system_contexts))
            owner.items = _preview(owner.cleanup)
        if state in ('enabled', 'disabled') and owner.services_backend is not None:
            try:
                # Stop both NVIDIA containers on cut (local before display) so they
                # rebind cleanly to the rediscovered dGPU LUID on restore (prevents
                # stale DisplaySessionContainer/UXD state from breaking Advanced
                # Optimus and reinitializes tray/session plugins).
                found = _discover_services(owner.services_backend, owner.approved_services)
            except Exception:
                owner.close()
                raise
            _populate_services(owner, found)
        elif state == 'missing':
            try:
                gpio_state = owner.power.read_gpio_state()
            except Exception as exc:
                raise RuntimeError('独显未枚举，且无法确认 GPIO 状态：' + str(exc)) from exc
            if gpio_state.get('gpio_low') is not True:
                raise RuntimeError('独显未枚举；请先恢复独显，或在常用页切换到标准模式并重启。')
        elif state != 'disabled':
            raise RuntimeError(_reason(record))

    def _preflight(self, owner, op):
        current = owner.backend.snapshot()
        _access(current)
        if (not op['initial_instance'] or current.get('target_instance_id') != op['initial_instance']
                or _dgpu_state(current) != op['initial_state']
                or op['initial_state'] not in ('enabled', 'disabled')):
            raise RuntimeError('设备或驱动状态已变化，请重新检查。')
        if op['initial_state'] == 'enabled' and (current.get('can_prepare_disable') is not True
                                                  or current.get('action', 'cut') != 'cut'):
            raise RuntimeError(_reason(current))
        self._check_power(owner, current)
        return current

    @staticmethod
    def _check_released(current, op, cleanup):
        _access(current)
        if (current.get('target_instance_id') != op['initial_instance']
                or _dgpu_state(current) != op['initial_state']):
            raise RuntimeError('设备或驱动状态已变化，未继续操作。')
        if op['initial_state'] != 'enabled':
            return
        remaining = current.get('blocking_gpu_processes')
        if ((current.get('activity') or {}).get('known') is not True
                or current.get('activity_deferred') or not isinstance(remaining, list)):
            raise RuntimeError('无法确认最新独显占用，请重新检查。')
        if remaining or current.get('can_disable') is not True or current.get('action', 'cut') != 'cut':
            if remaining and ((cleanup or {}).get('retry_plan') or {}).get('items'):
                raise RuntimeError(_reason(current) + '（GPU 子进程迁核显重试仍未生效）')
            raise RuntimeError(_reason(current))

    def run(self, owner, op, choices, close, release_ui):
        current, cleanup = owner.record, None

        def select_system(targets, after_apps):
            nonlocal current
            op['stage'] = 'recheck'
            # With no intervening app cleanup the preflight is already fresh.
            if after_apps:
                current = self._preflight(owner, op)
            live = gpu_cleanup.rows(current, owner.cleanup.luid)
            blocking = current.get('blocking_gpu_processes')
            if (current.get('activity_deferred') or not isinstance(blocking, list)
                    or {row['pid'] for row in blocking} != set(live)):
                raise RuntimeError('无法确认最新独显占用，未暂停服务。')
            confirmed = {pid for t in targets for pid, _ in t['members']}
            if live.keys() - confirmed:
                raise RuntimeError('仍有应用或新增进程占用独显，未暂停服务。')
            pending = [t for t in targets if any(pid in live for pid, _ in t['members'])]
            op['stage'] = 'services'
            op['service_attempted'] = any(t['kind'] == 'service' for t in pending)
            return {t['id'] for t in pending}

        try:
            current = self._preflight(owner, op)
            self._write_op(owner, op, status='in_progress', driver_disabled=False,
                           power_backend='so6110_gpio' if op['initial_state'] == 'disabled' else None)
            op['intent_saved'] = True
            if owner.cleanup:
                op['stage'] = 'cleanup'
                if release_ui:
                    owner.cleanup.check(current, close, allow_ui=True)
                    op['stage'] = 'ui_release'
                    release_ui()
                    current = self._preflight(owner, op)
                    if _ui_occupies(owner, current):
                        time.sleep(0.3)
                        current = self._preflight(owner, op)
                        if _ui_occupies(owner, current):
                            raise RuntimeError('Vagus 界面仍在使用独显，未关闭其他应用。')
                    op['stages'].append('ui_release')
                op['stage'] = 'cleanup'
                cleanup = owner.cleanup.execute(acknowledged=True, choices=choices, record=current,
                                               check_after=False, op_id=op['op_id'],
                                               keep_transient_prefs=True, select_system=select_system)
                op['stages'].append('cleanup')
                op['services_stopped'] = [r['service_name'] for r in cleanup['items']
                                          if r.get('service_name') and r['success']]
                # An application or its replacement GPU process can still hold
                # the adapter. Avoid cycling any additional NVIDIA containers.
                if owner.service_items and any(row.get('kind') in ('app', 'gpu_child')
                                               for row in cleanup['items']):
                    op['stage'] = 'recheck'
                    current = owner.backend.snapshot()
                    self._check_released(current, op, cleanup)
            op['stage'] = 'services'
            if owner.service_items and owner.services_backend:
                op['service_attempted'] = True
                prep = owner.services_backend.execute_for_gpu_off(owner.service_items, op_id=op['op_id'])
                op['stages'].append('services')
                op['services_stopped'].extend(prep.get('stopped_services') or [])
                if prep.get('service_errors'):
                    raise RuntimeError('；'.join(prep['service_errors']))
                owner.warnings.extend(prep.get('warnings') or [])
            elif owner.container_prep:
                prep = owner.container_prep() or {}
                owner.warnings.extend(prep.get('warnings') or [])
            op['stage'] = 'recheck'
            current = owner.backend.snapshot()
            op['stages'].append('recheck')
            self._check_released(current, op, cleanup)
        except Exception as exc:
            return owner._abort(op, current, op['stage'], '独显未关闭：' + str(exc), cleanup)

        baseline = None
        if getattr(owner.power, '__name__', '') == 'gpu_power':
            try:
                baseline = gpu_performance.capture_baseline(instance=op.get('initial_instance'))
            except Exception as exc:
                baseline = {'available': False, 'error': str(exc)}
            if op['initial_state'] == 'enabled':
                try:
                    settle = _wait_power_idle(op.get('initial_instance'), baseline=baseline)
                except Exception:
                    settle = None
                if settle and settle.get('waited_s', 0) > 0 and not settle.get('settled'):
                    final_w = settle.get('final_w')
                    w_text = f'{final_w:.1f} W' if isinstance(final_w, (int, float)) else '未知'
                    owner.warnings.append(
                        f"断电前独显功耗仍偏高（{w_text}），已等待 {settle['waited_s']:.1f} 秒回落后继续断电。")
        try:
            self._write_op(owner, op, status='in_progress', driver_disabled=False,
                           power_backend='so6110_gpio')
        except Exception as exc:
            return owner._abort(op, current, 'journal', str(exc), cleanup)
        if op['initial_state'] == 'enabled':
            try:
                identity = {'expected_instance': op['initial_instance']} if current.get('cut_supported') else {}
                report = owner.backend.set_enabled(False, acknowledged=True, **identity)
                live = report.get('after_snapshot') if isinstance(report, dict) else None
                if not isinstance(live, dict):
                    live = _snapshot_fast(owner.backend)
                if (live.get('target_instance_id') != op['initial_instance']
                        or _dgpu_state(live) != 'disabled'):
                    raise RuntimeError('驱动停用读回未确认。')
                current = live
                op['driver_disabled_by_op'] = True
                op['stages'].append('driver')
            except Exception as exc:
                detail = '停用独显驱动失败：' + str(exc)
                try:
                    live = _snapshot_fast(owner.backend)
                    if live.get('target_instance_id') == op['initial_instance']:
                        if _dgpu_state(live) == 'enabled':
                            res = owner._abort(op, live, 'driver', detail, cleanup)
                            return res
                        if _dgpu_state(live) == 'disabled':
                            recovered = owner._recover_driver_and_services(op, live)
                            if recovered['ok']:
                                self._clear_op(owner)
                            else:
                                self._write_op(owner, op, status='recovery_needed',
                                               driver_disabled=True, power_backend='so6110_gpio')
                            return owner._result(False, detail + '\n' + recovered['summary'], op, live,
                                                cleanup=cleanup, recovery_needed=not recovered['ok'],
                                                failed_stage='driver')
                except Exception as rollback_error:
                    detail += '\n' + str(rollback_error)
                self._write_op(owner, op, status='recovery_needed',
                               driver_disabled=op.get('driver_disabled_by_op', False),
                               power_backend='so6110_gpio')
                return owner._result(False, detail + '\n驱动恢复未确认，请使用“恢复独显”。',
                                    op, current, cleanup=cleanup, recovery_needed=True, failed_stage='driver')
        else:
            op['stages'].append('already_disabled')
        try:
            cut_kwargs = {'op_id': op['op_id']}
            if baseline is not None:
                cut_kwargs['performance_baseline'] = baseline
            power = owner.power.cut(**cut_kwargs)
        except Exception as exc:
            res = owner._handle_power_failure(exc, op, cleanup, current)
            if res.get('recovery_needed'):
                self._write_op(owner, op, status='recovery_needed',
                               driver_disabled=op.get('driver_disabled_by_op', False),
                               power_backend='so6110_gpio')
            else:
                self._clear_op(owner)
            return res
        op['stages'].append('power')
        self._write_op(owner, op, status='completed',
                       driver_disabled=op.get('driver_disabled_by_op', False),
                       power_backend='so6110_gpio')
        parts = [(cleanup or {}).get('summary', ''), '\n'.join(owner.warnings),
                 power.get('summary', '独显关闭流程已完成。')]
        return owner._result(True, '\n\n'.join(part for part in parts if part).strip(),
                            op, current, cleanup=cleanup, items=(cleanup or {}).get('items'),
                            power=power, driver_off_verified=True)


_ADAPTERS = {
    'release': ReleaseAdapter,
    'disable': PnpDisplayAdapter,
    'cut': So6110CutAdapter,
}


class OffPlan:
    def __init__(self, backend, *, action=None, power_backend=None, cleanup_factory=None,
                 container_prep=None, desktop_guard=None, services_backend=None,
                 self_tree=None, op_id=None, op_store=None):
        self.op_id = op_id or uuid.uuid4().hex
        self.backend = backend
        self.power = power_backend or gpu_power
        self._custom_cleanup_factory = cleanup_factory is not None
        self.cleanup_factory = cleanup_factory or gpu_cleanup.Plan
        self.container_prep = container_prep
        self.desktop_guard = desktop_guard
        self.services_backend = (services_backend if services_backend is not None else
                                 None if container_prep is not None else gpu_services)
        self.self_tree = self_tree
        self.op_store = _resolve_op_store(backend, op_store)
        self.cleanup = None
        self.targets, self.skipped, self.system_contexts = [], [], []
        self.items, self.service_items, self.warnings = [], [], []
        self.closed = False
        self.executing = False

        record = backend.snapshot()
        self.record = record
        self.system_contexts = list(record.get('system_display_processes') or [])
        self.profile = record.get('profile')
        self.profile_id = record.get('profile_id') or (self.profile or {}).get('profile_id')
        self.approved_services = (self.profile or {}).get('approved_services')

        resolved = action if action is not None else (
            record['action'] if 'action' in record else 'cut')
        self.action = resolved
        self.action_reason = str(record.get('action_reason') or '')
        if resolved == 'cut' and record.get('cut_supported') is False:
            raise RuntimeError(record.get('cut_driver_reason') or '当前设备不支持 GPIO 断电。')
        if resolved == 'disable' and record.get('cut_driver_reason'):
            self.warnings.append(record['cut_driver_reason'] + '本次只停用 Windows 独显驱动，不保证降低功耗。')
        if resolved == 'blocked':
            raise RuntimeError(self.action_reason or _reason(record))
        adapter_cls = _ADAPTERS.get(resolved)
        if adapter_cls is None:
            raise RuntimeError(f'不支持的独显操作类型：{resolved}')
        self.adapter = adapter_cls()
        self.include_system = self.adapter.include_system
        self.adapter.prepare(self)

    def close(self):
        if not self.closed:
            self.closed = True
            if self.cleanup is not None:
                self.cleanup.close()

    def _restore_services(self, op):
        return _restore_services(self.services_backend, op)

    def _abort(self, op, record, stage, reason, cleanup=None):
        restored = self._restore_services(op) if op.get('service_attempted') else None
        remaining = _blocking_processes(record, self.cleanup, cleanup)
        if stage == 'recheck':
            details = list(dict.fromkeys(f"{r['host_name']} {r['close_status']}"
                                         for r in remaining if r.get('close_status')))
            if details:
                reason += '\n' + '\n'.join(details[:3])
        if restored:
            reason += '\n' + restored['summary']
        failed = bool(restored and not restored['ok'])
        op['rollback_status'] = 'failed' if failed else 'restored' if restored else 'not_needed'
        if not failed and op.get('intent_saved'):
            self.adapter._clear_op(self)
        if (failed and op['action'] == 'cut' and op['initial_state'] == 'enabled'
                and not op['driver_disabled_by_op']):
            # A service stop may fail before the driver operation even starts.
            # Keep its op_id reachable without treating it as a power failure.
            self.adapter._write_op(self, op, status='recovery_needed', driver_disabled=False,
                                   power_backend=None, restore_stage='services')
        return self._result(False, reason, op, record, cleanup=cleanup,
                            items=(cleanup or {}).get('items'), recovery_needed=failed,
                            remaining=remaining, failed_stage=stage)

    def _result(self, success, summary, op, record, *, cleanup=None, items=None, power=None,
                remaining=None, recovery_needed=False, log_path=None, failed_stage=None,
                driver_off_verified=False):
        out = {'success': bool(success), 'summary': summary, 'op_id': op['op_id'],
               'action': op['action'], 'rollback_status': op.get('rollback_status', 'not_needed'),
               'services_started': op.get('services_started') or [],
               'cleanup': cleanup, 'power': power, 'items': items or [],
               'recovery_needed': bool(recovery_needed),
               'driver_off_verified': bool(driver_off_verified),
               'stages': list(op.get('stages') or []),
               'nvidia_state': _dgpu_state(record) if isinstance(record, dict) else None}
        if remaining is not None:
            out['remaining_processes'] = remaining
        if failed_stage:
            out['failed_stage'] = failed_stage
        if log_path:
            out['log_path'] = log_path
        retry_plan = (cleanup or {}).get('retry_plan') if isinstance(cleanup, dict) else None
        if retry_plan:
            out['retry_plan'] = retry_plan
        return out

    def _recover_driver_and_services(self, op, live):
        if live.get('target_instance_id') != op.get('initial_instance'):
            return {'ok': False, 'summary': '设备身份变化，未追加恢复；请使用“恢复独显”。'}
        after = live
        if _dgpu_state(live) != 'enabled':
            if not live.get('can_enable'):
                return {'ok': False, 'summary': '当前不允许重新启用驱动：' + '；'.join(
                    (live.get('reasons') or {}).get('enable') or [])}
            try:
                identity = {'expected_instance': op['initial_instance']} if live.get('cut_supported') else {}
                self.backend.set_enabled(True, **identity)
                after = _snapshot_fast(self.backend)
            except Exception as exc:
                return {'ok': False, 'summary': '重新启用独显驱动失败：' + str(exc)}
        if (_dgpu_state(after) != 'enabled'
                or after.get('target_instance_id') != op['initial_instance']):
            return {'ok': False, 'summary': '独显驱动未恢复到运行状态。', 'snapshot': after}
        sample = getattr(self.backend, 'restore_sample', None) if after.get('cut_supported') else None
        if sample and op.get('service_attempted'):
            check = _wait_restore_stable(sample, op['initial_instance'], check_display=False)
            if not check['stable']:
                return {'ok': False, 'summary': check['reason'] + ' 暂未启动服务，请点击“恢复独显”。'}
        restored = (self._restore_services(op) if op.get('service_attempted')
                    else {'ok': True, 'summary': '无需恢复服务。'})
        op['rollback_status'] = 'restored' if restored['ok'] else 'failed'
        return {'ok': restored['ok'], 'summary': '已重新启用独显驱动。\n' + restored['summary'],
                'snapshot': after}

    def _handle_power_failure(self, exc, op, cleanup, live):
        # A missing outcome after entering a hardware operation is uncertain.
        gpio_attempted = getattr(exc, 'gpio_attempted', None) is not False
        op['gpio_attempted'] = gpio_attempted
        op['domain_changed'] = bool(getattr(exc, 'domain_changed', False))
        op['domain_restored'] = bool(getattr(exc, 'domain_restored', False))
        log = getattr(exc, 'log_path', '')
        op['stages'].append('power_failed')
        try:
            live = _snapshot_fast(self.backend)
        except Exception:
            pass
        items = cleanup.get('items') if cleanup else None
        if gpio_attempted:
            return self._result(
                False, '已尝试 GPIO 供电写入，阶段不明；保留现场与恢复记录，请使用“恢复独显”。' +
                str(exc) + ((' 记录：' + log) if log else ''), op, live, cleanup=cleanup,
                items=items, recovery_needed=True, log_path=log, failed_stage='power')
        if op['driver_disabled_by_op'] and op['initial_state'] == 'enabled':
            if op['domain_changed'] and not op['domain_restored']:
                return self._result(
                    False, '供电前准备失败且域回滚未确认；保留恢复记录，请使用“恢复独显”。' + str(exc),
                    op, live, cleanup=cleanup, items=items, recovery_needed=True,
                    log_path=log, failed_stage='power')
            recovered = self._recover_driver_and_services(op, live)
            if recovered.get('ok'):
                return self._result(
                    False, '独显未关闭：' + str(exc) + '\n已恢复本次停用的驱动与服务。',
                    op, recovered.get('snapshot', live), cleanup=cleanup, items=items,
                    recovery_needed=False, log_path=log, failed_stage='power')
            return self._result(
                False, '独显未关闭：' + str(exc) + '\n' + recovered.get('summary', ''),
                op, recovered.get('snapshot', live), cleanup=cleanup, items=items,
                recovery_needed=True, log_path=log, failed_stage='power')
        if op['initial_state'] == 'disabled':
            if op['domain_changed'] and not op['domain_restored']:
                return self._result(
                    False, '供电前准备失败且域回滚未确认；保留恢复记录，请使用“恢复独显”。' + str(exc),
                    op, live, cleanup=cleanup, items=items, recovery_needed=True,
                    log_path=log, failed_stage='power')
            return self._abort(op, live, 'power', '独显未关闭：' + str(exc), cleanup)
        return self._result(
            False, '独显未关闭：' + str(exc) + ((' 记录：' + log) if log else ''),
            op, live, cleanup=cleanup, items=items, recovery_needed=False,
            log_path=log, failed_stage='power')

    def normal_choices(self):
        return dict(close_ids=[t['id'] for t in self.items if t['kind'] == 'app'],
                    force_ids=[], restart_ids=[])

    def execute(self, acknowledged=False, choices=None, *, release_ui=None):
        if self.closed or self.executing:
            raise RuntimeError('关闭计划已结束或正在执行，请重新检查。')
        self.executing = True
        target_dev = next((d for d in (self.record.get('devices') or [])
                           if d.get('instance_id') == self.record.get('target_instance_id')), None)
        op = dict(
            op_id=self.op_id,
            action=self.action,
            initial_instance=self.record.get('target_instance_id'),
            location_paths=list((target_dev or {}).get('location_paths') or []),
            initial_state=_dgpu_state(self.record),
            services_stopped=[],
            driver_disabled_by_op=False,
            stages=[],
            stage='preflight',
        )
        result = None
        try:
            if acknowledged is not True:
                raise RuntimeError('关闭独显前需要确认待处理名单。')
            close, _ = gpu_cleanup.validate_choices(self.items, choices)
            guard = self.desktop_guard() if self.desktop_guard else nullcontext({})
            with self.adapter.lock_context(self), _LOCK, guard as desktop:
                if desktop and desktop.get('had_shell') is False:
                    raise RuntimeError('桌面和任务栏未同时响应，未关闭应用或停用独显。')
                with self.adapter._in_flight(self, op):
                    result = self.adapter.run(self, op, choices, close, release_ui)
            if desktop:
                result['desktop'] = desktop
                if not desktop.get('alive'):
                    result['summary'] = '桌面或任务栏未恢复响应，请检查资源管理器。\n' + result['summary']
                elif not desktop.get('same_pid'):
                    result['summary'] = '切换期间资源管理器已重新启动，桌面和任务栏现已响应。\n' + result['summary']
            return result
        finally:
            cleanup = (result or {}).get('cleanup') if isinstance(result, dict) else None
            errors = gpu_cleanup.restore_transient_preferences((cleanup or {}).get('preferences'))
            if errors and isinstance(result, dict):
                result['preference_restore_errors'] = errors
                result['summary'] = ((result.get('summary') or '') + '\n图形偏好恢复未完成：' + '；'.join(errors)).strip()
            self.executing = False
            self.close()


def prepare_off(backend, *, action=None, self_tree=None, op_id=None, op_store=None):
    import desktop_guard
    return OffPlan(backend, action=action, desktop_guard=desktop_guard.guard_desktop,
                   self_tree=self_tree, op_id=op_id, op_store=op_store)


def _snapshot_fast(backend):
    if getattr(backend, '_supports_op_store', False) is True or (
            getattr(backend, '__name__', '') == 'gpu_runtime'):
        return backend.snapshot(include_activity=False)
    return backend.snapshot()


def _wait_driver(backend, *, accept_disabled=True):
    current = None
    for attempt in range(21):
        current = _snapshot_fast(backend)
        state = _dgpu_state(current)
        if state == 'enabled' or (state == 'disabled' and accept_disabled):
            return current
        if attempt < 20:
            time.sleep(0.25)
    return current


def _wait_restore_stable(sample, instance, *, check_display):
    """Bounded read-only checks. A changed adapter or path starts a fresh run."""
    start = time.monotonic()
    last, streak = None, 0
    reason = ''
    for attempt in range(13):
        try:
            value = sample(instance, check_display=check_display)
            if not value:
                raise RuntimeError('未读到显卡状态。')
            if value != last:
                streak = 0
                reason = '显卡或显示路径仍在变化。'
            last = value
            streak += 1
        except Exception as exc:
            last, streak, reason = None, 0, str(exc)
        if streak >= 3 or attempt == 12 or time.monotonic() - start >= 5:
            break
        time.sleep(0.4)
    return dict(stable=streak >= 3, samples=attempt + 1,
                elapsed_ms=round((time.monotonic() - start) * 1000),
                reason='' if streak >= 3 else reason)


def _services(service_backend=None):
    try:
        return (service_backend or gpu_services).restore_for_gpu()
    except Exception as exc:
        return {'success': False, 'summary': '服务恢复未完成：' + str(exc)}


def restore_services(backend, *, service_backend=None):
    with gpu_modes.operation_lock(), _LOCK:
        current = backend.snapshot()
        if current.get('cut_supported', True):
            _access(current)
        elif current.get('admin') is not True:
            raise RuntimeError('请以管理员身份运行 Vagus。')
        if _dgpu_state(current) != 'enabled':
            raise RuntimeError('请先恢复独显驱动，再恢复 NVIDIA 服务和 FrameView SDK。')
        return _services(service_backend)


def _restore_pnp_disable(backend, snap, active_op, service_backend, store):
    if snap.get('admin') is not True:
        raise RuntimeError('请以管理员身份运行 Vagus。')
    op_id = (active_op or {}).get('op_id')
    expected_instance = (active_op or {}).get('target_instance_id') or snap.get('target_instance_id')
    live_instance = snap.get('target_instance_id')
    state = _dgpu_state(snap)
    if not expected_instance:
        return {'success': False, 'action': 'disable', 'op_id': op_id,
                'summary': '未找到待恢复的目标独显设备实例。'}
    if live_instance and live_instance.upper() != expected_instance.upper():
        return {'success': False, 'action': 'disable', 'op_id': op_id,
                'summary': '当前独显设备实例与停用记录不一致，未执行恢复。'}

    driver = None
    current = snap
    if state == 'enabled':
        driver = {'status': 'already_enabled', 'applied': False}
    elif state == 'disabled':
        if hasattr(backend, 'pnp_set_enabled'):
            driver = backend.pnp_set_enabled(expected_instance, True)
        else:
            driver = backend.set_enabled(True)
        current = driver.get('after_snapshot') if isinstance(driver, dict) else backend.snapshot()
        if not isinstance(current, dict):
            current = backend.snapshot()
        if _dgpu_state(current) != 'enabled':
            return {'success': False, 'action': 'disable', 'op_id': op_id, 'driver': driver,
                    'services': None, 'summary': '标准启用独显驱动未完成，请刷新状态或重启系统。'}
    else:
        return {'success': False, 'action': 'disable', 'op_id': op_id, 'driver': None, 'services': None,
                'summary': f'目标独显当前处于 {state} 状态，无法通过标准驱动恢复。'}

    backend_services = service_backend or gpu_services
    services = None
    if op_id and hasattr(backend_services, 'restore_op'):
        try:
            services = backend_services.restore_op(op_id)
        except Exception as exc:
            services = {'success': False, 'summary': '本轮服务恢复未完成：' + str(exc)}
    services_ok = True if services is None else services.get('success') is True
    if services_ok and store is not None:
        store.clear()
    summary = '独显驱动已重新启用。'
    if services is not None:
        summary += '\n' + services.get('summary', '')
    if not services_ok:
        summary += '\n部分服务未恢复：请在“恢复 NV 服务”中重试。'
    return {'success': services_ok, 'action': 'disable', 'op_id': op_id,
            'driver': driver, 'services': services, 'summary': summary}


def restore(backend, *, power_backend=None, service_backend=None, op_store=None):
    store = _resolve_op_store(backend, op_store)
    with gpu_modes.operation_lock(), _LOCK:
        active_op = store.read() if store is not None else None
        snap = _snapshot_fast(backend)
        if snap.get('cut_restore_blocked'):
            raise RuntimeError((snap.get('facts') or {}).get('recovery_reason')
                               or 'GPIO 驱动不可用，已保留供电恢复记录。')
        if backend is gpu_runtime:
            import gpu_domain
            session = gpu_domain.read_session()
            if (session.get('error') or (active_op or {}).get('corrupt')
                    or (session.get('pending') and active_op and (
                        active_op.get('action') != 'cut' or not active_op.get('op_id')
                        or session.get('op_id') != active_op.get('op_id')))):
                raise RuntimeError('独显恢复记录冲突或损坏，已保留记录，未修改设备。')
            if not active_op and not session.get('pending') and _dgpu_state(snap) == 'enabled':
                return dict(success=True, summary='独显已启用，无需重复恢复。', warnings=[])
        if (isinstance(active_op, dict) and not active_op.get('corrupt')
                and active_op.get('action') == 'disable'):
            return _restore_pnp_disable(backend, snap, active_op, service_backend, store)

        use_cut = (
            power_backend is not None
            or snap.get('restore_action') == 'cut'
            or (isinstance(active_op, dict) and not active_op.get('corrupt') and active_op.get('action') == 'cut')
            or 'cut_supported' not in snap
            or snap.get('cut_supported') is True
        )
        if not use_cut:
            if _dgpu_state(snap) == 'disabled' or (isinstance(active_op, dict) and active_op.get('corrupt')):
                return _restore_pnp_disable(backend, snap, active_op if not (active_op or {}).get('corrupt') else None,
                                            service_backend, store)
            raise RuntimeError('当前没有待恢复的独显停用记录，且当前机型不支持 GPIO 恢复。')

        return _restore_cut(backend, snap, active_op or {}, power_backend or gpu_power,
                            service_backend or gpu_services, store)


def _restore_cut(backend, snap, active_op, pb, service_backend, store):
    op_id = active_op.get('op_id')
    instance = active_op.get('target_instance_id')
    retry_stage = active_op.get('restore_stage')
    if retry_stage and _dgpu_state(snap) == 'unknown' and not snap.get('eco_gate'):
        # DXCore can see an adapter one sample before its PnP node. Wait for
        # a fresh profile and gate rather than inferring permission from disk.
        snap = _wait_driver(backend)
    # A display-only retry must not replay power-on, driver enable or service
    # start, even if Windows has since changed which GPU owns the panel.
    verify_only = (retry_stage == 'display' and instance
                   and _dgpu_state(snap) not in ('disabled', 'missing'))
    power = driver = services = None
    checks = {}
    warnings = []
    sample = getattr(backend, 'restore_sample', None) if 'cut_supported' in snap else None

    def finish(stage, summary):
        success = stage is None
        if store is not None:
            if success:
                store.clear()
            elif not active_op or (active_op.get('action') == 'cut' and active_op.get('op_id') == op_id):
                store.write(dict(active_op, action='cut', op_id=op_id,
                                 status='recovery_needed', restore_stage=stage,
                                 target_instance_id=instance, pending_restore=True))
        if power and power.get('log_path') and power.get('record') and (checks or stage):
            try:
                pb.record_restore_checks(power, checks, stage)
            except Exception as exc:
                summary += '\n恢复检查日志写入失败：' + str(exc)
        return dict(success=success, action='cut', op_id=op_id, power=power, driver=driver,
                    services=services, services_started=(services or {}).get('started') or [],
                    checks=checks, failed_stage=stage, summary=summary, warnings=list(warnings))

    if verify_only and not sample:
        return finish('display', '当前无法复查显示路径，未改动独显供电或服务。')
    if not verify_only:
        _access(snap)
        same_enabled = (_dgpu_state(snap) == 'enabled' and instance
                        and (snap.get('target_instance_id') or '').upper() == instance.upper())
        services_only = active_op.get('power_backend', 'so6110_gpio') is None
        if services_only and not same_enabled:
            return finish('services', '本轮只需恢复服务，原独显尚未确认运行，未改动供电或驱动。')
        if services_only or (retry_stage in ('driver', 'services') and same_enabled):
            current = snap
        else:
            if backend is gpu_runtime and pb is gpu_power:
                if active_op and store is not None:
                    store.write(dict(active_op, status='recovery_needed', restore_stage='power'))
                power = pb.restore(expected_op_id=op_id)
            else:
                power = pb.restore()
            record = power.get('record') or {}
            domain = record.get('domain') or {}
            if op_id and domain.get('op_id') and domain['op_id'] != op_id:
                return finish('identity', '供电域与关闭记录不属于同一轮操作，已保留记录，未修改驱动或服务。')
            op_id = op_id or power.get('op_id') or record.get('op_id')
            current = _wait_driver(backend)
            # Only a verified GPP9 rediscovery can replace the journaled instance.
            instance = ((domain.get('rediscovered_devices') or {}).get('gpu')
                        or instance or domain.get('gpu_instance') or current.get('target_instance_id'))
        live = current.get('target_instance_id')
        if live and instance and live.upper() != instance.upper():
            return finish('driver', '独显设备实例与恢复记录不一致，未修改驱动或服务。')
        if _dgpu_state(current) == 'disabled' and current.get('can_enable'):
            try:
                driver = (backend.set_enabled(True, expected_instance=instance)
                          if sample else backend.set_enabled(True))
            except Exception as exc:
                return finish('driver', '独显驱动启动未确认：' + str(exc))
            if not sample:
                current = _wait_driver(backend, accept_disabled=False)
        if not sample and _dgpu_state(current) != 'enabled':
            reason = '；'.join((current.get('reasons') or {}).get('enable') or [])
            return finish('driver', '供电和端口恢复已执行，独显驱动尚未恢复。' +
                          (reason or '设备尚未重新枚举，请稍后点击“恢复独显”重试。'))
        if sample:
            # The dedicated sample verifies PnP as well as DXCore. Avoid
            # repeated firmware and full display queries during enumeration.
            checks['driver'] = _wait_restore_stable(sample, instance, check_display=False)
            if not checks['driver']['stable']:
                return finish('driver', checks['driver']['reason'] +
                              ' 已保留供电，暂未启动本轮服务，请稍后点击“恢复独显”。')
        if hasattr(service_backend, 'restore_op'):
            try:
                services = service_backend.restore_op(op_id)
            except Exception as exc:
                services = {'success': False, 'summary': '本轮服务恢复未完成：' + str(exc)}
            checks['services'] = {'success': services.get('success') is True,
                                  'started': services.get('started') or []}
        if services is not None and services.get('success') is not True:
            return finish('services', '独显供电、端口和驱动已恢复。' + services.get('summary', '') +
                          '\n部分服务未恢复，请点击“恢复独显”重试。')
    summary = '独显供电、端口和驱动已恢复。'
    if sample:
        checks['display'] = _wait_restore_stable(sample, instance, check_display=True)
        if not checks['display']['stable']:
            return finish('display', checks['display']['reason'] +
                          ' 已保留供电，请暂缓切直连，稍后点击“恢复独显”复查。')
        summary = '独显已恢复，当前显示路径已稳定。'
        if service_backend is gpu_services:
            checks['platform'] = gpu_services.platform_snapshot()
            if backend is gpu_runtime:
                import desktop_guard
                checks['desktop'] = desktop_guard.shell_snapshot()
                if not checks['desktop']['alive']:
                    warnings.append('独显已恢复，但桌面或任务栏未响应，请检查资源管理器。')
            if checks['platform'].get('nvpcf') == 1:
                summary = '独显已恢复，nvpcf 未运行，可用“恢复 NV 服务”检查。'
    if services and services.get('summary'):
        summary += '\n' + services['summary']
    record = (power or {}).get('record') if isinstance(power, dict) else None
    for item in ((power or {}).get('warnings') or []) if isinstance(power, dict) else ():
        if isinstance(item, str) and item and item not in warnings:
            warnings.append(item)
    if isinstance(record, dict):
        for item in (record.get('warnings') or []):
            if isinstance(item, str) and item and item not in warnings:
                warnings.append(item)
    perf_headline = None
    if (service_backend is gpu_services and isinstance(record, dict)
            and record.get('root_instance')):
        try:
            checks['performance'] = gpu_performance.verify(record, instance=instance)
        except Exception as exc:
            checks['performance'] = {'available': False, 'ok': None, 'warnings': [],
                                     'error': str(exc)}
        if checks['performance'].get('error'):
            warnings.append('性能状态复核未完成：' + str(checks['performance']['error']))
        perf_headline = checks['performance'].get('headline')
        link_check = checks['performance'].get('link') or {}
        if link_check and link_check.get('ok') is None:
            warnings.append('独显已恢复，GPP9 链路性能待验证。')
        power_check = checks['performance'].get('power') or {}
        if power_check.get('status') == 'unverified':
            warnings.append('当前供电或档位无法与关电前直接比较，功率待验证。')
        if power_check.get('status') in ('recovered', 'unverified') and power_check.get('note'):
            summary += '\n' + power_check['note']
        warnings.extend(str(item) for item in (checks['performance'].get('warnings') or []) if item)
    warnings = list(dict.fromkeys(warnings))
    if warnings:
        head = perf_headline or warnings[0]
        tail = [item for item in warnings if item != head]
        summary = head + '\n' + summary
        if tail:
            summary += '\n' + '\n'.join(tail)
    return finish(None, summary)
