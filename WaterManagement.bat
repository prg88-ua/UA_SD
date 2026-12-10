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
# Valores propuestos la primera vez: la IP publica de la instancia de la practica
# y la carpeta privada habitual. Basta con pulsar Enter si coinciden.
$script:DefaultAwsHost = '108.130.246.225'
$script:DefaultPrivateDir = 'C:\wm-private'
$script:DockerReady = $false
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
        & $script:Docker @Arguments 2>&1 | ForEach-Object {
            # PowerShell 5.1 envuelve stderr en ErrorRecord; las lineas vacias se
            # verian como "RemoteException". Se muestra solo el texto real.
            $text = if ($_ -is [Management.Automation.ErrorRecord]) { $_.Exception.Message } else { [string]$_ }
            if ($text -and $text -ne 'System.Management.Automation.RemoteException') { Write-Host $text }
        }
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
        # Kafka se publica en la propia IP de AWS: el host de Kafka siempre es AwsHost.
        $script:Config.KafkaHost = $script:Config.AwsHost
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

function Read-Valid {
    # Pregunta hasta obtener un valor valido: un error de escritura repite solo
    # esa pregunta en lugar de cerrar el BAT. Enter acepta el valor propuesto.
    param([string]$Prompt, [string]$Default, [scriptblock]$Check, [string]$Hint)
    while ($true) {
        $line = Read-Host "$Prompt [$Default]"
        if ($null -eq $line) { throw 'Entrada terminada antes de completar la configuracion.' }
        $value = $line.Trim()
        if (!$value) { $value = $Default }
        if ($value -and (& $Check $value)) { return $value }
        Write-Host $Hint -ForegroundColor Yellow
    }
}

function Set-Config {
    $role = (Read-Valid 'Perfil fo (operarios, PC 1) o ws (estaciones, PC 2)' $script:Config.Role {
        param($v) $v.ToLowerInvariant() -in @('fo', 'ws') } 'Escribe fo o ws.').ToLowerInvariant()
    $previousAws = $script:Config.AwsHost
    $awsDefault = if ($previousAws) { $previousAws } else { $script:DefaultAwsHost }
    $awsAddress = Read-Valid 'IP publica o DNS de AWS' $awsDefault {
        param($v) $v.Length -le 253 -and $v -match '^[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?$'
    } 'Introduce una IP o DNS, sin http://, espacios ni puerto.'
    $isPort = { param($v) $n = 0; [int]::TryParse($v, [ref]$n) -and $n -ge 1 -and $n -le 65535 }
    $portHint = 'Introduce un puerto entre 1 y 65535.'
    $web = [int](Read-Valid 'Puerto del panel' ([string]$script:Config.WebPort) $isPort $portHint)
    $central = [int](Read-Valid 'Puerto TCP de Central' ([string]$script:Config.CentralPort) $isPort $portHint)
    $kafka = [int](Read-Valid 'Puerto Kafka' ([string]$script:Config.KafkaPort) $isPort $portHint)
    # Si la IP de AWS cambia, las URL guardadas llevan la IP anterior: se proponen
    # de nuevo a partir de la IP nueva para que Enter no deje direcciones viejas.
    $sameAws = $previousAws -and $previousAws -eq $awsAddress
    $apiDefault = if ($sameAws -and $script:Config.ApiUrl) { $script:Config.ApiUrl } else { "http://${awsAddress}:5443" }
    $registryDefault = if ($sameAws -and $script:Config.RegistryUrl) { $script:Config.RegistryUrl } else { "https://${awsAddress}:5444" }
    # API_Central se sirve en HTTP; WM_Registry exige HTTPS (canal seguro de la guia).
    $api = Read-Valid 'URL de API_Central' $apiDefault { param($v) $v -match '^https?://[a-zA-Z0-9.-]+(:[0-9]{1,5})?/?$' } 'Usa una URL http://IP:puerto de API_Central.'
    $registry = Read-Valid 'URL HTTPS de Registry' $registryDefault { param($v) $v -match '^https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?/?$' } 'Usa una URL https://IP:puerto de Registry.'
    $privateDefault = if ($script:Config.PrivateDir) { $script:Config.PrivateDir } else { $script:DefaultPrivateDir }
    $private = Read-Valid 'Carpeta privada de este PC' $privateDefault {
        param($v) Test-Path -LiteralPath $v.Trim('"') -PathType Container } 'Carpeta no encontrada. Indica la carpeta privada (ca.crt, tokens y clave de OpenWeather).'
    $private = $private.Trim('"')
    $origin = $script:Config.FoOrigin
    if ($role -eq 'fo') {
        # La auditoria pide la IP del FO. Kafka no la revela a Central, asi que
        # se declara; por defecto se propone la IPv4 real de este PC.
        if (!$origin -or $origin -eq $env:COMPUTERNAME) { $origin = Get-LocalIPv4 }
        $origin = Read-Valid 'IP declarada del PC 1' $origin { param($v) $v -match '^[a-zA-Z0-9.:-]+$' } 'Introduce una IP o nombre de equipo.'
    }
    # Kafka se publica directamente en la IP de AWS (sin tunel): no se pregunta.
    $script:Config = @{Role=$role; AwsHost=$awsAddress; WebPort=$web; CentralPort=$central; KafkaPort=$kafka;
        ApiUrl=$api.TrimEnd('/'); RegistryUrl=$registry.TrimEnd('/'); KafkaHost=$awsAddress; PrivateDir=$private; FoOrigin=$origin;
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

function Test-TcpPort {
    # Conexion TCP con tiempo limite: distingue "el aula no deja salir a ese
    # puerto" de un fallo de la aplicacion, sin esperar a que Kafka reintente.
    param([string]$HostName, [int]$Port, [int]$TimeoutMs = 4000)
    $client = New-Object Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync($HostName, $Port)
        return ($task.Wait($TimeoutMs) -and $client.Connected)
    } catch { return $false } finally { $client.Dispose() }
}

function Assert-Central {
    # Comprueba, antes de lanzar nada, que este PC llega a cada servicio de AWS
    # que van a usar sus componentes y explica cual falla.
    param([ValidateSet('fo', 'ws', 'weather')][string]$Purpose = $script:Config.Role)
    $api = [Uri]$script:Config.ApiUrl
    $registry = [Uri]$script:Config.RegistryUrl
    $targets = [ordered]@{ "API_Central ($($api.Host):$($api.Port))" = @($api.Host, $api.Port) }
    if ($Purpose -in @('fo', 'ws')) {
        $targets["Kafka ($($script:Config.AwsHost):$($script:Config.KafkaPort))"] = @($script:Config.AwsHost, [int]$script:Config.KafkaPort)
    }
    if ($Purpose -eq 'ws') {
        $targets["WM_Central ($($script:Config.AwsHost):$($script:Config.CentralPort))"] = @($script:Config.AwsHost, [int]$script:Config.CentralPort)
    }
    if ($Purpose -in @('ws', 'weather')) {
        $targets["WM_Registry ($($registry.Host):$($registry.Port))"] = @($registry.Host, $registry.Port)
    }
    $failed = @($targets.Keys | Where-Object { !(Test-TcpPort $targets[$_][0] $targets[$_][1]) })
    if ($failed.Count) {
        throw ("Este PC no llega a: {0}. Comprueba que la instancia de AWS esta encendida, la IP (opcion C) " +
            "y que la red del aula permite esos puertos.") -f ($failed -join ', ')
    }
    try { $health = Invoke-Central '/health' }
    catch { throw "API_Central no responde en $($script:Config.ApiUrl). Revisa AWS (docker compose ps)." }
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
        if (@($net)[0].Labels.'wm.launcher' -eq $script:Owner) { return }
        # Red creada a mano (docker network create wm-lab, comandos de la memoria):
        # si nada en marcha la usa, se recrea con la etiqueta del BAT.
        if (@($net)[0].Containers.PSObject.Properties.Count) {
            throw "La red $script:Network se creo fuera del BAT y hay contenedores en marcha usandola. Cierralos (docker stop) y vuelve a intentarlo."
        }
        Write-Host "La red $script:Network se creo fuera del BAT: se recrea."
        Invoke-Docker -Arguments @('network', 'rm', $script:Network) | Out-Null
        Invoke-Docker -Arguments @('network', 'create', '--label', "wm.launcher=$script:Owner", $script:Network) | Out-Null
    } else {
        Invoke-Docker -Arguments @('network', 'create', '--label', "wm.launcher=$script:Owner", $script:Network) | Out-Null
    }
}

function Test-OnNetwork {
    # Un contenedor parado guarda el identificador de la red con que se creo. Si
    # la red se ha recreado, ya no podria arrancar: hay que recrearlo tambien.
    param($Container)
    $id = (Invoke-Docker -Arguments @('network', 'inspect', '--format', '{{.Id}}', $script:Network)) -join ''
    $attached = $Container.NetworkSettings.Networks.PSObject.Properties[$script:Network]
    return $attached -and $attached.Value.NetworkID -eq $id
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
        $same = $existing.Config.Labels.'wm.source' -eq $script:SourceHash -and $existing.Config.Labels.'wm.config' -eq $signature -and
            ($existing.State.Running -or (Test-OnNetwork $existing))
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
        # PowerShell 5.1 entrega la lista JSON como un unico objeto: ForEach-Object
        # la desenrolla para comparar estacion a estacion y no la lista entera.
        $stations = @(Invoke-Central '/api/stations' | ForEach-Object { $_ })
        $pending = @($Identities | Where-Object {
            $wanted = $_
            # Al arrancar, el Monitor puede informar LEAK unos segundos hasta que
            # su Engine responde: se espera tambien a que desaparezca.
            !@($stations | Where-Object { $_.id -eq $wanted -and $_.status -notin @('OFFLINE', 'LEAK') }).Count
        })
        if (!$pending.Count) { Write-Host 'Estaciones conectadas con Central.'; return }
        Start-Sleep -Milliseconds 500
    } while ($timer.Elapsed.TotalSeconds -lt 20)
    Write-Warning "Aun sin servicio (OFFLINE o LEAK): $($pending -join ', '). Revisa sus terminales y la conexion con AWS."
}

function Clear-Local {
    # CLEAN incluye ambos perfiles de ESTE PC, solo con nuestras etiquetas.
    $identities = @(Get-Managed | ForEach-Object { $_.Config.Labels.'wm.id' } | Sort-Object -Unique)
    foreach ($identity in $identities) { Stop-Identity $identity $false 'all' $true }
    Stop-Weather $false $true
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

function Test-WeatherId {
    param([string]$Value)
    return $Value -and $Value.Trim().ToUpperInvariant() -in @('W', 'WM_W', 'WEATHER')
}

function Get-DockerOS {
    # Devuelve 'linux' si Docker responde; vacio si Docker Desktop no esta listo.
    $ErrorActionPreference = 'Continue'
    $result = & $script:Docker info --format '{{.OSType}}' 2>$null
    if ($LASTEXITCODE -ne 0) { return '' }
    return ($result -join '').Trim()
}

function Wait-Docker {
    # Si Docker Desktop esta cerrado, lo abre y espera a que este listo en vez de
    # cerrar el BAT. docker.exe vive en <Docker Desktop>\resources\bin.
    $os = Get-DockerOS
    if (!$os) {
        $root = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $script:Docker))
        $candidates = @((Join-Path $root 'Docker Desktop.exe'),
            (Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'),
            (Join-Path $env:LOCALAPPDATA 'Programs\DockerDesktop\Docker Desktop.exe'))
        $desktop = $candidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
        if (!$desktop) { throw 'Docker no responde y no se encuentra Docker Desktop. Abrelo y vuelve a abrir el BAT.' }
        Write-Host 'Docker Desktop no esta abierto: arrancandolo (puede tardar 1-2 minutos)' -NoNewline
        Start-Process -FilePath $desktop | Out-Null
        $timer = [Diagnostics.Stopwatch]::StartNew()
        while (!$os -and $timer.Elapsed.TotalSeconds -lt 240) {
            Start-Sleep -Seconds 3
            Write-Host '.' -NoNewline
            $os = Get-DockerOS
        }
        Write-Host ''
        if (!$os) { throw 'Docker Desktop no ha terminado de arrancar. Espera a que este listo y vuelve a abrir el BAT.' }
    }
    if ($os -ne 'linux') { throw 'Activa los contenedores Linux en Docker Desktop.' }
    $script:DockerReady = $true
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
    $command = Get-Command docker.exe -ErrorAction SilentlyContinue
    if (!$command) { throw 'No se encuentra Docker. Instala Docker Desktop y vuelve a abrir el BAT.' }
    $script:Docker = $command.Source
    Wait-Docker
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
            Write-Host '4. Terminales   5. Estado          6. Cerrar ID (W = WM_W)'
            Write-Host '7. Simular caida  8. CLEAN local   9. Preparar imagen'
            Write-Host 'C. Configurar   P. Panel web   W. Meteorologia (PC 1)   0. Salir'
            $idPrompt = if ($script:Config.Role -eq 'fo') { 'ID (FO-01... o W para WM_W)' } else { 'ID (WS-01...)' }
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
                        $raw = Read-Host $idPrompt
                        if (Test-WeatherId $raw) {
                            $item = Get-Container 'wm-lab-weather'
                            if ($null -ne $item -and $item.State.Running) { Open-Console 'wm-lab-weather' 'weather' }
                            else { Write-Host 'WM_W no esta activo. Usa W para arrancarlo.' }
                        } else {
                            $identity = Normalize-Identity $raw
                            $parts = if ($identity.StartsWith('FO-')) { @('fo') } else { @('monitor', 'engine') }
                            foreach ($part in $parts) {
                                $item = Get-Container "wm-lab-$part-$identity"
                                if ($null -ne $item -and $item.Config.Labels.'wm.launcher' -eq $script:Owner -and $item.State.Running) {
                                    Open-Console "wm-lab-$part-$identity" $part
                                } else { Write-Host "$identity/$part no esta activo. Usa 3 para recuperarlo." }
                            }
                        }
                    }
                    '5' { Show-Status }
                    {$_ -in @('6', '7')} {
                        $raw = Read-Host $idPrompt
                        if (Test-WeatherId $raw) { Stop-Weather ($option -eq '7') }
                        else {
                            $identity = Normalize-Identity $raw
                            $part = 'all'
                            if ($identity.StartsWith('WS-')) {
                                $part = (Read-Host 'Componente engine, monitor o all [all]').Trim().ToLowerInvariant()
                                if (!$part) { $part = 'all' }
                                if ($part -notin @('engine', 'monitor', 'all')) { throw 'Componente invalido.' }
                            }
                            Stop-Identity $identity ($option -eq '7') $part
                        }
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

function Stop-Weather {
    # WM_W no tiene ID FO/WS: se cierra aparte (opciones 6, 7, CLEAN y salir).
    param([bool]$Crash = $false, [bool]$Remove = $false)
    $item = Get-Container 'wm-lab-weather'
    if ($null -eq $item) { return }
    if ($item.Config.Labels.'wm.launcher' -ne $script:Owner) { throw 'El contenedor de meteorologia pertenece a otro despliegue.' }
    if ($item.State.Running) {
        Write-Host 'Cerrando wm-lab-weather...'
        if ($Crash) { Invoke-Docker -Arguments @('kill', 'wm-lab-weather') | Out-Null }
        else { Invoke-Docker -Arguments @('stop', '-t', '10', 'wm-lab-weather') | Out-Null }
    } elseif (!$Remove) { Write-Host 'WM_W no estaba activo.' }
    # Sin -v: las ciudades elegidas siguen en el volumen wm-lab-weather-data.
    if ($Remove) { Invoke-Docker -Arguments @('rm', 'wm-lab-weather') | Out-Null }
}

function Start-Weather {
    if ($script:Config.Role -ne 'fo') { throw 'Meteorologia corresponde al perfil fo del PC 1.' }
    Assert-Central 'weather'
    Ensure-Image; Ensure-Network
    $name = 'wm-lab-weather'
    $current = Get-Container $name
    if ($null -ne $current -and $current.Config.Labels.'wm.launcher' -ne $script:Owner) {
        throw 'El contenedor de meteorologia pertenece a otro despliegue.'
    }
    # Igual que FO y WS: si cambio el codigo o la configuracion (URL, carpeta
    # privada), se recrea el contenedor; reutilizarlo dejaria argumentos viejos.
    $signature = "$($script:Config.RegistryUrl)|$($script:Config.ApiUrl)|$($script:Config.PrivateDir)"
    if ($null -ne $current -and ($current.Config.Labels.'wm.source' -ne $script:SourceHash -or
            $current.Config.Labels.'wm.config' -ne $signature -or (!$current.State.Running -and !(Test-OnNetwork $current)))) {
        Write-Host 'Actualizando WM_W a la version y configuracion actuales...'
        Stop-Weather $false $true
        $current = $null
    }
    if ($null -eq $current) {
        Invoke-Docker -Arguments @('create', '-it', '--name', $name, '--network', $script:Network,
            '--label', "wm.launcher=$script:Owner", '--label', 'wm.part=weather',
            '--label', "wm.source=$script:SourceHash", '--label', "wm.config=$signature",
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
        # El consejo sobre Docker solo tiene sentido si el fallo fue antes de tenerlo listo.
        if (!$script:DockerReady) { Write-Host 'Comprueba que Docker Desktop esta instalado y arrancado.' }
        if (!$env:WM_BAT_ACTION) { [void](Read-Host 'Pulsa Enter para cerrar') }
        exit 1
    }
}
#<WM_END>
