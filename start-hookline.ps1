# Start the local API and its ngrok tunnel in separate console windows.
$ErrorActionPreference = 'Stop'

$backend = Join-Path $PSScriptRoot 'hookline-backend'
$python = Join-Path $backend '.venv\Scripts\python.exe'
$port = 8000
$docsUrl = "http://127.0.0.1:$port/docs"

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Backend Python environment is missing. Create hookline-backend\.venv and install backend requirements first.'
}

foreach ($tool in 'ffmpeg', 'ffprobe', 'node', 'ngrok') {
    if (-not (Get-Command $tool -CommandType Application -ErrorAction SilentlyContinue)) {
        throw "$tool was not found on PATH. Install it, then open a new PowerShell window."
    }
}

if (-not (Test-Path -LiteralPath 'D:\node.exe' -PathType Leaf)) {
    throw 'The downloader is configured to use D:\node.exe. Update js_runtimes in hookline-backend\download.py if Node is installed elsewhere.'
}

$boundPorts = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
if ($boundPorts.Port -contains $port) {
    throw "Port $port is already in use. Stop the existing server before running this launcher."
}

$api = Start-Process -FilePath $python -WorkingDirectory $backend -PassThru `
    -ArgumentList '-m', 'uvicorn', 'main:app', '--host', '127.0.0.1', '--port', $port

$ready = $false
$deadline = [DateTime]::UtcNow.AddSeconds(30)
while ([DateTime]::UtcNow -lt $deadline -and -not $api.HasExited) {
    try {
        $response = Invoke-WebRequest -Uri $docsUrl -UseBasicParsing -TimeoutSec 2
        $ready = $response.StatusCode -eq 200
        if ($ready) { break }
    } catch {
        Start-Sleep -Milliseconds 300
    }
}

if (-not $ready) {
    throw 'Uvicorn did not start on port 8000. Check the backend window and confirm the requirements are installed.'
}

$ngrok = Get-Command ngrok -CommandType Application | Select-Object -First 1
Start-Process -FilePath $ngrok.Source -ArgumentList 'http', $port
Write-Host "Hookline API is ready at $docsUrl. Copy the HTTPS Forwarding URL from the ngrok window."
