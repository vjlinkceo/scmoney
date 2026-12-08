<#
.SYNOPSIS
    Регистрирует автозапуск STALCRAFT Telegram-бота при входе в Windows (Планировщик заданий).
.DESCRIPTION
    Не требует прав администратора. Бот запускается в фоне через pythonw.exe,
    пишет логи в logs\bot.log и автоматически перезапускается при сбое.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1
    powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -ShowConsole
#>
param(
    [string]$TaskName = "StalcraftAuctionBot",
    [switch]$ShowConsole,
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $PSScriptRoot
$ExeName = if ($ShowConsole) { "python.exe" } else { "pythonw.exe" }
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\$ExeName"
$BotScript = Join-Path $ProjectDir "stalcraft_bot.py"
$LogFile = Join-Path $ProjectDir "logs\bot.log"

if (-not (Test-Path $PythonExe)) {
    throw "Не найден интерпретатор: $PythonExe"
}
if (-not (Test-Path $BotScript)) {
    throw "Не найден скрипт бота: $BotScript"
}

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogFile) | Out-Null

$Action = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "`"$BotScript`" --log-file `"$LogFile`"" `
    -WorkingDirectory $ProjectDir

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1)

$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "STALCRAFT Auction Telegram Bot, Monitor & Local Dashboard" `
    -Force | Out-Null

Write-Host "Задача автозапуска '$TaskName' установлена." -ForegroundColor Green
Write-Host "Логи: $LogFile"
Write-Host "Веб-дашборд: http://127.0.0.1:8787"

if (-not $NoStart) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "Бот запущен в фоне." -ForegroundColor Cyan
}
