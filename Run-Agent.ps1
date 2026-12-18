[CmdletBinding()]
param(
    [string]$Target,
    [string]$Python,
    [switch]$Offline,
    [switch]$Json,
    [string]$Paper
)

$ErrorActionPreference = 'Stop'
$interactive = [string]::IsNullOrWhiteSpace($Target) -and [string]::IsNullOrWhiteSpace($Paper)
if (-not $interactive -and -not [string]::IsNullOrWhiteSpace($Target) -and -not [string]::IsNullOrWhiteSpace($Paper)) {
    throw '请单独使用 -Target 或 -Paper。'
}

if ($interactive) {
    Write-Host '学术输入  姓名 | 单位 | 研究方向 | 官方主页（可省略）'
    Write-Host '产业示例  万华化学集团股份有限公司 | 聚氨酯 | 600309'
    Write-Host '论文直读  arXiv:2510.04618、DOI 或公开论文链接'
    $Target = Read-Host '输入学者、企业或已知论文'
}
if ([string]::IsNullOrWhiteSpace($Paper) -and -not [string]::IsNullOrWhiteSpace($Target)) {
    $candidate = $Target.Trim()
    if ($candidate -match '^(?:arxiv\s*:|doi\s*:|10\.\d{4,9}/|https?://)|^\d{4}\.\d{4,5}(?:v\d+)?$') {
        $Paper = $candidate
    }
}
if ([string]::IsNullOrWhiteSpace($Paper)) {
    if ([string]::IsNullOrWhiteSpace($Target)) { return }

    $fields = @($Target.Split('|') | ForEach-Object { $_.Trim() })
    $track = if ($fields[0] -match '(公司|集团|企业|股份|工厂|\b(?:Ltd|Inc|Corp)\b)') { 'industry' } else { 'academic' }
    if ($fields.Count -gt 1 -and $fields[0] -in @('学术', '产业')) {
        $track = if ($fields[0] -eq '产业') { 'industry' } else { 'academic' }
        $fields = @($fields[1..($fields.Count - 1)])
    }
    $maxFields = if ($track -eq 'academic') { 4 } else { 3 }
    if (-not $fields[0] -or $fields.Count -gt $maxFields) {
        throw '学术输入为姓名 | 单位 | 研究方向 | 官方主页。产业输入为企业全称 | 材料方向 | 证券代码。'
    }
}

if (-not $Python) {
    $projectPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $projectPython -PathType Leaf)) {
        $projectPython = Join-Path $PSScriptRoot '.tools\chainlit-venv\Scripts\python.exe'
    }
    if (Test-Path -LiteralPath $projectPython -PathType Leaf) {
        $Python = $projectPython
    } else {
        $command = Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue |
            Where-Object { $_.Source -notlike '*\Microsoft\WindowsApps\python.exe' } | Select-Object -First 1
        if ($command) { $Python = $command.Source }
    }
    if (-not $Python -or $Python -like '*\Microsoft\WindowsApps\python.exe') {
        throw '未找到项目 Python。请通过 -Python 指定 Python 3.10 或更新版本的解释器。'
    }
}

function Invoke-AgentPython([string[]]$PythonArgs) {
    $info = [Diagnostics.ProcessStartInfo]::new($Python)
    # PS5 lacks ArgumentList: quote each argument for the Windows C runtime parser.
    $info.Arguments = ($PythonArgs | ForEach-Object {
        '"' + ($_ -creplace '(\\*)"', '$1$1\"' -creplace '(\\+)$', '$1$1') + '"'
    }) -join ' '
    $info.WorkingDirectory = $PSScriptRoot
    $info.UseShellExecute = $false
    $info.RedirectStandardOutput = $true
    $info.StandardOutputEncoding = $utf8
    $info.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'
    $process = [Diagnostics.Process]::Start($info)
    try {
        $stdoutJson = $process.StandardOutput.ReadToEnd()
        $process.WaitForExit()
        @{ Json = $stdoutJson; ExitCode = $process.ExitCode }
    } finally {
        $process.Dispose()
    }
}

$previousConsoleEncoding = [Console]::OutputEncoding
$utf8 = [Text.UTF8Encoding]::new($false)
if (-not [string]::IsNullOrWhiteSpace($Paper)) {
    $paperExitCode = 1
    Push-Location -LiteralPath $PSScriptRoot
    try {
        $Python = (Get-Command $Python -CommandType Application | Select-Object -First 1).Source
        [Console]::OutputEncoding = $utf8
        $paperArgs = @('-B', '-u', '-m', 'mca_harness', 'paper-read', "--paper=$($Paper.Trim())")
        if ($Offline) { $paperArgs += '--offline' }
        if (-not $Json -and -not [Console]::IsOutputRedirected) {
            $action = if ($Offline) { '预览单篇论文的原件入口' } else { '回读单篇论文原件' }
            [Console]::Error.WriteLine($action)
        }
        $paperOutput = Invoke-AgentPython $paperArgs
        if (-not $paperOutput.Json) { throw '论文直读未返回结果，请查看终端错误。' }
        if ($Json -or [Console]::IsOutputRedirected) {
            Write-Output $paperOutput.Json.TrimEnd()
        } else {
            $paperResult = $paperOutput.Json | ConvertFrom-Json
            $paperDoc = $paperResult.document
            [Console]::Error.WriteLine("状态 $($paperResult.status)  |  原件请求 $($paperResult.request_count) 次")
            $sourceUrl = if ($paperDoc -and $paperDoc.url) { $paperDoc.url } else { $paperResult.url }
            if ($sourceUrl) { [Console]::Error.WriteLine("原件入口 $sourceUrl") }
            if ($paperResult.doi) { [Console]::Error.WriteLine("DOI $($paperResult.doi)") }
            if ($paperDoc) {
                [Console]::Error.WriteLine("$($paperDoc.title)  |  $($paperDoc.access_level)")
                if ($paperDoc.text) {
                    $preview = $paperDoc.text.Substring(0, [Math]::Min(600, $paperDoc.text.Length))
                    [Console]::Error.WriteLine("`n$preview")
                }
            }
            if ($paperResult.error) { [Console]::Error.WriteLine($paperResult.error) }
        }
        $paperExitCode = $paperOutput.ExitCode
    } catch {
        [Console]::Error.WriteLine($_.Exception.Message)
    } finally {
        [Console]::OutputEncoding = $previousConsoleEncoding
        Pop-Location
    }
    if ($interactive -and -not $Json -and -not [Console]::IsInputRedirected) {
        $null = Read-Host '按 Enter 结束'
    }
    exit $paperExitCode
}

$header = if ($track -eq 'academic') { "姓名`t单位`t研究领域`t官方主页" } else { "企业全称`t主材料方向`t证券代码" }
$row = ($fields | ForEach-Object { '"' + $_.Replace('"', '""') + '"' }) -join "`t"
$date = [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8))
$cutoff = $date.ToString('yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture)
$stamp = $date.ToString('yyyyMMdd-HHmm', [Globalization.CultureInfo]::InvariantCulture)
$runName = '{0}-{1}' -f $fields[0].Replace('"', '_'), $stamp
$runId = 'R-AGENT-{0}-{1}' -f $date.ToString('yyyyMMdd-HHmmss', [Globalization.CultureInfo]::InvariantCulture),
    [Guid]::NewGuid().ToString('N').Substring(0, 8)
$inputPath = [IO.Path]::GetTempFileName()
$exitCode = 1
$result = $null

Push-Location -LiteralPath $PSScriptRoot
try {
    $Python = (Get-Command $Python -CommandType Application | Select-Object -First 1).Source
    [Console]::OutputEncoding = $utf8
    [IO.File]::WriteAllText($inputPath, "$header`n$row`n", $utf8)
    $trackLabel = if ($track -eq 'academic') { '学术' } else { '产业' }
    [Console]::Error.WriteLine("检索对象 $($fields[0])  |  $trackLabel  |  截止日 $cutoff")

    $receipt = Invoke-AgentPython @('-B', '-u', '-m', 'mca_harness', 'ingest', '--text-file', $inputPath,
        '--track', $track, '--cutoff', $cutoff, '--run-id', $runId, "--run-name=$runName")
    if ($receipt.ExitCode -ne 0) {
        $exitCode = $receipt.ExitCode
        throw '名单导入失败，请查看终端错误。'
    }
    $run = $receipt.Json | ConvertFrom-Json
    if ($run.opportunities -lt 1) { throw '该对象未生成研究机会，请核对输入。' }
    $runDir = $run.run_dir
    [Console]::Error.WriteLine("批次目录 $runDir")

    $runArgs = @('-B', '-u', '-m', 'mca_harness', 'run', '--run-dir', $runDir, '--progress')
    if ($Offline) { $runArgs += '--no-react', '--no-mcp', '--no-stream' }
    else { $runArgs += '--live', '--stream' }

    # Consume Ctrl+C only in this host so PS5 does not stop its pipeline before Python exits.
    # A non-null native handler is process-local; Python receives the same console event.
    if (-not ('McaAgent.ConsoleControl' -as [type])) {
        Add-Type @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
namespace McaAgent {
    public static class ConsoleControl {
        private delegate bool Handler(uint type);
        private static readonly Handler OnControl = type => type == 0;
        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool SetConsoleCtrlHandler(Handler handler, bool add);
        public static void Set(bool enable) {
            if (!SetConsoleCtrlHandler(OnControl, enable))
                throw new Win32Exception(Marshal.GetLastWin32Error());
        }
    }
}
'@
    }
    [McaAgent.ConsoleControl]::Set($true)
    try {
        $output = Invoke-AgentPython $runArgs
    } finally {
        [McaAgent.ConsoleControl]::Set($false)
    }

    $exitCode = $output.ExitCode
    if (-not $output.Json) { throw '研究进程未返回 CLI JSON，请查看终端错误。' }
    $result = $output.Json | ConvertFrom-Json
    if ($Json -or [Console]::IsOutputRedirected) {
        Write-Output $output.Json.TrimEnd()
    }

    if ($result.auto_report.validation.ok -eq $true) {
        $summaryPath = $result.auto_report.files.summary
        if ($summaryPath -and (Test-Path -LiteralPath $summaryPath -PathType Leaf)) {
            [Console]::Error.WriteLine("`n$(Get-Content -LiteralPath $summaryPath -Encoding UTF8 -Raw)")
        }
    }
    if ($exitCode -ne 0) { [Console]::Error.WriteLine("运行退出码 $exitCode，批次目录 $runDir") }
} catch {
    if ($null -eq $result -and $exitCode -eq 0) { $exitCode = 1 }
    [Console]::Error.WriteLine($_.Exception.Message)
} finally {
    [IO.File]::Delete($inputPath)
    [Console]::OutputEncoding = $previousConsoleEncoding
    Pop-Location
}
if ($interactive -and -not $Json -and $result.status -ne 'cancelled' -and -not [Console]::IsInputRedirected) {
    $null = Read-Host '按 Enter 结束'
}
exit $exitCode
