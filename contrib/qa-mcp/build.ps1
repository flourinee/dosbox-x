[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Python,
    [string]$Work = (Join-Path $env:TEMP 'dosbox-x-qa-build')
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$finder = Join-Path ([Environment]::GetFolderPath('ProgramFilesX86')) 'Microsoft Visual Studio/Installer/vswhere.exe'
$vs = & $finder -latest -products '*' -requires Microsoft.Component.MSBuild -property installationPath
if (-not $vs) { throw 'MSBuild was not found' }
$msbuild = Join-Path $vs 'MSBuild/Current/Bin/amd64/MSBuild.exe'
$solution = Join-Path $root 'vs/dosbox-x.sln'
$dist = Join-Path $root 'bin/x64/Release SDL2'
New-Item -ItemType Directory -Force -Path $Work | Out-Null
# Keep the emulator and dependency projects on the same compiler settings.
& $msbuild $solution '/t:Build' '/p:Configuration=Release SDL2' '/p:Platform=x64' '/p:PlatformToolset=v143' '/p:WindowsTargetPlatformVersion=10.0.26100.0' '/p:WholeProgramOptimization=false' '/m:3' '/v:minimal'
if ($LASTEXITCODE -ne 0) { throw "DOSBox-X build failed: $LASTEXITCODE" }
& $Python (Join-Path $PSScriptRoot 'build_server.py') --work $Work --dist $dist
if ($LASTEXITCODE -ne 0) { throw "QA MCP build failed: $LASTEXITCODE" }
