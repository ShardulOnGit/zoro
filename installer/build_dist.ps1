# Build a distributable Zoro bundle for Windows x64.
#
# Stages the Rust binaries and the frozen brain into dist\staged\, writes
# dist\sbom.txt, and (optionally) produces a portable zip. Run from the repo
# root:  powershell -ExecutionPolicy Bypass -File installer\build_dist.ps1
#
# Prereqs: cargo (release build), PyInstaller (brain\dist\zoro-brain).

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$staged = Join-Path $root "dist\staged"
New-Item -ItemType Directory -Force -Path $staged | Out-Null

# 1. Rust binaries (release, x64 GNU toolchain used in CI).
$cargo = "$env:USERPROFILE\.rustup\toolchains\stable-x86_64-pc-windows-msvc\bin\cargo.exe"
if (-not (Test-Path $cargo)) { $cargo = "cargo" }
$env:CARGO_TARGET_DIR = Join-Path $root "target-gnu"
& $cargo build --release --target x86_64-pc-windows-gnu
$rel = Join-Path $root "target-gnu\x86_64-pc-windows-gnu\release"
Copy-Item (Join-Path $rel "zoro.exe") $staged -Force
Copy-Item (Join-Path $rel "zoro-launcher.exe") $staged -Force

# 2. Frozen brain (PyInstaller onedir) — rebuild if missing.
$brainDist = Join-Path $root "brain\dist\zoro-brain"
if (-not (Test-Path (Join-Path $brainDist "zoro-brain.exe"))) {
    Push-Location (Join-Path $root "brain")
    python -m PyInstaller --noconfirm zoro-brain.spec
    Pop-Location
}
if (Test-Path (Join-Path $staged "brain")) { Remove-Item (Join-Path $staged "brain") -Recurse -Force }
Copy-Item $brainDist (Join-Path $staged "brain") -Recurse -Force

# 3. Docs into staged root (the .iss pulls them from the repo, but keep the
#    portable zip self-contained).
foreach ($doc in @("LICENSE", "PRIVACY.md", "THIRD_PARTY_NOTICES.md", "README.md")) {
    Copy-Item (Join-Path $root $doc) $staged -Force
}

# 4. SBOM: Python freeze + Rust dependency tree.
$sbom = Join-Path $root "dist\sbom.txt"
"== Python (brain) ==" | Set-Content $sbom
& python -m pip freeze | Add-Content $sbom
"" | Add-Content $sbom
"== Rust (companion + launcher) ==" | Add-Content $sbom
& $cargo tree --target x86_64-pc-windows-gnu | Add-Content $sbom
"SBOM written to $sbom"

# 5. Portable zip (Tier 2 deliverable).
$zip = Join-Path $root "dist\zoro-0.1.0-win-x64-portable.zip"
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path (Join-Path $staged "*") -DestinationPath $zip
"Portable zip written to $zip"
