param(
    [Parameter(Mandatory=$true)]
    [ValidatePattern('^wm-r2-[a-z0-9][a-z0-9-]*$')][string]$Project,
    [Parameter(Mandatory=$true)][string]$Private,
    [int]$KafkaPort=19092, [int]$CentralPort=16000, [int]$ApiPort=15443,
    [int]$RegistryPort=15444, [int]$FrontPort=15000,
    [string[]]$Stations=@('WS-01','WS-02')
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$Private = (Get-Item -LiteralPath $Private -ErrorAction Stop).FullName
$env:WM_PRIVATE_DIR = $Private.Replace('\','/')
$env:WM_IMAGE = "water-management:$Project"
$env:WM_BIND = '127.0.0.1'
$env:KAFKA_PUBLIC_HOST = '127.0.0.1'
$env:KAFKA_PUBLIC_PORT = "$KafkaPort"
$env:WM_CENTRAL_PUBLIC_PORT = "$CentralPort"
$env:WM_API_PUBLIC_PORT = "$ApiPort"
$env:WM_REGISTRY_PUBLIC_PORT = "$RegistryPort"
$env:WM_FRONT_PUBLIC_PORT = "$FrontPort"
$env:WM_FRONT_ORIGINS = "https://localhost:$FrontPort"
$env:WM_PUBLIC_API_URL = "https://localhost:$ApiPort"

function Invoke-Docker([string[]]$DockerArguments) {
    & docker @DockerArguments
    if ($LASTEXITCODE -ne 0) { throw "Docker terminó con código $LASTEXITCODE." }
}

function Assert-FreePorts {
    $bound = [System.Collections.Generic.List[System.Net.Sockets.TcpListener]]::new()
    try {
        foreach ($port in @($KafkaPort,$CentralPort,$ApiPort,$RegistryPort,$FrontPort)) {
            $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,$port)
            $listener.Start()
            $bound.Add($listener)
        }
    } finally { foreach ($listener in $bound) { $listener.Stop() } }
}

function Mount-Private([string]$Name,[string]$Target) {
    $path = (Get-Item -LiteralPath (Join-Path $Private $Name)).FullName
    return "type=bind,source=$path,target=$Target,readonly"
}

foreach ($station in $Stations) {
    if ($station -notmatch '^WS-0*[1-9][0-9]*$' -or $station.Length -lt 5 -or $station.Length -gt 9) {
        throw "ID de estación inválido."
    }
}

Push-Location -LiteralPath $root
try {
    Assert-FreePorts
    Invoke-Docker @('compose','-p',$Project,'config','--quiet')
    Invoke-Docker @('compose','-p',$Project,'build','central')
    Invoke-Docker @('compose','-p',$Project,'up','-d','--no-build')

    $pc1 = "$Project-pc1"
    Invoke-Docker @('network','create',$pc1)
    foreach ($pair in @('broker=broker','registry=registry','api_central=api')) {
        $service,$alias = $pair.Split('=')
        Invoke-Docker @('network','connect','--alias',$alias,$pc1,"$Project-$service-1")
    }

    foreach ($station in $Stations) {
        $id = $station.ToLowerInvariant()
        $network = "$Project-pc2-$id"
        $monitor = "$Project-monitor-$id"
        $engine = "$Project-engine-$id"
        $keys = "$Project-keys-$id"
        Invoke-Docker @('network','create',$network)
        foreach ($service in @('central','registry','broker')) {
            Invoke-Docker @('network','connect','--alias',$service,$network,"$Project-$service-1")
        }
        Invoke-Docker @('run','-dit','--name',$monitor,'--network',$network,
            '--mount',"source=$monitor-data,target=/data",'--mount',"source=$keys,target=/keys",
            '--mount',(Mount-Private 'ca.crt' '/run/wm/ca.crt'),
            '--mount',(Mount-Private "$station.token" '/run/wm/enroll.token'),$env:WM_IMAGE,
            'python','-m','WM_WS.WM_WS_M.WM_WS_M','--central-host','central','--monitor-port','6100',
            '--monitor-bind','0.0.0.0','--ws-id',$station,'--location',"Simulacro $station",
            '--registry-url','https://registry:5444','--enrollment-file','/run/wm/enroll.token',
            '--ca-file','/run/wm/ca.crt','--keys-dir','/keys','--register')
        Invoke-Docker @('run','-dit','--name',$engine,'--network',$network,
            '--mount',"source=$engine-data,target=/data",'--mount',"source=$keys,target=/keys,readonly",
            $env:WM_IMAGE,'python','-m','WM_WS.WM_WS_E.WM_WS_E',
            '--monitor-host',$monitor,'--monitor-port','6100','--kafka-broker','broker:29092',
            '--keys-dir','/keys')
    }
    $provider = "$Project-provider"
    Invoke-Docker @('run','-d','--name',$provider,'--network',$pc1,$env:WM_IMAGE,
        'python','-m','WM_W.fixture','--host','0.0.0.0')
    Invoke-Docker @('run','-dit','--name',"$Project-weather",'--network',$pc1,
        '--mount',"source=$Project-weather-data,target=/data",
        '--mount',(Mount-Private 'ca.crt' '/run/wm/ca.crt'),
        '--mount',(Mount-Private 'weather.token' '/run/wm/weather.token'),$env:WM_IMAGE,
        'python','-m','WM_W.WM_W','--registry-url','https://registry:5444','--api-url','https://api:5443',
        '--ca-file','/run/wm/ca.crt','--token-file','/run/wm/weather.token',
        '--simulate',"http://${provider}:8081/data/2.5/weather")
    Invoke-Docker @('ps','--filter',"name=$Project",'--format','{{.Names}} {{.Status}}')
} finally {
    Pop-Location
}
