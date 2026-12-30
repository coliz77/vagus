"""Explicit, reversible pause of the known Razer Game Manager controller.

No startup-type change, process termination, dependent-service stop or retry
loop. Reading this module never stops a service. Explicit acquire/release only.
"""
import ctypes as C
from ctypes import wintypes as W
import json
import ntpath
import os
from pathlib import Path
import threading

import service_manager as S

NAME = S.FAN_SERVICE


class Native(S._Native):
    def inspect(self):
        with self._service(NAME, 1 | 4) as handle:
            needed = W.DWORD()
            self.dll.QueryServiceConfigW(handle, None, 0, C.byref(needed))
            if not 0 < needed.value <= 65536:
                raise RuntimeError('无法读取雷蛇后台服务配置。')
            buffer = C.create_string_buffer(needed.value)
            self._check(self.dll.QueryServiceConfigW(handle, buffer, len(buffer), C.byref(needed)))
            config = C.cast(buffer, C.POINTER(S._Config)).contents
            path = os.path.expandvars(str(config.binary or '')).strip().strip('"')
            base = os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')
            expected = ntpath.join(base, 'Razer', 'Razer Services', 'GMS3', 'GameManagerService3.exe')
            if ntpath.normcase(path) != ntpath.normcase(expected) or config.type & 0x30 != 0x10:
                raise RuntimeError('雷蛇后台服务路径或类型不匹配，未修改服务。')
            return dict(state=self._state(handle), start_type=int(config.start_type), path=path)


class Controller:
    def __init__(self, native=None, path=None):
        self.native = native
        self.path = Path(path or Path(__file__).parent / 'fan_control/owner.json')
        self.lock = threading.RLock()

    def _api(self):
        if self.native is None:
            self.native = Native()
        return self.native

    def _load(self):
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        if not isinstance(value, dict) or (value and
                (value.get('service') != NAME or value.get('original_state') not in (1, 4))):
            raise RuntimeError('风扇接管恢复记录无效，请保留 fan_control 目录。')
        return value

    def snapshot(self):
        with self.lock:
            try:
                current, saved = self._api().inspect(), self._load()
                return dict(available=True, managed=bool(saved and current['state'] == 1),
                            running=current['state'] == 4, pending_restore=bool(saved),
                            service=NAME)
            except Exception as exc:
                return dict(available=False, managed=False, running=None, error=str(exc), service=NAME)

    def acquire(self):
        with S.LOCK, self.lock:
            api, saved = self._api(), self._load()
            backup = S._load(S.BACKUP)['services'] if S.BACKUP.exists() else {}
            if NAME in backup:
                raise RuntimeError('该服务已有套件清理恢复记录，请先恢复雷蛇服务后再接管。')
            current = api.inspect()
            if current['state'] not in (1, 4):
                raise RuntimeError('雷蛇后台服务正在切换状态，请稍后重试。')
            if current['state'] == 4 and current['start_type'] == 4:
                raise RuntimeError('雷蛇服务已禁用但仍运行，不能在保持启动类型的同时恢复；未停止服务。')
            previous = dict(saved)
            if not saved:
                saved = dict(service=NAME, original_state=current['state'],
                             start_type=current['start_type'], status='pending')
            S._save(self.path, saved)
            try:
                if current['state'] == 4:
                    api.stop(NAME)
                if api.inspect()['state'] != 1:
                    raise RuntimeError('雷蛇后台服务未停止，尚未接管。')
                saved['status'] = 'managed'
                S._save(self.path, saved)
            except Exception as exc:
                try:
                    if api.inspect()['state'] == current['state']:
                        S._save(self.path, previous)
                except Exception:
                    pass
                hint = ('；请以管理员身份运行 Vagus。' if isinstance(exc, PermissionError)
                        or getattr(exc, 'winerror', None) == 5 else '；恢复记录已保留。')
                raise RuntimeError('未接管原厂控制：' + str(exc) + hint) from exc
            return {'summary': '已暂停雷蛇 Game Manager 的后台控制；可调整风扇。取消接管可恢复服务。'}

    def release(self):
        with S.LOCK, self.lock:
            api, saved = self._api(), self._load()
            if saved:
                current = api.inspect()
                if saved['original_state'] == 4 and current['state'] == 1:
                    api.start(NAME)
                    if api.inspect()['state'] != 4:
                        raise RuntimeError('原厂服务未恢复运行；记录已保留。')
                elif current['state'] not in (1, 4):
                    raise RuntimeError('原厂服务正在切换状态；记录已保留。')
                S._save(self.path, {})
            return {'summary': '已交回原厂控制；仅恢复本程序暂停的服务，启动类型保持原样。'}
