# Assi: сервер одной командой.
#   .\assi.ps1 on       — поднять мост, туннель и иконку в трее
#   .\assi.ps1 off      — остановить всё
#   .\assi.ps1 toggle   — переключить (кнопка на рабочем столе)
#   .\assi.ps1 status   — что сейчас запущено
#   .\assi.ps1 chat     — открыть чат на ПК отдельным окном (как приложение)
param(
    [Parameter(Position = 0)]
    [ValidateSet('on', 'off', 'toggle', 'status', 'chat')]
    [string]$Action = 'toggle'
)

$ErrorActionPreference = 'SilentlyContinue'
$root = $PSScriptRoot
. (Join-Path $root 'secret.ps1')
$py = Join-Path $root '.venv\Scripts\python.exe'
$pyw = Join-Path $root '.venv\Scripts\pythonw.exe'
$state = Join-Path $root 'bridge.json'
$cfCfg = Join-Path $env:USERPROFILE '.cloudflared\config.yml'
$cf = Join-Path $env:USERPROFILE '.local\bin\cloudflared.exe'
if (-not (Test-Path $cf)) { $cf = (Get-Command cloudflared -ErrorAction SilentlyContinue).Source }
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$tunnelLog = Join-Path $logs 'tunnel.log'

$port = 8787
$stateObj = $null
if (Test-Path $state) {
    $stateObj = Get-Content $state -Raw | ConvertFrom-Json
    if ($stateObj.port) { $port = [int]$stateObj.port }
}

function Ping-Bridge {
    try {
        $r = Invoke-WebRequest "http://127.0.0.1:$port/api/ping" -UseBasicParsing -TimeoutSec 2
        return ($r.Content -like '*"ok":true*' -or $r.Content -like '*"ok": true*')
    } catch { return $false }
}

function Bridge-Running {
    $p = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -like '*app.py*' })
    return [bool]$p.Length
}

function Get-Activity {
    [pscustomobject]@{
        Bridge = (Bridge-Running) -and (Ping-Bridge)
        Tunnel = [bool](Get-Process cloudflared -ErrorAction SilentlyContinue)
        Tray   = [bool](Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
            Where-Object { $_.CommandLine -like '*phone_tray.py*' })
    }
}

function Save-StateUrl([string]$url) {
    if (-not (Test-Path $state)) { return }
    $j = Get-Content $state -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($j.public_url -ne $url) {
        $j | Add-Member -Force public_url $url
        [IO.File]::WriteAllText($state, ($j | ConvertTo-Json -Depth 8), (New-Object System.Text.UTF8Encoding $false))
        # connect.txt тоже обновляем: иначе на телефон вставляют адрес, который уже умер
        $tok = ConvertFrom-Dpapi ([string]$j.token)
        if ($tok) {
            $code = ($url.TrimEnd('/')) + '/#token=' + $tok
            $txt = Join-Path $root 'connect.txt'
            [IO.File]::WriteAllText($txt, $code + "`r`n", (New-Object System.Text.UTF8Encoding $true))
        }
    }
}

function Start-Bridge {
    if (-not (Test-Path $py)) { Write-Host "нет окружения: запусти setup.ps1" -ForegroundColor Red; return }
    # даём «спящему порту» умереть: иначе мост не сядет на занятый порт
    for ($i = 0; $i -lt 24; $i++) {
        if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 500
    }
    if (-not (Bridge-Running)) {
        Write-Host "поднимаю мост…"
        Start-Process -FilePath $py -ArgumentList '-u', 'app.py' -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardOutput "$logs\bridge.run.log" -RedirectStandardError "$logs\bridge.err.log"
    }
    for ($i = 0; $i -lt 60; $i++) {
        if (Ping-Bridge) { break }
        Start-Sleep -Milliseconds 700
    }
}

function Start-Tunnel {
    if (-not $cf) {
        Write-Host "cloudflared не найден — сервер будет доступен только в своей сети" -ForegroundColor Yellow
        return
    }
    if (Get-Process cloudflared -ErrorAction SilentlyContinue) { return }

    if (Test-Path $cfCfg) {
        Write-Host "поднимаю туннель (свой домен)…"
        Start-Process -FilePath $cf -ArgumentList '--config', $cfCfg, 'tunnel', '--no-autoupdate', 'run' `
            -WindowStyle Hidden -RedirectStandardError "$env:USERPROFILE\.cloudflared\run.err.log" `
            -RedirectStandardOutput "$env:USERPROFILE\.cloudflared\run.out.log"
        return
    }

    # Постоянный адрес от регистратора: cloudflared поднимается по токену туннеля.
    if (Test-Path $state) {
        $st = Get-Content $state -Raw -Encoding UTF8 | ConvertFrom-Json
        $tt = ConvertFrom-Dpapi ([string]$st.tunnel_token)
        if ($tt) {
            Write-Host "поднимаю туннель (постоянный адрес)…"
            Start-Process -FilePath $cf -ArgumentList 'tunnel', '--no-autoupdate', 'run', '--token', $tt `
                -WindowStyle Hidden -RedirectStandardOutput "$logs\tunnel.log" -RedirectStandardError "$logs\tunnel.err.log"
            if ($st.public_url) { Write-Host "адрес: $($st.public_url)" }
            return
        }
    }

    Write-Host "туннель не настроен (нет config.yml и tunnel_token) — сервер доступен только в своей сети" -ForegroundColor Yellow
}

function Start-Tray {
    if (-not (Test-Path $pyw)) { return }
    if (Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -like '*phone_tray.py*' }) { return }
    Start-Process -FilePath $pyw -ArgumentList (Join-Path $root 'phone_tray.py') -WorkingDirectory $root
}

function Start-Gate {
    if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
        Start-Process -FilePath $py -ArgumentList '-u', 'wake_gate.py' -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardOutput "$logs\gate.log" -RedirectStandardError "$logs\gate.err.log"
        Start-Sleep 2
    }
}

function Start-All {
    Start-Bridge
    Start-Tunnel
    Start-Tray
    $a = Get-Activity
    Write-Host ("сервер: {0} | туннель: {1} | трей: {2}" -f `
        $(if ($a.Bridge) { 'работает' } else { 'не отвечает' }), `
        $(if ($a.Tunnel) { 'есть' } else { 'нет' }), `
        $(if ($a.Tray) { 'есть' } else { 'нет' }))
}

function Stop-All {
    Write-Host "останавливаю…"
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -like '*app.py*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Start-Sleep 2
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -like '*phone_tray.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep 1
    Write-Host "сервер остановлен"
}

function Pause-All {
    Write-Host "выключаю мост (порт остаётся для телефона)…"
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -like '*app.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Start-Sleep 2
    Start-Gate
    Write-Host "сервер выключен — включить можно с телефона"
}

function Restart-All {
    Write-Host "перезапускаю мост…"
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -like '*app.py*' -or $_.CommandLine -like '*wake_gate.py*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    for ($i = 0; $i -lt 24; $i++) {
        if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 500
    }
    Start-All
}

switch ($Action) {
    'on' { Start-All }
    'off' { Stop-All }
    'pause' { Pause-All }
    'restart' { Restart-All }
    'resume' {
        Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
            Where-Object { $_.CommandLine -like '*wake_gate.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
        for ($i = 0; $i -lt 24; $i++) {
            if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) { break }
            Start-Sleep -Milliseconds 500
        }
        Start-All
    }
    'toggle' { if ((Get-Activity).Bridge) { Stop-All } else { Start-All } }
    'chat' {
        if (-not (Get-Activity).Bridge) { Start-All; Start-Sleep 2 }
        $tok = ''
        if ($stateObj -and $stateObj.token) { $tok = ConvertFrom-Dpapi ([string]$stateObj.token) }
        $url = "http://127.0.0.1:$port/#token=$tok"
        $brs = @(
            (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe'),
            (Join-Path $env:ProgramFiles 'Microsoft\Edge\Application\msedge.exe'),
            (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'),
            (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe')
        )
        $br = $brs | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
        if ($br) {
            $args2 = @("--app=$url", '--window-size=1150,880', ('--user-data-dir=' + (Join-Path $root 'logs\pc-window')))
            Start-Process -FilePath $br -ArgumentList $args2
        } else {
            Start-Process $url
        }
    }
    'status' {
        $a = Get-Activity
        Write-Host ("мост: {0} | туннель: {1} | трей: {2}" -f `
            $(if ($a.Bridge) { 'работает' } else { 'стоит' }), `
            $(if ($a.Tunnel) { 'есть' } else { 'нет' }), `
            $(if ($a.Tray) { 'есть' } else { 'нет' }))
    }
}
