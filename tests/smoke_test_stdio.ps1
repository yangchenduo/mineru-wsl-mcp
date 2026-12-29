# Smoke test for Windows -> WSL2 MinerU stdio MCP server.
# Usage:
#   .\tests\smoke_test_stdio.ps1 -WslUser "<WSL_USER>" -TestPdfPath "D:\path\to\sample.pdf"
# Note: Pass a PDF you want to parse with tier=flash for a quick end-to-end check.

param(
    [Parameter(Mandatory = $true)]
    [string]$WslUser,
    [string]$Distro = "Ubuntu",
    [string]$TestPdfPath = ""
)

$ErrorActionPreference = "Stop"

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = "wsl"
$psi.Arguments = "-d $Distro -- /home/$WslUser/mineru_env/bin/python /home/$WslUser/mineru_mcp/server.py"
$psi.UseShellExecute = $false
$psi.RedirectStandardInput = $true
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
$psi.StandardErrorEncoding = [System.Text.Encoding]::Unicode

$proc = [System.Diagnostics.Process]::Start($psi)
$proc.BeginErrorReadLine()
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$writer = New-Object System.IO.StreamWriter($proc.StandardInput.BaseStream, $utf8NoBom)
$writer.NewLine = "`n"
$writer.AutoFlush = $true

function Call-Mcp([int]$id, [string]$method, [string]$paramsJson) {
    $writer.WriteLine("{`"jsonrpc`":`"2.0`",`"id`":$id,`"method`":`"$method`",`"params`":$paramsJson}")
    $line = $proc.StandardOutput.ReadLine()
    if (-not $line) { throw "EOF from MCP stdout while calling $method" }
    $null = $line | ConvertFrom-Json
    return $line
}

try {
    Write-Output ("INIT => " + (Call-Mcp 1 "initialize" '{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"smoke-test","version":"1.0"}}'))
    $writer.WriteLine('{"jsonrpc":"2.0","method":"notifications/initialized"}')

    $toolsLine = Call-Mcp 2 "tools/list" "{}"
    $toolNames = (($toolsLine | ConvertFrom-Json).result.tools | ForEach-Object { $_.name }) -join ", "
    Write-Output "TOOLS => $toolNames"

    Write-Output ("STATUS => " + (Call-Mcp 3 "tools/call" '{"name":"mineru_status","arguments":{}}'))

    if ($TestPdfPath) {
        $escapedPdf = $TestPdfPath.Replace("\", "\\")
        $subLine = Call-Mcp 4 "tools/call" "{`"name`":`"submit_parse_job`",`"arguments`":{`"input_path`":`"$escapedPdf`",`"tier`":`"flash`",`"output_format`":`"markdown`"}}"
        Write-Output "SUBMIT_FLASH => $subLine"
        $jobId = ($subLine | ConvertFrom-Json).result.structuredContent.job_id

        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Seconds 2
            $pollLine = Call-Mcp (10 + $i) "tools/call" "{`"name`":`"get_parse_job`",`"arguments`":{`"job_id`":`"$jobId`"}}"
            $st = ($pollLine | ConvertFrom-Json).result.structuredContent.status
            Write-Output "POLL[$i] ($st) => $pollLine"
            if ($st -in @("completed", "failed", "cancelled", "not_found")) { break }
        }
    }
}
finally {
    $writer.Close()
    if (-not $proc.WaitForExit(3000)) { $proc.Kill() }
}
