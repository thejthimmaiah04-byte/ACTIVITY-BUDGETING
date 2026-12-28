# Copies the agent and your private camera configs to the Pi and installs them.
# Run from PowerShell:  .\deploy\deploy.ps1
# Asks for the Pi password twice (one scp, one ssh) unless you set up an SSH key.
param(
  [string]$Pi = "lenovo@192.168.1.121",
  [string]$ConfigDir = "$env:USERPROFILE\ethogrid-config"
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$stage = Join-Path $env:TEMP "ethogrid-stage"
$bundle = Join-Path $env:TEMP "ethogrid-bundle.tgz"

if (-not (Get-ChildItem "$ConfigDir\*.json" -ErrorAction SilentlyContinue)) {
  throw "No camera configs in $ConfigDir. Copy cameras\cam1.example.json there as cam1.json and fill it in."
}
Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Path "$stage\cameras" | Out-Null
Copy-Item "$repo\agent" $stage -Recurse
Copy-Item "$repo\deploy" $stage -Recurse
Copy-Item "$ConfigDir\*.json" "$stage\cameras"
Get-ChildItem $stage -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
Remove-Item $bundle -Force -ErrorAction SilentlyContinue   # never send an old one
# Windows' own tar: the one from Git reads "C:" as a computer name
& "$env:SystemRoot\System32\tar.exe" -czf $bundle -C $stage .
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $bundle)) { throw "Could not pack the files. Nothing was sent to the Pi." }

scp $bundle "${Pi}:ethogrid-bundle.tgz"
if ($LASTEXITCODE -ne 0) { throw "Could not copy to the Pi. Nothing was changed there." }
ssh $Pi "mkdir -p ethogrid && tar -xzf ethogrid-bundle.tgz -C ethogrid && rm ethogrid-bundle.tgz && sed -i 's/\r$//' ethogrid/deploy/*.sh && bash ethogrid/deploy/install.sh"

$installed = $LASTEXITCODE
Remove-Item $stage -Recurse -Force
Remove-Item $bundle -Force
if ($installed -ne 0) { throw "The install on the Pi reported a problem. See the messages above." }
