"""Reversible, per-user/per-EXE Windows graphics preferences.

This is a preference for the next application launch, not a migration API.
Applications choosing an explicit adapter, CUDA or their own GPU option may
ignore it. No global preference, driver setting or other user's hive is changed.
"""
import json
import ntpath
from pathlib import Path
import threading

import service_manager

KEY = r'Software\Microsoft\DirectX\UserGpuPreferences'
JOURNAL = Path(__file__).with_name('gpu_preferences_backup.json')
_LOCK = threading.RLock()
_MISSING = {'exists': False, 'value': None, 'type': None}


def _executable(path):
    if (not isinstance(path, str) or '\0' in path or not ntpath.isabs(path)
            or not ntpath.splitdrive(path)[0]
            or not path.lower().endswith('.exe') or len(path) > 32767):
        raise ValueError('图形偏好需要进程已确认的完整 EXE 路径。')
    return ntpath.normpath(path)


def power_saving_value(value):
    """Replace only GpuPreference while preserving unrelated graphics options."""
    if not isinstance(value, str) or '\0' in value:
        raise ValueError('现有图形偏好格式不支持，未覆盖。')
    fields = [field for field in value.split(';')
              if field and field.partition('=')[0].strip().casefold() != 'gpupreference']
    return ';'.join(fields + ['GpuPreference=1']) + ';'


class Registry:
    def read(self, executable):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_QUERY_VALUE) as key:
                value, kind = winreg.QueryValueEx(key, executable)
        except FileNotFoundError:
            return dict(_MISSING)
        if kind != winreg.REG_SZ or not isinstance(value, str):
            raise ValueError('现有图形偏好不是 REG_SZ，未覆盖。')
        return {'exists': True, 'value': value, 'type': kind}

    def write(self, executable, value):
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, executable, 0, winreg.REG_SZ, value)

    def remove(self, executable):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, executable)
        except FileNotFoundError:
            pass


def _load(path):
    path = Path(path)
    data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'version': 1, 'entries': {}}
    if (not isinstance(data, dict) or data.get('version') != 1
            or not isinstance(data.get('entries'), dict)):
        raise ValueError('图形偏好恢复记录格式无效。')
    for key, item in data['entries'].items():
        if not isinstance(item, dict):
            raise ValueError('图形偏好恢复记录内容无效。')
        executable = _executable(item.get('executable'))
        before = item.get('before')
        if (ntpath.normcase(executable) != key or not isinstance(before, dict)
                or type(before.get('exists')) is not bool
                or (before['exists'] and (before.get('type') != 1 or not isinstance(before.get('value'), str)))
                or (not before['exists'] and before != _MISSING)
                or not isinstance(item.get('expected'), str)
                or item.get('status') not in ('pending', 'applied')):
            raise ValueError('图形偏好恢复记录内容无效。')
    return data


def set_power_saving(executable, *, _registry=None, _path=JOURNAL):
    executable = _executable(executable)
    api, path = _registry or Registry(), Path(_path)
    key = ntpath.normcase(executable)
    with _LOCK:
        data = _load(path)
        current = api.read(executable)
        previous = data['entries'].get(key)
        if previous and current != {'exists': True, 'value': previous['expected'], 'type': 1}:
            raise ValueError('应用图形偏好已被外部修改，请先处理原恢复记录。')
        expected = power_saving_value(current['value'] if current['exists'] else '')
        if current == {'exists': True, 'value': expected, 'type': 1}:
            return {'executable': executable, 'success': True, 'changed': False,
                    'effective': 'next_launch_preference'}
        entry = {'executable': executable, 'before': previous['before'] if previous else current,
                 'expected': expected, 'status': 'pending'}
        data['entries'][key] = entry
        service_manager._save(path, data)
        api.write(executable, expected)
        if api.read(executable) != {'exists': True, 'value': expected, 'type': 1}:
            raise RuntimeError('图形偏好写后读回不一致；原值记录已保留。')
        entry['status'] = 'applied'
        service_manager._save(path, data)
        return {'executable': executable, 'success': True, 'changed': True,
                'effective': 'next_launch_preference'}


def backup_entries(*, _path=JOURNAL):
    data = _load(_path)
    return [{'key': key, 'executable': entry['executable'], 'name': ntpath.basename(entry['executable']),
             'status': entry['status']} for key, entry in data['entries'].items()]


def restore(*, _registry=None, _path=JOURNAL, keys=None):
    api, path = _registry or Registry(), Path(_path)
    with _LOCK:
        data, results = _load(path), []
        restored = conflicts = 0
        if keys is not None:
            if isinstance(keys, (str, bytes)) or not hasattr(keys, '__iter__'):
                raise ValueError('恢复键必须是键列表。')
            keys = list(keys)
            if not keys:
                return {'summary': '未选择需要恢复的图形偏好。', 'restored': 0, 'conflicts': 0,
                        'remaining': len(data['entries']), 'results': [], 'selected': 0}
            entries = data['entries']
            selected = []
            for key in keys:
                if not isinstance(key, str):
                    raise ValueError('恢复键格式无效。')
                match = next((name for name in entries if name.casefold() == key.casefold()), None)
                if match is None:
                    raise ValueError('恢复键不在当前记录中：' + key)
                if match not in selected:
                    selected.append(match)
            targets = {name: entries[name] for name in selected}
        else:
            targets = dict(data['entries'])
        for key, entry in list(targets.items()):
            executable, before = entry['executable'], entry['before']
            try:
                current = api.read(executable)
                if current == before:
                    del data['entries'][key]
                    service_manager._save(path, data)
                    restored += 1
                    results.append(ntpath.basename(executable) + '：已是原值，已清除记录')
                    continue
                if current != {'exists': True, 'value': entry['expected'], 'type': 1}:
                    raise ValueError('已被外部修改，保留当前值及恢复记录')
                if before['exists']:
                    api.write(executable, before['value'])
                else:
                    api.remove(executable)
                if api.read(executable) != before:
                    raise RuntimeError('原图形偏好读回不一致')
                del data['entries'][key]
                service_manager._save(path, data)
                restored += 1
                results.append(ntpath.basename(executable) + '：已恢复原图形偏好')
            except ValueError as exc:
                conflicts += 1
                results.append(ntpath.basename(executable) + '：未恢复：' + str(exc))
            except Exception as exc:
                results.append(ntpath.basename(executable) + '：未恢复：' + str(exc))
        if not data['entries']:
            try:
                path.unlink()
            except OSError:
                pass
        return {'summary': '\n'.join(results) or '没有需要恢复的图形偏好。',
                'restored': restored, 'conflicts': conflicts,
                'remaining': len(data['entries']), 'results': results}
