"""Eco boot display lifecycle. Only the current Windows loader's bootuxdisabled.

No global BCD changes, loader replacement, boot-menu or error-screen suppression.
Back up the exact element before mutation and restore it when SO6110 exits Eco.
"""
from pathlib import Path
import json
import os
import subprocess
import uuid

ROOT = Path(__file__).resolve().parent


def backend(action='query', identifier='{current}'):
    script = ROOT / 'boot_visuals_backend.ps1'
    completed = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
         '-File', str(script), '-Action', action, '-Identifier', identifier],
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        result = json.loads(completed.stdout.decode('utf-8-sig'))
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError('无法读取 Windows 启动显示配置；请以管理员运行。') from exc
    if completed.returncode or result.get('error'):
        raise RuntimeError('Windows 启动显示设置失败：' + result.get('error', 'BCD command failed'))
    if (result.get('element') != 'bootuxdisabled' or not isinstance(result.get('present'), bool)
            or (result['present'] and not isinstance(result.get('value'), bool))):
        raise RuntimeError('Windows 启动显示配置格式异常。')
    return result


def _path(root):
    return Path(root) / 'boot_visuals_state.json'


def _save(path, record):
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('x', encoding='utf-8') as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def _load(root):
    path = _path(root)
    if not path.exists():
        return None
    item = json.loads(path.read_text(encoding='utf-8-sig'))
    original = item['original']
    if (item.get('version') != 1 or item.get('phase') not in ('prepared', 'hidden')
            or not isinstance(original.get('present'), bool)
            or (original['present'] and not isinstance(original.get('value'), bool))
            or str(uuid.UUID(original['identifier'].strip('{}'))) != original['identifier'].strip('{}').lower()):
        raise RuntimeError('Eco 启动显示恢复记录无效，请保留记录排查。')
    return item


def preview(root=ROOT, query=backend):
    item = _load(root)
    current = query('query', item['original']['identifier'] if item else '{current}')
    return {'mode': 'eco-only-managed', 'original_saved': item is not None,
            'current': current, 'restore_on_so6110_exit_eco': True}


def begin(root=ROOT, query=backend):
    import gpu_modes
    with gpu_modes.operation_lock():
        return _begin(root, query)


def _begin(root, query):
    item = _load(root)
    if item:
        current = query('query', item['original']['identifier'])
        if current['present'] and current['value'] is True:
            return {'created': False, 'id': item['id']}
        raise RuntimeError('Eco 启动显示记录与 BCD 不一致，请先切回标准模式恢复。')
    original = query('query', '{current}')
    item = {'version': 1, 'id': uuid.uuid4().hex, 'phase': 'prepared', 'original': original}
    _save(_path(root), item)
    try:
        current = query('hide', original['identifier'])
        if not current['present'] or current['value'] is not True:
            raise RuntimeError('Windows 启动显示设置未确认。')
        _save(_path(root), item | {'phase': 'hidden'})
    except Exception:
        _restore(root, query)
        raise
    return {'created': True, 'id': item['id']}


def restore(root=ROOT, query=backend, token=None):
    if not _path(root).exists():
        return {'restored': False, 'changed': False}
    import gpu_modes
    with gpu_modes.operation_lock():
        return _restore(root, query, token)


def _restore(root, query, token=None):
    item = _load(root)
    if not item or (token is not None and (not token['created'] or token['id'] != item['id'])):
        return {'restored': False, 'changed': False}
    original = item['original']
    current = query('query', original['identifier'])
    def same(a, b):
        return a['identifier'] == b['identifier'] and a['present'] == b['present'] and (
            not a['present'] or a['value'] == b['value'])
    changed = not same(current, original)
    if changed:
        if not current['present'] or current['value'] is not True:
            raise RuntimeError('Windows 启动显示值被外部修改，未覆盖；恢复记录已保留。')
        action = 'hide' if original['present'] and original['value'] else 'show' if original['present'] else 'clear'
        current = query(action, original['identifier'])
        if not same(current, original):
            raise RuntimeError('Windows 启动显示原值未恢复，记录已保留。')
    history = Path(root) / 'boot_visuals_history'
    history.mkdir(exist_ok=True)
    archived = history / (item['id'] + '.json')
    if archived.exists():
        raise RuntimeError('启动显示恢复归档冲突，记录已保留。')
    os.replace(_path(root), archived)
    return {'restored': True, 'changed': changed, 'history': str(archived)}
