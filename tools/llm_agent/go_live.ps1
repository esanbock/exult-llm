<#
go_live.ps1 - Windows version of go_live.sh: start Exult with the in-engine
A/V feed and mux it into a local HLS stream (and optionally Twitch).

  1) Exult writes raw RGB24 frames and s16le PCM to two Windows named pipes
     (\\.\pipe\exult_video and \\.\pipe\exult_audio), the Windows stand-in
     for the FIFOs used on Linux.
  2) ffmpeg reads both pipes, draws the agent's reasoning overlay, encodes
     H.264/AAC and writes HLS segments served by a small Python HTTP server.

Watch in VLC:  http://<this-host>:8090/stream.m3u8
Then start the agent in another window (it finds the running Exult):
  launch_driver.bat [model]

Usage (from anywhere):
  powershell -ExecutionPolicy Bypass -File tools\llm_agent\go_live.ps1
    [-Twitch] [-NewGame] [-Headless] [-Fps 10] [-Port 8090]

-Twitch reads TWITCH_STREAM_KEY (and optional TWITCH_OAUTH/NICK/CHANNEL for
the chat bridge) from tools\llm_agent\twitch.env. Without it the stream is
local only. Needs ffmpeg and python on PATH.
#>
[CmdletBinding()]
param(
    [switch]$Twitch,
    [switch]$NewGame,
    [switch]$Headless,
    [int]$Fps = 10,
    [int]$Port = 8090,
    [int]$OverlayFontSize = 20    # = driver.py
)
$ErrorActionPreference = 'Stop'

$AgentDir = $PSScriptRoot
$Repo     = (Resolve-Path (Join-Path $AgentDir '..\..')).Path
Set-Location $Repo

$Exe = @('Exult.exe', 'exult.exe') | ForEach-Object { Join-Path $Repo $_ } |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $Exe) { throw "Exult.exe not found in $Repo - build it first (README.windows)." }
foreach ($tool in 'ffmpeg', 'python') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "$tool not found on PATH."
    }
}

$Tmp       = Join-Path $env:TEMP 'exult_llm'
New-Item -ItemType Directory -Force -Path $Tmp | Out-Null
$VideoPipe = '\\.\pipe\exult_video'
$AudioPipe = '\\.\pipe\exult_audio'
$Overlay   = Join-Path $env:TEMP 'exult_overlay.txt'    # = driver.py default on Windows
$ExultOut  = Join-Path $Tmp 'exult_stdout.log'
$ExultErr  = Join-Path $Tmp 'exult_stream.log'
$HlsDir    = Join-Path $Tmp 'hls'
$Font      = Join-Path $env:WINDIR 'Fonts\arial.ttf'
$Spacing   = [Math]::Max(2, [int][Math]::Floor($OverlayFontSize / 4))

# Twitch settings (KEY=value lines, '#' comments, optional 'export ').
$tw = @{}
if ($Twitch) {
    $envFile = Join-Path $AgentDir 'twitch.env'
    if (-not (Test-Path $envFile)) { throw "-Twitch given but $envFile is missing." }
    foreach ($line in Get-Content $envFile) {
        if ($line -match '^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$') {
            $tw[$Matches[1]] = $Matches[2].Trim('"').Trim("'")
        }
    }
    if (-not $tw['TWITCH_STREAM_KEY']) { throw 'TWITCH_STREAM_KEY missing from twitch.env.' }
}
$Ingest = if ($tw['TWITCH_INGEST']) { $tw['TWITCH_INGEST'] } else { 'rtmps://live.twitch.tv/app' }

Write-Host "[go_live] repo=$Repo"
Set-Content -Path $Overlay -Value "Exult LLM agent`nwaiting for the agent..." -NoNewline

# --- 1) Exult ---------------------------------------------------------------
$exArgs = @('--bg', '--nomenu', '--llmagent',
            '--llmstream', $VideoPipe, '--llmstream-fps', "$Fps",
            '--llmaudio', $AudioPipe)
if ($NewGame) {
    $exArgs += '--newgame'
    $mem = Join-Path $AgentDir 'agent_memory.json'
    if (Test-Path $mem) {
        $arch = Join-Path $AgentDir ("agent_memory.before-newgame.{0}.json" -f [DateTimeOffset]::Now.ToUnixTimeSeconds())
        Move-Item $mem $arch
        Write-Host "[go_live] NEW GAME: archived agent memory -> $arch"
    }
} else {
    Write-Host '[go_live] resuming the saved game (-NewGame to start over)'
}
if ($Headless) { $env:SDL_VIDEODRIVER = 'dummy'; $env:SDL_AUDIODRIVER = 'dummy' }
$exult = Start-Process -FilePath $Exe -ArgumentList $exArgs -WorkingDirectory $Repo `
    -RedirectStandardOutput $ExultOut -RedirectStandardError $ExultErr -PassThru
if ($Headless) { Remove-Item Env:SDL_VIDEODRIVER, Env:SDL_AUDIODRIVER }
Write-Host "[go_live] exult pid $($exult.Id); waiting for the first frame..."

# Exult logs the frame size once the game loop runs ("first frame WxH").
$W = 0; $H = 0
for ($i = 0; $i -lt 120 -and -not $exult.HasExited; $i++) {
    Start-Sleep -Seconds 1
    $m = Select-String -Path $ExultErr -Pattern 'LLM stream: first frame (\d+)x(\d+)' -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($m) { $W = [int]$m.Matches[0].Groups[1].Value; $H = [int]$m.Matches[0].Groups[2].Value; break }
}
if ($exult.HasExited -or $W -eq 0) {
    Write-Host "[go_live] ERROR: no video from Exult; see $ExultErr"
    if (Test-Path $ExultErr) { Get-Content $ExultErr -Tail 10 }
    if (-not $exult.HasExited) { Stop-Process -Id $exult.Id -Force }
    exit 1
}
Write-Host "[go_live] exult up, frames ${W}x${H}."
# From here on, native tools write progress to stderr; in Windows PowerShell
# 5.1 that would become a terminating error under 'Stop'.
$ErrorActionPreference = 'Continue'

# Opening theme, once (a looping track blocks the game's own music).
# MUSIC_LOOP=1 loops it, same as go_live.sh.
$loop = if ($env:MUSIC_LOOP -eq '1') { 1 } else { 0 }
for ($i = 0; $i -lt 5; $i++) {
    $r = & python -c "import sys; sys.path.insert(0, r'$AgentDir'); import json, play; print(json.dumps(play.send({'cmd':'act','action':{'type':'play_music','track':9,'repeat':$loop}})))" 2>$null
    if ("$r" -match 'ok') { Write-Host "[go_live] music started (track 9, loop=$loop)"; break }
    Start-Sleep -Seconds 1
}

# --- 2) HLS server + optional chat bridge ------------------------------------
if (Test-Path $HlsDir) { Remove-Item -Recurse -Force $HlsDir }
New-Item -ItemType Directory -Path $HlsDir | Out-Null
$httpd = Start-Process -FilePath python -ArgumentList @('-m', 'http.server', "$Port", '--directory', $HlsDir, '--bind', '0.0.0.0') `
    -RedirectStandardOutput (Join-Path $Tmp 'hls_http.log') -RedirectStandardError (Join-Path $Tmp 'hls_http.err.log') `
    -WindowStyle Hidden -PassThru
Write-Host "[go_live] HLS -> http://0.0.0.0:$Port/stream.m3u8   (Ctrl-C to stop)"

$bridge = $null
if ($Twitch -and $tw['TWITCH_OAUTH'] -and $tw['TWITCH_NICK'] -and $tw['TWITCH_CHANNEL']) {
    foreach ($k in 'TWITCH_OAUTH', 'TWITCH_NICK', 'TWITCH_CHANNEL') { Set-Item "Env:$k" $tw[$k] }
    $bridge = Start-Process -FilePath python -ArgumentList @((Join-Path $AgentDir 'twitch_bridge.py')) `
        -WorkingDirectory $AgentDir -RedirectStandardOutput (Join-Path $Tmp 'twitch_bridge.log') `
        -RedirectStandardError (Join-Path $Tmp 'twitch_bridge.err.log') -WindowStyle Hidden -PassThru
    Write-Host "[go_live] Twitch chat: bridge running; joined #$($tw['TWITCH_CHANNEL'])"
}

# --- 3) A/V mux --------------------------------------------------------------
# ffmpeg filter args: forward slashes, and ':' escaped (C\:/Windows/...).
function FfPath([string]$p) { ($p -replace '\\', '/') -replace ':', '\:' }
# Drawn at twice the size: Twitch blows a small picture up, and the text with
# it, large and blurred. driver.py wraps to this strip (1024x256 below 1024x768).
$W2 = $W * 2; $H2 = $H * 2
$padH = $H2 + 256
$vf = "scale=${W2}:${H2}:flags=neighbor,pad=${W2}:${padH}:0:0:color=black," +
      "drawtext=fontfile='$(FfPath $Font)':textfile='$(FfPath $Overlay)':reload=1:" +
      "fontcolor=white:fontsize=${OverlayFontSize}:line_spacing=${Spacing}:x=12:y=$($H2 + 10):" +
      "box=1:boxcolor=black@0.6:boxborderw=8,format=yuv420p"
# The tee muxer splits its options on ':', which a C:/... path would break, so
# ffmpeg runs inside $HlsDir and writes relative names. append_list keeps the
# segment numbers going when the mux restarts, so players don't freeze.
$hlsOut = '[f=hls:use_fifo=0:hls_time=2:hls_list_size=15:hls_flags=delete_segments+omit_endlist+append_list:hls_segment_filename=seg%05d.ts]stream.m3u8'
if ($Twitch) {
    Write-Host '[go_live] Twitch: LIVE'
    $teeOut = "$hlsOut|[f=flv:onfail=ignore]$Ingest/$($tw['TWITCH_STREAM_KEY'])"
} else {
    Write-Host '[go_live] Twitch: OFF (use -Twitch to go live)'
    $teeOut = $hlsOut
}
$ffArgs = @('-hide_banner', '-loglevel', 'warning',
    '-f', 'rawvideo', '-pixel_format', 'rgb24', '-video_size', "${W}x${H}", '-framerate', "$Fps", '-i', $VideoPipe,
    '-f', 's16le', '-ar', '48000', '-ac', '2', '-i', $AudioPipe,
    '-vf', $vf,
    '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '4', '-pix_fmt', 'yuv420p', '-g', "$($Fps * 2)", '-r', "$Fps",
    '-b:v', '2000k', '-maxrate', '2000k', '-bufsize', '4000k',
    '-c:a', 'aac', '-b:a', '128k', '-ar', '48000', '-ac', '2',
    # Exit (and get restarted) if Exult drops a stalled video reader, instead
    # of carrying on with audio only.
    '-shortest',
    # Twitch gets its own buffered thread that reconnects by itself. Otherwise a
    # slow connect blocks ffmpeg long enough for Exult to drop the video pipe.
    '-use_fifo', '1', '-fifo_options',
    'queue_size=1000:drop_pkts_on_overflow=1:attempt_recovery=1:recover_any_error=1:recovery_wait_time=2:restart_with_keyframe=1',
    '-f', 'tee', '-map', '0:v', '-map', '1:a', $teeOut)

Push-Location $HlsDir
try {
    while (-not $exult.HasExited) {
        # Call operator passes each array element as its own argument, so the
        # filter string's quotes and the tee spec survive intact.
        & ffmpeg @ffArgs 2>&1 | ForEach-Object {
            $line = "$_"
            if ($tw['TWITCH_STREAM_KEY']) { $line = $line.Replace($tw['TWITCH_STREAM_KEY'], '<key>') }
            Write-Host $line
        }
        if ($exult.HasExited) { break }
        Write-Host '[go_live] mux exited; restarting in 1s...'
        Start-Sleep -Seconds 1
    }
    Write-Host '[go_live] exult exited; stopping.'
} finally {
    Pop-Location
    foreach ($p in @($httpd, $bridge)) {
        if ($p -and -not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
    }
    if (-not $exult.HasExited) {
        Write-Host '[go_live] Exult is still running (stop the agent first so it saves, then close Exult).'
    }
}
