#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Create the BamDummy virtual adapter and assign 10.88.0.0/24 addresses.

.DESCRIPTION
    Installs the Microsoft KM-TEST Loopback Adapter when it is missing,
    renames it BamDummy, and gives each enabled printer in config.yaml
    the next address from 10.88.0.11 upward. Disabled printers that
    already use an address on that network get the address added too.

    Run from an elevated PowerShell prompt after `pip install -r requirements.txt`.
#>
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Config = Join-Path $Root "config.yaml"
$Name = "BamDummy"

function Get-LoopbackAdapter {
    Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object {
        $_.Status -ne "Not Present" -and (
            $_.Name -eq $Name -or $_.InterfaceDescription -match "Loopback|KM-TEST"
        )
    } | Select-Object -First 1
}

$adapter = Get-LoopbackAdapter
if (-not $adapter) {
    Write-Host "Installing Microsoft KM-TEST Loopback Adapter..."
    $inf = Join-Path $env:SystemRoot "inf\netloop.inf"
    if (-not (Test-Path $inf)) {
        throw "Cannot find $inf. Add 'Microsoft KM-TEST Loopback Adapter' from Device Manager (Action, Add legacy hardware, Network adapters)."
    }
    & pnputil.exe /add-driver $inf /install
    Start-Sleep -Seconds 3
    $adapter = Get-NetAdapter -ErrorAction SilentlyContinue |
        Where-Object { $_.InterfaceDescription -match "Loopback|KM-TEST" } |
        Sort-Object -Property ifIndex -Descending |
        Select-Object -First 1
    if (-not $adapter) {
        throw "The loopback adapter did not appear. Install it from Device Manager, name it BamDummy, and run this script again."
    }
}

if ($adapter.Name -ne $Name) {
    $taken = Get-NetAdapter -Name $Name -ErrorAction SilentlyContinue
    if ($taken -and $taken.ifIndex -ne $adapter.ifIndex) {
        throw "An adapter named $Name already exists and it is not the loopback adapter."
    }
    if (-not $taken) {
        Rename-NetAdapter -Name $adapter.Name -NewName $Name
    }
}
Enable-NetAdapter -Name $Name -Confirm:$false -ErrorAction SilentlyContinue | Out-Null

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python is not on PATH. Install dependencies, then run this script again."
}

$env:PYTHONPATH = $Root
Push-Location $Root
try {
    $code = @"
from pathlib import Path
from bamdummy.config import load_config, save_config, assign_vlan_addresses
config = load_config(Path(r'$Config'))
print('\n'.join(assign_vlan_addresses(config)))
save_config(config)
"@
    $raw = & python -c $code
    if ($LASTEXITCODE -ne 0) {
        throw "Python could not update config.yaml. Install requirements.txt first."
    }
}
finally {
    Pop-Location
}

$ips = @($raw | Where-Object { $_ -match '^\d+\.\d+\.\d+\.\d+$' })
if ($ips.Count -eq 0) {
    Write-Host "No 10.88.0.0/24 addresses to assign. Enable a printer in config.yaml and run this script again."
    exit 0
}

foreach ($ip in $ips) {
    $existing = Get-NetIPAddress -InterfaceAlias $Name -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -eq $ip }
    if ($existing) {
        Write-Host "$ip is already on $Name"
        continue
    }
    New-NetIPAddress -InterfaceAlias $Name -IPAddress $ip -PrefixLength 24 | Out-Null
    Write-Host "Assigned $ip to $Name"
}

Write-Host ""
Write-Host "BamDummy virtual LAN is ready. In Bambuddy, scan subnet 10.88.0.0/24 or add each printer by IP, serial, and access code."
