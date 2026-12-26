# Builds dist\wincua-setup-x64.exe, a per-user installer with its own x64 Python. Needs only uv.
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$root = Split-Path $PSScriptRoot
$build = Join-Path $root 'build\x64'
$app = Join-Path $build 'app'
$py = Join-Path $app 'python'
$pythonVersion = '3.12.16'
$innoVersion = '7.1.1'
$innoHash = '8a5a6711c3766a6e5fb74f280ba0e3551e719ce94538d901fdbd1f8f9920b3f0'

if (Test-Path $build) { Remove-Item $build -Recurse -Force }
New-Item -ItemType Directory -Force $app | Out-Null

uv python install "cpython-$pythonVersion-windows-x86_64-none" --install-dir "$build\download" --no-bin --no-registry
Move-Item "$build\download\cpython-$pythonVersion-windows-x86_64-none" $py
Get-ChildItem $py -Recurse -Filter EXTERNALLY-MANAGED | Remove-Item
foreach ($unused in 'include', 'libs', 'tcl', 'Scripts', 'Lib\test', 'Lib\idlelib', 'Lib\tkinter', 'Lib\turtledemo', 'Lib\ensurepip', 'Lib\site-packages\pip') {
    if (Test-Path "$py\$unused") { Remove-Item "$py\$unused" -Recurse -Force }
}

uv export --project $root --frozen --no-dev --no-emit-project --output-file "$build\requirements.txt" --quiet
uv pip install --python "$py\python.exe" --require-hashes -r "$build\requirements.txt"
uv build --project $root --wheel --out-dir "$build\wheel" $root
uv pip install --python "$py\python.exe" --no-deps (Get-ChildItem "$build\wheel\*.whl").FullName

# Makes every process started from this folder ignore PYTHONPATH and packages from other Pythons.
Set-Content "$py\python312._pth" "Lib`nDLLs`nLib\site-packages`nimport site" -Encoding ascii
& "$py\python.exe" -m compileall -q "$py\Lib"
& "$py\python.exe" -c "from PIL import Image, ImageDraw; i = Image.new('RGBA', (256, 256)); ImageDraw.Draw(i).ellipse((20, 20, 236, 236), fill=(59, 130, 246), outline=(42, 94, 177), width=16); i.save(r'$app\wincua.ico', sizes=[(s, s) for s in (16, 24, 32, 48, 256)])"

$inno = Join-Path $root 'build\inno'
if (-not (Test-Path "$inno\ISCC.exe")) {
    $setup = Join-Path $build 'inno.exe'
    Invoke-WebRequest "https://github.com/jrsoftware/issrc/releases/download/is-$($innoVersion.Replace('.', '_'))/innosetup-$innoVersion-x64.exe" -OutFile $setup
    if ((Get-FileHash $setup).Hash -ne $innoHash) { throw 'Inno Setup download does not match its expected hash' }
    Start-Process $setup -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/CURRENTUSER', '/PORTABLE=1', "/DIR=`"$inno`"" -Wait
}
$version = & "$py\python.exe" -c "import importlib.metadata as m; print(m.version('wincua'))"
& "$inno\ISCC.exe" /Qp "/DAppVersion=$version" "/DSourceDir=$app" "/DOutputDir=$root\dist" "$PSScriptRoot\wincua.iss"
Get-Item "$root\dist\wincua-setup-x64.exe" | Select-Object FullName, @{ n = 'MB'; e = { [math]::Round($_.Length / 1MB, 1) } }
