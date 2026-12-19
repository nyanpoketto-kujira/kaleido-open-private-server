# Kaleido Open Private Server (KOPS) - Windows one-command installer.
#   irm https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.ps1 | iex
# Interactive, bilingual (Indonesia / English). Safe to re-run (idempotent):
# existing config and player.db are never overwritten.
#
# Non-interactive mode (automation), via environment variables:
#   $env:KALEIDO_YES=1; $env:KALEIDO_LANG='en'; $env:KALEIDO_SERVER_NAME='...'
#   KALEIDO_PUBLIC_HOST, KALEIDO_GAME_PORT, KALEIDO_API_PORT,
#   KALEIDO_ADMIN_PORT, KALEIDO_LINK=yes|no,
#   KALEIDO_LINK_MODE=active|passive, KALEIDO_LINK_NODE=host:port,
#   KALEIDO_LINK_PORT, KALEIDO_INSTALL_DIR, KALEIDO_RESOURCE_URL,
#   KALEIDO_DATA_URL, KALEIDO_SKIP_DATA=1, KALEIDO_REPO_URL,
#   KALEIDO_DRY_RUN=1 (plan only), KALEIDO_FORCE_CONFIG=1,
#   KALEIDO_AUTOSTART=yes|no (Scheduled Task at logon, default yes),
#   KALEIDO_NO_START=1 (install only, do not start the server)
$ErrorActionPreference = 'Stop'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}

$RepoUrl = if ($env:KALEIDO_REPO_URL) { $env:KALEIDO_REPO_URL } else { 'https://github.com/nyanpoketto-kujira/kaleido-open-private-server.git' }
$DefaultResourceUrl = 'http://nyanpo.my.id:30035/Resources'
$DefaultLinkNode = 'nyanpo.my.id:11000'
# Game data (resources/data + swirlnoisetexture) is not in the repo
# (gitignored). Official upstream source: resources.zip from byzp/of-ps.
$DefaultDataUrl = 'https://github.com/byzp/of-ps/releases/download/v4.0/resources.zip'
$DataUrl = if ($env:KALEIDO_DATA_URL) { $env:KALEIDO_DATA_URL } else { $DefaultDataUrl }
$SkipData = ($env:KALEIDO_SKIP_DATA -eq '1')
$DryRun = ($env:KALEIDO_DRY_RUN -eq '1')
$AssumeYes = ($env:KALEIDO_YES -eq '1')
$ForceConfig = ($env:KALEIDO_FORCE_CONFIG -eq '1')
$NoStart = ($env:KALEIDO_NO_START -eq '1')

# --- language / bahasa -------------------------------------------------------
$script:Lang = $env:KALEIDO_LANG
if (-not $script:Lang) {
    if (-not $AssumeYes) {
        Write-Host 'Kaleido Open Private Server'
        Write-Host '  1) Bahasa Indonesia'
        Write-Host '  2) English'
        $choice = Read-Host 'Pilih bahasa / Choose language [1]'
        if ($choice -match '^(2|en|english)$') { $script:Lang = 'en' } else { $script:Lang = 'id' }
    } else { $script:Lang = 'id' }
}
if ($script:Lang -notin @('id', 'en')) { Write-Error 'KALEIDO_LANG must be id or en'; exit 2 }

function T([string]$Id, [string]$En) { if ($script:Lang -eq 'id') { $Id } else { $En } }
function Say([string]$Msg) { Write-Host $Msg }
function Die([string]$Msg) { Write-Host $Msg -ForegroundColor Red; exit 1 }

function Ask([string]$Current, [string]$PromptId, [string]$PromptEn, [string]$Default) {
    if ($Current) { return $Current }
    if ($AssumeYes) { return $Default }
    $ans = Read-Host ("{0} [{1}]" -f (T $PromptId $PromptEn), $Default)
    if (-not $ans) { return $Default }
    return $ans
}

Say ''
Say '== Kaleido Open Private Server (Windows) =='
Say (T 'Installer ini mengambil source dari GitHub, menyiapkan config + admin,' 'This installer fetches the source from GitHub, sets up config + admin,')
Say (T 'dan menjalankan server. Resource in-game tidak diunduh (redirect).' 'and starts the server. In-game resources are not downloaded (redirect).')
Say ''

# --- prerequisites: Python 3.11+ and git --------------------------------------
function Refresh-Path {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machine;$user"
}
function Find-Python {
    # Prefer the py launcher, then python/python3. Skip the Microsoft Store
    # stub in WindowsApps: it only opens the Store and cannot run code.
    $candidates = @()
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) { $candidates += , @($py.Source, '-3') }
    foreach ($name in @('python', 'python3')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notlike '*\WindowsApps\*') { $candidates += , @($cmd.Source) }
    }
    foreach ($cand in $candidates) {
        try {
            $exe = $cand[0]; $pre = @($cand | Select-Object -Skip 1)
            $ver = & $exe @pre -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver -match '^(\d+)\.(\d+)$') {
                if ([int]$Matches[1] -gt 3 -or ([int]$Matches[1] -eq 3 -and [int]$Matches[2] -ge 11)) {
                    return @{ Exe = $exe; Pre = $pre; Version = $ver }
                }
            }
        } catch {}
    }
    return $null
}
function Install-WithWinget([string]$Id, [string]$Label) {
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $winget) { return $false }
    Say (T "$Label tidak ditemukan - memasang lewat winget..." "$Label not found - installing via winget...")
    & winget install --id $Id --exact --silent --accept-package-agreements --accept-source-agreements
    Refresh-Path
    return ($LASTEXITCODE -eq 0)
}

$Python = Find-Python
if (-not $Python) {
    if (-not $DryRun) { [void](Install-WithWinget 'Python.Python.3.12' 'Python 3.11+'); $Python = Find-Python }
    if (-not $Python) {
        Die (T 'Python 3.11+ tidak ditemukan. Pasang dari https://www.python.org/downloads/ (centang "Add python.exe to PATH"), lalu jalankan installer lagi.' 'Python 3.11+ not found. Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then re-run the installer.')
    }
}
$git = Get-Command git -ErrorAction SilentlyContinue
if (-not $git -and -not $DryRun) {
    [void](Install-WithWinget 'Git.Git' 'git')
    $git = Get-Command git -ErrorAction SilentlyContinue
}
if (-not $git) {
    Die (T 'git tidak ditemukan. Pasang dari https://git-scm.com/download/win lalu jalankan installer lagi.' 'git not found. Install it from https://git-scm.com/download/win then re-run the installer.')
}
Say (T "Prasyarat OK: Python $($Python.Version), git." "Prerequisites OK: Python $($Python.Version), git.")

# --- questions / pertanyaan ----------------------------------------------------
$ServerName = Ask $env:KALEIDO_SERVER_NAME 'Nama server' 'Server name' 'Kaleido'

function Detect-PublicHost {
    if (-not $DryRun) {
        try {
            $ip = (Invoke-RestMethod -Uri 'https://api.ipify.org' -TimeoutSec 3).ToString().Trim()
            if ($ip -match '^\d+\.\d+\.\d+\.\d+$') { return $ip }
        } catch {}
    }
    try {
        $udp = New-Object Net.Sockets.UdpClient
        $udp.Connect('1.1.1.1', 80)
        $local = $udp.Client.LocalEndPoint.Address.ToString()
        $udp.Close()
        if ($local -and $local -notlike '127.*') { return $local }
    } catch {}
    return '127.0.0.1'
}
$publicDefault = if ($env:KALEIDO_PUBLIC_HOST) { $env:KALEIDO_PUBLIC_HOST } else { Detect-PublicHost }
$PublicHost = Ask $env:KALEIDO_PUBLIC_HOST 'Domain/IP publik server ini (yang dilihat launcher pemain)' 'Public domain/IP of this server (what players'' launchers see)' $publicDefault
if ($PublicHost -match '^(127\.|localhost|::1|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)') {
    Say (T "PERINGATAN: $PublicHost adalah alamat lokal/private. Launcher di HP/PC lain TIDAK akan bisa connect; isi domain/IP publik bila pemain dari luar LAN." "WARNING: $PublicHost is a local/private address. Launchers on other phones/PCs will NOT be able to connect; use a public domain/IP for players outside your LAN.")
}
$GamePort = Ask $env:KALEIDO_GAME_PORT 'Port game (TCP)' 'Game port (TCP)' '11033'
$ApiPort = Ask $env:KALEIDO_API_PORT 'Port API/dispatch (HTTP)' 'API/dispatch port (HTTP)' '21000'
$AdminPort = Ask $env:KALEIDO_ADMIN_PORT 'Port admin panel' 'Admin panel port' '21110'

Say ''
Say (T 'Interconnection menghubungkan server ini dengan server lain:' 'Interconnection connects this server with other servers:')
Say (T 'pemain dari server berbeda bisa bertemu di scene yang sama.' 'players from different servers can meet in the same scene.')
$Link = Ask $env:KALEIDO_LINK 'Buka Interconnection? yes/no' 'Open Interconnection? yes/no' 'yes'
if ($Link -match '^(y|yes|ya|true|1)$') { $Link = 'yes' } else { $Link = 'no' }
$LinkMode = ''; $LinkNode = ''; $LinkNodeHost = ''; $LinkNodePort = ''
$LinkPort = if ($env:KALEIDO_LINK_PORT) { $env:KALEIDO_LINK_PORT } else { '11000' }
if ($Link -eq 'yes') {
    Say ''
    Say (T 'Mode Interconnection:' 'Interconnection mode:')
    Say (T '  aktif  - alamat server ini diumumkan ke jaringan, server lain bisa' '  active  - this server address is announced to the network, other')
    Say (T '           menghubungi langsung. Perlu port UDP Interconnection' '           servers can connect directly. Needs the Interconnection')
    Say (T '           terbuka/ter-forward ke mesin ini.' '           UDP port open/forwarded to this machine.')
    Say (T '  pasif  - server ini yang menghubungi node, alamatnya tidak' '  passive - this server connects out to the node and its address is')
    Say (T '           diumumkan. Cocok untuk NAT/shared-IP atau bila port UDP' '           not announced. Best for NAT/shared-IP or when the UDP port')
    Say (T '           tidak bisa dibuka; tetap bisa ketemu pemain lain lewat' '           cannot be opened; you still meet other players through')
    Say (T '           node yang terhubung. (disarankan)' '           the connected node. (recommended)')
    while ($true) {
        $m = Ask $env:KALEIDO_LINK_MODE 'Mode aktif atau pasif? active/passive' 'Active or passive mode? active/passive' 'passive'
        if ($m -match '^(aktif|active|a)$') { $LinkMode = 'active'; break }
        if ($m -match '^(pasif|passive|p)$') { $LinkMode = 'passive'; break }
        if ($AssumeYes) { Die (T "KALEIDO_LINK_MODE harus active atau passive: $m" "KALEIDO_LINK_MODE must be active or passive: $m") }
        Say (T 'Jawab active atau passive ya.' 'Please answer active or passive.')
        $env:KALEIDO_LINK_MODE = $null
    }
    while ($true) {
        $n = Ask $env:KALEIDO_LINK_NODE 'URL node Interconnection (host:port)' 'Interconnection node URL (host:port)' $DefaultLinkNode
        $n = $n -replace '^udp://', '' -replace '/$', ''
        if ($n -match '^([A-Za-z0-9._-]+):(\d+)$' -and [int]$Matches[2] -ge 1 -and [int]$Matches[2] -le 65535) {
            $LinkNodeHost = $Matches[1]; $LinkNodePort = $Matches[2]
            $LinkNode = "$LinkNodeHost`:$LinkNodePort"; break
        }
        if ($AssumeYes) { Die (T "URL node tidak valid (harus host:port): $n" "Invalid node URL (must be host:port): $n") }
        Say (T 'URL node harus host:port, contoh nyanpo.my.id:11000.' 'Node URL must be host:port, e.g. nyanpo.my.id:11000.')
        $env:KALEIDO_LINK_NODE = $null
    }
    $LinkPort = Ask $env:KALEIDO_LINK_PORT 'Port UDP Interconnection di mesin ini' 'Interconnection UDP port on this machine' '11000'
}
$InstallDir = Ask $env:KALEIDO_INSTALL_DIR 'Folder instalasi' 'Install folder' (Join-Path $HOME 'kaleido-server')
$ResourceUrl = Ask $env:KALEIDO_RESOURCE_URL 'URL resource in-game (redirect, kosongkan = server Kaleido)' 'In-game resource URL (redirect, empty = Kaleido server)' $DefaultResourceUrl
if (-not $ResourceUrl) { $ResourceUrl = $DefaultResourceUrl }
$Autostart = Ask $env:KALEIDO_AUTOSTART 'Jalankan otomatis saat login Windows? yes/no' 'Start automatically at Windows logon? yes/no' 'yes'
if ($Autostart -match '^(y|yes|ya|true|1)$') { $Autostart = 'yes' } else { $Autostart = 'no' }

# --- port validation ------------------------------------------------------------
function Check-Port([string]$Name, [string]$Value, [bool]$Udp) {
    if ($Value -notmatch '^\d+$' -or [int]$Value -lt 1024 -or [int]$Value -gt 65535) {
        Die (T "Port $Name harus 1024-65535: $Value" "$Name port must be 1024-65535: $Value")
    }
    if ($DryRun) { return }
    try {
        if ($Udp) {
            $u = New-Object Net.Sockets.UdpClient([int]$Value); $u.Close()
        } else {
            $l = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Any, [int]$Value)
            $l.Start(); $l.Stop()
        }
    } catch {
        Die (T "Port $Name ($Value) sudah dipakai proses lain. Pilih port lain." "$Name port ($Value) is already in use. Pick another port.")
    }
}
Check-Port 'game' $GamePort $false
Check-Port 'api' $ApiPort $false
Check-Port 'admin' $AdminPort $false
if ($GamePort -eq $ApiPort -or $GamePort -eq $AdminPort -or $ApiPort -eq $AdminPort) {
    Die (T 'Port game/API/admin harus berbeda.' 'Game/API/admin ports must differ.')
}
if ($Link -eq 'yes') { Check-Port 'UDP Interconnection' $LinkPort $true }

Say ''
Say (T 'Rencana:' 'Plan:')
Say "  Server         : $ServerName @ $PublicHost"
Say "  Ports          : game=$GamePort api=$ApiPort admin=$AdminPort"
if ($Link -eq 'yes') { Say "  Interconnection: yes ($LinkMode, node $LinkNode, UDP $LinkPort)" }
else { Say '  Interconnection: no' }
Say "  Folder         : $InstallDir"
Say "  Resource       : $ResourceUrl $(T '(redirect, tidak diunduh)' '(redirect, not downloaded)')"
Say "  Source         : $RepoUrl"
Say "  Autostart      : $Autostart $(T '(Scheduled Task saat login)' '(Scheduled Task at logon)')"
if ($DryRun) {
    Say ''
    Say (T 'Dry-run: tidak ada yang diubah.' 'Dry-run: nothing was changed.')
    exit 0
}

# --- clone / update from GitHub --------------------------------------------------
if (Test-Path (Join-Path $InstallDir '.git')) {
    Say (T 'Folder sudah ada - update dari GitHub (config & data tidak disentuh).' 'Folder exists - updating from GitHub (config & data untouched).')
    & git -C $InstallDir pull --ff-only
    if ($LASTEXITCODE -ne 0) { Say (T 'Pull gagal, lanjut dengan kode yang ada.' 'Pull failed, continuing with existing code.') }
} elseif ((Test-Path $InstallDir) -and (Get-ChildItem $InstallDir -Force | Select-Object -First 1)) {
    Die (T "$InstallDir sudah ada dan bukan repo git. Pilih folder lain." "$InstallDir exists and is not a git repo. Choose another folder.")
} else {
    Say (T 'Mengunduh source dari GitHub...' 'Downloading source from GitHub...')
    & git clone --depth 1 $RepoUrl $InstallDir
    if ($LASTEXITCODE -ne 0) { Die (T 'git clone gagal.' 'git clone failed.') }
}
Set-Location $InstallDir

# --- venv + dependencies -----------------------------------------------------------
$VenvPython = Join-Path $InstallDir 'venv\Scripts\python.exe'
if (-not (Test-Path $VenvPython)) {
    & $Python.Exe @($Python.Pre) -m venv (Join-Path $InstallDir 'venv')
    if ($LASTEXITCODE -ne 0) { Die (T 'Membuat venv gagal.' 'Creating the venv failed.') }
}
& $VenvPython -m pip install -q --upgrade pip
& $VenvPython -m pip install -q -r requirements-server.txt
if ($LASTEXITCODE -ne 0) { Die (T 'pip install dependensi gagal.' 'pip install of dependencies failed.') }
# setuptools: KCP build. httpx: tools/login_patch_test.py (TestClient).
& $VenvPython -m pip install -q setuptools wheel httpx

# --- proto: net_pb2.py is not in the repo (gitignored) -----------------------------
if (-not (Test-Path 'proto\net_pb2.py')) {
    Say (T 'Mengompilasi proto/net.proto -> proto/net_pb2.py ...' 'Compiling proto/net.proto -> proto/net_pb2.py ...')
    $protoc = Get-Command protoc -ErrorAction SilentlyContinue
    if ($protoc) {
        & protoc --proto_path=proto --python_out=proto proto/net.proto
        if ($LASTEXITCODE -ne 0) { Die (T 'protoc gagal mengompilasi proto/net.proto. Periksa versi protoc lalu jalankan installer lagi.' 'protoc failed to compile proto/net.proto. Check your protoc version and re-run the installer.') }
    } else {
        & $VenvPython -m pip install -q grpcio-tools
        if ($LASTEXITCODE -ne 0) { Die (T 'Tidak ada protoc dan grpcio-tools gagal dipasang. Pasang protoc lalu jalankan installer lagi.' 'No protoc and grpcio-tools failed to install. Install protoc and re-run the installer.') }
        & $VenvPython -m grpc_tools.protoc --proto_path=proto --python_out=proto proto/net.proto
        if ($LASTEXITCODE -ne 0) { Die (T 'Kompilasi net.proto via grpcio-tools gagal. Pasang protoc lalu jalankan installer lagi.' 'Compiling net.proto via grpcio-tools failed. Install protoc and re-run the installer.') }
    }
}
& $VenvPython -c 'from proto import net_pb2'
if ($LASTEXITCODE -ne 0) { Die (T 'proto/net_pb2.py ada tapi tidak bisa diimpor (versi protobuf tidak cocok?). Hapus proto\net_pb2.py lalu jalankan installer lagi.' 'proto/net_pb2.py exists but cannot be imported (protobuf version mismatch?). Delete proto\net_pb2.py and re-run the installer.') }
Say (T 'Proto OK: proto/net_pb2.py bisa diimpor.' 'Proto OK: proto/net_pb2.py imports.')

# --- game data: resources/data + swirlnoisetexture ---------------------------------
function Test-DataReady {
    $data = Get-ChildItem 'resources\data\*.json' -ErrorAction SilentlyContinue | Select-Object -First 1
    $tex = Get-ChildItem 'resources\swirlnoisetexture' -ErrorAction SilentlyContinue | Select-Object -First 1
    return [bool]($data -and $tex)
}
$DataReady = $false
if (Test-DataReady) {
    $DataReady = $true
    Say (T 'Data game OK: resources/data + swirlnoisetexture sudah ada.' 'Game data OK: resources/data + swirlnoisetexture present.')
} elseif ($SkipData) {
    Say (T 'KALEIDO_SKIP_DATA=1: data game tidak diunduh.' 'KALEIDO_SKIP_DATA=1: game data not downloaded.')
} else {
    Say (T "Mengunduh data game dari $DataUrl ..." "Downloading game data from $DataUrl ...")
    $env:KALEIDO_DATA_URL_TMP = $DataUrl
    $extract = @'
import io, os, pathlib, urllib.request, zipfile
url = os.environ["KALEIDO_DATA_URL_TMP"]
req = urllib.request.Request(url, headers={"User-Agent": "kaleido-installer"})
data = urllib.request.urlopen(req, timeout=120).read()
zf = zipfile.ZipFile(io.BytesIO(data))
root = pathlib.Path("resources").resolve()
for name in zf.namelist():
    if name.endswith("/"):
        continue
    if name == "client_versions.json" and (root / name).exists():
        continue
    dest = (root / name).resolve()
    if root not in dest.parents:
        raise SystemExit("unsafe path in zip: " + name)
    if dest.exists():
        continue
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(zf.read(name))
print("game data extracted")
'@
    $extract | & $VenvPython -
    if ($LASTEXITCODE -eq 0 -and (Test-DataReady)) { $DataReady = $true }
    else { Say (T 'Unduhan data game gagal.' 'Game data download failed.') }
}
if (-not $DataReady) {
    Say ''
    Say (T 'DATA GAME BELUM ADA: resources/data/*.json dan/atau resources/swirlnoisetexture kosong.' 'GAME DATA MISSING: resources/data/*.json and/or resources/swirlnoisetexture is empty.')
    Say (T 'Server TIDAK akan bisa jalan tanpa data ini (crash FileNotFoundError).' 'The server will NOT run without this data (FileNotFoundError crash).')
    Say (T "Unduh resources.zip dari $DefaultDataUrl" "Download resources.zip from $DefaultDataUrl")
    Say (T "lalu ekstrak ke $InstallDir\resources\ sehingga ada resources\data\ dan resources\swirlnoisetexture\," "and extract it into $InstallDir\resources\ so resources\data\ and resources\swirlnoisetexture\ exist,")
    Say (T 'kemudian jalankan installer ini lagi (aman diulang).' 'then re-run this installer (safe to repeat).')
}

# --- KCP (Interconnection) ----------------------------------------------------------
# Building the KCP extension on Windows needs the MSVC C++ compiler
# (Visual Studio Build Tools, "Desktop development with C++" workload).
# The result is reported plainly; without it Interconnection stays off.
$KcpStatus = T 'tidak dicek (Interconnection mati)' 'not checked (Interconnection off)'
if ($Link -eq 'yes') {
    & $VenvPython -c 'from utils.kcp import _kcp' 2>$null
    if ($LASTEXITCODE -eq 0) {
        $KcpStatus = T 'OK (sudah terbangun)' 'OK (already built)'
    } else {
        Say (T 'Membangun modul KCP untuk Interconnection ...' 'Building the KCP module for Interconnection ...')
        $buildLog = Join-Path $env:TEMP 'kaleido-kcp-build.log'
        & $VenvPython utils/kcp/setup.py build_ext --inplace *> $buildLog
        $built = ($LASTEXITCODE -eq 0)
        if ($built) {
            & $VenvPython -c 'from utils.kcp import _kcp' 2>$null
            $built = ($LASTEXITCODE -eq 0)
        }
        if ($built) {
            $KcpStatus = T 'OK (baru dibangun)' 'OK (just built)'
        } else {
            $KcpStatus = T 'GAGAL dibangun - Interconnection TIDAK akan jalan. Pasang Visual Studio Build Tools (workload "Desktop development with C++"): winget install Microsoft.VisualStudio.2022.BuildTools --override "--add Microsoft.VisualStudio.Workload.VCTools --includeRecommended" lalu jalankan installer lagi. Log:' 'BUILD FAILED - Interconnection will NOT work. Install Visual Studio Build Tools ("Desktop development with C++" workload): winget install Microsoft.VisualStudio.2022.BuildTools --override "--add Microsoft.VisualStudio.Workload.VCTools --includeRecommended" then re-run the installer. Log:'
            $KcpStatus = "$KcpStatus $buildLog"
            Get-Content $buildLog -Tail 15 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_ }
        }
    }
    Say "KCP: $KcpStatus"
}

# --- config ---------------------------------------------------------------------------
$Marker = '.kaleido-installed'
$ConfigKept = $false
if ((Test-Path $Marker) -and -not $ForceConfig) {
    $ConfigKept = $true
    Say (T 'Config yang ada dipertahankan (set KALEIDO_FORCE_CONFIG=1 untuk menulis ulang).' 'Existing config kept (set KALEIDO_FORCE_CONFIG=1 to rewrite).')
} else {
    $stamp = Get-Date -Format 'yyyyMMddHHmmss'
    Copy-Item 'config.py' "config.py.bak-$stamp" -ErrorAction SilentlyContinue
    $env:K_SERVER_NAME = $ServerName; $env:K_PUBLIC_HOST = $PublicHost
    $env:K_GAME_PORT = $GamePort; $env:K_API_PORT = $ApiPort
    $env:K_LINK = $Link; $env:K_LINK_MODE = $LinkMode
    $env:K_LINK_NODE_HOST = $LinkNodeHost; $env:K_LINK_NODE_PORT = $LinkNodePort
    $env:K_LINK_PORT = $LinkPort; $env:K_RESOURCE_URL = $ResourceUrl
    $rewrite = @'
import os, re
src = open("config.py", encoding="utf-8").read()
def set_key(text, key, value_repr):
    pat = re.compile(r"^(\s*)" + key + r"\s*=.*$", re.M)
    if pat.search(text):
        return pat.sub(lambda m: f"{m.group(1)}{key} = {value_repr}", text, count=1)
    return text
link = os.environ["K_LINK"] == "yes"
src = set_key(src, "HTTP_PORT", os.environ["K_API_PORT"])
src = set_key(src, "GAME_SERVER_PORT", os.environ["K_GAME_PORT"])
src = set_key(src, "GAME_SERVER_GADGET_PORT", os.environ["K_GAME_PORT"])
src = set_key(src, "GAME_SERVER_GADGET_IP", repr(os.environ["K_PUBLIC_HOST"]))
src = set_key(src, "SERVER_NAME", repr(os.environ["K_SERVER_NAME"]))
src = set_key(src, "LINK_OTHER_SERVER", "True" if link else "False")
link_port = int(os.environ["K_LINK_PORT"])
active = link and os.environ.get("K_LINK_MODE") == "active"
src = set_key(src, "LINK_LISTEN", repr(("0.0.0.0", link_port)))
src = set_key(src, "SELF_ADDR", repr((os.environ["K_PUBLIC_HOST"] if active else "0.0.0.0", link_port)))
src = set_key(src, "SELF_ADDR_IS_PUBLIC", "True" if active else "False")
if link:
    pool = "[(%r, %d)]" % (os.environ["K_LINK_NODE_HOST"], int(os.environ["K_LINK_NODE_PORT"]))
    pat = re.compile(r"^(\s*)LINK_POOL\s*=\s*\[.*?\]", re.M | re.S)
    if pat.search(src):
        src = pat.sub(lambda m: f"{m.group(1)}LINK_POOL = {pool}", src, count=1)
src = set_key(src, "RES_URL", repr(os.environ["K_RESOURCE_URL"]))
open("config.py", "w", encoding="utf-8").write(src)
print("config.py updated")
'@
    $rewrite | & $VenvPython -
    if ($LASTEXITCODE -ne 0) { Die (T 'Menulis config.py gagal.' 'Writing config.py failed.') }
    New-Item -ItemType File $Marker -Force | Out-Null
}

# --- initial admin ---------------------------------------------------------------------
# Web admin panel reads ~\.config\kaleido-admin.json (PBKDF2-HMAC-SHA256,
# 240000 iterations, 16-byte hex salt, initial_password field). The installer
# writes exactly that file so the printed password really logs in.
function Protect-File([string]$Path) {
    # Best effort: restrict to the current user, like chmod 600 on Linux.
    try {
        & icacls $Path /inheritance:r /grant:r "$($env:USERNAME):(F)" | Out-Null
    } catch {}
}
$AdminCfg = Join-Path $HOME '.config\kaleido-admin.json'
$env:K_ADMIN_CFG = $AdminCfg
$adminScript = @'
import hashlib, json, os, secrets, time
path = os.environ["K_ADMIN_CFG"]
try:
    cfg = json.load(open(path, encoding="utf-8"))
    if cfg.get("password_hash") and cfg.get("salt"):
        print(cfg.get("initial_password") or "")
        raise SystemExit
except SystemExit:
    raise
except Exception:
    pass
password = secrets.token_urlsafe(18)
salt = secrets.token_bytes(16)
cfg = {
    "password_hash": hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 240_000).hex(),
    "salt": salt.hex(),
    "iterations": 240_000,
    "initial_password": password,
    "created_at": int(time.time()),
}
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "w", encoding="utf-8") as f:
    f.write(json.dumps(cfg, indent=2) + "\n")
print(password)
'@
$AdminPass = ($adminScript | & $VenvPython - | Select-Object -Last 1)
Protect-File $AdminCfg
if ($AdminPass) {
    $AdminNote = T 'password awal panel admin WEB (/admin) - simpan sekarang, ganti setelah login pertama' 'initial WEB admin panel (/admin) password - save it now, change after first login'
} else {
    $AdminPass = T '(sudah diganti; pakai password admin web kamu yang sekarang)' '(already changed; use your current web admin password)'
    $AdminNote = '~\.config\kaleido-admin.json'
}
# Second, different admin: the local token panel uses a Bearer token in
# ~\.config\ofps-admin\token, NOT the password above.
$AdminTokenFile = Join-Path $HOME '.config\ofps-admin\token'
$AdminTokenNew = $false
if (-not (Test-Path $AdminTokenFile) -or (Get-Item $AdminTokenFile).Length -eq 0) {
    New-Item -ItemType Directory -Force (Split-Path $AdminTokenFile) | Out-Null
    $token = & $VenvPython -c 'import secrets; print(secrets.token_urlsafe(32))'
    Set-Content -Path $AdminTokenFile -Value $token -Encoding ascii
    Protect-File $AdminTokenFile
    $AdminTokenNew = $true
}

# --- start/stop scripts + autostart ------------------------------------------------------
# Windows has no systemd. The closest beginner-friendly equivalent:
# start-kaleido.ps1 / stop-kaleido.ps1 in the install folder (PID + log
# files), plus an optional Scheduled Task that runs the start script at
# logon (current user, no admin rights needed).
$StartScript = Join-Path $InstallDir 'start-kaleido.ps1'
$StopScript = Join-Path $InstallDir 'stop-kaleido.ps1'
$startBody = @"
# Start Kaleido Open Private Server. Generated by install.ps1.
`$ErrorActionPreference = 'Stop'
`$dir = Split-Path -Parent `$MyInvocation.MyCommand.Path
Set-Location `$dir
`$pidFile = Join-Path `$dir 'kaleido.pid'
if (Test-Path `$pidFile) {
    `$old = Get-Content `$pidFile -ErrorAction SilentlyContinue
    if (`$old -and (Get-Process -Id `$old -ErrorAction SilentlyContinue)) {
        Write-Host "Kaleido already running (PID `$old)."
        exit 0
    }
}
`$env:OF_ADMIN_PORT = '$AdminPort'
`$proc = Start-Process -FilePath (Join-Path `$dir 'venv\Scripts\python.exe') ``
    -ArgumentList 'main.py' -WorkingDirectory `$dir -WindowStyle Hidden ``
    -RedirectStandardOutput (Join-Path `$dir 'kaleido.log') ``
    -RedirectStandardError (Join-Path `$dir 'kaleido-error.log') -PassThru
Set-Content -Path `$pidFile -Value `$proc.Id
Write-Host "Kaleido started (PID `$(`$proc.Id)). Log: `$dir\kaleido.log"
"@
Set-Content -Path $StartScript -Value $startBody -Encoding ascii
$stopBody = @'
# Stop Kaleido Open Private Server. Generated by install.ps1.
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pidFile = Join-Path $dir 'kaleido.pid'
if (Test-Path $pidFile) {
    $serverPid = Get-Content $pidFile -ErrorAction SilentlyContinue
    if ($serverPid -and (Get-Process -Id $serverPid -ErrorAction SilentlyContinue)) {
        Stop-Process -Id $serverPid
        Write-Host "Kaleido stopped (PID $serverPid)."
    } else {
        Write-Host 'Kaleido is not running.'
    }
    Remove-Item $pidFile -ErrorAction SilentlyContinue
} else {
    Write-Host 'Kaleido is not running (no PID file).'
}
'@
Set-Content -Path $StopScript -Value $stopBody -Encoding ascii

$TaskName = 'Kaleido Open Private Server'
if (-not $DataReady) {
    Say (T 'Server TIDAK dijalankan karena data game belum ada (lihat di atas).' 'Server NOT started because game data is missing (see above).')
} else {
    if ($Autostart -eq 'yes') {
        try {
            $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$StartScript`""
            $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Force | Out-Null
            Say (T "Autostart terpasang: Scheduled Task '$TaskName' jalan saat login." "Autostart installed: Scheduled Task '$TaskName' runs at logon.")
        } catch {
            Say (T "Autostart gagal dipasang ($($_.Exception.Message)). Jalankan manual: powershell -File `"$StartScript`"" "Autostart could not be installed ($($_.Exception.Message)). Run manually: powershell -File `"$StartScript`"")
        }
    }
    if (-not $NoStart) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $StartScript
        Start-Sleep -Seconds 3
        $pidFile = Join-Path $InstallDir 'kaleido.pid'
        $serverPid = Get-Content $pidFile -ErrorAction SilentlyContinue
        if ($serverPid -and (Get-Process -Id $serverPid -ErrorAction SilentlyContinue)) {
            Say (T "Server jalan (PID $serverPid). Log: $InstallDir\kaleido.log" "Server is running (PID $serverPid). Log: $InstallDir\kaleido.log")
        } else {
            Say (T "Server belum jalan. Cek log: $InstallDir\kaleido-error.log" "Server is not running yet. Check the log: $InstallDir\kaleido-error.log")
        }
    }
    # Firewall: only possible with admin rights; otherwise print the commands.
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    $fwRules = @(
        @{ Name = 'Kaleido game'; Port = $GamePort; Proto = 'TCP' },
        @{ Name = 'Kaleido API'; Port = $ApiPort; Proto = 'TCP' }
    )
    if ($Link -eq 'yes' -and $LinkMode -eq 'active') {
        $fwRules += @{ Name = 'Kaleido Interconnection'; Port = $LinkPort; Proto = 'UDP' }
    }
    foreach ($rule in $fwRules) {
        if ($isAdmin) {
            try {
                if (-not (Get-NetFirewallRule -DisplayName $rule.Name -ErrorAction SilentlyContinue)) {
                    New-NetFirewallRule -DisplayName $rule.Name -Direction Inbound -Protocol $rule.Proto -LocalPort $rule.Port -Action Allow | Out-Null
                }
            } catch {}
        } else {
            Say (T "Firewall: buka $($rule.Proto) $($rule.Port) (perlu PowerShell admin): New-NetFirewallRule -DisplayName '$($rule.Name)' -Direction Inbound -Protocol $($rule.Proto) -LocalPort $($rule.Port) -Action Allow" "Firewall: open $($rule.Proto) $($rule.Port) (needs admin PowerShell): New-NetFirewallRule -DisplayName '$($rule.Name)' -Direction Inbound -Protocol $($rule.Proto) -LocalPort $($rule.Port) -Action Allow")
        }
    }
}

# --- summary --------------------------------------------------------------------------------
Say ''
if ($DataReady) { Say "== $(T 'Selesai' 'Done') ==" }
else { Say "== $(T 'BELUM SIAP - data game belum ada, server belum bisa jalan' 'NOT READY - game data missing, server cannot run yet') ==" }
if ($ConfigKept) {
    Say "  $(T 'Catatan: config lama dipertahankan, jawaban barusan tidak ditulis' 'Note: existing config was kept, the answers just given were not')"
    Say "  $(T 'ke config.py (set KALEIDO_FORCE_CONFIG=1 untuk menulis ulang).' 'written to config.py (set KALEIDO_FORCE_CONFIG=1 to rewrite).')"
}
Say "  Dispatch (launcher): http://$PublicHost`:$ApiPort"
Say "  Game gate          : $PublicHost`:$GamePort"
Say "  $(T 'Admin ada DUA, jangan tertukar:' 'There are TWO different admins, do not mix them up:')"
Say "  1) $(T 'Panel admin WEB' 'WEB admin panel')  : http://$PublicHost`:$ApiPort/admin"
Say "     $(T 'Password' 'Password')          : $AdminPass  ($AdminNote)"
Say "  2) $(T 'Panel admin TOKEN (lokal saja)' 'TOKEN admin panel (local only)') : http://127.0.0.1:$AdminPort/admin/"
Say "     $(T 'Buka alamat itu di browser PC ini.' 'Open that address in this PC''s browser.')"
if ($AdminTokenNew) {
    Say "     Token             : $(Get-Content $AdminTokenFile)  ($(T 'baru dibuat, simpan sekarang; file' 'newly created, save it now; file') ~\.config\ofps-admin\token)"
} else {
    Say "     Token             : $(T 'sudah ada, baca dari file' 'already exists, read it from') ~\.config\ofps-admin\token"
}
Say "     $(T 'Password web di atas TIDAK berlaku di panel token ini, dan sebaliknya.' 'The web password above does NOT work on this token panel, and vice versa.')"
if ($Link -eq 'yes') {
    Say "  KCP                : $KcpStatus"
    Say "  Interconnection    : $LinkMode, node $LinkNode, UDP $LinkPort"
    if ($LinkMode -eq 'active') {
        Say "    $(T "Mode aktif: pastikan UDP $LinkPort terbuka/ter-forward ke mesin ini," "Active mode: make sure UDP $LinkPort is open/forwarded to this machine,")"
        Say "    $(T 'supaya server lain bisa menghubungi langsung.' 'so other servers can connect directly.')"
    } else {
        Say "    $(T 'Mode pasif: tidak perlu membuka port UDP masuk; server ini' 'Passive mode: no inbound UDP port needed; this server connects')"
        Say "    $(T 'menghubungi node keluar. Pastikan UDP keluar tidak diblokir.' 'out to the node. Make sure outbound UDP is not blocked.')"
    }
}
Say "  Resource           : $ResourceUrl"
Say "    $(T 'Resource update in-game diarahkan ke resource server di atas sampai' 'In-game resource updates are redirected to the resource server above')"
Say "    $(T 'client bisa dimainkan; assets besar tidak diunduh ke mesin ini.' 'until the client is playable; large assets are not downloaded here.')"
Say "    $(T 'Ganti RES_URL di config.py bila hosting resource sendiri.' 'Change RES_URL in config.py if you host resources yourself.')"
Say "    $(T 'Patch update server berbeda: itu update tambahan sisi server dan' 'Server patch updates are different: those are extra server-side updates')"
Say "    $(T 'tanggung jawab operator server ini sendiri, bukan Kaleido.' 'and are this server operator''s own responsibility, not Kaleido''s.')"
Say "  $(T 'Start/stop manual' 'Manual start/stop') : powershell -File `"$StartScript`" / `"$StopScript`""
if ($DataReady) {
    Say "  $(T 'Langkah berikutnya: arahkan launcher ke dispatch di atas, login admin web, ganti password.' 'Next: point the launcher at the dispatch above, log in to the web admin, change the password.')"
} else {
    Say "  $(T 'Langkah berikutnya: lengkapi data game (lihat arahan di atas) lalu jalankan installer lagi.' 'Next: add the game data (see instructions above) and re-run the installer.')"
    exit 1
}
