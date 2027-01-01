"""Explicit per-user logon task; no writes until the switch is changed."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys


TASK_NAME = 'Vagus'
DESCRIPTION = 'Vagus 登录自启'
LEGACY_DESCRIPTION = 'SO6110 desktop logon v1'
ROOT = Path(__file__).resolve().parent
SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
function Resolve-SidString([string]$id) {
    if ([string]::IsNullOrWhiteSpace($id)) { return '' }
    try {
        $sidObj = New-Object System.Security.Principal.SecurityIdentifier($id)
        return $sidObj.Value
    } catch {
        try {
            $nt = New-Object System.Security.Principal.NTAccount($id)
            return $nt.Translate([System.Security.Principal.SecurityIdentifier]).Value
        } catch {
            return $id
        }
    }
}
function Get-TaskSafe($folder, [string]$name) {
    try { return $folder.GetTask($name) } catch {
        if (($_.Exception.HResult -band 0xFFFF) -ne 2) { throw }
        return $null
    }
}
function Test-TaskMatch($task, [string]$expectedDesc, [string]$accountSid, $payload) {
    if ($null -eq $task) { return $null }
    $d = $task.Definition
    $pSid = Resolve-SidString $d.Principal.UserId
    $owned = ($d.RegistrationInfo.Description -eq $expectedDesc -and
              $d.Actions.Count -eq 1 -and
              $pSid -eq $accountSid)
    if (-not $owned) { return @{owned=$false; same=$false; active=$false} }
    $act = $d.Actions.Item(1)
    $same = ($act.Path -eq $payload.python -and
             $act.Arguments -eq $payload.arguments -and
             $act.WorkingDirectory -eq $payload.directory)
    $tSid = if ($d.Triggers.Count -eq 1) { Resolve-SidString $d.Triggers.Item(1).UserId } else { '' }
    $active = ($same -and $task.Enabled -and $d.Principal.RunLevel -eq 1 -and
               $d.Principal.LogonType -eq 3 -and $d.Triggers.Count -eq 1 -and
               $d.Triggers.Item(1).Type -eq 9 -and $d.Triggers.Item(1).Enabled -and
               $tSid -eq $accountSid -and
               -not $d.Settings.DisallowStartIfOnBatteries -and
               -not $d.Settings.StopIfGoingOnBatteries)
    return @{owned=$true; same=[bool]$same; active=[bool]$active}
}
try {
    $payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $accountSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $taskName = $payload.task_name
    $legacyName = 'SO6110.Login.' + $accountSid
    $scheduler = New-Object -ComObject 'Schedule.Service'
    $scheduler.Connect()
    $folder = $scheduler.GetFolder('\')
    $task = Get-TaskSafe $folder $taskName
    $legacyTask = Get-TaskSafe $folder $legacyName
    $state = Test-TaskMatch $task $payload.description $accountSid $payload
    $legacyState = Test-TaskMatch $legacyTask $payload.legacy_description $accountSid $payload
    $warning = ''
    if ($null -ne $task -and -not $state.owned) {
        throw '任务计划程序根目录已存在同名 Vagus 任务，但它属于另一个安装或用户，未覆盖。'
    }
    if ($payload.action -eq 'enable') {
        $definition = $scheduler.NewTask(0)
        $definition.RegistrationInfo.Description = $payload.description
        $definition.Principal.UserId = $accountSid
        $definition.Principal.LogonType = 3
        $definition.Principal.RunLevel = 1
        $definition.Settings.Enabled = $true
        $definition.Settings.DisallowStartIfOnBatteries = $false
        $definition.Settings.StopIfGoingOnBatteries = $false
        $definition.Settings.ExecutionTimeLimit = 'PT0S'
        $definition.Settings.MultipleInstances = 2
        $definition.Settings.AllowDemandStart = $true
        $definition.Settings.StartWhenAvailable = $true
        $trigger = $definition.Triggers.Create(9)
        $trigger.UserId = $accountSid
        $trigger.Enabled = $true
        $trigger.Delay = 'PT15S'
        $action = $definition.Actions.Create(0)
        $action.Path = $payload.python
        $action.Arguments = $payload.arguments
        $action.WorkingDirectory = $payload.directory
        $null = $folder.RegisterTaskDefinition($taskName, $definition, 6, $accountSid, $null, 3)
        $task = Get-TaskSafe $folder $taskName
        $state = Test-TaskMatch $task $payload.description $accountSid $payload
        if ($null -eq $state -or -not $state.active) { throw '登录自启任务创建后校验未通过。' }
        if ($null -ne $legacyTask -and $legacyState.owned) {
            try {
                $folder.DeleteTask($legacyName, 0)
                $legacyTask = $null
                $legacyState = $null
            } catch {
                $warning = '旧登录任务清理失败：' + $_.Exception.Message
            }
        }
    } elseif ($payload.action -eq 'disable') {
        if ($null -ne $task -and $state.owned) {
            try {
                $folder.DeleteTask($taskName, 0)
                $task = $null
                $state = $null
            } catch {
                $warning = '登录任务删除失败：' + $_.Exception.Message
            }
        }
        if ($null -ne $legacyTask -and $legacyState.owned) {
            try {
                $folder.DeleteTask($legacyName, 0)
                $legacyTask = $null
                $legacyState = $null
            } catch {
                if ($warning) { $warning = $warning + '；' } else { $warning = '' }
                $warning = $warning + '旧登录任务删除失败：' + $_.Exception.Message
            }
        }
    } elseif ($payload.action -ne 'snapshot') {
        throw '未知操作。'
    }
    $active = $false
    $isLegacy = $false
    $reportedName = $taskName
    if ($null -ne $state -and $state.active) {
        $active = $true
    } elseif ($null -eq $task -and $null -ne $legacyState -and $legacyState.active) {
        $active = $true
        $isLegacy = $true
        $reportedName = $legacyName
    }
    $mismatch = ''
    if ($payload.action -eq 'snapshot' -and $null -ne $task -and
        $state.owned -and $task.Enabled -and -not $state.same) {
        $other = $task.Definition.Actions.Item(1)
        $mismatch = '登录任务与本次启动不一致。任务程序：' + $other.Path +
                    '，工作目录：' + $other.WorkingDirectory +
                    '。在此开启自启可切换到当前目录：' + $payload.directory
    }
    @{
        available = $true
        enabled = [bool]$active
        error = $mismatch
        task_name = $reportedName
        legacy = [bool]$isLegacy
        warning = $warning
        exists = ($null -ne $task -or ($null -ne $legacyTask -and $legacyState.owned))
    } | ConvertTo-Json -Compress
} catch {
    @{available=$false; enabled=$false; error=$_.Exception.Message} | ConvertTo-Json -Compress
    exit 1
}
'''


class Controller:
    def __init__(self, root=ROOT, python=None, run=subprocess.run):
        self.root = Path(root).resolve()
        if python is not None:
            self.python = Path(python).resolve()
        else:
            vagus_exe = self.root / 'Vagus.exe'
            self.python = vagus_exe.resolve() if vagus_exe.is_file() else Path(sys.executable).with_name('pythonw.exe').resolve()
        self.run = run

    def _call(self, action):
        is_vagus = self.python.name.lower() == 'vagus.exe'
        if not self.python.is_file() or not (self.root / 'eco_boot_panel.py').is_file():
            raise RuntimeError('自启所需的 Python 或 Vagus 程序文件缺失。')
        arguments = '--autostart' if is_vagus else ('"' + str(self.root / 'eco_boot_panel.py') + '" --autostart')
        payload = {'action': action, 'task_name': TASK_NAME, 'description': DESCRIPTION,
                   'legacy_description': LEGACY_DESCRIPTION, 'python': str(self.python),
                   'arguments': arguments,
                   'directory': str(self.root)}
        powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        encoded = base64.b64encode(SCRIPT.encode('utf-16le')).decode('ascii')
        response = self.run([str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
            input=json.dumps(payload), text=True, encoding='utf-8', errors='replace', capture_output=True,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), timeout=20)
        try:
            result = json.loads(response.stdout.lstrip('\ufeff').strip())
        except (ValueError, AttributeError) as exc:
            raise RuntimeError('无法读取 Windows 开机启动任务状态。') from exc
        if response.returncode or result.get('available') is not True:
            raise RuntimeError('开机启动未完成，请以管理员运行 Vagus：' + str(result.get('error') or response.stderr)[:200])
        return result

    def snapshot(self):
        return self._call('snapshot')

    def set_enabled(self, enabled):
        result = self._call('enable' if enabled else 'disable')
        if result.get('enabled') is not bool(enabled):
            raise RuntimeError('开机启动状态未按请求改变，请重试。')
        return result


_controller = Controller()
snapshot = _controller.snapshot
set_enabled = _controller.set_enabled
