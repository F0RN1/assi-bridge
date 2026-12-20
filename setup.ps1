# Assi: установка и первая настройка в одном запуске.
#
# Что делает:
#   1. ставит Python 3.12, если его нет;
#   2. создаёт .venv и ставит зависимости;
#   3. спрашивает имя сервера (2–8 символов: латиница и цифры);
#   4. генерирует токен и порт, поднимает мост и туннель;
#   5. печатает «код подключения» для телефона и копирует его в буфер.
#
# Запуск:  powershell -ExecutionPolicy Bypass -File setup.ps1
#          powershell -ExecutionPolicy Bypass -File setup.ps1 -Autostart -Name mypc

param(
    [switch]$Autostart,
    [string]$Name = '',
    # Неинтерактивный режим (для скриптов/ВМ): вариант доступа 2 (постоянный адрес) / 3 (свой домен) и код.
    [ValidateSet('', '2', '3')][string]$Access = '',
    [string]$Invite = '',
    [string]$AddressName = '',
    [switch]$NoBrowser
)

# PowerShell 5.1 по умолчанию ходит по старому TLS — включаем 1.2 сразу для всего скрипта.
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch { }

# Адрес регистратора (Cloudflare Worker из папки registrar/), без слэша на конце.
# Пусто — постоянные адреса не предлагаются, наружу не выходим (только своя сеть).
$RegistrarUrl = 'https://registrar.assi.pro'

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$state = Join-Path $root 'bridge.json'

# DPAPI-хелпер: секреты в bridge.json хранятся зашифрованными
. (Join-Path $root 'secret.ps1')
function Save-BridgeState($c) {
    $copy = $c | ConvertTo-Json -Depth 8 | ConvertFrom-Json
    foreach ($k in @('token', 'tunnel_token', 'password')) {
        $v = $copy.$k
        if ($v) { $copy | Add-Member -Force $k (ConvertTo-Dpapi ([string]$v)) }
    }
    [IO.File]::WriteAllText($state, ($copy | ConvertTo-Json -Depth 8), (New-Object System.Text.UTF8Encoding $false))
}

function Say($msg) { Write-Host $msg }
function Fail($msg) { Write-Host "ошибка: $msg" -ForegroundColor Red; exit 1 }

function Register-Name([string]$nm) {
    if (-not $RegistrarUrl) {
        Say "в setup.ps1 не заполнен `$RegistrarUrl — постоянный адрес сейчас недоступен" -ForegroundColor Yellow
        return $null
    }
    $inv = if ($Invite) { $Invite } else { (Read-Host "Пригласительный код").Trim() }
    $body = @{ name = $nm; invite = $inv } | ConvertTo-Json -Compress
    try {
        return Invoke-RestMethod -Uri ($RegistrarUrl.TrimEnd('/') + '/register') -Method Post `
            -ContentType 'application/json; charset=utf-8' -Body $body -TimeoutSec 45
    } catch {
        $msg = $_.ErrorDetails.Message
        if ($msg) { try { $msg = ($msg | ConvertFrom-Json).error } catch { } }
        if (-not $msg) { $msg = $_.Exception.Message }
        Say "не вышло: $msg" -ForegroundColor Yellow
        return $null
    }
}

Say "== Assi: установка =="
Say "папка: $root"

# --- Python ---------------------------------------------------------------
function Find-Python {
    foreach ($cand in @(@('py', '-3.12'), @('python', ''), @('python3', ''))) {
        $exe = Get-Command $cand[0] -ErrorAction SilentlyContinue
        if (-not $exe) { continue }
        # Заглушка Microsoft Store (WindowsApps\python.exe) — не настоящий Python.
        if ($exe.Source -like '*\WindowsApps\*') { continue }
        $a = @($cand[1..($cand.Length - 1)] | Where-Object { $_ })
        $ver = $null
        try { $ver = (& $cand[0] @a -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>&1 | Out-String).Trim() } catch { $ver = $null }
        if ($ver -match '^\d+\.\d+$' -and [version]$ver -ge [version]'3.10') { return ,$cand }
    }
    # Python из установки по умолчанию, даже если его нет в PATH.
    foreach ($dir in @("$env:LOCALAPPDATA\Programs\Python\Python312", "$env:ProgramFiles\Python312", "${env:ProgramFiles(x86)}\Python312")) {
        $exe = Join-Path $dir 'python.exe'
        if (Test-Path $exe) { return ,@($exe) }
    }
    return $null
}

function Test-Python-Healthy([object]$cmd) {
    if (-not $cmd) { return $false }
    $args2 = @()
    if ($cmd.Length -gt 1) { $args2 = @($cmd[1..($cmd.Length - 1)] | Where-Object { $_ }) }
    try {
        $out = (& $cmd[0] @args2 -c "import sys; print('PYOK')" 2>&1 | Out-String)
        return [bool]($out -match 'PYOK')
    } catch { return $false }
}

$pyCmd = Find-Python
if (-not $pyCmd) {
    Say "Python не найден — ставлю Python 3.12…"
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
        $pyCmd = Find-Python
    }
    if (-not $pyCmd) {
        Say "winget не справился — качаю установщик с python.org (27 МБ)…"
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $pySetup = Join-Path $env:TEMP 'python-3.12.10-amd64.exe'
        try {
            Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe' -OutFile $pySetup -UseBasicParsing
        } catch {
            Fail "не удалось скачать Python ($($_.Exception.Message)). Проверь интернет и запусти setup.ps1 снова"
        }
        Say "ставлю Python 3.12 (тихо, около минуты)…"
        Start-Process -FilePath $pySetup -ArgumentList '/quiet InstallAllUsers=0 PrependPath=1 Include_test=0 Include_launcher=1' -Wait
        # Установщик возвращается раньше, чем msiexec доделает копирование файлов:
        # ждём, пока появится стандартная библиотека (Lib\os.py).
        for ($i = 0; $i -lt 90; $i++) {
            $ok = $false
            foreach ($d in @("$env:LOCALAPPDATA\Programs\Python\Python312", "$env:ProgramFiles\Python312", "${env:ProgramFiles(x86)}\Python312")) {
                if (Test-Path (Join-Path $d 'Lib\os.py')) { $ok = $true }
            }
            if ($ok) { break }
            Start-Sleep -Seconds 2
        }
        Remove-Item $pySetup -Force -ErrorAction SilentlyContinue
        $pyCmd = Find-Python
    }
    if (-not $pyCmd) { Fail "Python не найден после установки. Перезапусти setup.ps1 (или поставь Python 3.12 с python.org)" }
}
if (-not (Test-Python-Healthy $pyCmd)) {
    Say "Python стоит не полностью (нет стандартной библиотеки) — переустанавливаю…"
    $pySetup = Join-Path $env:TEMP 'python-3.12.10-amd64.exe'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    if (-not (Test-Path $pySetup)) {
        try {
            Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe' -OutFile $pySetup -UseBasicParsing
        } catch {
            Fail "Python установлен не полностью. Скачай и запусти python-3.12.10-amd64.exe с python.org (Modify/Repair), затем запусти setup.ps1 снова"
        }
    }
    Start-Process -FilePath $pySetup -ArgumentList '/uninstall /quiet' -Wait -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 5
    Start-Process -FilePath $pySetup -ArgumentList '/quiet InstallAllUsers=0 PrependPath=1 Include_test=0 Include_launcher=1' -Wait
    for ($i = 0; $i -lt 90; $i++) {
        $ok = $false
        foreach ($d in @("$env:LOCALAPPDATA\Programs\Python\Python312", "$env:ProgramFiles\Python312", "${env:ProgramFiles(x86)}\Python312")) {
            if (Test-Path (Join-Path $d 'Lib\os.py')) { $ok = $true }
        }
        if ($ok) { break }
        Start-Sleep -Seconds 2
    }
    Remove-Item $pySetup -Force -ErrorAction SilentlyContinue
    $pyCmd = Find-Python
    if (-not $pyCmd -or -not (Test-Python-Healthy $pyCmd)) { Fail "Python не удалось поставить полностью. Поставь Python 3.12 с python.org вручную и запусти setup.ps1 снова" }
}
$pyExe = $pyCmd[0]
$pyArgs = @()
if ($pyCmd.Length -gt 1) { $pyArgs = @($pyCmd[1..($pyCmd.Length - 1)] | Where-Object { $_ }) }
Say "Python: $pyExe $pyArgs"

# --- окружение ------------------------------------------------------------
$vpy = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $vpy)) {
    Say "создаю .venv…"
    & $pyExe @pyArgs -m venv (Join-Path $root '.venv')
    if (-not (Test-Path $vpy)) { Fail "не получилось создать .venv" }
}
Say "ставлю зависимости (один раз, пара минут)…"
& $vpy -m pip install --upgrade pip --quiet
& $vpy -m pip install -r (Join-Path $root 'requirements.txt') --quiet
& $vpy -m pip install -r (Join-Path $root 'requirements-tray.txt') --quiet
if ($LASTEXITCODE -ne 0) { Fail "зависимости не поставились" }

# --- cloudflared ----------------------------------------------------------
$cf = Join-Path $env:USERPROFILE '.local\bin\cloudflared.exe'
if (-not (Test-Path $cf)) { $cf = (Get-Command cloudflared -ErrorAction SilentlyContinue).Source }
if (-not $cf) {
    Say ""
    Say "Для доступа с телефона через интернет нужен cloudflared (бесплатно, без аккаунта)."
    $ans = if ($Access) { 'y' } else { Read-Host "Поставить cloudflared сейчас? [Y/n]" }
    if ($ans -notmatch '^[nN]') {
        Say "качаю cloudflared (55 МБ)…"
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $cfTarget = Join-Path $env:USERPROFILE '.local\bin\cloudflared.exe'
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $cfTarget) | Out-Null
        try {
            Invoke-WebRequest -Uri 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' -OutFile $cfTarget -UseBasicParsing
            $cf = $cfTarget
            Say "cloudflared: $cf"
        } catch {
            Say "не вышло скачать ($($_.Exception.Message)) — скачай вручную: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"
        }
    }
}

# --- настройка ------------------------------------------------------------
$cfg = $null
if (Test-Path $state) { $cfg = Get-Content $state -Raw | ConvertFrom-Json }

if (-not $cfg -or -not $cfg.token) {
    if (-not $Name) {
        do {
            $Name = (Read-Host "Имя сервера (2–8 символов, латиница и цифры)").Trim().ToLower()
            if ($Name -notmatch '^[a-z0-9]{2,8}$') {
                Say "не подходит: только a-z и 0-9, длина 2–8. Например: mypc, home1" -ForegroundColor Yellow
                $Name = ''
            }
        } while (-not $Name)
    } elseif ($Name -notmatch '^[a-z0-9]{2,8}$') {
        Fail "имя должно быть 2–8 символов: a-z и 0-9"
    }

    # свободный порт: 8787, иначе первый свободный выше
    $port = 8787
    while (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) { $port++ }

    $token = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 32 | ForEach-Object { [char]$_ })
    $cfg = [pscustomobject]@{
        token      = $token
        port       = $port
        name       = $Name
        instance   = 'assi'
        public_url = ''
        created    = (Get-Date -Format 'yyyy-MM-dd HH:mm')
    }
    Save-BridgeState $cfg
    Say "имя: $Name · порт: $port"
} else {
    Say "настройка уже есть: имя $($cfg.name), порт $($cfg.port)"
}

# --- доступ снаружи: постоянный адрес или свой домен -----------------------
if (-not $cfg.public_url -and -not $cfg.tunnel_token) {
    Say ""
    Say "Как открывать сервер с телефона (из любой сети):"
    Say "  2) постоянный <имя>.assi.pro по пригласительному коду — адрес не меняется"
    Say "  3) свой домен — если cloudflared уже настроен на этот ПК"
    $pick = $Access
    if (-not $pick) {
        do { $pick = (Read-Host "Выбор [2/3]").Trim() } while ($pick -notin @('2', '3'))
    } else {
        Say "вариант доступа: $pick"
    }
    if ($pick -eq '2') {
        while ($true) {
            $nm = $AddressName
            if (-not $nm -and $Access -and $Name) { $nm = $Name }
            if (-not $nm) { $nm = (Read-Host "Имя для адреса (2–8 символов: a-z, 0-9)").Trim().ToLower() }
            if ($nm -notmatch '^[a-z0-9]{2,8}$') {
                Say "не подходит: только a-z и 0-9, длина 2–8" -ForegroundColor Yellow
                if ($Access) { Fail "имя для адреса '$nm' не подходит (2–8 символов: a-z, 0-9)" }
                continue
            }
            $res = Register-Name $nm
            if ($res -and $res.ok) {
                $cfg | Add-Member -Force public_url ("https://" + $nm + ".assi.pro")
                if ($res.token) { $cfg | Add-Member -Force tunnel_token $res.token }
                Save-BridgeState $cfg
                Say "постоянный адрес: https://$nm.assi.pro"
                break
            }
            if ($Access) { Fail "не удалось занять адрес $nm.assi.pro (занято или код не подошёл)" }
            $again = (Read-Host "Попробовать другое имя? [Y/n]").Trim()
            if ($again -match '^[nN]') { break }
        }
    }
}

# --- автозапуск -----------------------------------------------------------
if ($Autostart) {
    $startup = [Environment]::GetFolderPath('Startup')
    $lnk = Join-Path $startup 'Assi Bridge.lnk'
    $shell = New-Object -ComObject WScript.Shell
    $s = $shell.CreateShortcut($lnk)
    $s.TargetPath = 'powershell.exe'
    $s.Arguments = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$root\start-assi.ps1`""
    $s.WorkingDirectory = $root
    $s.WindowStyle = 7
    $s.Description = 'Assi: сервер для телефона'
    $s.Save()
    Say "автозапуск при входе: включён"
}

# --- запуск ---------------------------------------------------------------
& (Join-Path $root 'assi.ps1') on
Start-Sleep 3

$cfg = Get-Content $state -Raw | ConvertFrom-Json
$url = ($cfg.public_url -replace '/$', '')
if (-not $url) {
    $lan = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } |
        Select-Object -First 1).IPAddress
    if ($lan) { $url = "http://${lan}:$($cfg.port)" }
}
$plainToken = ConvertFrom-Dpapi ([string]$cfg.token)
$code = if ($url) { "$url/#token=$plainToken" } else { "http://127.0.0.1:$($cfg.port)/#token=$plainToken" }

$code | Set-Clipboard -ErrorAction SilentlyContinue
$code | Out-File (Join-Path $root 'connect.txt') -Encoding UTF8

Say ""
Say "=============================================="
Say " готово. Код подключения (скопирован):"
Say ""
Say " $code"
Say ""
Say " В приложении на телефоне вставь его в поле"
Say " «код подключения» — всё, можно пользоваться."
Say "=============================================="
Say ""

if (-not $NoBrowser) { Start-Process "http://127.0.0.1:$($cfg.port)/local" }
