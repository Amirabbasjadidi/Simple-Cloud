# Phase 0 spike: Windows-side checks for the SMB network drive. Throwaway.
#   powershell -ExecutionPolicy Bypass -File windows-test.ps1 -Server cloud.lan -User amir
# Connects \\Server\User as drive Z:, measures read/write speed, tries Persian names and the
# Office "save" pattern inside _scratch, prints a summary, then disconnects.
param(
    [Parameter(Mandatory)] [string]$Server,
    [Parameter(Mandatory)] [string]$User,
    [int]$WriteMB = 1024
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$share = "\\$Server\$User"
$results = [ordered]@{}

function Measure-Copy($from, $to) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    Copy-Item -LiteralPath $from -Destination $to -Force
    $sw.Stop()
    $mb = (Get-Item -LiteralPath $to).Length / 1MB
    '{0:N0} MB in {1:N1} s = {2:N1} MB/s' -f $mb, $sw.Elapsed.TotalSeconds, ($mb / $sw.Elapsed.TotalSeconds)
}

Write-Host "Connecting $share (password prompt follows; user name: $User)"
net use Z: /delete /y 2>$null | Out-Null
net use Z: $share /user:$User * /persistent:no
if ($LASTEXITCODE -ne 0) { throw "net use failed" }
try {
    $results['Connect'] = 'OK'
    $items = Get-ChildItem Z:\ -Force
    $results['Top-level entries'] = $items.Count
    Write-Host "`nTop level:"; $items | Select-Object -First 15 Mode, Length, Name | Format-Table -AutoSize

    $big = Get-ChildItem Z:\ -Recurse -File -Force -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -notlike 'Z:\_scratch*' } | Sort-Object Length -Descending | Select-Object -First 1
    if ($big) {
        Write-Host "`nRead test: $($big.FullName)"
        $results['Read (largest cloud file)'] = Measure-Copy $big.FullName "$env:TEMP\sc-spike-read.bin"
        Remove-Item "$env:TEMP\sc-spike-read.bin"
    }

    Write-Host "`nWrite test: $WriteMB MB to _scratch"
    $local = "$env:TEMP\sc-spike-write.bin"
    $buf = New-Object byte[] (1MB); (New-Object Random).NextBytes($buf)
    $fs = [IO.File]::Create($local); 1..$WriteMB | ForEach-Object { $fs.Write($buf, 0, $buf.Length) }; $fs.Close()
    $results['Write (to _scratch)'] = Measure-Copy $local 'Z:\_scratch\write.bin'
    Remove-Item $local, 'Z:\_scratch\write.bin'

    Write-Host "`nPersian name in _scratch"
    $fa = 'Z:\_scratch\' + [string]::new([char[]](0x0633,0x0644,0x0627,0x0645)) + '.txt'
    Set-Content -LiteralPath $fa -Value 'test' -Encoding UTF8
    $results['Persian file name'] = if (Test-Path -LiteralPath $fa) { 'OK' } else { 'FAILED' }
    Remove-Item -LiteralPath $fa

    Write-Host "`nOffice save pattern (temp file, rename original, rename temp, delete backup)"
    Set-Content 'Z:\_scratch\doc.docx' 'v1'
    Set-Content 'Z:\_scratch\~WRL0001.tmp' 'v2'
    Rename-Item 'Z:\_scratch\doc.docx' 'doc.bak'
    Rename-Item 'Z:\_scratch\~WRL0001.tmp' 'doc.docx'
    Remove-Item 'Z:\_scratch\doc.bak'
    $results['Office save pattern'] = if ((Get-Content 'Z:\_scratch\doc.docx') -eq 'v2') { 'OK' } else { 'FAILED' }
    Remove-Item 'Z:\_scratch\doc.docx'

    try { Set-Content 'Z:\should-fail.txt' 'x'; $results['Read-only outside _scratch'] = 'NOT read-only!' }
    catch { $results['Read-only outside _scratch'] = 'OK (write refused)' }
}
catch { $results['Error'] = $_.Exception.Message }
finally { net use Z: /delete /y | Out-Null }

Write-Host "`n===== Summary (paste this back) ====="
$results.GetEnumerator() | ForEach-Object { '{0,-28} {1}' -f $_.Key, $_.Value }
Write-Host "Windows: $([Environment]::OSVersion.VersionString)"
