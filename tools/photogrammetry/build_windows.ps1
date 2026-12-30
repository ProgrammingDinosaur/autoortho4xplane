param(
    [Parameter(Mandatory=$true)][string]$Destination,
    [Parameter(Mandatory=$true)][string]$Python,
    [Parameter(Mandatory=$true)][string]$Sdk,
    [Parameter(Mandatory=$true)][string]$Compiler,
    [string]$Revision = "HEAD"
)
# Run from the repository root. Build a committed tree, not a live mount.
$ErrorActionPreference = "Stop"
function Confirm-PhotoBuildStep([string]$Step) {
    if ($LASTEXITCODE -ne 0) { throw "Failed $Step ($LASTEXITCODE)" }
}
$Python = (Resolve-Path -LiteralPath $Python).Path
$Sdk = (Resolve-Path -LiteralPath $Sdk).Path
$Compiler = (Resolve-Path -LiteralPath $Compiler).Path
$commit = git rev-parse --verify "$Revision^{commit}"
Confirm-PhotoBuildStep "identifying the source commit"
if (Test-Path -LiteralPath $Destination) { throw "Choose a new destination." }
$build = (New-Item -ItemType Directory -Path $Destination).FullName
$source = (New-Item -ItemType Directory -Path "$build/source").FullName
$scratch = (New-Item -ItemType Directory -Path "$build/profile").FullName
git archive --format=tar -o "$build/source.tar" $commit
Confirm-PhotoBuildStep "archiving source"
# Git's tar may interpret the drive letter as a remote host.
$tar = "$env:SystemRoot/System32/tar.exe"
& $tar -xf "$build/source.tar" -C $source
Confirm-PhotoBuildStep "extracting source"
# Some source snapshots omit entry points. Only supplement missing files,
# never overwrite a committed entry point with a working-tree version.
foreach ($entry in 'autoortho/__main__.py', 'tools/photogrammetry/simulator/__main__.py') {
    $target = Join-Path $source $entry
    if (!(Test-Path -LiteralPath $target -PathType Leaf)) {
        if (!(Test-Path -LiteralPath $entry -PathType Leaf)) {
            throw "Missing entry point in archive and checkout: $entry"
        }
        Copy-Item -LiteralPath $entry -Destination $target
        Write-Output "Added $entry from checkout"
    }
    if (!(Get-Item -LiteralPath $target).Length) { throw "Empty entry point: $entry" }
    Write-Output "$entry $((Get-FileHash -LiteralPath $target).Hash)"
}
$previous = @{}
foreach ($name in 'USERPROFILE','HOME','TEMP','TMP','LOCALAPPDATA','APPDATA','PYTHONDONTWRITEBYTECODE','PYTHONUTF8','VERNAME','PATH') {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name)
}
Push-Location -LiteralPath $source
try {
    $env:USERPROFILE = $scratch
    $env:HOME = $env:TEMP = $env:TMP = $env:APPDATA = $env:LOCALAPPDATA = $scratch
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:PYTHONUTF8 = '1'
    $env:VERNAME = "local-photo-" + $commit.Substring(0,8)
    $originalPath = $env:PATH
    $bin = Split-Path -Parent $Compiler
    [IO.File]::WriteAllText("$source/autoortho/.version", $env:VERNAME)
    & $Python -c "import sqlite3, PIL, shapely, numpy, httpx, h2, PyInstaller"
    Confirm-PhotoBuildStep "checking packaging dependencies"
    $env:PATH = "$bin;$originalPath"
    # --fake enables study code in the lighting library. Keep that build separate.
    & $Python tools/photogrammetry/build_plugin.py --sdk $Sdk --gcc $Compiler --fake --output build/checks
    Confirm-PhotoBuildStep "compiling the SDK fixture"
    & $Python tools/photogrammetry/build_plugin.py --sdk $Sdk --gcc $Compiler
    Confirm-PhotoBuildStep "compiling photogrammetry"
    $lib = "$source/autoortho/aopipeline/lib/windows"
    & $tar -xf autoortho/aoimage/libjpeg-turbo-gcc64.tgz -C autoortho/aoimage
    Confirm-PhotoBuildStep "extracting turbojpeg"
    Push-Location autoortho/aopipeline
    try {
        $jpeg = "../aoimage/libjpeg-turbo-gcc64"
        $objects = @()
        foreach ($component in "aocache", "aodecode", "aodds", "aopipeline", "aofast") {
            & $Compiler -O3 -g -Wall -DWIN32 -DAOPIPELINE_EXPORTS "-I$jpeg/include" -I../aoimage -fopenmp -mdll -c "$component.c" -o "$component.o"
            Confirm-PhotoBuildStep "compiling $component"
            $objects += "$component.o"
        }
        & $Compiler -o "$lib/aopipeline.dll" -shared -static-libgcc -fopenmp @objects "-L$jpeg/lib" -lturbojpeg
        Confirm-PhotoBuildStep "linking the imagery pipeline"
        & $Compiler -O2 -g -Wall -Wextra -Werror -municode -static-libgcc ../native/crash_collector.c -o "$lib/ao-crash-collector.exe" -ldbghelp
        Confirm-PhotoBuildStep "compiling the crash collector"
        foreach ($dll in 'libgomp-1.dll','libgcc_s_seh-1.dll','libwinpthread-1.dll') {
            Copy-Item -LiteralPath "$bin/$dll" -Destination "$lib/$dll" -Force
        }
    } finally { Pop-Location }
    $env:PATH = $originalPath
    & $Python autoortho/native_build.py record --source-root . --directory $lib --revision $commit
    Confirm-PhotoBuildStep "recording native hashes"
    & $Python autoortho/native_build.py versions --source-root . --directory $lib
    Confirm-PhotoBuildStep "checking native versions"
    & $Python -m PyInstaller --noconfirm --distpath "$build/dist" autoortho.spec
    Confirm-PhotoBuildStep "building the application"
    $app = "$build/dist/autoortho"
    & $Python autoortho/native_build.py verify --source-root . --directory "$app/ao_files/autoortho/aopipeline/lib/windows"
    Confirm-PhotoBuildStep "verifying packaged binaries"
    $photoFiles = @(
        "build/checks/AutoOrthoPhoto.xpl"
        "build/photogrammetry/aophotomesh.dll"
        "build/photogrammetry/AutoOrthoPhoto.xpl"
        "build/photogrammetry/aophotonight.dll"
        "autoortho/photogrammetry/night-brightness-v1.bin"
        "autoortho/photogrammetry/night-landmarks-v1.bin"
        "autoortho/photogrammetry/night-sources.txt"
    )
    foreach ($inputPath in $photoFiles) {
        $name = Split-Path -Path $inputPath -Leaf
        $packaged = Join-Path "$app/ao_files/photogrammetry" $name
        if ((Get-FileHash -LiteralPath $packaged -ErrorAction Stop).Hash -ne
            (Get-FileHash -LiteralPath $inputPath -ErrorAction Stop).Hash) {
            throw "Photogrammetry checksum changed for $name"
        }
    }
    Write-Output "Ready $app"
} finally {
    Pop-Location
    foreach ($name in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name])
    }
}
