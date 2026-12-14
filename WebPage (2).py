#!/usr/bin/env python3
# WebPage.py — responsive yt-dlp downloader for Termux
# Install: pkg install python ffmpeg && pip install -U flask yt-dlp
# Optional speed-up: pkg install aria2
# Run: python WebPage.py

from flask import Flask, request, jsonify, Response, render_template_string, send_file, abort
from werkzeug.utils import secure_filename
from threading import Thread, Lock
from queue import Queue, Empty
from pathlib import Path
from datetime import datetime
import os
import re
import time
import uuid
import json
import shutil
from urllib.parse import quote

try:
    import yt_dlp
except ImportError:
    raise SystemExit("Missing yt-dlp. Run: pip install -U yt-dlp")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

MUSIC_DIR = Path("/storage/emulated/0/Music")
VIDEO_DIR = Path("/storage/emulated/0/Movies")
MUSIC_DIR.mkdir(parents=True, exist_ok=True)
VIDEO_DIR.mkdir(parents=True, exist_ok=True)

jobs = {}
jobs_lock = Lock()
MAX_LOG_LINES = 250


def human_size(value):
    value = float(value or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TiB"


def safe_name(name):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(name or "download"))
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name[:120] or "download")


def add_log(job, line):
    line = str(line).strip()
    if not line:
        return
    with job["lock"]:
        job["logs"].append(line[-700:])
        job["logs"] = job["logs"][-MAX_LOG_LINES:]
        job["updated"] = time.time()


def update_job(job, **values):
    with job["lock"]:
        job.update(values)
        job["updated"] = time.time()


class YTDLPLogger:
    def __init__(self, job):
        self.job = job

    def debug(self, message):
        msg = str(message)
        # Keep useful yt-dlp stages; progress hooks provide the live transfer line.
        if any(tag in msg for tag in ("[ExtractAudio]", "[Merger]", "[Fixup", "[Metadata", "[Thumbnails")):
            add_log(self.job, msg)

    def warning(self, message):
        add_log(self.job, "[warning] " + str(message))

    def error(self, message):
        add_log(self.job, "[error] " + str(message))


def progress_hook(job, data):
    status = data.get("status")
    if status == "downloading":
        downloaded = data.get("downloaded_bytes") or 0
        total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
        percent = (downloaded / total * 100) if total else 0
        speed = data.get("speed") or 0
        eta = data.get("eta")
        line = (
            f"[download] {percent:5.1f}% of {human_size(total) if total else 'unknown size'} "
            f"at {human_size(speed)}/s" if speed else
            f"[download] {percent:5.1f}% of {human_size(total) if total else 'unknown size'}"
        )
        if eta is not None:
            line += f" ETA {int(eta)}s"
        update_job(job, percent=round(percent, 1), downloaded=human_size(downloaded),
                   total=human_size(total) if total else "Estimating…",
                   speed=human_size(speed) + "/s" if speed else "—",
                   eta=int(eta) if eta is not None else None,
                   stage="Downloading", status="running")
        add_log(job, line)
    elif status == "finished":
        update_job(job, percent=100, stage="Processing", speed="—", eta=None)
        add_log(job, "[download] 100% — Download finished; processing file…")


def postprocessor_hook(job, data):
    name = data.get("postprocessor", "PostProcessor")
    status = data.get("status", "")
    if status == "started":
        add_log(job, f"[{name}] started")
        update_job(job, stage=name)
    elif status == "processing":
        add_log(job, f"[{name}] processing")
    elif status == "finished":
        add_log(job, f"[{name}] finished")


def run_download(job_id, url, mode, quality):
    job = jobs[job_id]
    started = time.time()
    folder = MUSIC_DIR if mode == "music" else VIDEO_DIR
    kind = "music" if mode == "music" else "video"
    output = str(folder / "%(title).100s.%(ext)s")

    opts = {
        "outtmpl": output,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": False,
        "logger": YTDLPLogger(job),
        "progress_hooks": [lambda d: progress_hook(job, d)],
        "postprocessor_hooks": [lambda d: postprocessor_hook(job, d)],
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "continuedl": True,
        "overwrites": False,
    }

    if mode == "music":
        opts.update({
            "format": "bestaudio/best",
            "outtmpl": str(MUSIC_DIR / "%(title).80s.%(ext)s"),
            "writethumbnail": True,
            "addmetadata": True,
            "postprocessors": [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                 "preferredquality": "256"},
                {"key": "EmbedThumbnail"},
                {"key": "FFmpegMetadata"},
            ],
        })
    else:
        height = int(quality)
        opts.update({
            "format": f"bestvideo[height<={height}][ext=mp4][fps<=60]+bestaudio[ext=m4a]/mp4",
            "format_sort": ["vcodec:h264", "lang", "quality", "res", "fps", "hdr:12", "acodec:aac"],
            "merge_output_format": "mp4",
            "outtmpl": str(VIDEO_DIR / "%(title).80s.%(ext)s"),
        })

    # aria2c is optional. Use it when installed; otherwise yt-dlp's native downloader.
    if shutil.which("aria2c"):
        opts["external_downloader"] = "aria2c"
        opts["external_downloader_args"] = {"aria2c": ["-x", "8", "-s", "8", "-k", "1M"]}

    try:
        update_job(job, status="running", stage="Fetching information", started=started)
        add_log(job, "[info] Fetching media information…")
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = info.get("title") or "Downloaded file"

            # Prefer yt-dlp's final post-processed filepath. requested_downloads
            # can point to temporary video/audio streams that are removed after merge.
            final_path = None
            for key in ("filepath",):
                value = info.get(key)
                if value:
                    candidate = Path(value)
                    if candidate.is_file():
                        final_path = candidate
                        break

            # Check the prepared output filename and its MP4 merge result.
            if final_path is None:
                try:
                    prepared = Path(ydl.prepare_filename(info))
                    possible_names = [prepared]
                    if mode == "video":
                        possible_names.extend([
                            prepared.with_suffix(".mp4"),
                            prepared.with_suffix(".mkv"),
                        ])
                    for candidate in possible_names:
                        if candidate.is_file():
                            final_path = candidate
                            break
                except Exception:
                    pass

            # Last fallback: choose the newest completed media file created
            # during this job, never a .part/.ytdl temporary download.
            if final_path is None:
                media_exts = (".mp4", ".m4v", ".mkv", ".webm", ".mov") if mode == "video" else (".mp3", ".m4a", ".aac", ".opus", ".ogg", ".wav", ".flac")
                candidates = [
                    item for item in folder.iterdir()
                    if item.is_file()
                    and item.suffix.lower() in media_exts
                    and item.stat().st_mtime >= started - 2
                ]
                if candidates:
                    final_path = max(candidates, key=lambda item: item.stat().st_mtime)

            if final_path is None or not final_path.is_file():
                raise RuntimeError("Download finished, but the final media file could not be found. Check the yt-dlp log.")
            final_path = final_path.resolve()
            elapsed = time.time() - started
            size = final_path.stat().st_size
            update_job(job, status="completed", stage="Completed", percent=100,
                       filename=final_path.name, title=title, kind=kind,
                       file_size=human_size(size), elapsed=round(elapsed, 1),
                       average_speed=human_size(size / max(elapsed, 0.1)) + "/s",
                       file_url=f"/media/{kind}/{quote(final_path.name)}")
            add_log(job, f"[done] Saved: {final_path.name}")
            add_log(job, f"[done] Size: {human_size(size)} • Time: {elapsed:.1f}s")
    except Exception as exc:
        update_job(job, status="error", stage="Error", error=str(exc), eta=None)
        add_log(job, "[error] " + str(exc))


BASE_STYLE = """
:root{color-scheme:dark;--bg:#080e19;--panel:#111d2d;--panel2:#17263a;--line:#2b405b;--text:#eef5ff;--muted:#9db0c8;--blue:#428cff;--green:#20c58a;--gold:#f5c96b}
*{box-sizing:border-box}html{min-height:100%;-webkit-text-size-adjust:100%}
body{margin:0;min-height:100vh;padding:env(safe-area-inset-top) max(14px,env(safe-area-inset-right)) max(28px,env(safe-area-inset-bottom)) max(14px,env(safe-area-inset-left));font-family:system-ui,-apple-system,"Noto Sans Khmer",Arial,sans-serif;color:var(--text);background:radial-gradient(ellipse at 50% -10%,#1d385b 0,var(--bg) 58%);font-size:15px}
.wrap{width:min(100%,980px);margin:0 auto}.top{padding:25px 0 16px;text-align:center}.logo{display:inline-grid;place-items:center;width:54px;height:54px;border-radius:17px;background:linear-gradient(135deg,#388dff,#21c68c);font-size:27px;box-shadow:0 8px 28px #0005}
h1{font-size:clamp(23px,5vw,34px);margin:12px 0 4px;letter-spacing:-.5px}.sub{color:var(--muted);margin:0}
.panel{background:linear-gradient(145deg,#17283e,#101a29);border:1px solid var(--line);border-radius:21px;padding:clamp(16px,3.5vw,26px);box-shadow:0 18px 45px #0004;margin:14px 0}
label{display:block;font-weight:650;margin:0 0 8px}.field{margin:0 0 16px}
input,select{width:100%;min-height:51px;padding:12px 14px;border-radius:13px;border:1px solid #3b5371;background:#0b1523;color:var(--text);font:inherit;font-size:16px;outline:none}
input:focus,select:focus{border-color:#67a7ff;box-shadow:0 0 0 3px #428cff26}
.tabs{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:17px}.tab{border:1px solid var(--line);background:#0d1827;color:#bdcbe0;border-radius:13px;min-height:49px;font:inherit;font-weight:700;cursor:pointer}.tab.active{background:#163e63;border-color:#4c9cff;color:white}
.btn{display:inline-flex;align-items:center;justify-content:center;text-align:center;gap:8px;min-height:51px;padding:12px 17px;border:0;border-radius:13px;color:white;text-decoration:none;font:inherit;font-weight:750;cursor:pointer;touch-action:manipulation}
.primary{width:min(100%,420px);margin:0 auto;display:flex;background:linear-gradient(135deg,#348cff,#2160c7)}.green{background:linear-gradient(135deg,#1fbd85,#12835f)}.ghost{background:#20344e;border:1px solid #3b5472}.btn:disabled{opacity:.55;cursor:wait}
.hidden{display:none!important}.hint{font-size:13px;color:var(--muted);margin:7px 0 0}
.status-head{display:flex;justify-content:space-between;gap:10px;align-items:center;margin-bottom:13px}.pill{font-size:12px;font-weight:750;border-radius:30px;padding:6px 10px;background:#263b54;color:#d9e8fb}.pill.running{background:#173f68;color:#a8d2ff}.pill.completed{background:#124b3a;color:#8df0c8}.pill.error{background:#542a34;color:#ffc0c8}
.progress{height:13px;background:#081321;border:1px solid #2a405a;border-radius:20px;overflow:hidden}.bar{height:100%;width:0;background:linear-gradient(90deg,#318cff,#22d39a);border-radius:20px;transition:width .25s}
.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:9px;margin-top:14px}.metric{background:#0b1625;border:1px solid #263b55;border-radius:12px;padding:11px;min-width:0}.metric small{display:block;color:var(--muted);font-size:11px}.metric strong{display:block;font-size:14px;margin-top:4px;overflow-wrap:anywhere}
.log{background:#050b12;border:1px solid #263b55;border-radius:13px;padding:12px;max-height:260px;overflow:auto;text-align:left;font:12px/1.65 ui-monospace,SFMono-Regular,Consolas,monospace;color:#b9d3ef;white-space:pre-wrap;overflow-wrap:anywhere}.log .line{border-bottom:1px solid #ffffff0b;padding:2px 0}
.file-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,245px),1fr));gap:12px}.file{background:#0c1726;border:1px solid #2a4058;border-radius:15px;padding:14px;min-width:0}.file-name{font-weight:700;overflow-wrap:anywhere;margin-bottom:7px}.file-meta{color:var(--muted);font-size:12px;margin-bottom:12px}.actions{display:flex;justify-content:center;align-items:center;gap:8px}.actions .btn{flex:1;min-width:0;font-size:13px;min-height:43px;padding:8px}
.preview{display:block;width:100%;max-width:100%;height:auto;max-height:calc(100svh - 250px);min-height:150px;object-fit:contain;border-radius:13px;background:#000;margin:12px auto 0}.preview:fullscreen{width:100vw;height:100vh;max-height:100vh;object-fit:contain;border-radius:0}.media-box{width:100%;margin:12px auto 0;padding:12px;border:1px solid #36516e;border-radius:15px;background:#07111e}.result-actions{display:flex;justify-content:center;align-items:center;gap:10px;margin:14px auto 0}.result-actions .btn{min-width:min(100%,220px)}.empty{text-align:center;color:var(--muted);padding:24px}
footer{text-align:center;color:#71859e;font-size:12px;padding:15px}
@media(max-width:560px){.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.preview{max-height:calc(100svh - 230px)}.result-actions .btn{width:100%;max-width:320px}.top{padding-top:20px}.panel{border-radius:17px}.status-head{align-items:flex-start}}
@media(min-width:900px){body{padding-top:20px}.top{padding-top:30px}}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
"""

HOME = r"""<!doctype html><html lang="km"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#080e19"><title>WebPage • Media Downloader</title><style>""" + BASE_STYLE + r"""</style></head>
<body><main class="wrap"><header class="top"><div class="logo">⬇</div><h1>WebPage</h1><p class="sub">Media Downloader • Live progress • Music & Video</p></header>
<section class="panel">
<div class="tabs mode-tabs"><button class="tab active" id="musicTab" type="button" onclick="setMode('music')">Music / MP3</button><button class="tab" id="videoTab" type="button" onclick="setMode('video')">Video / MP4</button></div>
<form id="downloadForm"><input type="hidden" id="mode" value="music">
<div class="field"><label for="url">Media URL</label><input id="url" type="url" placeholder="https://…" required autocomplete="url"></div>
<div class="field" id="qualityField" hidden><label for="quality">🎞 Video quality</label><select id="quality"><option value="360">360p</option><option value="480">480p</option><option value="720" selected>720p</option><option value="1080">1080p</option></select></div>
<div class="submit-center"><button class="btn primary" id="startBtn" type="submit">Download MP3</button></div><p class="hint" id="modeHint">MP3 • 256 kbps • Embedded thumbnail and metadata</p>
</form></section>
<section class="panel" id="progressPanel" hidden>
<div class="status-head"><strong>Live download status</strong><span class="pill" id="statePill">Waiting</span></div>
<div class="progress"><div class="bar" id="bar"></div></div>
<div style="display:flex;justify-content:space-between;margin:8px 0 0;color:var(--muted);font-size:13px"><span id="stage">Ready</span><strong id="percent">0%</strong></div>
<div class="metrics">
<div class="metric"><small>⏱ Elapsed</small><strong id="elapsed">0:00</strong></div>
<div class="metric"><small>🚀 Speed</small><strong id="speed">—</strong></div>
<div class="metric"><small>📦 Downloaded</small><strong id="downloaded">—</strong></div>
<div class="metric"><small>⌛ ETA</small><strong id="eta">—</strong></div>
</div>
<h3 style="font-size:15px;margin:18px 0 9px">📟 Live log</h3><div class="log" id="logs">Waiting for download…</div>
<div id="result" hidden></div>
</section>
<section class="panel"><div class="status-head"><strong>📁 Download folders</strong><a class="btn ghost" href="/files/music" style="min-height:40px;padding:8px 12px;font-size:13px">Open files</a></div>
<div class="tabs"><a class="btn ghost" href="/files/music">🎵 Music folder</a><a class="btn ghost" href="/files/video">🎬 Video folder</a></div>
<p class="hint">The folder page shows only the selected type, with Preview and Download actions.</p></section>
<footer>WebPage • Responsive layout for phone, tablet and desktop</footer></main>
<script>
let currentJob=null, startedAt=0, timer=null, poller=null, logCount=0;
function setMode(mode){document.getElementById('mode').value=mode;document.getElementById('musicTab').classList.toggle('active',mode==='music');document.getElementById('videoTab').classList.toggle('active',mode==='video');document.getElementById('qualityField').hidden=mode!=='video';document.getElementById('startBtn').textContent=mode==='music'?'Download MP3':'Download Video';document.getElementById('modeHint').textContent=mode==='music'?'MP3 • 256 kbps • Embedded thumbnail and metadata':'MP4 • H.264 preferred • Up to 60 FPS';}
function fmtTime(s){s=Math.max(0,Math.floor(s||0));let h=Math.floor(s/3600),m=Math.floor((s%3600)/60),sec=s%60;return h?`${h}:${String(m).padStart(2,'0')}:${String(sec).padStart(2,'0')}`:`${m}:${String(sec).padStart(2,'0')}`;}
function showPanel(){document.getElementById('progressPanel').hidden=false;document.getElementById('result').hidden=true;document.getElementById('logs').textContent='Starting…';logCount=0;}
function appendLogs(lines){let box=document.getElementById('logs');for(let line of (lines||[])){let div=document.createElement('div');div.className='line';div.textContent=line;box.appendChild(div);logCount++;}while(box.children.length>250)box.removeChild(box.firstChild);box.scrollTop=box.scrollHeight;}
async function refresh(){if(!currentJob)return;try{let r=await fetch(`/api/status/${currentJob}`,{cache:'no-store'});if(!r.ok)return;let d=await r.json();document.getElementById('bar').style.width=(d.percent||0)+'%';document.getElementById('percent').textContent=(d.percent||0).toFixed(1)+'%';document.getElementById('stage').textContent=d.stage||'Working';document.getElementById('speed').textContent=d.speed||'—';document.getElementById('downloaded').textContent=d.downloaded||'—';document.getElementById('eta').textContent=d.eta==null?'—':fmtTime(d.eta);let pill=document.getElementById('statePill');pill.textContent=d.status.toUpperCase();pill.className='pill '+d.status;appendLogs(d.logs);if(d.status==='completed'){clearInterval(poller);clearInterval(timer);document.getElementById('elapsed').textContent=fmtTime(d.elapsed);let res=document.getElementById('result');res.hidden=false;const isVideo=d.kind==='video';const previewUrl=`/media/${d.kind}/${encodeURIComponent(d.filename)}`;res.innerHTML=`<div style="margin-top:17px;padding:16px;background:#103b31;border:1px solid #236b55;border-radius:15px;text-align:center"><b>Download completed</b><p style="margin:7px 0;color:#c8f5e3;overflow-wrap:anywhere">${escapeHtml(d.filename)}<br>${escapeHtml(d.file_size)} • ${escapeHtml(d.elapsed)}s • Avg ${escapeHtml(d.average_speed)}</p><div class="media-box">${isVideo?`<video class="preview" controls autoplay playsinline preload="metadata" src="${previewUrl}"></video>`:`<audio class="preview" controls autoplay preload="metadata" src="${previewUrl}"></audio>`}</div><div class="result-actions"><a class="btn green" href="${previewUrl}" download>Save file</a></div></div>`;}else if(d.status==='error'){clearInterval(poller);clearInterval(timer);let res=document.getElementById('result');res.hidden=false;res.innerHTML=`<p style="color:#ffabb6;overflow-wrap:anywhere">❌ ${escapeHtml(d.error||'Download failed')}</p>`;}}catch(e){}}
function escapeHtml(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
document.getElementById('downloadForm').addEventListener('submit',async e=>{e.preventDefault();let btn=document.getElementById('startBtn');btn.disabled=true;btn.textContent='Starting…';showPanel();try{let payload={url:document.getElementById('url').value.trim(),mode:document.getElementById('mode').value,quality:document.getElementById('quality').value};let r=await fetch('/api/download',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});let d=await r.json();if(!r.ok)throw new Error(d.error||'Could not start');currentJob=d.job_id;startedAt=Date.now();timer=setInterval(()=>document.getElementById('elapsed').textContent=fmtTime((Date.now()-startedAt)/1000),1000);poller=setInterval(refresh,650);refresh();}catch(err){document.getElementById('logs').textContent='[error] '+err.message;}finally{btn.disabled=false;setMode(document.getElementById('mode').value);}});
</script></body></html>"""

FILES = r"""<!doctype html><html lang="km"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>WebPage Files</title><style>""" + BASE_STYLE + r"""</style></head><body><main class="wrap"><header class="top"><div class="logo">📁</div><h1>{{ heading }}</h1><p class="sub">{{ folder }}</p></header>
<section class="panel"><div class="status-head"><strong>{{ count }} file(s)</strong><a href="/" class="btn ghost" style="min-height:40px;padding:8px 12px;font-size:13px">← Home</a></div>
<div class="tabs"><a class="btn {{ 'green' if kind=='music' else 'ghost' }}" href="/files/music">🎵 Music</a><a class="btn {{ 'green' if kind=='video' else 'ghost' }}" href="/files/video">🎬 Video</a></div>
{% if files %}<div class="file-grid">{% for f in files %}<article class="file"><div class="file-name">{{ f.name }}</div><div class="file-meta">{{ f.size }} • {{ f.modified }}</div><div class="actions"><a class="btn green" href="/preview/{{ kind }}/{{ f.quoted }}">Preview</a><a class="btn ghost" href="/media/{{ kind }}/{{ f.quoted }}" download>Download</a></div></article>{% endfor %}</div>{% else %}<div class="empty">No {{ kind }} files yet.</div>{% endif %}</section><footer>WebPage • Files are read from Android storage</footer></main></body></html>"""

PREVIEW = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>Preview • {{ filename }}</title><style>""" + BASE_STYLE + r"""</style></head><body><main class="wrap"><header class="top"><div class="logo">{{ '🎵' if kind=='music' else '🎬' }}</div><h1>Media Preview</h1><p class="sub">{{ filename }}</p></header><section class="panel" style="text-align:center"><div class="metric"><small>File size</small><strong>{{ size }}</strong></div>{% if kind=='music' %}<audio class="preview" controls autoplay src="{{ media_url }}"></audio>{% else %}<video class="preview" controls playsinline src="{{ media_url }}"></video>{% endif %}<p><a class="btn green" href="{{ media_url }}" download>Save file</a> <a class="btn ghost" href="/files/{{ kind }}">Back to folder</a></p></section></main></body></html>"""


@app.get("/")
def home():
    return render_template_string(HOME)


@app.post("/api/download")
def api_download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    mode = data.get("mode", "music")
    quality = str(data.get("quality", "720"))
    if not url.startswith(("https://", "http://")):
        return jsonify(error="Please enter a valid http:// or https:// URL."), 400
    if mode not in ("music", "video"):
        return jsonify(error="Choose Music or Video."), 400
    if quality not in ("360", "480", "720", "1080"):
        quality = "720"
    job_id = uuid.uuid4().hex[:12]
    job = {"id": job_id, "status": "queued", "stage": "Queued", "percent": 0,
           "speed": "—", "downloaded": "—", "total": "—", "eta": None,
           "logs": [], "lock": Lock(), "updated": time.time()}
    with jobs_lock:
        jobs[job_id] = job
    Thread(target=run_download, args=(job_id, url, mode, quality), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/status/<job_id>")
def api_status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        return jsonify(error="Job not found"), 404
    with job["lock"]:
        data = {k: v for k, v in job.items() if k not in ("lock",)}
        data["logs"] = list(job["logs"])
    return jsonify(data)


@app.get("/files/<kind>")
def list_files(kind):
    if kind not in ("music", "video"):
        abort(404)
    folder = MUSIC_DIR if kind == "music" else VIDEO_DIR
    files = []
    for p in sorted(folder.iterdir(), key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True):
        if not p.is_file() or p.name.startswith("."):
            continue
        if kind == "music" and p.suffix.lower() not in (".mp3", ".m4a", ".aac", ".opus", ".ogg", ".wav", ".flac"):
            continue
        if kind == "video" and p.suffix.lower() not in (".mp4", ".mkv", ".webm", ".mov", ".m4v"):
            continue
        files.append({"name": p.name, "quoted": quote(p.name), "size": human_size(p.stat().st_size),
                      "modified": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")})
    return render_template_string(FILES, kind=kind, files=files, count=len(files),
                                  heading="Music Library" if kind == "music" else "Video Library",
                                  folder=str(folder))


def resolve_media(kind, filename):
    if kind not in ("music", "video"):
        abort(404)
    folder = MUSIC_DIR if kind == "music" else VIDEO_DIR
    path = (folder / filename).resolve()
    if path.parent != folder.resolve() or not path.is_file():
        abort(404)
    return path


@app.get("/media/<kind>/<path:filename>")
def media(kind, filename):
    path = resolve_media(kind, filename)
    return send_file(path, as_attachment=False, conditional=True)


@app.get("/preview/<kind>/<path:filename>")
def preview(kind, filename):
    path = resolve_media(kind, filename)
    return render_template_string(PREVIEW, kind=kind, filename=path.name,
                                  size=human_size(path.stat().st_size),
                                  media_url=f"/media/{kind}/{quote(path.name)}")


if __name__ == "__main__":
    print("━" * 48)
    print(" WebPage • Termux Media Downloader")
    print(f" Music: {MUSIC_DIR}")
    print(f" Video: {VIDEO_DIR}")
    print(" Open: http://127.0.0.1:8080")
    print(" LAN:  http://PHONE-IP:8080")
    print("━" * 48)
    app.run(host="0.0.0.0", port=8080, threaded=True)
