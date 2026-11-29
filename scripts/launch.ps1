$ErrorActionPreference = 'Stop'
try {
    $bridgeRoot = Split-Path -Parent $PSScriptRoot
    $bridgeScript = Join-Path $bridgeRoot 'bridge.py'
    $bridgePython = (Get-Command python.exe -ErrorAction Stop).Source
    $bridgePythonWindowless = Join-Path (Split-Path -Parent $bridgePython) 'pythonw.exe'
    if (-not (Test-Path -LiteralPath $bridgePythonWindowless)) {
        throw 'Python with Tk is required. The pythonw.exe next to python.exe was not found.'
    }
    # The child is the visible application requested by the owner; no console window.
    Start-Process -FilePath $bridgePythonWindowless -ArgumentList @(('"' + $bridgeScript + '"'), 'launch') -WorkingDirectory $bridgeRoot -WindowStyle Normal
} catch {
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show($_.Exception.Message, 'Agent Bridge could not open') | Out-Null
}
