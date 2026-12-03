[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$localUrl = 'http://localhost:8000/'
$launchGate = [Threading.Mutex]::new($false, 'Local\McaChainlitPort8000')
$ownsGate = $false
try {
    try {
        $ownsGate = $launchGate.WaitOne(0)
    } catch [Threading.AbandonedMutexException] {
        $ownsGate = $true
    }

    $listener = Get-NetTCPConnection -State Listen -LocalPort 8000 -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalAddress -in @('127.0.0.1', '0.0.0.0') } | Select-Object -First 1
    if ($listener) {
        $projectRunning = $false
        if ($listener.LocalAddress -eq '127.0.0.1') {
            try {
                $status = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/mca-history/status' -TimeoutSec 3
                $projectRunning = $status.service -eq 'mca-research-chat'
            } catch {
                $projectRunning = $false
            }
        }
        if ($projectRunning) {
            Write-Host "本项目的 Chainlit 已在运行，可直接打开 $localUrl"
            return
        }
        throw "8000 端口已被其他进程占用（PID $($listener.OwningProcess)）。请先确认该进程。"
    }

    if (-not $ownsGate) {
        Write-Host "本项目的 Chainlit 正在启动。就绪后打开 $localUrl"
        return
    }

    $webPython = Join-Path $PSScriptRoot '.tools\chainlit-venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $webPython -PathType Leaf)) {
        throw '找不到项目的 Chainlit 虚拟环境。首次安装步骤见 README.md。'
    }
    Push-Location -LiteralPath $PSScriptRoot
    try {
        Write-Host "正在启动 Chainlit。服务就绪后打开 $localUrl"
        & $webPython -B -u -X utf8 -m chainlit run mca_harness/chainlit_app.py --host 127.0.0.1 --port 8000 --headless
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
} finally {
    if ($ownsGate) { $launchGate.ReleaseMutex() }
    $launchGate.Dispose()
}
