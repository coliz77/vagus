"""Explicit temporary full charge, with a durable, conflict-aware restore token.

Only begin()/finish()/set_temp_charge() write hardware. due() consumes the
caller's battery sample; no service or extra battery polling is installed.
"""
import copy
import json
import os
from pathlib import Path
import threading
import time
import uuid


class ChargeError(RuntimeError):
    pass


LIMITS = (50, 55, 60, 65, 70, 75, 80, 100)
ACTIVE = ('pending', 'active', 'restoring')
_UNSET = object()


def due(token, battery=None, now=None, fresh=True):
    if not token or token.get('status') not in ACTIVE:
        return False
    if token.get('status') in ('pending', 'restoring'):
        return True
    if (time.time() if now is None else now) >= token['expires_at']:
        return True
    if not fresh:
        return False
    battery = battery or {}
    full, remaining = battery.get('max_capacity_mwh'), battery.get('remaining_capacity_mwh')
    return (battery.get('state') == 'OK' and battery.get('ac_online') is True
            and type(full) in (int, float) and full > 0
            and type(remaining) in (int, float) and remaining / full >= 0.99
            and battery.get('charging') is False)


class Controller:
    def __init__(self, backend=None, path=None, clock=time.time):
        if backend is None:
            import blade_control
            backend = blade_control
        self.backend = backend
        self.path = Path(path or Path(__file__).with_name('temporary_charge.json'))
        self.clock = clock
        self.lock = threading.RLock()
        self._cached = _UNSET
        self._percent = None
        self.revision = 0
        self.last_error = ''

    def _load(self):
        if not self.path.exists():
            return None
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise ChargeError('临时充电记录损坏；请保留记录，并在硬件页手动恢复充电上限。') from exc
        if (not isinstance(value, dict) or value.get('version') != 1
                or not isinstance(value.get('id'), str) or not value['id']
                or value.get('status') not in ('pending', 'active', 'restoring', 'restored', 'conflict')
                or type(value.get('original')) is not int or value['original'] not in LIMITS
                or value.get('target') != 100
                or type(value.get('expires_at')) not in (int, float)
                or not 0 < value['expires_at'] < 1e12):
            raise ChargeError('临时充电记录损坏；请保留记录，并在硬件页手动恢复充电上限。')
        return value

    def _save(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + '.tmp')
        with temporary.open('w', encoding='utf-8') as stream:
            stream.write(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)

    def _remember(self, token):
        previous = None if self._cached is _UNSET else self._cached
        if token != previous:
            self.revision += 1
        self._cached = copy.deepcopy(token)
        return self._cached

    def _sync(self, *, reload=False):
        if reload or self._cached is _UNSET:
            self._remember(self._load())
        return copy.deepcopy(self._cached)

    def _resync_after_error(self):
        try:
            self._remember(self._load())
        except ChargeError as exc:
            self.last_error = str(exc)

    def load_token(self):
        """Read the recovery journal without opening a hardware interface."""
        with self.lock:
            return self._sync()

    def token(self):
        return self.load_token()

    def _read_percent(self):
        current = self.backend.charge_snapshot()
        value = current.get('percent')
        if current.get('available') is not True or type(value) is not int or value not in LIMITS:
            raise ChargeError('无法确认原厂充电上限；没有发送充电写入。')
        self._percent = value
        return value

    def state(self, *, force=False):
        with self.lock:
            token = self._sync(reload=force)
            error = ''
            if force or self._percent is None:
                try:
                    self._read_percent()
                except Exception as exc:
                    error = str(exc)
            return {
                'token': token,
                'percent': self._percent,
                'conflict': bool(token and token.get('status') == 'conflict'),
                'error': error or self.last_error,
                'revision': self.revision,
            }

    def snapshot(self):
        with self.lock:
            return {'percent': self._read_percent(), 'token': self._sync(reload=True)}

    def begin(self, hours=12):
        if type(hours) is not int or not 1 <= hours <= 24:
            raise ChargeError('临时充满时限应为 1～24 小时。')
        with self.lock:
            try:
                old = self._sync(reload=True)
                if old and old['status'] in ACTIVE:
                    raise ChargeError('已有临时充电任务，请先结束并恢复原上限。')
                before = self._read_percent()
                if before == 100:
                    raise ChargeError('当前上限已经是 100%；请先在硬件页设置长期上限。')
                token = {'version': 1, 'id': uuid.uuid4().hex, 'status': 'pending',
                         'original': before, 'target': 100, 'created_at': self.clock(),
                         'expires_at': self.clock() + hours * 3600}
                self._save(token)
                self._remember(token)
                self.backend.set_charge_limit(100)
                if self._read_percent() != 100:
                    raise ChargeError('临时充满写入后读回不匹配。')
                token['status'] = 'active'
                self._save(token)
                self._remember(token)
                self.last_error = ''
                return {'ok': True, 'percent': 100, 'token': copy.deepcopy(token), 'changed': True}
            except Exception as error:
                self._resync_after_error()
                if isinstance(error, ChargeError):
                    raise
                raise ChargeError('临时充满未确认；保留了恢复记录，请刷新或结束临时充电。') from error

    def finish(self, token_id=None):
        with self.lock:
            try:
                token = self._sync(reload=True)
                if not token or token['status'] not in ACTIVE:
                    return {'ok': True, 'token': token, 'changed': False, 'percent': self._percent}
                if token_id is not None and token_id != token['id']:
                    return {'ok': True, 'token': token, 'changed': False, 'stale': True,
                            'percent': self._percent}
                current = self._read_percent()
                if current == token['original']:
                    token['status'] = 'restored'
                    self._save(token)
                    self._remember(token)
                    return {'ok': True, 'token': copy.deepcopy(token), 'percent': current, 'changed': False}
                if current != 100:
                    token['status'] = 'conflict'
                    token['observed'] = current
                    self._save(token)
                    self._remember(token)
                    return {'ok': True, 'token': copy.deepcopy(token), 'percent': current,
                            'changed': False, 'conflict': True}
                token['status'] = 'restoring'
                self._save(token)
                self._remember(token)
                self.backend.set_charge_limit(token['original'])
                if self._read_percent() != token['original']:
                    raise ChargeError('恢复充电上限后读回不匹配；请在硬件页检查。')
                token['status'] = 'restored'
                self._save(token)
                self._remember(token)
                self.last_error = ''
                return {'ok': True, 'token': copy.deepcopy(token), 'percent': token['original'], 'changed': True}
            except Exception:
                self._resync_after_error()
                raise

    def set_temp_charge(self, action, expected_id=None):
        if action not in ('begin', 'finish', 'refresh'):
            raise ChargeError('不支持的临时充电操作。')
        with self.lock:
            if action == 'refresh':
                state = self.state(force=True)
                return {**state, 'ok': not bool(state.get('error'))}
            token = self._sync(reload=True)
            active = bool(token and token['status'] in ACTIVE)
            if action == 'begin':
                if active:
                    raise ChargeError('已有临时充电任务，请先结束并恢复原上限。')
                res = self.begin(12)
                return {**res, 'summary': '已开启临时充满（充满/12h/退出自动恢复）。'}
            if expected_id is None:
                raise ChargeError('结束临时充满需要当前任务 ID。')
            if not active or expected_id != token['id']:
                state = self.state(force=False)
                return {'ok': True, 'token': state['token'], 'percent': state['percent'],
                        'changed': False, 'stale': True, 'revision': state['revision'],
                        'summary': '该临时充满任务已结束或已更换，已刷新当前状态。'}
            res = self.finish(expected_id)
            out = dict(res)
            out['revision'] = self.revision
            if res.get('conflict'):
                out['summary'] = f"当前为 {res.get('percent')}%，检测到外部修改，已保留当前上限。"
            elif res.get('changed'):
                out['summary'] = f"已恢复到 {res.get('percent')}%。"
            elif res.get('stale'):
                out['summary'] = '任务状态已变化，未修改当前任务。'
            else:
                out['summary'] = f"上限已是 {res.get('percent')}%。"
            out['conflict'] = bool(res.get('conflict'))
            return out

    def set_limit(self, percent):
        with self.lock:
            token = self._sync(reload=True)
            if token and token['status'] in ACTIVE:
                raise ChargeError('存在待恢复的临时充满任务，请先结束并恢复原上限。')
            self.backend.set_charge_limit(int(percent))
            self._percent = int(percent)
            return int(percent)
