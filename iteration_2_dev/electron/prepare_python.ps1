$ErrorActionPreference = "Stop"
$targetDir = Join-Path $PSScriptRoot "..\python"
New-Item -ItemType Directory -Force -Path $targetDir | Out-Null

$venvPython = Join-Path $PSScriptRoot "..\..\.venv\Scripts\python.exe"
if (Test-Path $venvPython) {
    $pyHome = & $venvPython -c "import sys; print(sys.base_prefix)"
    if ($pyHome -and (Test-Path (Join-Path $pyHome "python.exe"))) {
        Copy-Item -Path (Join-Path $pyHome "python*.exe") -Destination $targetDir -Force -ErrorAction SilentlyContinue
        Copy-Item -Path (Join-Path $pyHome "python*.dll") -Destination $targetDir -Force -ErrorAction SilentlyContinue
        Copy-Item -Path (Join-Path $pyHome "vcruntime*.dll") -Destination $targetDir -Force -ErrorAction SilentlyContinue
        $libSrc = Join-Path $pyHome "Lib"
        $libDst = Join-Path $targetDir "Lib"
        if ((Test-Path $libSrc) -and -not (Test-Path $libDst)) {
            Copy-Item -Path $libSrc -Destination $libDst -Recurse -Force -ErrorAction SilentlyContinue
        }
        $dllsSrc = Join-Path $pyHome "DLLs"
        $dllsDst = Join-Path $targetDir "DLLs"
        if ((Test-Path $dllsSrc) -and -not (Test-Path $dllsDst)) {
            Copy-Item -Path $dllsSrc -Destination $dllsDst -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}
