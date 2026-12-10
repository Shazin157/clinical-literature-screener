param([switch]$Share)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python)) { throw 'Create the virtual environment and install requirements first. See README.md.' }
$tunnel = $null
try {
    if ($Share) {
        $env:SCREENER_SHARED = '1'
        $exe = (Get-Command cloudflared -ErrorAction Stop).Source
        New-Item -ItemType Directory -Force runtime | Out-Null
        $log = Join-Path $PSScriptRoot 'runtime\tunnel.log'
        $tunnel = Start-Process -FilePath $exe -ArgumentList 'tunnel','--url','http://127.0.0.1:8501' -RedirectStandardError $log -WindowStyle Hidden -PassThru
        Write-Host "The temporary HTTPS address will appear in $log"
    }
    & $python -m streamlit run app.py --server.address 127.0.0.1 --server.port 8501 --server.headless true --browser.gatherUsageStats false
} finally {
    if ($tunnel -and !$tunnel.HasExited) { $tunnel.Kill() }
}

