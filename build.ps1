param(
    [string]$Python
)

# Not 'Stop': Windows PowerShell 5.1 would treat PyInstaller's progress lines on stderr as errors.
# Each step checks its exit code instead.
$ErrorActionPreference = 'Continue'

if (-not $Python) {
    $pythonCommand = Get-Command -Name python -CommandType Application -All -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -notlike '*\WindowsApps\python.exe' } |
        Select-Object -First 1
    if ($pythonCommand) {
        $Python = $pythonCommand.Path
    } else {
        $launcher = Get-Command -Name py -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($launcher) {
            $pythonPath = & $launcher.Path -3 -c 'import sys; print(sys.executable)'
            if ($LASTEXITCODE -eq 0) {
                $Python = $pythonPath
            }
        }
    }
}

if (-not $Python -or -not (Test-Path -LiteralPath $Python -PathType Leaf) -or
    $Python -like '*\WindowsApps\python.exe') {
    [Console]::Error.WriteLine("Could not find a usable Python interpreter. Put Python or the py launcher on PATH, or pass the full path of python.exe with -Python.")
    exit 1
}
$Python = (Resolve-Path -LiteralPath $Python -ErrorAction Stop).ProviderPath
Write-Host "Using Python: $Python"

# Anaconda's PyQt5 and some standard modules load DLLs from Library\bin, which is on PATH only in an
# activated conda prompt. Without it PyInstaller can't find them and the exe fails on other PCs.
$pythonHome = Split-Path -Parent $Python
foreach ($dir in 'Library\bin', 'Library\mingw-w64\bin', 'Library\usr\bin', 'DLLs') {
    $full = Join-Path $pythonHome $dir
    if (Test-Path -LiteralPath $full -PathType Container) {
        $env:PATH = "$full;$env:PATH"
    }
}

$missingImports = foreach ($module in 'PyInstaller', 'PyQt5.QtWidgets', 'PyQt5.QtNetwork', 'zstandard', 'PIL.Image', 'PIL.ImageDraw') {
    $global:LASTEXITCODE = 1
    & $Python -c "import $module" >$null 2>$null
    if ($global:LASTEXITCODE -ne 0) {
        $module
    }
}
if ($missingImports) {
    [Console]::Error.WriteLine("Could not import $($missingImports -join ', ') using '$Python'. Install the required packages for this interpreter with: & '$Python' -m pip install PyInstaller PyQt5 zstandard Pillow")
    exit 1
}

$sourceDir = Join-Path $PSScriptRoot 'usage_widget'
$buildDir = Join-Path $PSScriptRoot 'build'
$distDir = Join-Path $PSScriptRoot 'dist'
$icon = Join-Path $buildDir 'icon.ico'
$versionFile = Join-Path $buildDir 'version-info.txt'
$exeName = 'AI-Usage-Widget'
$productName = 'AI Usage Widget'

& $Python (Join-Path $PSScriptRoot 'tools\make_icon.py')
if ($LASTEXITCODE -ne 0) {
    throw 'Could not generate the widget icon.'
}

$versionSource = Get-Content -Raw -LiteralPath (Join-Path $sourceDir 'version.py') -ErrorAction Stop
if ($versionSource -notmatch '(?m)^VERSION = "([0-9]+\.[0-9]+\.[0-9]+)"\r?$') {
    throw 'Expected VERSION = "major.minor.patch" in usage_widget/version.py.'
}
$version = $Matches[1]
$versionTuple = ($version.Split('.') + '0') -join ', '
$versionInfo = @"
VSVersionInfo(
    ffi=FixedFileInfo(filevers=($versionTuple), prodvers=($versionTuple)),
    kids=[
        StringFileInfo([
            StringTable('040904b0', [
                StringStruct('FileDescription', 'Desktop widget for AI plan usage'),
                StringStruct('FileVersion', '$version'),
                StringStruct('OriginalFilename', '$exeName.exe'),
                StringStruct('ProductName', '$productName'),
                StringStruct('ProductVersion', '$version'),
            ]),
        ]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])]),
    ],
)
"@
Set-Content -LiteralPath $versionFile -Value $versionInfo -Encoding Ascii -ErrorAction Stop

$buildArgs = @(
    '-m', 'PyInstaller',
    '--onefile', '--windowed', '--noconfirm', '--clean',
    '--name', $exeName,
    '--paths', $sourceDir,
    '--icon', $icon,
    '--version-file', $versionFile,
    '--workpath', $buildDir,
    '--distpath', $distDir,
    '--specpath', $buildDir
)
foreach ($module in 'numpy', 'scipy', 'pandas', 'matplotlib', 'tkinter', '_tkinter',
                   'IPython', 'jupyter', 'notebook', 'pytest', 'PIL') {
    $buildArgs += '--exclude-module', $module
}

& $Python @buildArgs (Join-Path $sourceDir 'widget.py')
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE."
}

$exe = Get-Item -LiteralPath (Join-Path $distDir "$exeName.exe") -ErrorAction Stop
$hash = (Get-FileHash -LiteralPath $exe.FullName -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
$checksumPath = $exe.FullName + '.sha256'
Set-Content -LiteralPath $checksumPath -Value "$hash  $($exe.Name)`n" -Encoding Ascii -NoNewline -ErrorAction Stop
'{0} ({1:N0} bytes)' -f $exe.FullName, $exe.Length
"SHA-256: $hash"
