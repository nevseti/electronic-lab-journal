# Сколько места portable-exe занимает в %TEMP%, пока работает (этап 6).
#   powershell -File build/temp_usage.ps1 [-TimeoutS 120]
# Ждёт появления папки распаковщика NSIS (ns*.tmp) и замеряет её и папку, из
# которой запущено приложение (в ней лежит AgentRAG.exe); печатает максимум.
param([int]$TimeoutS = 120)
$deadline = (Get-Date).AddSeconds($TimeoutS)
$peak = 0; $detail = ""
function SizeMB($dir) { [math]::Round(((Get-ChildItem $dir -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum) / 1MB) }
while ((Get-Date) -lt $deadline) {
  $ours = Get-ChildItem $env:TEMP -Directory -ErrorAction SilentlyContinue | Where-Object {
    (Test-Path (Join-Path $_.FullName "AgentRAG.exe")) -or (Test-Path (Join-Path $_.FullName "7z-out\AgentRAG.exe")) -or (Test-Path (Join-Path $_.FullName "app-64.7z"))
  }
  if ($ours) {
    $parts = $ours | ForEach-Object { "{0}={1} МБ" -f $_.Name, (SizeMB $_.FullName) }
    $total = ($ours | ForEach-Object { SizeMB $_.FullName } | Measure-Object -Sum).Sum
    if ($total -gt $peak) { $peak = $total; $detail = $parts -join ", " }
  }
  Start-Sleep -Milliseconds 700
}
"пик в %TEMP%: $peak МБ ($detail)"
