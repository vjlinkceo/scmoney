<#
.SYNOPSIS
    Останавливает и удаляет задачу автозапуска STALCRAFT Telegram-бота из Планировщика заданий Windows.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\uninstall_autostart.ps1
#>
param(
    [string]$TaskName = "StalcraftAuctionBot"
)

$ErrorActionPreference = "Stop"

$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $Existing) {
    Write-Host "Задача '$TaskName' не найдена." -ForegroundColor Yellow
    exit 0
}

try {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
} catch {}

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "Автозапуск '$TaskName' остановлен и удалён." -ForegroundColor Green
