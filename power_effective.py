"""Resolve Windows mode overrides; journal only the layers actually changed.

No polling, shell commands, driver access, or automatic mode selection.
Readback verifies policy configuration, never physical frequency or energy savings.

Windows power-mode overrides are stored under the overlay GUID, not under the
active power plan.  Plan-layer and overlay-layer entries therefore use separate
journals: switching the base plan must not orphan an overlay restore record.
"""
import copy
import json
import os
from datetime import datetime, timezone
import uuid

import cpu_power as p

MODE_NAMES = {
    '961cc777-2547-4f9d-8174-7d86181b8a7a': '最佳能效',
    'ded574b5-45a0-4f42-8737-46345c09c238': '最佳性能',
    None: '平衡',
}
TRADITIONAL = {key for key in p.SETTINGS if key.startswith(('increase_', 'decrease_'))} | {'check_time'}


def resolve(plan, scope, overlay, keys=None):
    base = (p._read_values(plan, scope) if keys is None else
            {key: p._api().read(plan, scope, key) for key in keys})
    overrides = {key: p._api().overlay_read(overlay, scope, key) for key in base} if overlay else {}
    owners = {key: overlay if overrides.get(key) is not None else plan for key in base}
    values = {key: overrides[key] if owners[key] == overlay and overlay else value
              for key, value in base.items()}
    return values, owners


def _guard(plan, overlay):
    p._active_plan(plan)
    if p._api().overlay() != overlay:
        raise p.PowerError('Windows 电源模式已改变，请重新读取后操作。')


def _path(layer, scope):
    return p.BACKUPS / f'effective_{layer}_{scope}.json'


def _empty(layer, scope):
    return {'version': 1, 'layer_guid': layer, 'scope': scope, 'entries': {}, 'pending': None}


def _layers(plan, overlay):
    return [plan] + ([overlay] if overlay and overlay != plan else [])


def _load(layer, scope):
    path = _path(layer, scope)
    if not path.exists():
        return _empty(layer, scope)
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
        # Older single-file journals stored the plan under plan_guid. Entries of
        # another layer are ignored here; only this layer's tokens are restored.
        identity = state.get('layer_guid') or state.get('plan_guid')
        if (state['version'] != 1 or identity != layer or state['scope'] != scope
                or not isinstance(state['entries'], dict)):
            raise ValueError('identity')
        entries = {}
        for token, entry in state['entries'].items():
            owner, key = token.split('/')
            if owner != layer:
                continue
            if key not in p.SETTINGS or type(entry['managed']) is not bool:
                raise ValueError('entry')
            if not all(p._valid_value(key, entry[name]) for name in ('original', 'expected')):
                raise ValueError('value')
            entries[token] = entry
        pending = state.get('pending')
        if pending is not None:
            if set(pending) != {'before', 'target'} or set(pending['before']) != set(pending['target']):
                raise ValueError('pending')
            tokens = [token for token in pending['target'] if token.split('/')[0] == layer]
            pending = ({name: {token: pending[name][token] for token in tokens}
                        for name in ('before', 'target')} if tokens else None)
            for token in (pending or {}).get('target', {}):
                if token not in entries:
                    raise ValueError('pending token')
                if not all(p._valid_value(token.split('/')[1], pending[name][token]) for name in pending):
                    raise ValueError('pending value')
        return {'version': 1, 'layer_guid': layer, 'scope': scope, 'entries': entries, 'pending': pending}
    except (ValueError, KeyError, TypeError, OSError, AttributeError) as exc:
        raise p.PowerError(f'电源模式备份不可用，请保留并检查：{path}') from exc


def _load_all(plan, scope, overlay):
    entries, pendings = {}, []
    for layer in _layers(plan, overlay):
        state = _load(layer, scope)
        entries.update(state['entries'])
        if state['pending']:
            pendings.append(state['pending'])
    # Journals contain disjoint portions of a transaction, one per layer.
    pending = {'before': {}, 'target': {}}
    for part in pendings:
        for name in ('before', 'target'):
            for token, value in part[name].items():
                if token in pending[name] and pending[name][token] != value:
                    raise p.PowerError('Conflicting pending power transactions; inspect the backups.')
                pending[name][token] = value
    return entries, (pending if pending['target'] else None)


def _save_layer(layer, scope, entries, pending):
    own = {token: entry for token, entry in entries.items() if token.split('/')[0] == layer}
    path = _path(layer, scope)
    if not own and not pending and not path.exists():
        return
    p._save(path, {'version': 1, 'layer_guid': layer, 'scope': scope,
                   'entries': own, 'pending': pending})


def _restore_bytes(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        return
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def enrich(record):
    plan, overlay = record['plan_guid'], p._api().overlay()
    record['base_values'] = copy.deepcopy(record['values'])
    record['overlay_guid'] = overlay
    record['mode_label'] = MODE_NAMES.get(overlay, '自定义电源模式')
    record['sources'], record['inactive_reasons'] = {}, {}
    for scope in ('ac', 'dc'):
        values, owners = resolve(plan, scope, overlay)
        reasons = {key: '自主性能控制已开启，传统升降频算法不适用'
                   for key in TRADITIONAL if values.get('autonomous') == 1}
        values.update({alias: values[key] for alias, key in p.ADVANCED_ALIASES.items()})
        owners.update({alias: owners[key] for alias, key in p.ADVANCED_ALIASES.items()})
        record['values'][scope] = values
        record['sources'][scope] = owners
        record['inactive_reasons'][scope] = reasons
        record['capabilities'][scope] = {key: value is not None and key not in reasons
                                          for key, value in values.items()}
        record['capabilities'][scope]['scheduling'] = all(
            values.get(key) is not None for key in ('scheduling', 'scheduling_short'))
        entries, pending = _load_all(plan, scope, overlay)
        record['restore_available'][scope] |= bool(pending) or any(
            entry['managed'] for entry in entries.values())
    _guard(plan, overlay)
    record['note'] = (f"当前模式：{record['mode_label']}。显示覆盖后的配置；应用会写入对应生效层。"
                      '已读回不等于实测频率、核心驻留或省电量。')


def _read(token, scope):
    layer, key = token.split('/')
    return p._api().read(layer, scope, key)


def _write(token, scope, value):
    layer, key = token.split('/')
    p._api().write(layer, scope, key, value)


def _activate(plan, overlay):
    _guard(plan, overlay)
    p._api().activate(plan)
    # Never silently switch back over a concurrently selected Windows mode.
    _guard(plan, overlay)
    p._api().activate_overlay(overlay)
    _guard(plan, overlay)


def _transaction(plan, scope, overlay, before, target, entries, expected, operation):
    layers = _layers(plan, overlay)
    touched = [layer for layer in layers if any(token.split('/')[0] == layer for token in target)]
    saved = {layer: (_path(layer, scope).read_bytes() if _path(layer, scope).exists() else None)
             for layer in touched}
    archive = p.BACKUPS / f'effective_{datetime.now(timezone.utc):%Y%m%dT%H%M%S}_{uuid.uuid4().hex}.json'
    p._save(archive, {'operation': operation, 'plan_guid': plan, 'scope': scope,
                      'overlay_guid': overlay, 'before': before, 'target': target})
    pending = {'before': before, 'target': target}
    for layer in touched:
        _save_layer(layer, scope, entries, pending)
    attempted = []
    try:
        for token, value in target.items():
            _guard(plan, overlay)
            if _read(token, scope) != before[token]:
                raise p.PowerError('设置被其他程序修改，请重新读取。')
            attempted.append(token)
            _write(token, scope, value)
            if _read(token, scope) != value:
                raise p.PowerError('写入读回不一致：' + token)
        _activate(plan, overlay)
        if any(_read(token, scope) != value for token, value in target.items()):
            raise p.PowerError('应用后设置被覆盖。')
        effective, _ = resolve(plan, scope, overlay)
        if any(effective[key] != value for key, value in expected.items()):
            raise p.PowerError('覆盖后的配置与请求不一致，不能报告成功。')
        _guard(plan, overlay)
        for layer in touched:
            _save_layer(layer, scope, entries, None)
    except Exception as exc:
        errors = []
        for token in reversed(attempted):
            try:
                actual = _read(token, scope)
                if actual == target[token]:
                    _write(token, scope, before[token])
                if _read(token, scope) != before[token]:
                    raise p.PowerError('回滚值已被外部改变')
            except Exception as rollback:
                errors.append(str(rollback))
        try:
            if p._api().active() == plan and p._api().overlay() == overlay:
                _activate(plan, overlay)
        except Exception as rollback:
            errors.append(str(rollback))
        if not errors:
            for layer in touched:
                try:
                    _restore_bytes(_path(layer, scope), saved[layer])
                except OSError as rollback:
                    errors.append(str(rollback))
        raise p.PowerError(str(exc) + ('；已回滚本次写入。' if not errors else
                           '；恢复未完成，保留备份：' + '; '.join(errors))) from exc
    return str(archive)


def apply(scope, values, plan_guid=None, overlay_guid='unchecked'):
    scope, plan = p._scope(scope), p._active_plan(plan_guid)
    overlay = p._api().overlay()
    if overlay_guid != 'unchecked' and overlay_guid != overlay:
        raise p.PowerError('Windows 电源模式已改变，请重新读取。')
    current, owners = resolve(plan, scope, overlay)
    requested = p._validate(values, current)
    if (current | requested).get('autonomous') == 1 and set(requested) & TRADITIONAL:
        raise p.PowerError('自主性能控制已开启，传统升降频选项不适用，未写入。')
    entries, pending = _load_all(plan, scope, overlay)
    legacy = p._load(plan, scope)
    if pending or legacy.get('pending'):
        raise p.PowerError('上一次修改未完成，请先恢复原值。')
    updated = copy.deepcopy(entries)
    before, target = {}, {}
    for key, value in requested.items():
        layer = owners[key]
        token = layer + '/' + key
        entry = entries.get(token)
        # Explicit user writes are always allowed, even after Windows Settings,
        # Synapse or another tool changed this key. The first pre-SO6110 value
        # is kept as the restore target; restore() still refuses to clobber
        # values that changed externally after this write.
        if value == current[key]:
            continue
        original = entry['original'] if entry and entry['managed'] else current[key]
        if not p._valid_value(key, original):
            raise p.PowerError(f'{key} 原值不在支持范围，无法安全备份。')
        before[token], target[token] = current[key], value
        updated[token] = {'original': original, 'expected': value, 'managed': value != original}
    backup = _transaction(plan, scope, overlay, before, target, updated, requested, 'apply') if target else None
    actual, sources = resolve(plan, scope, overlay)
    _guard(plan, overlay)
    if any(actual[key] != value for key, value in requested.items()):
        raise p.PowerError('最终配置已发生变化，请刷新；不能报告成功。')
    return {'operation': 'apply', 'scope': scope, 'plan_guid': plan, 'overlay_guid': overlay,
            'changed': {token.split('/')[1]: value for token, value in target.items()},
            'backup': backup, 'warnings': [], 'verification': 'effective_policy_readback',
            'verified_values': {key: actual[key] for key in requested},
            'sources': {key: sources[key] for key in requested},
            'hardware_effect_verified': False}


def restore(scope, plan_guid=None, overlay_guid='unchecked'):
    scope, plan = p._scope(scope), p._active_plan(plan_guid)
    overlay = p._api().overlay()
    if overlay_guid != 'unchecked' and overlay_guid != overlay:
        raise p.PowerError('Windows 电源模式已改变，请重新读取。')
    entries, pending_state = _load_all(plan, scope, overlay)
    updated = copy.deepcopy(entries)
    before, target, conflicts = {}, {}, {}
    for token, entry in updated.items():
        pending = pending_state or {'before': {}}
        if not entry['managed'] and token not in pending['before']:
            continue
        actual = _read(token, scope)
        if actual == entry['original']:
            entry['managed'] = False
        elif actual not in (entry['expected'], pending['before'].get(token)) or actual is None:
            conflicts[token] = '外部已修改，保留当前值'
        else:
            before[token], target[token] = actual, entry['original']
            entry.update(expected=entry['original'], managed=False)
    if pending_state and any(token in pending_state['before'] for token in conflicts):
        raise p.PowerError('Pending power settings were changed externally; recovery was preserved in the backup.')
    # Validate combined restored bounds independently for every touched layer.
    for layer in {token.split('/')[0] for token in target}:
        changes = {token.split('/')[1]: value for token, value in target.items() if token.startswith(layer + '/')}
        p._validate_restored_ranges(p._read_values(layer, scope) | changes, changed=changes)
    effective, owners = resolve(plan, scope, overlay)
    changes = {key: target[owner + '/' + key] for key, owner in owners.items() if owner + '/' + key in target}
    p._validate_restored_ranges(effective | changes, changed=changes)
    backup = _transaction(plan, scope, overlay, before, target, updated, changes, 'restore') if target else None
    if not target and entries and not conflicts:
        for layer in _layers(plan, overlay):
            _save_layer(layer, scope, updated, None)
    # Old releases kept a separate base-plan journal; preserve its recovery path.
    legacy = p._restore_base(scope, plan)
    _guard(plan, overlay)
    return {'operation': 'restore',
            'changed': {token.split('/')[1]: value for token, value in target.items()} | legacy.get('changed', {}),
            'conflicts': {token.split('/')[1]: value for token, value in conflicts.items()} | legacy.get('conflicts', {}),
            'backup': backup, 'warnings': [], 'verification': 'policy_restore_readback',
            'hardware_effect_verified': False}
