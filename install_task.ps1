param(
    [string]$TaskName = 'ShanbayDaily',
    [string]$DailyTime = '12:00'
)
$ErrorActionPreference = 'Stop'

# run.bat lives next to this script; resolve from PSScriptRoot so paths with spaces work.
$runBat = Join-Path $PSScriptRoot 'run.bat'

try {
    $dailyAt = [datetime]::ParseExact($DailyTime, 'HH:mm', $null)
}
catch {
    throw "DailyTime must use HH:mm format, got: $DailyTime"
}

$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument ('/c "{0}"' -f $runBat)

# 登录后延迟 45 秒启动，等待网络就绪和浏览器启动
$logonTrigger = New-ScheduledTaskTrigger -AtLogOn
$logonTrigger.Delay = 'PT45S'

# 增加每日触发，解决电脑长期不注销时只靠登录触发不会再次运行的问题
$dailyTrigger = New-ScheduledTaskTrigger -Daily -At $dailyAt

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 15) `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger @($logonTrigger, $dailyTrigger) `
    -Settings $settings `
    -Force | Out-Null

Write-Output (
    '[OK] Task "{0}" registered -> runs {1} at logon (45s delay) and daily at {2}.' -f $TaskName, $runBat, $DailyTime
)
