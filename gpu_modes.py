"""Three boot modes and current-boot bookkeeping. Status reads never write hardware."""
import ctypes as C
from ctypes import wintypes as W
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
import uuid

NAMES = {'eco': 'Eco', 'standard': '标准', 'dedicated': '独显直连'}
STATE = Path(__file__).resolve().parent / 'gpu_boot_state.json'


def boot_id():
    # BootIdentifier alone can equal the persistent Windows BCD loader GUID.
    # Include the kernel's actual boot time (PHNT SystemTimeOfDayInformation).
    class Boot(C.Structure):
        _fields_ = [('id', C.c_ubyte * 16), ('firmware', W.ULONG), ('flags', C.c_ulonglong)]
    api = C.WinDLL('ntdll').NtQuerySystemInformation
    api.argtypes, api.restype = [W.ULONG, C.c_void_p, W.ULONG, C.POINTER(W.ULONG)], C.c_long
    value, size = Boot(), W.ULONG()
    result = api(90, C.byref(value), C.sizeof(value), C.byref(size))
    if result < 0 or size.value != C.sizeof(value) or not any(value.id):
        raise RuntimeError('无法确认本次 Windows 启动标识。')
    class Times(C.Structure):
        _fields_ = [('boot', C.c_longlong), ('now', C.c_longlong),
                    ('zone_bias', C.c_longlong), ('zone_id', W.ULONG), ('reserved', W.ULONG),
                    ('boot_bias', C.c_ulonglong), ('sleep_bias', C.c_ulonglong)]
    times, returned = Times(), W.ULONG()
    result = api(3, C.byref(times), C.sizeof(times), C.byref(returned))
    if result < 0 or returned.value != C.sizeof(times) or times.boot <= 0 or times.boot > times.now:
        raise RuntimeError('无法确认本次 Windows 启动时间。')
    return str(uuid.UUID(bytes_le=bytes(value.id))) + ':' + str(times.boot)


def new_intent(state, target):
    return {'version': 1, 'boot_id': state['boot_id'], 'current': state['current'],
            'target': target, 'phase': 'preparing',
            'requested_at_filetime': time.time_ns() // 100 + 116444736000000000}


def _request_time(journal):
    stamp = journal.get('requested_at_filetime')
    if type(stamp) is int and stamp > 0:
        return stamp
    # Older processes recorded the UTC request time in the backup directory.
    # Use that original time, never the journal mtime (confirmation rewrites it).
    backup = journal.get('backup')
    if isinstance(backup, str):
        name = backup.replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]
        try:
            requested = datetime.strptime(name[:23], '%Y%m%dT%H%M%S_%fZ').replace(tzinfo=timezone.utc)
            elapsed = requested - datetime(1601, 1, 1, tzinfo=timezone.utc)
            return ((elapsed.days * 86400 + elapsed.seconds) * 10000000
                    + elapsed.microseconds * 10)
        except ValueError:
            pass
    return None


def _legacy_session(journal, session):
    """Whether an old loader-only ID and a timestamped ID share the loader."""
    previous = journal['boot_id']
    if ':' in previous or ':' not in session:
        return False
    loader, _, stamp = session.rpartition(':')
    try:
        return uuid.UUID(previous) == uuid.UUID(loader) and int(stamp) > 0
    except ValueError:
        return False


def _same_boot(journal, session):
    if journal['boot_id'] == session:
        return True
    if _legacy_session(journal, session):
        requested = _request_time(journal)
        # A format change alone never proves a reboot. With no original request
        # time, keep pending until fresh EFI proof or a new mode selection.
        return requested is None or int(session.rpartition(':')[2]) <= requested
    return False


def _active_journal(journal):
    """Undo confirmations caused only by upgrading the boot-ID format."""
    confirmed = (journal or {}).get('confirmed_boot_id')
    if (journal and journal['phase'] == 'confirmed' and isinstance(confirmed, str)
            and journal.get('confirmation_evidence') != 'efi-current-request'
            and _request_time(journal) is not None and _legacy_session(journal, confirmed)
            and _same_boot(journal, confirmed)):
        active = journal | {'phase': 'saved', 'rejected_confirmation_boot_id': confirmed}
        active.pop('confirmed_boot_id', None)
        return active
    return journal


@contextmanager
def operation_lock():
    api = C.WinDLL('kernel32', use_last_error=True)
    api.CreateMutexW.argtypes, api.CreateMutexW.restype = [C.c_void_p, W.BOOL, W.LPCWSTR], W.HANDLE
    api.WaitForSingleObject.argtypes, api.WaitForSingleObject.restype = [W.HANDLE, W.DWORD], W.DWORD
    api.ReleaseMutex.argtypes = api.CloseHandle.argtypes = [W.HANDLE]
    handle = api.CreateMutexW(None, False, r'Global\SO6110.GpuMode')
    if not handle:
        raise C.WinError(C.get_last_error())
    acquired = False
    try:
        result = api.WaitForSingleObject(handle, 0)
        acquired = result in (0, 0x80)
        if result == 0x80:
            raise RuntimeError('上次显卡操作异常退出，已中止本次操作，请重新检查恢复状态。')
        if not acquired:
            raise RuntimeError('显卡操作正在进行，请稍后重试。')
        yield
    finally:
        if acquired:
            api.ReleaseMutex(handle)
        api.CloseHandle(handle)


def load_state():
    if not STATE.exists():
        return None
    try:
        record = json.loads(STATE.read_text(encoding='utf-8'))
        if (record['version'] != 1 or record['target'] not in NAMES or
                record['current'] not in (*NAMES, 'unknown') or
                record['phase'] not in ('preparing', 'saved', 'failed', 'confirmed') or
                not isinstance(record['boot_id'], str)):
            raise ValueError('Invalid mode journal')
        return record
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise RuntimeError('显卡启动记录无法读取，请查看诊断记录。') from exc


def save_state(record):
    if STATE.exists():
        try:
            load_state()
        except RuntimeError:
            backup = STATE.with_name('gpu_boot_state.invalid.' + uuid.uuid4().hex + '.json')
            with backup.open('xb') as stream:
                stream.write(STATE.read_bytes())
                stream.flush()
                os.fsync(stream.fileno())
    temporary = STATE.with_name(STATE.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, STATE)
    finally:
        temporary.unlink(missing_ok=True)


def panel_owner(display):
    """Available internal paths also identify the MUX with the lid closed."""
    paths = [p for p in display.get('paths', []) if p.get('internal') and p.get('available')]
    active = [p for p in paths if p.get('active')]
    paths = active or paths
    vendors = set()
    for path in paths:
        name = (path.get('adapter_device_path') or '').upper()
        vendors.add('amd' if 'VEN_1002&' in name else 'nvidia' if 'VEN_10DE&' in name else 'unknown')
    return next(iter(vendors)) if len(vendors) == 1 else 'unknown'


def describe(record, *, display=None, journal='load', session=None):
    if display is None:
        import display_paths
        display = display_paths.snapshot()
    session = session or boot_id()
    journal_error = None
    if journal == 'load':
        try:
            journal = load_state()
        except RuntimeError as exc:
            journal, journal_error = None, str(exc)
    journal = _active_journal(journal)
    config = record.get('gpu_boot_mode')
    disabled = (record.get('port_settings') or {}).get('disabled_requested')
    persistent = record.get('persistent') or {}
    result = record.get('boot_result') or {}
    owner = panel_owner(display)
    eco_confirmed = bool(record.get('boot_result_is_current_action') and result.get('phase') == 60
                         and result.get('action_success') and result.get('poweroff_procedure_entered')
                         and result.get('control_bits_confirmed') and result.get('windows_preloaded')
                         and (result.get('request_consumed') or result.get('persistent_policy_revalidated'))
                         and result.get('windows_start_attempted') and not result.get('windows_start_returned')
                         and (record.get('devices') or {}).get('nvidia_present') is False)
    configured = ('eco' if disabled and persistent.get('enabled') else
                  'dedicated' if config == '独显直连' and disabled is False else
                  'standard' if config == 'Optimus' and disabled is False else 'unknown')
    native = record.get('board_gpu_mode')
    # Standard/Optimus can temporarily drive the panel through NVIDIA. The
    # firmware mode and native mode query distinguish that from Dedicated.
    observed = ('eco' if eco_confirmed and owner == 'amd' else
                'dedicated' if native == 'dedicated' else
                'standard' if native == 'standard' and configured != 'eco' else
                'dedicated' if configured == 'dedicated' and owner == 'nvidia' else
                'standard' if configured == 'standard' and owner == 'amd' else 'unknown')
    if (journal and journal['phase'] == 'failed' and _same_boot(journal, session)
            and journal['current'] == 'eco' and owner == 'amd'
            and (record.get('devices') or {}).get('nvidia_present') is False):
        observed = 'eco'
    # A matching volatile Eco result proves EFI ran after the request was saved,
    # even when Windows retained a kernel session through hybrid startup.
    proof_nonce = result.get('nonce')
    firmware_confirmed = bool(journal and journal['phase'] == 'saved' and journal['target'] == 'eco'
                              and configured == observed == 'eco' and eco_confirmed
                              and persistent.get('current_action') and isinstance(proof_nonce, str)
                              and len(proof_nonce) == 32
                              and (persistent.get('policy') or {}).get('nonce') == proof_nonce)
    same_boot = bool(journal and journal['phase'] in ('preparing', 'saved')
                     and _same_boot(journal, session) and not firmware_confirmed)
    current = journal['current'] if same_boot else observed
    pending, error = None, None
    if journal and journal['phase'] == 'failed' and journal.get('recovery_needed'):
        pending, error = journal['target'], '上次切换未完整撤回，请重新选择目标模式。'
    elif journal and journal['phase'] in ('preparing', 'saved'):
        if journal['phase'] == 'preparing':
            pending, error = journal['target'], '上次切换未完成，请重新选择目标模式。'
        elif same_boot:
            pending = journal['target']
        elif configured != journal['target'] or observed != journal['target']:
            pending, error = journal['target'], '重启后的模式尚未确认，请刷新状态。'
    elif configured != observed:
        pending = configured if configured in NAMES else None
        error = '启动设置与当前模式不一致。'
    if persistent.get('error'):
        error = '启动 Eco 状态读取失败。'
    error = error or journal_error
    runtime = bool(current == 'standard' and configured == 'standard' and owner == 'amd'
                   and pending is None and not error and not persistent.get('policy')
                   and not record.get('pending_request') and not record.get('boot_next_present')
                   and not record.get('board_gpu_error'))
    title = '当前：' + NAMES.get(current, '待确认')
    if pending:
        title += ' → ' + NAMES[pending] + ('（待重启）' if same_boot else '（待确认）')
    return {'current': current, 'configured': configured, 'pending': pending,
            'boot_id': session, 'firmware_boot_confirmed': firmware_confirmed,
            'panel_owner': owner, 'runtime_allowed': runtime,
            'error': error, 'title': title,
            'message': error or ('重启后生效。' if pending else
                                NAMES[current] + ' 模式已生效。' if current in NAMES else '当前模式待确认，请刷新。'),
            'can_switch': current != 'unknown' or configured != 'unknown'}


def confirm_boot(state):
    """Record a completed reboot so later manual BIOS changes are not stale requests."""
    try:
        original = load_state()
        journal = _active_journal(original)
        if journal and journal.get('recovery_needed'):
            raise RuntimeError('上次显卡启动设置尚未完整撤回。')
    except RuntimeError:
        return
    if (journal and journal['phase'] == 'saved'
            and (not _same_boot(journal, state['boot_id']) or state.get('firmware_boot_confirmed'))
            and not state.get('error') and state.get('pending') is None
            and state.get('current') == state.get('configured') == journal['target']):
        journal = journal | {'phase': 'confirmed', 'confirmed_boot_id': state['boot_id'],
                             'confirmation_evidence': ('efi-current-request' if state.get('firmware_boot_confirmed')
                                                       else 'kernel-boot')}
    if journal != original:
        # Serialize with runtime/mode operations; never replace a newer intent.
        with operation_lock():
            if load_state() == original:
                save_state(journal)


def runtime_gate():
    """Called again immediately before every Windows GPU power/driver mutation."""
    try:
        import boot_formats as fmt
        import eco_control as port
        import gpu_boot_mode as config
        from firmware_api import Firmware
        with Firmware() as api:
            setup, pbs = config._read(api)
            port.validate(setup, pbs)
            if config.fields(setup, pbs) != config.HYBRID:
                raise RuntimeError('当前不是标准（Optimus）启动设置。')
            if setup[port.PORT_CONTROL] == 1 and setup[port.DEVICE0] == 0:
                raise RuntimeError('当前为 Eco 启动设置。')
            for name, guid in (('So6110EcoPersistent', fmt.ECO), (fmt.REQUEST, fmt.ECO), ('BootNext', fmt.GLOBAL)):
                data, _attrs, error = api.read(name, guid)
                if data is not None or error not in (2, 203):
                    raise RuntimeError('存在待执行的启动设置。')
        journal = _active_journal(load_state())
        if journal and journal['phase'] in ('preparing', 'saved') and (
                journal['phase'] != 'saved' or _same_boot(journal, boot_id()) or journal['target'] != 'standard'):
            raise RuntimeError('显卡模式尚未重启生效。')
        import display_paths
        if panel_owner(display_paths.snapshot()) != 'amd':
            raise RuntimeError('当前内屏未确认连接核显。')
        from gpu_mode_board import BoardMode
        with operation_lock(), BoardMode() as board:
            if board.read() & 3 != 2:
                raise RuntimeError('原厂模式查询尚未确认标准模式。')
        return {'allowed': True, 'reason': ''}
    except Exception as exc:
        return {'allowed': False, 'reason': '仅已生效的标准模式可使用 Windows 独显开关。' + str(exc)}
