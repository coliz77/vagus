"""SO6110 BIOS 2.02 GPU MODE callback: board mode plus Setup/PBS policy."""
import hashlib
import json
import os
import winreg
from datetime import datetime, timezone
from pathlib import Path

import eco_control as port
from gpu_mode_board import BoardMode
from firmware_api import Firmware


HYBRID = (4, 4, 4, 1)  # Setup GPU MODE, Display Mode, PBS 04, PBS 05
DEDICATED = (1, 2, 0, 2)
BACKUPS = Path(__file__).resolve().parent / 'gpu_mode_backups'
AMD_PROTECTION = ('AmdVariableProtection', '{408F573D-65EE-49ED-8BC5-5A32BBEAE745}')


def _require_platform():
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DESCRIPTION\System\BIOS') as key:
        vendor = str(winreg.QueryValueEx(key, 'SystemManufacturer')[0]).strip()
        model = str(winreg.QueryValueEx(key, 'SystemProductName')[0]).strip()
        version = str(winreg.QueryValueEx(key, 'BIOSVersion')[0]).strip()
    if vendor != 'Razer' or 'RZ09-0528' not in model or version != '2.02':
        raise port.ToolError('GPU MODE 变量偏移仅核对过 Razer RZ09-0528 / BIOS 2.02。')


def fields(setup, pbs):
    return (setup[port.GPU_MODE], setup[port.DISPLAY_MODE], pbs[4], pbs[5])


def label(values):
    return {HYBRID: 'Optimus', DEDICATED: '独显直连'}.get(values, '其他/不一致')


def _read(api):
    return (port.read_variable(api, port.SETUP_NAME, port.SETUP_GUID, port.SETUP_LEN),
            port.read_variable(api, port.PBS_NAME, port.PBS_GUID, port.PBS_LEN))


def validate_source(setup, pbs):
    # Allow repair of an interrupted two-variable write, using only known encodings.
    values = fields(setup, pbs)
    if any(value not in allowed for value, allowed in zip(values, ((1,4),(2,4),(0,4),(1,2)))):
        raise port.ToolError('当前 BIOS 显卡设置包含未知取值，未执行切换。')
    if setup[port.PORT_CONTROL] not in (0,1) or setup[port.DEVICE0] not in (0,1,255):
        raise port.ToolError('独显端口设置无法识别。')
    if pbs[0x10] != 1 or pbs[0x34] != 1:
        raise port.ToolError('独显供电设置与已核对的正常配置不符。')


def require_writable(api, pbs, mode):
    values = DEDICATED if mode == 'dedicated' else HYBRID
    if (pbs[4], pbs[5]) != values[2:]:
        data, _attrs, _error = api.read(*AMD_PROTECTION)
        if data == b'\x01':
            raise port.ToolError('AMD_PBS_SETUP 仍受 AMD 固件变量保护，无法保存显卡模式；尚未更改设置。')


def _save(before, expected, mode='dedicated', board=None):
    folder = BACKUPS / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '_' + os.urandom(4).hex())
    folder.mkdir(parents=True)
    names = ('setup', 'pbs')
    for name, original, target in zip(names, before, expected):
        for suffix, data in (('before', original), ('expected', target)):
            with (folder / f'{name}-{suffix}.bin').open('xb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
    metadata = {'operation': 'gpu-mode-' + mode, 'before': list(fields(*before)), 'board': board,
                'expected': list(fields(*expected)),
                'sha256': {name: hashlib.sha256(data).hexdigest()
                           for name, data in zip(names, before)},
                'expected_sha256': {name: hashlib.sha256(data).hexdigest()
                                    for name, data in zip(names, expected)}}
    with (folder / 'state.json').open('x', encoding='utf-8') as stream:
        json.dump(metadata, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    return folder


def request(mode, apply=False, on_backup=None):
    """Apply the native display request; the coordinator owns Eco and boot state."""
    if mode not in ('standard', 'dedicated'):
        raise ValueError('Unknown BIOS GPU mode')
    _require_platform()
    with Firmware() as api:
        setup, pbs = before = _read(api)
        current = fields(setup, pbs)
        validate_source(setup, pbs)
        require_writable(api, pbs, mode)
        values = DEDICATED if mode == 'dedicated' else HYBRID
        report = {'operation': 'gpu-mode-' + mode, 'before': label(current),
                  'target': mode, 'applied': False, 'reboot_recommended': True,
                  'display_route_verified': False}
        next_setup, next_pbs = bytearray(setup), bytearray(pbs)
        next_setup[port.GPU_MODE], next_setup[port.DISPLAY_MODE] = values[:2]
        next_pbs[4], next_pbs[5] = values[2:]
        # Both normal modes enumerate the GPU. Eco arms port-off afterwards.
        if setup[port.PORT_CONTROL] == 1 and setup[port.DEVICE0] == 0:
            next_setup[port.PORT_CONTROL], next_setup[port.DEVICE0] = 0, 1
        expected = bytes(next_setup), bytes(next_pbs)
        report['planned_changes'] = {'Setup': port.diff(setup, expected[0]),
                                     'AMD_PBS_SETUP': port.diff(pbs, expected[1])}
        if not apply:
            report['result'] = 'DRY_RUN_NO_WRITE'
            return report
        board = BoardMode()
        board_attempted = False
        stage = 'board-read'
        try:
            old_board = board.read()
            target_board = board.target(old_board, mode == 'dedicated')
            stage = 'backup'
            folder = _save(before, expected, mode, {'before': old_board, 'target': target_board})
            report['backup_directory'] = str(folder)
            if on_backup:
                on_backup(str(folder))
            stage = 'pre-write-check'
            if _read(api) != before or board.read() != old_board:
                raise port.ToolError('BIOS 设置在备份后发生变化，已取消写入。')
            board_attempted = True
            stage = 'board-write'
            # Always replace the pending request, including selecting the current
            # mode again to cancel a different target before reboot.
            board.write(target_board)
            report['board_request_accepted'] = True
            # Match the OEM callback's order: PBS first, then Setup.
            for name, guid, original, target in (
                    (port.PBS_NAME, port.PBS_GUID, pbs, expected[1]),
                    (port.SETUP_NAME, port.SETUP_GUID, setup, expected[0])):
                stage = 'pbs-write' if name == port.PBS_NAME else 'setup-write'
                if original != target:
                    port.write_variable(api, name, guid, target)
                if port.read_variable(api, name, guid, len(target)) != target:
                    raise port.ToolError(name + ' 写入后的读回不一致。')
            stage = 'final-readback'
            if _read(api) != expected:
                raise port.ToolError('最终 BIOS 设置读回不一致。')
            board_actual = board.read()
            report['board_readback'] = board_actual
        except Exception as error:
            if not board_attempted:
                raise
            failures = []
            # A failed API call can leave uncertain state. Inspect both variables,
            # including the one whose write call reported failure.
            for name, guid, original, target in (
                    (port.SETUP_NAME, port.SETUP_GUID, setup, expected[0]),
                    (port.PBS_NAME, port.PBS_GUID, pbs, expected[1])):
                try:
                    actual = port.read_variable(api, name, guid, len(target))
                    if actual == target:
                        port.write_variable(api, name, guid, original)
                    elif actual != original:
                        failures.append(name + ' 被其他操作修改')
                        continue
                    if port.read_variable(api, name, guid, len(target)) != original:
                        failures.append(name + ' 未恢复')
                except Exception as rollback:
                    failures.append(name + ': ' + str(rollback))
            try:
                actual = board.read()
                if actual in (old_board, target_board):
                    # Undo the queued request even if the live query still
                    # reports the original mode before reboot.
                    board.write(old_board)
                else:
                    failures.append('板级模式被其他操作修改')
            except Exception as rollback:
                failures.append('板级模式：' + str(rollback))
            if failures:
                failure = port.ToolError('写入失败（' + stage + '）：' + str(error) + '；回滚未完成；备份：'
                                        + str(folder) + '；' + '; '.join(failures))
                failure.recovery_needed = True
                raise failure from error
            raise port.ToolError('写入失败（' + stage + '）：' + str(error)
                                 + '；已恢复原设置；备份：' + str(folder)) from error
        finally:
            board.__exit__(None, None, None)
        report.update(applied=True, result='SETTINGS_READBACK_PASS',
                      note='BIOS 与板级请求已读回；重启后核对实际模式。')
        return report

