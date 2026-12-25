# Entry point. Finds or fetches a private Python, then hands everything to convert.py.
# powershell -NoProfile -ExecutionPolicy Bypass -File convert.ps1 INPUT FORMAT [-o KEY=VALUE ...]
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$line = '3.14'          # newest line that every pinned package supports
$tested = '3.14.11'
$testedHash = 'wulgx7C++1DVsQaHcx2HDs3WkJWf0K4jYTh2MS/lmgPX0ch/pt4VFS5YV2CnMq5zLQ/RUjbpwvZUeUooBaS3OQ=='
$cache = if ($env:CONVERT_CACHE) { $env:CONVERT_CACHE } else { Join-Path $env:LOCALAPPDATA 'convert-skill' }
$py = Join-Path $cache 'python\python.exe'

function Get-Python([string]$version) {
    # python.org publishes this package on nuget.org for exactly this use
    $tmp = Join-Path $cache ("tmp\python-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force $tmp | Out-Null
    try {
        $zip = Join-Path $tmp 'python.zip'
        Invoke-WebRequest -UseBasicParsing "https://api.nuget.org/v3-flatcontainer/python/$version/python.$version.nupkg" -OutFile $zip
        $want = $testedHash
        if ($version -ne $tested) {
            $leaf = Invoke-RestMethod "https://api.nuget.org/v3/registration5-semver1/python/$version.json"
            $entry = Invoke-RestMethod $leaf.catalogEntry
            if ($entry.packageHashAlgorithm -ne 'SHA512') { throw "no SHA512 for Python $version" }
            $want = $entry.packageHash
        }
        $sha = [Security.Cryptography.SHA512]::Create()
        $stream = [IO.File]::OpenRead($zip)
        try { $hash = [Convert]::ToBase64String($sha.ComputeHash($stream)) } finally { $stream.Dispose() }
        if ($hash -cne $want) { throw "checksum mismatch for Python $version" }
        Add-Type -AssemblyName System.IO.Compression.FileSystem  # Expand-Archive takes minutes here
        [IO.Compression.ZipFile]::ExtractToDirectory($zip, (Join-Path $tmp 'x'))
        $new = Join-Path $tmp 'x\tools'
        $sig = Get-AuthenticodeSignature (Join-Path $new 'python.exe')
        if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'CN=Python Software Foundation') { throw "Python $version is not signed by the Python Software Foundation" }
        foreach ($wait in 1, 2, 4, 8, 0) {  # a virus scanner can hold new files, and another process may have been faster
            if (Test-Path $py) { break }
            try { [IO.Directory]::Move($new, (Join-Path $cache 'python')); break } catch { if (-not $wait -and -not (Test-Path $py)) { throw } }
            Start-Sleep $wait
        }
    } finally { Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue }
}

if (-not (Test-Path $py)) {
    [Console]::Error.WriteLine("setup: fetching Python $line from python.org's nuget.org package (first run only)")
    try {
        $latest = $tested
        if (-not $env:CONVERT_PINNED) {
            try {
                $latest = (Invoke-RestMethod 'https://api.nuget.org/v3-flatcontainer/python/index.json').versions |
                    Where-Object { $_ -match "^$([regex]::Escape($line))\.\d+$" } | Sort-Object { [version]$_ } | Select-Object -Last 1
            } catch {}
            if (-not $latest) { $latest = $tested }
        }
        try { Get-Python $latest } catch { if ($latest -eq $tested) { throw }; [Console]::Error.WriteLine("setup: $_; using $tested"); Get-Python $tested }
    } catch { [Console]::Error.WriteLine("ERROR: could not set up Python: $_"); exit 1 }
}
# as JSON, because PowerShell 5.1 damages quotes and empty values; an unquoted 1-3,7 arrives as a list
[string[]]$pass = @($args | ForEach-Object { $_ -join ',' })
$env:CONVERT_ARGS = ConvertTo-Json -Compress -InputObject $pass
$ErrorActionPreference = 'Continue'  # progress on stderr is not an error
try { & $py -I (Join-Path $PSScriptRoot 'convert.py') } finally { $env:CONVERT_ARGS = $null }
exit $LASTEXITCODE
