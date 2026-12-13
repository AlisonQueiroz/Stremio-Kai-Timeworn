<#
.SYNOPSIS
  Instala (ou atualiza) a parte do PC do Stremio Kai Timeworn no Windows 10/11.

.DESCRIPTION
  - stremio-server: servidor do Stremio (Stremio Service oficial) sem janela, com as correções para a TV;
  - kai-downloads: baixa filmes/séries no PC para ver depois (página, addon do Stremio, ajuste para a TV);
  - legendas-ia (opcional): legendas traduzidas por IA (precisa do Ollama).
  Tudo fica em %LOCALAPPDATA%\StremioKai e liga sozinho quando você entra no Windows (tarefa agendada).
  Pode rodar de novo para atualizar: arquivos que mudaram ganham uma cópia .bak-<data> antes de serem trocados.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\pc-server\windows\install-windows.ps1
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\pc-server\windows\install-windows.ps1 -Desinstalar
#>
param(
  [switch]$SemDownloads,  # só o servidor do Stremio
  [switch]$ComLegendas,   # instala o legendas-ia mesmo sem achar o Ollama
  [switch]$SemLegendas,   # não instala o legendas-ia
  [switch]$SemAdmin,      # não pede permissão de administrador (firewall fica por sua conta)
  [switch]$Desinstalar    # remove o programa (mantém os vídeos e a pasta "dados")
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$PcServer = Split-Path -Parent $Here
$Base = Join-Path $env:LOCALAPPDATA 'StremioKai'
$TaskName = 'Stremio Kai'
$FwRule = 'Stremio Kai (TV)'
$Stamp = Get-Date -Format 'yyyy-MM-dd-HHmmss'
# Stremio Service oficial (zip portátil do GitHub), conferido pelo SHA256 (o mesmo do winget).
$SsVersion = '0.1.22'
$SsUrl = "https://github.com/Stremio/stremio-service/releases/download/v$SsVersion/stremio-service-windows.zip"
$SsSha256 = '73CE7018149CB152F4066801E53C8D5B8C33D24E31E874D0009208CE8254A4AA'

function Say($t) { Write-Host ''; Write-Host $t -ForegroundColor Cyan }
function Info($t) { Write-Host "  $t" }
function Warn($t) { Write-Host "  AVISO: $t" -ForegroundColor Yellow }
function Fail($t) { Write-Host ''; Write-Host "ERRO: $t" -ForegroundColor Red; exit 1 }

function Invoke-Elevated($command) {
  # Roda um comando como administrador (abre a confirmação do Windows). Devolve $true se deu certo.
  try {
    $p = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden `
      -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', $command)
    return ($p.ExitCode -eq 0)
  } catch {
    return $false
  }
}

function Stop-Kai {
  $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
  if ($t) { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }
  # O iniciador põe os serviços num "job" do Windows: encerrado o iniciador, eles saem junto. Espera soltarem os arquivos.
  for ($i = 0; $i -lt 20; $i++) {
    $left = Get-Process -Name 'stremio-runtime' -ErrorAction SilentlyContinue |
      Where-Object { $_.Path -and $_.Path.StartsWith($Base, [StringComparison]::OrdinalIgnoreCase) }
    if (-not $left) { return }
    Start-Sleep -Milliseconds 500
  }
  $left | Stop-Process -Force -ErrorAction SilentlyContinue
}

function Copy-KaiFile($src, $dst) {
  $dir = Split-Path -Parent $dst
  New-Item -ItemType Directory -Force $dir | Out-Null
  if (Test-Path $dst) {
    if ((Get-FileHash $src).Hash -eq (Get-FileHash $dst).Hash) { return }
    Copy-Item $dst "$dst.bak-$Stamp" -Force
    Info "atualizado: $dst (anterior em $(Split-Path -Leaf $dst).bak-$Stamp)"
  } else {
    Info "instalado:  $dst"
  }
  Copy-Item $src $dst -Force
}

function Update-PathFromRegistry {
  $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
}

function Find-Python {
  # Devolve o caminho real do python.exe (3.8+), ou $null.
  foreach ($c in @(@('py', '-3'), @('python'))) {
    if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
    try {
      $args2 = @($c | Select-Object -Skip 1) + @('-c', 'import sys; print(sys.executable if sys.version_info >= (3, 8) else str())')
      $out = & $c[0] @args2 2>$null
      if ($LASTEXITCODE -eq 0 -and $out -and (Test-Path ($out | Select-Object -Last 1))) { return ($out | Select-Object -Last 1).Trim() }
    } catch { }
  }
  return $null
}

function Get-LanIp {
  $r = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | Sort-Object RouteMetric | Select-Object -First 1
  if ($r) {
    $ip = Get-NetIPAddress -InterfaceIndex $r.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($ip) { return $ip.IPAddress }
  }
  return 'IP-DO-PC'
}

# Como administrador, o PowerShell pode estar em OUTRA conta (ex.: conta de administrador separada): tudo iria
# para a pasta e a tarefa dessa conta, não para a sua. O próprio instalador pede a permissão só para o firewall.
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
  Fail ("rode num PowerShell normal (sem 'Executar como administrador'). Agora ele está como " +
    [Security.Principal.WindowsIdentity]::GetCurrent().Name + "; a permissão de administrador é pedida só onde precisa.")
}

# ---------- Desinstalar ----------
if ($Desinstalar) {
  Say 'Removendo o Stremio Kai'
  Stop-Kai
  if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Info 'tarefa agendada removida'
  }
  foreach ($d in 'stremio-service', 'server', 'kai-downloads', 'legendas-ia', 'logs') {
    $p = Join-Path $Base $d
    if (Test-Path $p) { Remove-Item -Recurse -Force $p }
  }
  Get-ChildItem $Base -File -ErrorAction SilentlyContinue | Remove-Item -Force
  Info "programa removido de $Base"
  if (Get-NetFirewallRule -DisplayName $FwRule -ErrorAction SilentlyContinue) {
    if ($SemAdmin -or -not (Invoke-Elevated "Remove-NetFirewallRule -DisplayName '$FwRule'")) {
      Warn "a regra de firewall '$FwRule' ficou; remova como administrador se quiser."
    } else { Info 'regra de firewall removida' }
  }
  Info "Mantidos: seus vídeos (pasta Vídeos\Kai) e $Base\dados (estado e configurações). Apague à mão se quiser."
  exit 0
}

# ---------- 1. Pré-requisitos ----------
Say '1/6 Verificando o que o PC precisa'
$haveWinget = [bool](Get-Command winget -ErrorAction SilentlyContinue)
$py = Find-Python
if (-not $py) {
  if (-not $haveWinget) { Fail 'instale o Python 3 (https://www.python.org/downloads/) e rode de novo.' }
  Info 'Python não encontrado: instalando pelo winget...'
  winget install -e --id Python.Python.3.13 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Null
  Update-PathFromRegistry
  $py = Find-Python
  if (-not $py) { Fail 'o Python foi instalado mas não apareceu. Feche e abra o PowerShell e rode de novo.' }
}
$pyw = Join-Path (Split-Path -Parent $py) 'pythonw.exe'
if (-not (Test-Path $pyw)) { Fail "não achei o pythonw.exe ao lado de $py." }
Info "Python: $py"
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
  if (-not $haveWinget) { Fail 'instale o ffmpeg (https://www.gyan.dev/ffmpeg/builds/), coloque no PATH e rode de novo.' }
  Info 'ffmpeg não encontrado: instalando pelo winget...'
  winget install -e --id Gyan.FFmpeg --silent --accept-package-agreements --accept-source-agreements | Out-Null
  Update-PathFromRegistry
  if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) { Fail 'o ffmpeg foi instalado mas não apareceu. Feche e abra o PowerShell e rode de novo.' }
}
Info "ffmpeg: $((Get-Command ffmpeg).Source)"
$withDl = -not $SemDownloads
$withIa = if ($SemLegendas) { $false } elseif ($ComLegendas) { $true } else { [bool](Get-Command ollama -ErrorAction SilentlyContinue) }
if ($withDl) { Info 'vai instalar: servidor do Stremio + downloads' } else { Info 'vai instalar: servidor do Stremio' }
if ($withIa) { Info '+ legendas por IA' } else { Info 'sem legendas por IA (precisa do Ollama; depois rode com -ComLegendas)' }

# ---------- 2. Stremio Service ----------
Say "2/6 Stremio Service $SsVersion"
Stop-Kai
$ssDir = Join-Path $Base 'stremio-service'
$ssMark = Join-Path $ssDir 'versao.txt'
if ((Test-Path $ssMark) -and ((Get-Content $ssMark -Raw).Trim() -eq $SsVersion)) {
  Info 'já está na versão certa'
} else {
  $tmpZip = Join-Path $env:TEMP "stremio-service-$SsVersion.zip"
  Info 'baixando do GitHub oficial...'
  Invoke-WebRequest -UseBasicParsing $SsUrl -OutFile $tmpZip
  if ((Get-FileHash $tmpZip -Algorithm SHA256).Hash -ne $SsSha256) {
    Remove-Item $tmpZip -Force
    Fail 'o arquivo baixado não confere (SHA256 diferente). Nada foi instalado.'
  }
  if (Test-Path $ssDir) { Remove-Item -Recurse -Force $ssDir }
  Expand-Archive $tmpZip $ssDir -Force
  Remove-Item $tmpZip -Force
  Set-Content -Path $ssMark -Value $SsVersion -Encoding ASCII
  Info "instalado em $ssDir (conferido pelo SHA256)"
}

# ---------- 3. Arquivos ----------
Say "3/6 Copiando arquivos para $Base"
Copy-KaiFile (Join-Path $PcServer 'patch_server.py') (Join-Path $Base 'patch_server.py')
Copy-KaiFile (Join-Path $PcServer 'kai-mojibake.js') (Join-Path $Base 'kai-mojibake.js')
Copy-KaiFile (Join-Path $Here 'kai_launcher.py') (Join-Path $Base 'kai_launcher.py')
$dlDir = Join-Path $Base 'kai-downloads'
if ($withDl) {
  Copy-KaiFile (Join-Path $PcServer 'kai-downloads\kai_downloads.py') (Join-Path $dlDir 'kai_downloads.py')
  Copy-KaiFile (Join-Path $PcServer 'kai-downloads\page.html') (Join-Path $dlDir 'page.html')
} elseif (Test-Path $dlDir) {
  Remove-Item -Recurse -Force $dlDir
}
$iaDir = Join-Path $Base 'legendas-ia'
if ($withIa) {
  Copy-KaiFile (Join-Path $PcServer 'legendas-ia\legendas_ia.py') (Join-Path $iaDir 'legendas_ia.py')
} elseif (Test-Path $iaDir) {
  Remove-Item -Recurse -Force $iaDir
}
$envFile = Join-Path $Base 'dados\kai.env'
if (-not (Test-Path $envFile)) {
  New-Item -ItemType Directory -Force (Split-Path -Parent $envFile) | Out-Null
  @'
# Configuração local do Stremio Kai (fica só neste PC). Tudo é opcional.
# Depois de mudar, reinicie: Agendador de Tarefas > "Stremio Kai" > Finalizar e Executar (ou faça logoff/logon).
#
# Pasta dos vídeos (padrão: sua pasta Vídeos\Kai)
#KAI_DL_DIR=D:\Filmes\Kai
# Espaço máximo usado pelos downloads, em GB
#KAI_DL_LIMIT_GB=200
# Endereço do PC na rede de casa (padrão: descoberto sozinho)
#KAI_DL_LAN_BASE=http://192.168.0.10:11481
'@ | Set-Content -Path $envFile -Encoding UTF8
  Info "criado:     $envFile (configurações opcionais)"
}

# ---------- 4. Ligar junto com o Windows ----------
Say '4/6 Configurando para ligar sozinho'
$action = New-ScheduledTaskAction -Execute $pyw -Argument ('"' + (Join-Path $Base 'kai_launcher.py') + '"') -WorkingDirectory $Base
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
  -Description 'Stremio Kai Timeworn: servidor do Stremio e downloads para a TV (tools\pc-server\windows)' -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Info "tarefa agendada '$TaskName' criada e iniciada (liga quando você entra no Windows)"

# ---------- 5. Firewall ----------
Say '5/6 Liberando o acesso da TV (firewall)'
$ports = @('11470')
if ($withDl) { $ports += '11481' }
if ($withIa) { $ports += '11480' }
$rule = Get-NetFirewallRule -DisplayName $FwRule -ErrorAction SilentlyContinue
$rulePorts = if ($rule) { @(($rule | Get-NetFirewallPortFilter).LocalPort) } else { @() }
if ($rule -and -not (Compare-Object $rulePorts $ports)) {
  Info "já liberado: $($ports -join ', ')"
} elseif ($SemAdmin) {
  Warn "pulado (-SemAdmin). Libere as portas TCP $($ports -join ', ') na rede privada, senão a TV não acha o PC."
} else {
  Info 'o Windows vai pedir permissão de administrador...'
  $cmd = "Remove-NetFirewallRule -DisplayName '$FwRule' -ErrorAction SilentlyContinue; " +
    "New-NetFirewallRule -DisplayName '$FwRule' -Direction Inbound -Protocol TCP -LocalPort $($ports -join ',') -Profile Private,Domain -Action Allow | Out-Null"
  if (Invoke-Elevated $cmd) { Info "liberado na rede privada: $($ports -join ', ')" }
  else { Warn "não liberado (permissão negada). Sem isso a TV não acha o PC. Rode de novo como administrador." }
}
$publicNets = Get-NetConnectionProfile -ErrorAction SilentlyContinue | Where-Object NetworkCategory -eq 'Public'
if ($publicNets) {
  Warn "a rede '$($publicNets[0].Name)' está como Pública: o Windows bloqueia a TV. Mude para Privada em Configurações > Rede e Internet."
}

# ---------- 6. Conferindo ----------
Say '6/6 Esperando os serviços responderem'
function Wait-Http($url, $secs) {
  for ($i = 0; $i -lt $secs; $i++) {
    try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 $url | Out-Null; return $true } catch { Start-Sleep -Seconds 1 }
  }
  return $false
}
$logs = Join-Path $Base 'logs'
if (Wait-Http 'http://127.0.0.1:11470/settings' 60) { Info 'ok: servidor do Stremio' }
else { Warn "o servidor do Stremio não respondeu. Veja $logs\stremio-server.log" }
if ($withDl) {
  if (Wait-Http 'http://127.0.0.1:11481/' 30) { Info 'ok: serviço de downloads' }
  else { Warn "o serviço de downloads não respondeu. Veja $logs\kai-downloads.log" }
}

$ip = Get-LanIp
Say 'Pronto'
Info "No app da TV (Ajustes > Servidor de streaming), use: $ip"
if ($withDl) {
  Info "Página de downloads (celular/PC na rede de casa):   http://${ip}:11481/"
  Info "Addon 'Baixados no PC' para o Stremio do PC/celular: http://${ip}:11481/manifest.json"
}
if ($withIa) { Info "Addon de legendas por IA:                          http://${ip}:11480/manifest.json" }
Write-Host ''
Info 'Dicas:'
Info '- Reserve esse IP para o PC no roteador (DHCP fixo), para o endereço não mudar.'
Info '- Os serviços ligam quando você entra no Windows. Se o PC dormir (suspensão), a TV perde o servidor:'
Info '  para nunca dormir na tomada: powercfg /change standby-timeout-ac 0'
Info "- Logs: $logs"
Info "- Para remover: powershell -ExecutionPolicy Bypass -File `"$($MyInvocation.MyCommand.Path)`" -Desinstalar"
