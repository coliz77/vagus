"""On-demand internal-panel brightness through the Windows WMI provider.

One short-lived, hidden PowerShell process per explicit read or write. Request
values travel as JSON on stdin; command text is fixed. No service or polling.
"""
import json
import os
from pathlib import Path
import subprocess
import threading
import time


_SNAPSHOT_TTL = 2.0
_cache_lock = threading.Lock()
_cache = {'at': 0.0, 'value': None}
_inflight = None


def _copy_state(state):
    return {**state, 'levels': list(state.get('levels') or [])}


def _store(state):
    with _cache_lock:
        _cache['at'] = time.monotonic()
        _cache['value'] = _copy_state(state)


class BrightnessError(RuntimeError):
    def __init__(self, message, readback=None):
        super().__init__(message)
        self.readback = readback


_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
function Output-Result($value) {
    $json = $value | ConvertTo-Json -Depth 4 -Compress
    [regex]::Replace($json, '[^\x00-\x7F]', {
        param($match) '\u' + ([int][char]$match.Value).ToString('x4')
    })
}
function Read-Panel {
    $panels = @(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness |
        Where-Object { $_.Active })
    if ($panels.Count -ne 1) {
        return [ordered]@{ available = $false; percent = $null; instance = $null;
            levels = @(); reason = 'Windows 未报告唯一可调节的内屏；请启用内屏后重新读取。' }
    }
    $panel = $panels[0]
    return [ordered]@{ available = $true; percent = [int]$panel.CurrentBrightness;
        instance = [string]$panel.InstanceName;
        levels = @($panel.Level | ForEach-Object { [int]$_ } | Sort-Object -Unique);
        reason = '' }
}
try {
    $request = [Console]::In.ReadToEnd() | ConvertFrom-Json
    if ($request.action -notin @('read', 'set')) { throw '无效的亮度操作。' }
    $before = Read-Panel
    if ($request.action -eq 'read') { Output-Result $before; exit 0 }
    if (-not $before.available) { throw $before.reason }
    if (($request.percent -isnot [int] -and $request.percent -isnot [long]) -or
        $request.percent -lt 0 -or $request.percent -gt 100) { throw '亮度必须为 0–100 的整数。' }
    if ($null -ne $request.instance -and $request.instance -cne $before.instance) {
        throw '内屏身份已改变；请重新读取后再调节。'
    }
    if ($before.levels.Count -gt 0 -and [int]$request.percent -notin $before.levels) {
        throw '内屏不支持此亮度档位；请选择报告的可用值。'
    }
    $methods = @(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods |
        Where-Object { $_.Active -and $_.InstanceName -ceq $before.instance })
    if ($methods.Count -ne 1) { throw '未找到匹配内屏的亮度控制接口。' }
    $result = Invoke-CimMethod -InputObject $methods[0] -MethodName WmiSetBrightness `
        -Arguments @{ Timeout = [uint32]0; Brightness = [byte]$request.percent }
    # This machine's CIM method omits ReturnValue entirely after a successful
    # physical change. Reject explicit error codes; missing codes are confirmed
    # by the identity + actual brightness readback below, never assumed success.
    $accepted = $true
    if ($null -ne $result -and $null -ne $result.ReturnValue) {
        $accepted = if ($result.ReturnValue -is [bool]) { $result.ReturnValue }
                    else { [uint32]$result.ReturnValue -eq 0 }
    }
    if (-not $accepted) {
        throw 'Windows 拒绝了内屏亮度请求。'
    }
    # The firmware brightness change can precede the WMI provider's cache.
    # Stay in this one process and wait at most 800 ms for its readback.
    for ($attempt = 0; $attempt -le 8; $attempt++) {
        if ($attempt -gt 0) { Start-Sleep -Milliseconds 100 }
        $after = Read-Panel
        if (-not $after.available -or $after.instance -cne $before.instance -or
            $after.percent -eq [int]$request.percent) { break }
    }
    if (-not $after.available -or $after.instance -cne $before.instance -or
        $after.percent -ne [int]$request.percent) {
        Output-Result ([ordered]@{ error = '亮度请求已发出，但读回未确认；页面已显示实际读回。'; readback = $after })
        exit 1
    }
    Output-Result $after
} catch {
    Output-Result ([ordered]@{ error = $_.Exception.Message })
    exit 1
}
""".strip()


def _unavailable(reason):
    return {'available': False, 'percent': None, 'instance': None,
            'levels': [], 'reason': reason}


def _instance(value):
    return (isinstance(value, str) and 0 < len(value) <= 2048 and
            not any(ord(character) < 32 for character in value))


def _panel(result):
    if not isinstance(result, dict):
        raise BrightnessError('Windows 返回的内屏亮度信息不完整。')
    if result.get('available') is False:
        return _unavailable(str(result.get('reason') or '当前内屏不支持此亮度接口。'))
    percent, instance, levels = (result.get(key) for key in ('percent', 'instance', 'levels'))
    if (result.get('available') is not True or type(percent) is not int or
            not 0 <= percent <= 100 or not _instance(instance) or
            not isinstance(levels, list) or any(type(level) is not int or
                not 0 <= level <= 100 for level in levels)):
        raise BrightnessError('Windows 返回的内屏亮度信息不完整。')
    return {'available': True, 'percent': percent, 'instance': instance,
            'levels': sorted(set(levels)), 'reason': ''}


class _Backend:
    def __init__(self, runner=None):
        self.runner = runner or subprocess.run

    def _call(self, request):
        executable = str(Path(os.environ.get('SystemRoot', r'C:\Windows')) /
                         'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe')
        try:
            completed = self.runner(
                [executable, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', _SCRIPT],
                input=json.dumps(request, ensure_ascii=True), capture_output=True,
                text=True, encoding='utf-8', errors='strict', shell=False,
                creationflags=0x08000000 if os.name == 'nt' else 0,
                timeout=10, check=False)
        except subprocess.TimeoutExpired as exc:
            raise BrightnessError('内屏亮度接口响应超时，请稍后重新读取。') from exc
        except (OSError, UnicodeError) as exc:
            raise BrightnessError('无法调用 Windows 内屏亮度接口。') from exc
        try:
            result = json.loads(completed.stdout.strip().lstrip('\ufeff'))
            if not isinstance(result, dict):
                raise ValueError('object expected')
        except (ValueError, AttributeError) as exc:
            raise BrightnessError('Windows 未返回有效的内屏亮度信息。') from exc
        if completed.returncode or result.get('error'):
            message = result.get('error')
            readback = None
            if result.get('readback') is not None:
                try:
                    readback = _panel(result['readback'])
                except BrightnessError:
                    pass
            raise BrightnessError(message if isinstance(message, str) and message
                                  else 'Windows 内屏亮度操作未完成。', readback)
        return _panel(result)

    def snapshot(self):
        """Read the unique active WMI panel, or an explicit unavailable state."""
        try:
            return self._call({'action': 'read'})
        except BrightnessError as exc:
            return _unavailable(str(exc))

    def set_brightness(self, percent, instance=None):
        """Set an explicit supported percentage after checking panel identity."""
        if type(percent) is not int or not 0 <= percent <= 100:
            raise BrightnessError('亮度必须为 0–100 的整数。')
        if instance is not None and not _instance(instance):
            raise BrightnessError('内屏身份无效；请重新读取。')
        result = self._call({'action': 'set', 'percent': percent, 'instance': instance})
        if not result['available']:
            raise BrightnessError(result['reason'])
        if result['percent'] != percent or (instance is not None and result['instance'] != instance):
            raise BrightnessError('亮度请求已发出，但读回未确认；页面已显示实际读回。', result)
        return result


_backend = _Backend()


def snapshot(force=False):
    global _inflight
    with _cache_lock:
        cached = _cache['value']
        if not force and cached is not None and time.monotonic() - _cache['at'] < _SNAPSHOT_TTL:
            return _copy_state(cached)
        event = _inflight
        owner = event is None
        if owner:
            event = _inflight = threading.Event()
    if not owner:
        event.wait(11.0)
        with _cache_lock:
            cached = _cache['value']
        return _copy_state(cached) if cached is not None else _unavailable('亮度读取未完成，请重试。')
    try:
        value = _backend.snapshot()
        _store(value)
        return _copy_state(value)
    finally:
        with _cache_lock:
            _inflight = None
        event.set()


def invalidate():
    with _cache_lock:
        _cache['value'] = None
        _cache['at'] = 0.0


def set_brightness(percent, instance=None):
    value = _backend.set_brightness(percent, instance)
    _store(value)
    return _copy_state(value)
