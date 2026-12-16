# DPAPI для секретов в bridge.json ("dpapi:<base64>", привязка к текущему пользователю Windows).
# Подключать:  . (Join-Path $root 'shared\secret.ps1')

function ConvertFrom-Dpapi([string]$Value) {
    if (-not $Value) { return $Value }
    if (-not $Value.StartsWith('dpapi:')) { return $Value }
    try {
        Add-Type -AssemblyName System.Security
        $b = [Convert]::FromBase64String($Value.Substring(6))
        $plain = [System.Security.Cryptography.ProtectedData]::Unprotect(
            $b, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser)
        return [Text.Encoding]::UTF8.GetString($plain)
    } catch {
        return ''
    }
}

function ConvertTo-Dpapi([string]$Value) {
    if (-not $Value) { return $Value }
    if ($Value.StartsWith('dpapi:')) { return $Value }
    try {
        Add-Type -AssemblyName System.Security
        $b = [Text.Encoding]::UTF8.GetBytes($Value)
        $enc = [System.Security.Cryptography.ProtectedData]::Protect(
            $b, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser)
        return 'dpapi:' + [Convert]::ToBase64String($enc)
    } catch {
        return $Value
    }
}
