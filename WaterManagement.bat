@echo off
setlocal
set "WM_BAT_PATH=%~f0"
set "WM_BAT_ACTION=%~1"
set "WM_BAT_SOURCE=%~2"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$t=[IO.File]::ReadAllText($env:WM_BAT_PATH); $m=[regex]::Match($t,'(?s)\r?\n#<WM_POWERSHELL>\r?\n(.*?)\r?\n#<WM_END>\s*$'); if(!$m.Success){Write-Host 'BAT incompleto';exit 1}; & ([ScriptBlock]::Create($m.Groups[1].Value))"
exit /b %errorlevel%
#<WM_POWERSHELL>
# Fuente del BAT: PowerShell ya viene con Windows; no requiere Python local.
# El BAT solo incorpora estas instrucciones; lee la aplicacion de una carpeta.
$ErrorActionPreference = 'Stop'
$script:Owner = 'water-management-bat-v1'
$script:Image = 'water-management:bat'
$script:Network = 'wm-lab'
$script:ConfigKey = 'HKCU:\Software\WaterManagement\Bat'
$script:Config = @{ Role = 'fo'; AwsHost = ''; WebPort = 5000; CentralPort = 6000; KafkaPort = 9092;
    ApiUrl = ''; RegistryUrl = ''; KafkaHost = ''; PrivateDir = ''; FoOrigin = $env:COMPUTERNAME; SourceDir = '' }
$script:ProjectDir = ''
$script:SourceHash = ''
$script:StationSettings = @{}
$script:RequiredSources = @('Dockerfile', 'docker-compose.yml', '.dockerignore', 'requirements.txt',
    'wm_common.py', 'wm_state.py', 'wm_security.py', 'wm_messages.py', 'WM_Central/__init__.py', 'WM_Central/database.py', 'WM_Central/WM_Central.py',
    'WM_Central/logs.py', 'WM_Central/station_security.py', 'WM_Central/weather.py', 'WM_Central/internal_api.py',
    'API_Central/__main__.py', 'WM_Registry/__main__.py', 'WM_W/WM_W.py', 'WM_W/fixture.py',
    'WM_Dashboard/__init__.py', 'WM_Dashboard/__main__.py', 'WM_Dashboard/index.html', 'WM_Dashboard/dashboard.css', 'WM_Dashboard/dashboard.js',
    'WM_FO/WM_FO.py', 'WM_WS/WM_WS_M/WM_WS_M.py', 'WM_WS/WM_WS_E/WM_WS_E.py')

function Invoke-Docker {
    param([string[]]$Arguments, [switch]$ShowProgress)
    # En Windows PowerShell, stderr de un programa nativo puede ser ErrorRecord.
    # Su codigo de salida, no el texto de progreso de Docker, decide si ha fallado.
    $ErrorActionPreference = 'Continue'
    if ($ShowProgress) {
        & $script:Docker @Arguments 2>&1 | ForEach-Object { Write-Host $_ }
        if ($LASTEXITCODE -ne 0) { throw 'No se pudo preparar la imagen Docker.' }
        return
    }
    $result = & $script:Docker @Arguments 2>&1
    $code = $LASTEXITCODE
    if ($code -ne 0) { throw "Docker: $($result -join [Environment]::NewLine)" }
    $result | ForEach-Object { $_.ToString() }
}

function Get-Container {
    param([string]$Name)
    $names = @(Invoke-Docker -Arguments @('ps', '-a', '--filter', "name=^/$Name$", '--format', '{{.Names}}'))
    if ($names -notcontains $Name) { return $null }
    $data = (Invoke-Docker -Arguments @('inspect', $Name)) -join "`n" | ConvertFrom-Json
    return @($data)[0]
}

function Get-Managed {
    $names = @(Invoke-Docker -Arguments @('ps', '-a', '--filter', "label=wm.launcher=$script:Owner", '--format', '{{.Names}}'))
    foreach ($name in $names) {
        $item = Get-Container $name
        if ($null -ne $item) { $item }
    }
}

function Read-Number {
    param([string]$Prompt, [int]$Default = -1, [int]$Maximum = 500, [int]$Minimum = 0)
    $raw = (Read-Host $Prompt).Trim()
    if (!$raw -and $Default -ge 0) { return $Default }
    $value = 0
    if (![int]::TryParse($raw, [ref]$value) -or $value -lt $Minimum -or $value -gt $Maximum) {
        throw "Introduce un numero entre $Minimum y $Maximum."
    }
    return $value
}

function Read-Config {
    if (Test-Path -LiteralPath $script:ConfigKey) {
        $saved = Get-ItemProperty -LiteralPath $script:ConfigKey
        foreach ($key in @($script:Config.Keys)) {
            if ($null -ne $saved.PSObject.Properties[$key]) { $script:Config[$key] = $saved.$key }
        }
        # Preferencias guardadas por versiones anteriores del lanzador: API_Central
        # ya no usa HTTPS y Kafka ya no va por tunel SSH (host.docker.internal).
        if ($script:Config.ApiUrl -match '^https://') { $script:Config.ApiUrl = 'http://' + $script:Config.ApiUrl.Substring(8) }
        if ($script:Config.KafkaHost -eq 'host.docker.internal') { $script:Config.KafkaHost = $script:Config.AwsHost }
        if ($saved.PSObject.Properties['StationsJson'] -and $saved.StationsJson) {
            $stations = $saved.StationsJson | ConvertFrom-Json
            foreach ($entry in $stations.PSObject.Properties) {
                $script:StationSettings[$entry.Name] = @{
                    Location=[string]$entry.Value.Location; MonitorPort=[int]$entry.Value.MonitorPort
                }
            }
        }
    }
}

function Save-Config {
    # Solo preferencias de usuario: no crea archivos junto al BAT.
    New-Item -Path $script:ConfigKey -Force | Out-Null
    foreach ($key in $script:Config.Keys) {
        New-ItemProperty -LiteralPath $script:ConfigKey -Name $key -Value ([string]$script:Config[$key]) -PropertyType String -Force | Out-Null
    }
    # Las preferencias de cada WS sobreviven a CLEAN sin crear archivos auxiliares.
    $stationsJson = ConvertTo-Json -InputObject $script:StationSettings -Depth 5 -Compress
    New-ItemProperty -LiteralPath $script:ConfigKey -Name 'StationsJson' -Value $stationsJson -PropertyType String -Force | Out-Null
}

function Test-ProjectFolder {
    param([string]$Folder)
    if (!$Folder -or !(Test-Path -LiteralPath $Folder -PathType Container)) { return $false }
    foreach ($relative in $script:RequiredSources) {
        if (!(Test-Path -LiteralPath (Join-Path $Folder $relative) -PathType Leaf)) { return $false }
    }
    return $true
}

function Set-ProjectFolder {
    param([string]$Folder)
    $candidate = $Folder.Trim().Trim('"')
    if (!(Test-ProjectFolder $candidate)) {
        throw 'Elige la carpeta UA_SD que contiene Dockerfile, requirements.txt y los componentes de la practica actualizada.'
    }
    $script:ProjectDir = (Resolve-Path -LiteralPath $candidate).ProviderPath
    $script:Config.SourceDir = $script:ProjectDir
}

function Find-ProjectFolder {
    param([bool]$Prompt = $true)
    if ($script:ProjectDir) { Set-ProjectFolder $script:ProjectDir; return }
    if ($env:WM_BAT_SOURCE) { Set-ProjectFolder $env:WM_BAT_SOURCE; return }
    $batDirectory = if ($env:WM_BAT_PATH) { Split-Path -Parent $env:WM_BAT_PATH } else { '' }
    $candidates = @($batDirectory)
    # Git clone crea UA_SD: buscar ese nombre permite dejar el BAT junto a la carpeta.
    if ($batDirectory) { $candidates += Join-Path $batDirectory 'UA_SD' }
    $candidates += @((Get-Location).ProviderPath, (Join-Path (Get-Location).ProviderPath 'UA_SD'), $script:Config.SourceDir)
    foreach ($folder in $candidates) {
        if (Test-ProjectFolder $folder) { Set-ProjectFolder $folder; return }
    }
    if (!$Prompt) { throw 'No se encuentra el proyecto. Coloca el BAT dentro de UA_SD o indica su carpeta como segundo argumento.' }
    Set-ProjectFolder (Read-Host 'Ruta de la carpeta UA_SD con el codigo descargado')
}

function Get-ProjectHash {
    # Leer las fuentes actuales en cada preparacion permite detectar cambios sin
    # guardar una copia del codigo dentro del BAT ni generar un archivo de estado.
    $files = @($script:RequiredSources | ForEach-Object { Join-Path $script:ProjectDir $_ })
    $files += @(Get-ChildItem -LiteralPath $script:ProjectDir -Filter '*.py' -File | ForEach-Object { $_.FullName })
    foreach ($folder in @('WM_Central', 'WM_FO', 'WM_WS', 'WM_Dashboard')) {
        $files += @(Get-ChildItem -LiteralPath (Join-Path $script:ProjectDir $folder) -File -Recurse |
            Where-Object { $_.Extension -in @('.py', '.html', '.css', '.js', '.json', '.txt') } |
            ForEach-Object { $_.FullName })
    }
    $batch = Join-Path $script:ProjectDir 'peticiones.txt'
    if (Test-Path -LiteralPath $batch -PathType Leaf) { $files += $batch }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $manifest = foreach ($file in @($files | Sort-Object -Unique)) {
            $relative = $file.Substring($script:ProjectDir.Length).Replace('\', '/')
            $digest = [BitConverter]::ToString($sha.ComputeHash([IO.File]::ReadAllBytes($file)))
            "$relative=$digest"
        }
        return [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes(($manifest -join "`n")))).Replace('-', '').ToLowerInvariant()
    } finally { $sha.Dispose() }
}

function Get-LocalIPv4 {
    # IPv4 del adaptador activo con puerta de enlace (la red del laboratorio).
    # Si Windows no la ofrece, se mantiene el nombre del equipo como antes.
    try {
        $address = Get-NetIPConfiguration -ErrorAction Stop |
            Where-Object { $_.IPv4DefaultGateway -and $_.NetAdapter.Status -eq 'Up' } |
            ForEach-Object { $_.IPv4Address.IPAddress } | Select-Object -First 1
        if ($address) { return [string]$address }
    } catch {}
    return $env:COMPUTERNAME
}

function Set-Config {
    $role = (Read-Host "Perfil fo (operarios) o ws (estaciones) [$($script:Config.Role)]").Trim().ToLowerInvariant()
    if (!$role) { $role = $script:Config.Role }
    if ($role -notin @('fo', 'ws')) { throw 'El perfil debe ser fo o ws.' }
    $awsAddress = (Read-Host "IP publica o DNS de AWS [$($script:Config.AwsHost)]").Trim()
    if (!$awsAddress) { $awsAddress = $script:Config.AwsHost }
    if ($awsAddress.Length -gt 253 -or $awsAddress -notmatch '^[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?$') {
        throw 'Introduce una IP o DNS, sin http://, espacios ni puerto.'
    }
    $web = Read-Number "Puerto del panel [$($script:Config.WebPort)]" $script:Config.WebPort 65535 1
    $central = Read-Number "Puerto TCP de Central [$($script:Config.CentralPort)]" $script:Config.CentralPort 65535 1
    $kafka = Read-Number "Puerto Kafka [$($script:Config.KafkaPort)]" $script:Config.KafkaPort 65535 1
    $kafkaDefault = if ($script:Config.KafkaHost) { $script:Config.KafkaHost } else { $awsAddress }
    $kafkaHost = (Read-Host "Host Kafka accesible desde Docker [$kafkaDefault]").Trim()
    if (!$kafkaHost) { $kafkaHost = $kafkaDefault }
    if ($kafkaHost -notmatch '^[a-zA-Z0-9][a-zA-Z0-9.-]*$') { throw 'Host Kafka invalido.' }
    $apiDefault = if ($script:Config.ApiUrl) { $script:Config.ApiUrl } else { "http://${awsAddress}:5443" }
    $registryDefault = if ($script:Config.RegistryUrl) { $script:Config.RegistryUrl } else { "https://${awsAddress}:5444" }
    $api = (Read-Host "URL de API_Central [$apiDefault]").Trim()
    $registry = (Read-Host "URL HTTPS de Registry [$registryDefault]").Trim()
    if (!$api) { $api = $apiDefault }
    if (!$registry) { $registry = $registryDefault }
    # API_Central se sirve en HTTP; WM_Registry exige HTTPS (canal seguro de la guia).
    if ($api -notmatch '^https?://[a-zA-Z0-9.-]+(:[0-9]{1,5})?/?$') { throw 'Usa una URL http(s):// de API_Central con puerto opcional.' }
    if ($registry -notmatch '^https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?/?$') { throw 'Usa una URL HTTPS de Registry con puerto opcional.' }
    $private = (Read-Host "Carpeta privada de este PC [$($script:Config.PrivateDir)]").Trim()
    if (!$private) { $private = $script:Config.PrivateDir }
    if (!(Test-Path -LiteralPath $private -PathType Container)) { throw 'Carpeta privada no encontrada.' }
    $origin = $script:Config.FoOrigin
    if ($role -eq 'fo') {
        # La auditoria pide la IP del FO. Kafka no la revela a Central, asi que
        # se declara; por defecto se propone la IPv4 real de este PC.
        if (!$origin -or $origin -eq $env:COMPUTERNAME) { $origin = Get-LocalIPv4 }
        $inputOrigin = (Read-Host "IP declarada del PC 1 [$origin]").Trim()
        if ($inputOrigin) { $origin = $inputOrigin }
    }
    $script:Config = @{Role=$role; AwsHost=$awsAddress; WebPort=$web; CentralPort=$central; KafkaPort=$kafka;
        ApiUrl=$api.TrimEnd('/'); RegistryUrl=$registry.TrimEnd('/'); KafkaHost=$kafkaHost; PrivateDir=$private; FoOrigin=$origin;
        SourceDir=$script:ProjectDir}
    if ($script:StationSettings.Count -gt 0 -or @(Get-LocalIdentities).Count -gt 0) {
        $reset = (Read-Host "Reiniciar contador de IDs y olvidar componentes previos? [s/N]").Trim().ToLowerInvariant()
        if ($reset -eq 's') {
            $script:StationSettings = @{}
            try { Clear-Local } catch {}
            Write-Host 'IDs y componentes previos reiniciados; empezara a contar desde 01.'
        }
    }
    # El registro guarda solo preferencias; no se generan .env, JSON ni carpetas.
    Save-Config
    Write-Host 'Configuracion guardada en este usuario de Windows.'
}

function Invoke-Central {
    param([string]$Path, [object]$Body = $null)
    $url = $script:Config.ApiUrl + $Path
    if ($null -ne $Body) {
        $json = $Body | ConvertTo-Json -Depth 8 -Compress
        return Invoke-RestMethod -Uri $url -Method Post -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($json)) -TimeoutSec 10
    }
    return Invoke-RestMethod -Uri $url -TimeoutSec 10
}

function Get-PrivateFile {
    param([string]$FileName)
    if (!$script:Config.PrivateDir) { throw 'Configura la carpeta privada desde el menu C.' }
    $path = Join-Path $script:Config.PrivateDir $FileName
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "Falta el fichero privado $FileName." }
    return (Get-Item -LiteralPath $path).FullName
}

function Assert-Central {
    $health = Invoke-Central '/health'
    if (!$health.kafka) { throw 'Central no tiene Kafka preparado. Revisa AWS.' }
}

function Ensure-Image {
    Find-ProjectFolder
    $script:SourceHash = Get-ProjectHash
    $images = @(Invoke-Docker -Arguments @('image', 'ls', '--format', '{{.Repository}}:{{.Tag}}'))
    if ($images -contains $script:Image) {
        $imageData = (Invoke-Docker -Arguments @('image', 'inspect', $script:Image)) -join "`n" | ConvertFrom-Json
        if (@($imageData)[0].Config.Labels.'wm.source' -eq $script:SourceHash) { return }
    }
    Write-Host "Preparando imagen desde: $script:ProjectDir"
    # Equivale a docker build -t water-management:bat <carpeta-del-proyecto>.
    # La ruta se pasa como un argumento, incluso con espacios o tildes.
    Invoke-Docker -Arguments @('build', '--label', "wm.source=$script:SourceHash", '-t', $script:Image, $script:ProjectDir) -ShowProgress
}

function Ensure-Network {
    $networks = @(Invoke-Docker -Arguments @('network', 'ls', '--format', '{{.Name}}'))
    if ($networks -contains $script:Network) {
        $net = (Invoke-Docker -Arguments @('network', 'inspect', $script:Network)) -join "`n" | ConvertFrom-Json
        if (@($net)[0].Labels.'wm.launcher' -ne $script:Owner) {
            throw "La red $script:Network pertenece a otro despliegue."
        }
    } else {
        Invoke-Docker -Arguments @('network', 'create', '--label', "wm.launcher=$script:Owner", $script:Network) | Out-Null
    }
}

function Normalize-Identity {
    param([string]$Value)
    $prefix = if ($script:Config.Role -eq 'fo') { 'FO' } else { 'WS' }
    $text = $Value.Trim().ToUpperInvariant()
    if ($text -notmatch "^$prefix-([0-9]{1,6})$" -or [int]$Matches[1] -lt 1) {
        throw "Usa un ID como $prefix-01."
    }
    return '{0}-{1:D2}' -f $prefix, [int]$Matches[1]
}

function Read-Batch {
    if ($script:Config.Role -ne 'fo') { return '' }
    $path = (Read-Host 'Archivo de riegos (Enter para menu manual)').Trim().Trim('"')
    if (!$path) { return '' }
    $resolved = (Resolve-Path -LiteralPath $path).ProviderPath
    if (!(Test-Path -LiteralPath $resolved -PathType Leaf) -or $resolved.Contains(',')) {
        throw 'Elige un archivo existente cuya ruta no contenga comas.'
    }
    return $resolved
}

function Assert-StationSettings {
    param([hashtable]$Station)
    if (!$Station -or [string]::IsNullOrWhiteSpace($Station.Location) -or
        $Station.Location.Length -gt 100 -or $Station.Location.IndexOfAny([char[]]"#`r`n`0") -ge 0) {
        throw 'La ubicacion debe tener entre 1 y 100 caracteres, sin # ni saltos de linea.'
    }
    if ($Station.MonitorPort -lt 1 -or $Station.MonitorPort -gt 65535) {
        throw 'El puerto del Monitor debe estar entre 1 y 65535.'
    }
}

function Get-StationSettings {
    param([string]$Identity)
    if ($script:StationSettings.ContainsKey($Identity)) {
        $saved = $script:StationSettings[$Identity]
        return @{Location=[string]$saved.Location; MonitorPort=[int]$saved.MonitorPort}
    }
    $station = @{Location="Estacion_$Identity"; MonitorPort=7000}
    $monitor = Get-Container "wm-lab-monitor-$Identity"
    if ($null -ne $monitor -and $monitor.Config.Labels.'wm.launcher' -eq $script:Owner) {
        # Importar tambien contenedores del BAT anterior, que no tenian estas etiquetas.
        $command = @($monitor.Config.Cmd)
        $index = [Array]::IndexOf($command, '--location')
        if ($index -ge 0 -and $index + 1 -lt $command.Count) { $station.Location = $command[$index+1] }
        $index = [Array]::IndexOf($command, '--monitor-port')
        if ($index -ge 0 -and $index + 1 -lt $command.Count) { $station.MonitorPort = [int]$command[$index+1] }
        if ($monitor.Config.Labels.'wm.location') { $station.Location = $monitor.Config.Labels.'wm.location' }
        if ($monitor.Config.Labels.'wm.monitor-port') { $station.MonitorPort = [int]$monitor.Config.Labels.'wm.monitor-port' }
    }
    return $station
}

function Read-StationSettings {
    param([string]$Identity, [switch]$Custom)
    $station = Get-StationSettings $Identity
    # Recuperar un componente caido nunca cambia la configuracion del que sigue vivo.
    $running = @('monitor','engine') | ForEach-Object { Get-Container "wm-lab-$_-$Identity" } |
        Where-Object { $_ -and $_.State.Running }
    if (@($running).Count) { return $station }
    $location = (Read-Host "Ubicacion de $Identity [$($station.Location)]").Trim()
    if ($location) { $station.Location = $location }
    if ($Custom) {
        $station.MonitorPort = Read-Number "Puerto interno del Monitor [$($station.MonitorPort)]" $station.MonitorPort 65535 1
    }
    Assert-StationSettings $station
    return $station
}

function Get-NewIdentities {
    param([int]$Count)
    $prefix = if ($script:Config.Role -eq 'fo') { 'FO' } else { 'WS' }
    $known = @(Get-LocalIdentities)
    if ($prefix -eq 'WS') { $known += @($script:StationSettings.Keys) }
    $selected = @()
    for ($number=1; $selected.Count -lt $Count -and $number -le 999999; $number++) {
        $identity = '{0}-{1:D2}' -f $prefix, $number
        if ($known -notcontains $identity) { $selected += $identity }
    }
    if ($selected.Count -ne $Count) { throw 'No quedan IDs automaticos disponibles.' }
    return $selected
}

function Get-PartSignature {
    param([string]$Identity, [string]$Batch, [hashtable]$Station)
    $signature = '{0}|{1}|{2}|{3}|{4}' -f $script:Config.AwsHost, $script:Config.WebPort, $script:Config.CentralPort, $script:Config.KafkaPort, $Batch
    $signature += "|$($script:Config.ApiUrl)|$($script:Config.RegistryUrl)|$($script:Config.KafkaHost)|$($script:Config.PrivateDir)|$($script:Config.FoOrigin)"
    if ($Identity.StartsWith('WS-')) {
        # Una huella evita meter comillas de JSON en un argumento nativo de
        # Windows PowerShell. Sirve para detectar cambios, no para autenticarse.
        $json = ConvertTo-Json -InputObject ([ordered]@{Location=$Station.Location; MonitorPort=$Station.MonitorPort}) -Compress
        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            $signature += '|' + [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($json))).Replace('-','')
        } finally { $sha.Dispose() }
    }
    return $signature
}

function Get-ConsoleCode {
    param([string]$Name, [string]$Part)
    # Nombre y tipo proceden de etiquetas propias y se validan antes de usarlos.
    if ($Name -ne 'wm-lab-weather' -and $Name -notmatch '^wm-lab-(fo|monitor|engine)-(FO|WS)-[0-9]{2,6}$') { throw 'Nombre de contenedor invalido.' }
    if ($Part -notin @('fo', 'monitor', 'engine', 'weather')) { throw 'Componente invalido.' }
    $command = if ($Part -eq 'monitor') {
        # La terminal controla el proceso: Ctrl+C debe detener el Monitor,
        # no solamente cerrar un visor de logs que deje la WS conectada.
        "& docker logs --tail 30 '$Name'; & docker attach --sig-proxy=true '$Name'"
    } else {
        "& docker logs --tail 20 '$Name'; & docker attach --sig-proxy=false '$Name'"
    }
    $code = "[Console]::Title='Water Management - $Name'; $command"
    return [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
}

function Open-Console {
    param([string]$Name, [string]$Part)
    $encoded = Get-ConsoleCode $Name $Part
    $existing = @(Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($encoded) })
    if ($existing.Count -gt 0) { Write-Host "La terminal de $Name ya esta abierta."; return }
    # Ventana visible: el usuario maneja aqui el FO y las teclas del Engine.
    Start-Process -FilePath 'powershell.exe' -ArgumentList "-NoLogo -NoProfile -ExecutionPolicy Bypass -EncodedCommand $encoded" | Out-Null
}

function Start-Part {
    param([string]$Identity, [string]$Part, [string]$Batch = '', [hashtable]$Station = $null)
    $name = "wm-lab-$Part-$Identity"
    $signature = Get-PartSignature $Identity $Batch $Station
    $existing = Get-Container $name
    if ($null -ne $existing) {
        if ($existing.Config.Labels.'wm.launcher' -ne $script:Owner) { throw "$name pertenece a otro despliegue." }
        $same = $existing.Config.Labels.'wm.source' -eq $script:SourceHash -and $existing.Config.Labels.'wm.config' -eq $signature
        if (!$same -and $existing.State.Running) { throw "Cierra $Identity antes de cambiar su imagen, IP, puertos o archivo." }
        if (!$same) { Invoke-Docker -Arguments @('rm', $name) | Out-Null; $existing = $null }
    }
    if ($null -eq $existing) {
        $argsList = @('create', '--init', '-it', '--name', $name, '--network', $script:Network,
            '--label', "wm.launcher=$script:Owner", '--label', "wm.id=$Identity", '--label', "wm.part=$Part",
            '--label', "wm.source=$script:SourceHash", '--label', "wm.config=$signature")
        if ($Identity.StartsWith('WS-')) {
            $argsList += @('--label', "wm.location=$($Station.Location)", '--label', "wm.monitor-port=$($Station.MonitorPort)")
        }
        if ($Part -in @('fo', 'monitor', 'engine')) {
            $argsList += @('--mount', "source=$name-data,target=/data")
        }
        if ($Part -eq 'fo') {
            $argsList += @('--env', "WM_FO_ORIGIN=$($script:Config.FoOrigin)")
        }
        if ($Part -eq 'monitor') {
            $argsList += @('--mount', "source=wm-lab-keys-$Identity,target=/keys",
                '--mount', "type=bind,source=$(Get-PrivateFile 'ca.crt'),target=/run/wm/ca.crt,readonly",
                '--mount', "type=bind,source=$(Get-PrivateFile "$Identity.token"),target=/run/wm/enroll.token,readonly")
        }
        if ($Part -eq 'engine') {
            $argsList += @('--mount', "source=wm-lab-keys-$Identity,target=/keys,readonly")
        }
        if ($Part -eq 'fo' -and $Batch) {
            $argsList += @('--mount', "type=bind,source=$Batch,target=/app/lote.txt,readonly")
        }
        $brokerHost = if ($script:Config.KafkaHost) { $script:Config.KafkaHost } else { $script:Config.AwsHost }
        $broker = '{0}:{1}' -f $brokerHost, $script:Config.KafkaPort
        $command = switch ($Part) {
            'fo' { @('WM_FO/WM_FO.py', '--kafka-broker', $broker, '--id-operario', $Identity) }
            'monitor' { @('WM_WS/WM_WS_M/WM_WS_M.py', '--central-host', $script:Config.AwsHost,
                '--central-port', [string]$script:Config.CentralPort, '--monitor-port', [string]$Station.MonitorPort,
                '--ws-id', $Identity, '--location', $Station.Location, '--monitor-bind', '0.0.0.0',
                '--registry-url', $script:Config.RegistryUrl, '--ca-file', '/run/wm/ca.crt',
                '--enrollment-file', '/run/wm/enroll.token', '--keys-dir', '/keys', '--register') }
            'engine' { @('WM_WS/WM_WS_E/WM_WS_E.py', '--monitor-host', "wm-lab-monitor-$Identity",
                '--monitor-port', [string]$Station.MonitorPort, '--kafka-broker', $broker, '--keys-dir', '/keys') }
        }
        if ($Part -eq 'fo' -and $Batch) { $command += @('--file', '/app/lote.txt') }
        Invoke-Docker -Arguments ($argsList + @($script:Image, 'python') + $command) | Out-Null
        $existing = Get-Container $name
    }
    if (!$existing.State.Running) { Invoke-Docker -Arguments @('start', $name) | Out-Null }
    Open-Console $name $Part
}

function Start-Identity {
    param([string]$Identity, [string]$Batch = '', [hashtable]$Station = $null)
    if ($Identity.StartsWith('WS-')) {
        if ($null -eq $Station) { $Station = Get-StationSettings $Identity }
        Assert-StationSettings $Station
    }
    # Comprobar ambas mitades ANTES de recrear alguna: evita cambiar un Monitor
    # mientras su Engine sigue activo con un puerto o ubicacion diferentes.
    $signature = Get-PartSignature $Identity $Batch $Station
    $parts = if ($Identity.StartsWith('WS-')) { @('monitor','engine') } else { @('fo') }
    foreach ($part in $parts) {
        $item = Get-Container "wm-lab-$part-$Identity"
        if ($null -ne $item) {
            if ($item.Config.Labels.'wm.launcher' -ne $script:Owner) { throw "$Identity pertenece a otro despliegue." }
            if ($item.State.Running -and ($item.Config.Labels.'wm.source' -ne $script:SourceHash -or $item.Config.Labels.'wm.config' -ne $signature)) {
                throw "Cierra $Identity con la opcion 6 antes de cambiar su version, ubicacion o puertos."
            }
        }
    }
    Write-Host "Abriendo/recuperando $Identity..."
    if ($script:Config.Role -eq 'fo') {
        $body = @{operators=@(@{id=$Identity; name="Operario_$Identity"})}
        Invoke-Central '/api/catalog' $body | Out-Null
    }
    if ($script:Config.Role -eq 'fo') { Start-Part $Identity 'fo' $Batch }
    else {
        Start-Part $Identity 'monitor' '' $Station
        Start-Part $Identity 'engine' '' $Station
        $script:StationSettings[$Identity] = $Station
        Save-Config
    }
}

function Stop-Identity {
    param([string]$Identity, [bool]$Crash = $false, [string]$Part = 'all', [bool]$Remove = $false)
    $parts = if ($Identity.StartsWith('FO-')) { @('fo') } else { @('engine', 'monitor') }
    foreach ($component in $parts) {
        if ($Part -ne 'all' -and $Part -ne $component) { continue }
        $name = "wm-lab-$component-$Identity"
        $item = Get-Container $name
        if ($null -eq $item) { continue }
        if ($item.Config.Labels.'wm.launcher' -ne $script:Owner) { throw "$name pertenece a otro despliegue." }
        if ($item.State.Running) {
            Write-Host "Cerrando $name..."
            if ($Crash) { Invoke-Docker -Arguments @('kill', $name) | Out-Null }
            else { Invoke-Docker -Arguments @('stop', '-t', '30', $name) | Out-Null }
        }
        # Nunca usar -v: el diario del Engine y el estado del FO se conservan.
        if ($Remove) { Invoke-Docker -Arguments @('rm', $name) | Out-Null }
    }
}

function Get-LocalIdentities {
    $prefix = if ($script:Config.Role -eq 'fo') { 'FO-' } else { 'WS-' }
    Get-Managed | ForEach-Object { $_.Config.Labels.'wm.id' } |
        Where-Object { $_ -and $_.StartsWith($prefix) } | Sort-Object -Unique
}

function Test-ActiveIdentity {
    param([string]$Identity)
    $parts = if ($Identity.StartsWith('FO-')) { @('fo') } else { @('monitor', 'engine') }
    foreach ($part in $parts) {
        $item = Get-Container "wm-lab-$part-$Identity"
        if ($null -eq $item -or !$item.State.Running) { return $false }
    }
    return $true
}

function Wait-Stations {
    param([string[]]$Identities)
    if ($script:Config.Role -ne 'ws' -or $Identities.Count -eq 0) { return }
    $timer = [Diagnostics.Stopwatch]::StartNew()
    do {
        $stations = @(Invoke-Central '/api/stations')
        $pending = @($Identities | Where-Object {
            $wanted = $_
            !@($stations | Where-Object { $_.id -eq $wanted -and $_.status -ne 'OFFLINE' }).Count
        })
        if (!$pending.Count) { Write-Host 'Estaciones conectadas con Central.'; return }
        Start-Sleep -Milliseconds 500
    } while ($timer.Elapsed.TotalSeconds -lt 20)
    Write-Warning "Aun esperando: $($pending -join ', '). Revisa sus terminales y la conexion con AWS."
}

function Clear-Local {
    # CLEAN incluye ambos perfiles de ESTE PC, solo con nuestras etiquetas.
    $identities = @(Get-Managed | ForEach-Object { $_.Config.Labels.'wm.id' } | Sort-Object -Unique)
    foreach ($identity in $identities) { Stop-Identity $identity $false 'all' $true }
    $networks = @(Invoke-Docker -Arguments @('network', 'ls', '--format', '{{.Name}}'))
    if ($networks -contains $script:Network) {
        $net = (Invoke-Docker -Arguments @('network', 'inspect', $script:Network)) -join "`n" | ConvertFrom-Json
        if (@($net)[0].Labels.'wm.launcher' -eq $script:Owner -and !@($net)[0].Containers.PSObject.Properties.Count) {
            Invoke-Docker -Arguments @('network', 'rm', $script:Network) | Out-Null
        }
    }
    Write-Host 'CLEAN terminado. Volumenes, imagen y preferencias conservados.'
}

function Show-Status {
    Invoke-Docker -Arguments @('ps', '-a', '--filter', "label=wm.launcher=$script:Owner", '--format', 'table {{.Names}}\t{{.Status}}') | Out-Host
    Invoke-Central '/api/stations' | Format-Table id, location, status, current_operator -AutoSize | Out-Host
}

function Start-Launcher {
    if ($env:WM_BAT_ACTION -in @('--help', '/?')) {
        Write-Host 'WaterManagement.bat: doble clic, perfil fo o ws, IP de AWS y menu.'
        Write-Host 'Requiere Windows PowerShell 5.1 y Docker Desktop con contenedores Linux.'
        Write-Host 'Usa el codigo descargado: coloca el BAT dentro de UA_SD o selecciona su carpeta.'
        Write-Host 'No requiere Python local. --check [carpeta] comprueba las fuentes; --project carpeta abre el menu con esa ruta.'
        return
    }
    if ($env:WM_BAT_ACTION -eq '--check') {
        Find-ProjectFolder $false
        Write-Host "Proyecto correcto: $script:ProjectDir"
        Write-Host "Version de las fuentes actuales: $(Get-ProjectHash)"
        return
    }
    $script:Docker = (Get-Command docker.exe -ErrorAction Stop).Source
    $osType = (Invoke-Docker -Arguments @('info', '--format', '{{.OSType}}')) -join ''
    if ($osType -ne 'linux') { throw 'Activa los contenedores Linux en Docker Desktop.' }
    Read-Config
    Find-ProjectFolder
    if (!$script:Config.AwsHost -or !$script:Config.ApiUrl) { Set-Config }
    else { Save-Config }
    $mutex = New-Object Threading.Mutex($false, 'Local\WaterManagementBat')
    $locked = $false
    try {
        try { $locked = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked = $true }
        if (!$locked) { throw 'Ya hay otro menu Water Management abierto en este PC.' }
        while ($true) {
            Write-Host "`n=== WATER MANAGEMENT | $($script:Config.Role) | AWS $($script:Config.AwsHost) ==="
            Write-Host "Codigo: $script:ProjectDir"
            Write-Host '1. Abrir varias    2. Anadir una    3. Crear/recuperar ID (WS: ubicacion y puerto)'
            Write-Host '4. Terminales   5. Estado          6. Cerrar ID'
            Write-Host '7. Simular caida  8. CLEAN local   9. Preparar imagen'
            Write-Host 'C. Configurar   P. Panel web   W. Meteorologia (PC 1)   0. Salir'
            try {
                $option = (Read-Host 'Opcion').Trim().ToUpperInvariant()
                switch ($option) {
                    {$_ -in @('1', '2', '3')} {
                        $selected = @()
                        if ($option -eq '3') { $selected = @(Normalize-Identity (Read-Host 'ID')) }
                        else {
                            $count = if ($option -eq '2') { 1 } else { Read-Number 'Cantidad a anadir' 1 500 1 }
                            $selected = @(Get-NewIdentities $count)
                        }
                        $batch = Read-Batch
                        $settings = @{}
                        if ($script:Config.Role -eq 'ws') {
                            foreach ($identity in $selected) {
                                $settings[$identity] = Read-StationSettings $identity -Custom:($option -eq '3')
                            }
                        }
                        Assert-Central
                        Ensure-Image; Ensure-Network
                        foreach ($identity in $selected) {
                            Start-Identity $identity $batch $settings[$identity]
                        }
                        Wait-Stations $selected
                    }
                    '4' {
                        $identity = Normalize-Identity (Read-Host 'ID')
                        $parts = if ($identity.StartsWith('FO-')) { @('fo') } else { @('monitor', 'engine') }
                        foreach ($part in $parts) {
                            $item = Get-Container "wm-lab-$part-$identity"
                            if ($null -ne $item -and $item.Config.Labels.'wm.launcher' -eq $script:Owner -and $item.State.Running) {
                                Open-Console "wm-lab-$part-$identity" $part
                            } else { Write-Host "$identity/$part no esta activo. Usa 3 para recuperarlo." }
                        }
                    }
                    '5' { Show-Status }
                    {$_ -in @('6', '7')} {
                        $identity = Normalize-Identity (Read-Host 'ID')
                        $part = 'all'
                        if ($identity.StartsWith('WS-')) {
                            $part = (Read-Host 'Componente engine, monitor o all [all]').Trim().ToLowerInvariant()
                            if (!$part) { $part = 'all' }
                            if ($part -notin @('engine', 'monitor', 'all')) { throw 'Componente invalido.' }
                        }
                        Stop-Identity $identity ($option -eq '7') $part
                    }
                    '8' { Clear-Local }
                    '9' { Ensure-Image }
                    'C' { Set-Config }
                    'P' { Start-Process ('http://{0}:{1}' -f $script:Config.AwsHost, $script:Config.WebPort) | Out-Null }
                    'W' { Start-Weather }
                    '0' {
                        if ((Read-Host 'Cerrar componentes con CLEAN antes de salir? [s/N]').Trim().ToLowerInvariant() -eq 's') { Clear-Local }
                        return
                    }
                    default { Write-Host 'Elige una opcion del menu.' }
                }
            } catch { Write-Host "ERROR: $($_.Exception.Message)" -ForegroundColor Red }
        }
    } finally {
        if ($locked) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

function Start-Weather {
    if ($script:Config.Role -ne 'fo') { throw 'Meteorologia corresponde al perfil fo del PC 1.' }
    Ensure-Image; Ensure-Network
    $name = 'wm-lab-weather'
    $current = Get-Container $name
    if ($null -ne $current -and $current.Config.Labels.'wm.launcher' -ne $script:Owner) {
        throw 'El contenedor de meteorologia pertenece a otro despliegue.'
    }
    if ($null -eq $current) {
        Invoke-Docker -Arguments @('create', '-it', '--name', $name, '--network', $script:Network,
            '--label', "wm.launcher=$script:Owner",
            '--mount', 'source=wm-lab-weather-data,target=/data',
            '--mount', "type=bind,source=$(Get-PrivateFile 'ca.crt'),target=/run/wm/ca.crt,readonly",
            '--mount', "type=bind,source=$(Get-PrivateFile 'openweather.key'),target=/run/wm/openweather.key,readonly",
            $script:Image, 'python', '-m', 'WM_W.WM_W', '--registry-url', $script:Config.RegistryUrl,
            '--api-url', $script:Config.ApiUrl, '--ca-file', '/run/wm/ca.crt',
            '--key-file', '/run/wm/openweather.key') | Out-Null
    }
    if ($null -eq $current -or !$current.State.Running) { Invoke-Docker -Arguments @('start', $name) | Out-Null }
    Open-Console $name 'weather'
}

# Las pruebas cargan las funciones sin abrir ventanas ni tocar Docker/registro.
if ($env:WM_LAUNCHER_TEST -ne '1') {
    try { Start-Launcher }
    catch {
        Write-Host "ERROR: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host 'Abre Docker Desktop y espera a que este preparado antes de abrir el BAT.'
        if (!$env:WM_BAT_ACTION) { [void](Read-Host 'Pulsa Enter para cerrar') }
        exit 1
    }
}
#<WM_END>
