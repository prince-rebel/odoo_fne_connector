<#
.SYNOPSIS
  Installe (ou met a jour) les modules Enterprise de comptabilite dans une base Odoo.

.DESCRIPTION
  Prerequis : les modules sont deja extraits dans C:\Program Files\Odoo19\enterprise
  et ce dossier est dans addons_path (odoo.conf). Le script sauvegarde la base,
  arrete le service, installe les modules, controle le journal, puis redemarre le service.
  En cas d'echec, la base n'est PAS modifiee automatiquement : la commande de restauration est affichee.

.EXAMPLE
  .\installer_modules_enterprise.ps1 -DbName mitmi              # installe la liste complete
  .\installer_modules_enterprise.ps1 -DbName mitmi -Update      # met a jour les modules deja installes

  A lancer dans PowerShell "Executer en tant qu'administrateur".
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$DbName,
    [switch]$Update,
    [string[]]$Modules = @(
        'account_accountant', 'accountant', 'account_reports', 'account_asset', 'account_followup',
        'account_loans', 'account_fiscal_categories', 'account_base_import',
        'account_bank_statement_import', 'account_bank_statement_import_csv',
        'account_bank_statement_import_ofx', 'account_bank_statement_import_camt',
        'account_online_synchronization', 'accountant_knowledge',
        'l10n_ci_reports', 'l10n_syscohada_reports'
    )
)

$ErrorActionPreference = 'Stop'

# ======================= CONFIGURATION =======================
$OdooRoot    = 'C:\Program Files\Odoo19'
$Python      = Join-Path $OdooRoot 'python\python.exe'
$OdooBin     = Join-Path $OdooRoot 'server\odoo-bin'
$OdooConf    = Join-Path $OdooRoot 'server\odoo.conf'
$EnterpriseDir = Join-Path $OdooRoot 'enterprise'
$OdooService = 'odoo-server-19.0'
$PgDump      = Join-Path $OdooRoot 'PostgreSQL\bin\pg_dump.exe'
$WorkDir     = 'C:\Deploiement\enterprise'
$KeepBackups = 5
# =============================================================

function Log([string]$Msg) { Write-Host ("[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $Msg) }

function Get-OdooConf([string]$Key, [string]$Default = '') {
    $line = Select-String -Path $OdooConf -Pattern "^\s*$Key\s*=\s*(.*)$" | Select-Object -First 1
    if ($line) {
        $v = $line.Matches[0].Groups[1].Value.Trim()
        if ($v -and $v -ne 'False') { return $v }
    }
    return $Default
}

# ---------- Controles ----------
if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Lancez ce script dans PowerShell en administrateur."
}
foreach ($p in @($Python, $OdooBin, $OdooConf, $PgDump, $EnterpriseDir)) {
    if (-not (Test-Path $p)) { throw "Introuvable : $p" }
}
$addons = Get-OdooConf 'addons_path'
if ($addons -notlike '*odoo19\enterprise*') { throw "Le dossier enterprise n'est pas dans addons_path (odoo.conf). Ajoutez-le puis redemarrez Odoo." }
foreach ($m in $Modules) {
    if (-not (Test-Path (Join-Path $EnterpriseDir "$m\__manifest__.py"))) { throw "Module absent de $EnterpriseDir : $m" }
}

$Stamp  = Get-Date -Format 'yyyyMMdd_HHmmss'
$Backup = Join-Path $WorkDir "sauvegardes\$Stamp"
New-Item -ItemType Directory -Force -Path $Backup | Out-Null
$Flag = if ($Update) { '-u' } else { '-i' }
$ModList = $Modules -join ','

# ---------- 1. Sauvegarde de la base ----------
Log "Sauvegarde de la base $DbName"
$dbHost = Get-OdooConf 'db_host' 'localhost'
$dbPort = Get-OdooConf 'db_port' '5432'
$dbUser = Get-OdooConf 'db_user' 'openpg'
$env:PGPASSWORD = Get-OdooConf 'db_password'
$Dump = Join-Path $Backup 'base.dump'
$old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
& $PgDump -h $dbHost -p $dbPort -U $dbUser -Fc -f $Dump $DbName 2>&1 | Out-Null
$dumpCode = $LASTEXITCODE
$ErrorActionPreference = $old
Remove-Item Env:\PGPASSWORD -ErrorAction SilentlyContinue
if ($dumpCode -ne 0 -or -not (Test-Path $Dump) -or (Get-Item $Dump).Length -lt 100000) {
    throw "Sauvegarde de la base echouee (code $dumpCode). Rien n'a ete modifie."
}
Log ("Sauvegarde OK : {0} ({1:N1} Mo)" -f $Dump, ((Get-Item $Dump).Length / 1MB))

# ---------- 2. Installation ----------
$LogFile = Join-Path $Backup 'installation_odoo.log'
$failed = $false
try {
    if ((Get-Service $OdooService).Status -ne 'Stopped') {
        Log "Arret du service $OdooService"
        Stop-Service $OdooService -Force
        (Get-Service $OdooService).WaitForStatus('Stopped', '00:01:30')
    }
    Log "Odoo $Flag $($Modules.Count) modules dans la base $DbName (plusieurs minutes)"
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    & $Python $OdooBin -c $OdooConf -d $DbName $Flag $ModList --stop-after-init --no-http "--logfile=$LogFile" 2>&1 | Out-Null
    $code = $LASTEXITCODE
    $ErrorActionPreference = $old
    if (-not (Test-Path $LogFile)) { throw "Journal Odoo introuvable : $LogFile" }
    $hasErrors = [bool](Select-String -Path $LogFile -Pattern 'CRITICAL|Failed to load registry|Traceback \(most recent call last\)' -Quiet)
    # Le Traceback de l'avertissement PostgreSQL 12 (< 13) est connu et sans gravite : on l'ignore
    if ($hasErrors) {
        $real = Select-String -Path $LogFile -Pattern 'CRITICAL|Failed to load registry' -Quiet
        $tb   = Select-String -Path $LogFile -Pattern 'Traceback \(most recent call last\)' -Context 0,12 |
                Where-Object { ($_.Context.PostContext -join ' ') -notmatch 'Postgres version|MIN_PG_VERSION|sql_db.py' }
        $hasErrors = $real -or [bool]$tb
    }
    if ($code -ne 0 -or $hasErrors) { $failed = $true }
}
catch {
    Log "ERREUR : $_"
    $failed = $true
}

# ---------- 3. Redemarrage et resultat ----------
Log "Demarrage du service $OdooService"
Start-Service $OdooService

if ($failed) {
    Log "ECHEC de l'installation. Journal : $LogFile"
    Log "La base a pu etre modifiee en partie. Envoyez le journal pour diagnostic."
    Log "Pour revenir a l'etat d'avant (arreter le service d'abord) :"
    Log "  pg_restore -h $dbHost -p $dbPort -U $dbUser -d $DbName --clean --if-exists `"$Dump`""
    exit 1
}

Get-ChildItem (Join-Path $WorkDir 'sauvegardes') -Directory | Sort-Object Name -Descending |
    Select-Object -Skip $KeepBackups | ForEach-Object { Remove-Item $_.FullName -Recurse -Force }
"{0}  {1} {2}  base {3}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm'), $Flag, $ModList, $DbName |
    Add-Content (Join-Path $WorkDir 'historique.txt')
Log "Termine : modules Enterprise installes dans $DbName. Sauvegarde : $Backup"
Log "Dans Odoo : verifiez Facturation > Comptabilite, puis enregistrez le code d'abonnement (Parametres)."
