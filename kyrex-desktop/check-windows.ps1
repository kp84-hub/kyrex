# Run on a disposable Windows builder before publishing any installer.
$ErrorActionPreference = 'Stop'
$release = Join-Path $PSScriptRoot 'src-tauri/target/release'
$installers = @(Get-ChildItem "$release/bundle/nsis/*.exe" -File)
if ($installers.Count -ne 1) { throw 'Expected exactly one installer.' }
$file = $installers[0]
$hash = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
"Installer SHA256: $hash" | Out-File $env:GITHUB_STEP_SUMMARY -Append
$status = Get-MpComputerStatus
if (-not $status.AntivirusEnabled -or -not $status.AMServiceEnabled) {
    throw 'Defender unavailable. Installer withheld.'
}
if ($status.AntivirusSignatureAge -gt 1) {
    Update-MpSignature
    $status = Get-MpComputerStatus
}
if (!$status.AntivirusSignatureVersion -or $status.AntivirusSignatureAge -gt 1) {
    throw 'No fresh antivirus signatures. Installer withheld.'
}
"Defender signatures: $($status.AntivirusSignatureVersion)" | Out-File $env:GITHUB_STEP_SUMMARY -Append
$worker = Join-Path $PSScriptRoot '../kyrex-voice/windows/dist/kbot-worker'
$binary = Join-Path $release 'kyrex-chat-desktop.exe'
if (!(Test-Path "$worker/kbot-worker.exe") -or !(Test-Path $binary)) { throw 'Incomplete build.' }
foreach ($path in @($worker, $binary, $file.FullName)) {
    Start-MpScan -ScanType CustomScan -ScanPath (Resolve-Path $path).Path
}
# This hosted runner is disposable. Treat even remediated detections as failures.
if (@(Get-MpThreatDetection).Count -or @(Get-MpThreat).Count) {
    throw 'Defender reported a threat. Installer withheld.'
}
if ((Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash -ne $hash) {
    throw 'Installer changed while scanning.'
}
"$hash  $($file.Name)" | Set-Content -LiteralPath "$($file.FullName).sha256" -Encoding ascii
'Defender checks completed.' | Out-File $env:GITHUB_STEP_SUMMARY -Append
