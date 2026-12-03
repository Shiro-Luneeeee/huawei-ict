# Install the official Windows CLI release inside this repository on D:.
$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$toolsRoot = Join-Path $projectRoot '.local-tools'
$installRoot = Join-Path $toolsRoot 'codearts'
$staging = Join-Path $toolsRoot ("codearts-staging-" + [guid]::NewGuid().ToString('N'))
$archive = Join-Path $toolsRoot 'codearts.zip'
$releaseUrl = 'https://cnnorth4-cloudide-marketplace.obs.cn-north-4.myhuaweicloud.com/codearts/cli_tui/install_script/codearts_cli_versioninfo_v1.0.json'

New-Item -ItemType Directory -Force -Path $toolsRoot | Out-Null
$releases = Invoke-RestMethod -Uri $releaseUrl
$arch = if ([System.Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITECTURE') -eq 'AMD64') { 'x64' } else { throw 'Only Windows x64 is supported.' }
$release = $releases | Where-Object { $_.os -eq 'win32' -and $_.arch -eq $arch } | Select-Object -First 1
if (-not $release -or -not $release.url) { throw 'Official Windows x64 release not found.' }

Invoke-WebRequest -Uri $release.url -OutFile $archive
Expand-Archive -LiteralPath $archive -DestinationPath $staging
$bin = Join-Path $installRoot 'bin'
$prebuild = Join-Path $bin 'prebuilds\win32-x64'
New-Item -ItemType Directory -Force -Path $prebuild | Out-Null

$files = @{
    'agentkernel.exe' = (Join-Path $bin 'codearts.exe')
    'codearts' = (Join-Path $installRoot 'codearts')
    'codearts.cmd' = (Join-Path $installRoot 'codearts.cmd')
    'win32-x64-@primno+dpapi.node' = (Join-Path $prebuild '@primno+dpapi.node')
}
foreach ($name in $files.Keys) {
    $source = Join-Path $staging $name
    if (-not (Test-Path -LiteralPath $source)) { throw "Release is missing $name" }
    Copy-Item -LiteralPath $source -Destination $files[$name] -Force
}

Remove-Item -LiteralPath $archive -Force
$toolsRootFull = [IO.Path]::GetFullPath($toolsRoot).TrimEnd('\') + '\'
$stagingFull = [IO.Path]::GetFullPath($staging)
if (-not $stagingFull.StartsWith($toolsRootFull, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Staging directory is outside the project tools directory: $stagingFull"
}
Remove-Item -LiteralPath $staging -Recurse -Force
& (Join-Path $bin 'codearts.exe') --version
Write-Output "Installed to $installRoot. Restart Shengban to use the CLI."
