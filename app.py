#!/usr/bin/env python3
"""本地视频下载小工具：网页界面 + 浏览器书签一键下载。

只用 Python 标准库；不写注册表，关闭窗口或删除本文件夹即完全卸载。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
INDEX_PATH = os.path.join(BASE, "index.html")
UPLOAD_DIR = os.path.join(BASE, "uploads")
HOST = "127.0.0.1"
PORT = 8765

DEFAULT_CONFIG = {
    "proxy": "http://127.0.0.1:6864",
    "outdir": os.path.join(BASE, "downloads"),
    "format": "bv*+ba/best",
    "cookies_browser": "",
    "cookies_file": "",
}

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
# 可作为音频源的本地文件类型
SOURCE_EXTS = VIDEO_EXTS | {".mp3", ".m4a", ".aac", ".flac", ".wav"}
# 这些音轨可以直接复制进 mp4；其余（如 opus）转 aac，避免封装失败
AUDIO_COPY_OK = {"aac", "mp3", "alac", "ac3", "eac3"}

_JOBS = []
_QUEUE = []
_LOCK = threading.Lock()
_COND = threading.Condition(_LOCK)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f) or {})
        except Exception:
            pass
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


_PREVIEW_CACHE = {}
_PREVIEW_LOCK = threading.Lock()


def auth_args(cfg):
    """登录态参数：优先用浏览器 cookies，其次 cookies.txt。"""
    browser = (cfg.get("cookies_browser") or "").strip()
    if browser:
        return ["--cookies-from-browser", browser]
    path = (cfg.get("cookies_file") or "").strip()
    if path and os.path.isfile(path):
        return ["--cookies", path]
    return []


def preview_info(url):
    """解析视频标题、时长和封面地址，结果按链接缓存。"""
    with _PREVIEW_LOCK:
        if url in _PREVIEW_CACHE:
            return _PREVIEW_CACHE[url]

    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise RuntimeError("找不到 yt-dlp，请确认已安装并在 PATH 中")

    cfg = load_config()
    cmd = [
        ytdlp,
        "--proxy", cfg.get("proxy", ""),
        *auth_args(cfg),
        "--dump-single-json",
        "--skip-download",
        "--no-playlist",
        "--no-warnings",
        url,
    ]
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        lines = [l for l in (proc.stderr or "").splitlines() if l.strip()]
        raise RuntimeError(lines[-1][:200] if lines else "解析失败")

    data = json.loads(proc.stdout or "{}")
    # 从 thumbnails 列表里挑分辨率最高的那张，拿不到列表时退回 thumbnail 字段
    best = None
    for t in data.get("thumbnails") or []:
        if not t.get("url"):
            continue
        if best is None or (t.get("width") or 0) * (t.get("height") or 0) > \
                (best.get("width") or 0) * (best.get("height") or 0):
            best = t
    info = {
        "title": data.get("title") or "",
        "duration": data.get("duration") or 0,
        "thumbnail": (best or {}).get("url") or data.get("thumbnail") or "",
        "width": (best or {}).get("width") or 0,
        "height": (best or {}).get("height") or 0,
        "id": data.get("id") or "",
        "uploader": data.get("uploader") or "",
    }
    with _PREVIEW_LOCK:
        _PREVIEW_CACHE[url] = info
    return info


def fetch_image(src):
    """通过同一个代理抓取封面图片，避免浏览器跨域/防盗链问题。"""
    cfg = load_config()
    proxy = cfg.get("proxy") or ""
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=30) as resp:
        return resp.read(), resp.headers.get("Content-Type", "image/jpeg")


def save_thumbnail(url):
    """把封面存进保存目录，返回文件名。"""
    info = preview_info(url)
    if not info["thumbnail"]:
        raise RuntimeError("没有找到封面")
    data, ctype = fetch_image(info["thumbnail"])
    outdir = load_config().get("outdir") or DEFAULT_CONFIG["outdir"]
    os.makedirs(outdir, exist_ok=True)
    name = re.sub(r'[\\/:*?"<>|]', "_", info["title"] or "cover").strip()[:80]
    if info["id"]:
        name += f" [{info['id']}]"
    ext = {
        "image/webp": ".webp",
        "image/png": ".png",
        "image/gif": ".gif",
    }.get((ctype or "").split(";")[0].strip().lower(), ".jpg")
    path = os.path.join(outdir, name + ext)
    with open(path, "wb") as f:
        f.write(data)
    return path


def probe_media(path):
    """读取时长、画面尺寸和音频编码；失败时返回空值。"""
    info = {"duration": 0.0, "width": 0, "height": 0, "acodec": ""}
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return info
    try:
        res = subprocess.run(
            [ffprobe, "-v", "error",
             "-show_entries", "stream=codec_type,codec_name,width,height",
             "-show_entries", "format=duration",
             "-of", "json", path],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30,
        )
        data = json.loads(res.stdout or "{}")
    except Exception:
        return info
    try:
        info["duration"] = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        pass
    for s in data.get("streams") or []:
        if s.get("codec_type") == "video" and not info["width"]:
            info["width"] = int(s.get("width") or 0)
            info["height"] = int(s.get("height") or 0)
        elif s.get("codec_type") == "audio" and not info["acodec"]:
            info["acodec"] = (s.get("codec_name") or "").lower()
    return info


def add_jobs(raw_text, mode="video"):
    """把一段文本里的链接全部加入队列，返回新增任务的 id 列表。"""
    mode = "audio" if mode == "audio" else "video"
    urls = [u.strip() for u in re.split(r"\s+", raw_text or "") if u.strip()]
    added = []
    for url in urls:
        if not re.match(r"^https?://", url, re.I):
            continue
        job = {
            "id": uuid.uuid4().hex[:8],
            "url": url,
            "title": url,
            "mode": mode,
            "status": "queued",
            "percent": 0.0,
            "speed": "",
            "file": "",
            "error": "",
            "created": time.time(),
        }
        with _COND:
            _JOBS.append(job)
            _QUEUE.append(job)
            _COND.notify()
        added.append(job["id"])
    return added


def _run_job(job):
    cfg = load_config()
    outdir = cfg.get("outdir") or DEFAULT_CONFIG["outdir"]
    os.makedirs(outdir, exist_ok=True)

    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        job["status"] = "error"
        job["error"] = "找不到 yt-dlp，请确认已安装并在 PATH 中"
        return

    cmd = [
        ytdlp,
        "--proxy", cfg.get("proxy", ""),
        *auth_args(cfg),
        "--no-playlist",
        "--no-colors",
        "--newline",
        "--continue",
        "--retries", "10",
        "--fragment-retries", "10",
        "-P", outdir,
        "-o", "%(title)s [%(id)s].%(ext)s",
    ]
    if job.get("mode") == "audio":
        # 只要音频：取最佳音轨并转成 mp3
        cmd += ["-f", "ba/best", "-x", "--audio-format", "mp3"]
    else:
        cmd += ["-f", cfg.get("format") or DEFAULT_CONFIG["format"],
                "--merge-output-format", "mp4"]
    cmd.append(job["url"])
    job["status"] = "downloading"
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    for line in proc.stdout:
        line = line.rstrip("\r\n")
        m = re.search(r"\[download\]\s+([\d.]+)%", line)
        if m:
            job["percent"] = float(m.group(1))
            s = re.search(r"\bat\s+(\S+/s)", line)
            if s:
                job["speed"] = s.group(1)
        if line.startswith("[download] Destination:"):
            job["file"] = line.split("Destination:", 1)[1].strip()
        elif "Merging formats into" in line:
            job["file"] = line.split("Merging formats into", 1)[1].strip().strip('"')
        elif line.startswith("[ExtractAudio] Destination:"):
            job["file"] = line.split("Destination:", 1)[1].strip()
        elif "has already been downloaded" in line:
            job["file"] = line.split("[download]", 1)[-1].split("has already been downloaded")[0].strip()
        elif line.startswith("ERROR"):
            job["error"] = line
        if job["file"]:
            job["title"] = os.path.basename(job["file"])

    code = proc.wait()
    if code == 0:
        job["status"] = "done"
        job["percent"] = 100.0
        job["speed"] = ""
    else:
        job["status"] = "error"
        job["error"] = job["error"] or f"yt-dlp 退出码 {code}"


def _worker():
    while True:
        with _COND:
            while not _QUEUE:
                _COND.wait()
            job = _QUEUE.pop(0)
        try:
            if job.get("mode") == "frame":
                _run_frame(job)
            elif job.get("mode") == "remix":
                _run_remix(job)
            else:
                _run_job(job)
        except Exception as exc:  # 兜底，避免工作线程退出
            job["status"] = "error"
            job["error"] = str(exc)


def _run_frame(job):
    """下载指定时间点附近的一小段视频，再用 ffmpeg 截取该帧为 jpg。"""
    cfg = load_config()
    outdir = cfg.get("outdir") or DEFAULT_CONFIG["outdir"]
    os.makedirs(outdir, exist_ok=True)

    ytdlp = shutil.which("yt-dlp")
    ffmpeg = shutil.which("ffmpeg")
    if not ytdlp or not ffmpeg:
        job["status"] = "error"
        job["error"] = "需要 yt-dlp 和 ffmpeg，请确认已安装并在 PATH 中"
        return

    secs = max(0.0, float(job.get("ts") or 0))
    start = max(0.0, secs - 5.0)
    tmp = tempfile.mkdtemp(prefix="frame_", dir=outdir)
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")

    try:
        job["status"] = "downloading"
        cmd = [
            ytdlp,
            "--proxy", cfg.get("proxy", ""),
            *auth_args(cfg),
            "-f", "bv*",
            "--download-sections", f"*{start:.2f}-{start + 10:.2f}",
            "--force-keyframes-at-cuts",
            "--no-playlist",
            "--no-colors",
            "--newline",
            "-P", tmp,
            "-o", "seg.%(ext)s",
            job["url"],
        ]
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in proc.stdout:
            m = re.search(r"\[download\]\s+([\d.]+)%", line)
            if m:
                job["percent"] = float(m.group(1)) * 0.8
            elif line.startswith("ERROR"):
                job["error"] = line
        if proc.wait() != 0:
            job["status"] = "error"
            job["error"] = job["error"] or "片段下载失败"
            return

        seg = next((os.path.join(tmp, f) for f in os.listdir(tmp) if f.startswith("seg.")), None)
        if not seg:
            job["status"] = "error"
            job["error"] = "没有拿到视频片段"
            return

        try:
            info = preview_info(job["url"])
        except Exception:
            info = {"title": "", "id": ""}
        if info.get("duration") and secs > info["duration"]:
            job["status"] = "error"
            job["error"] = "时间点超出视频时长"
            return

        name = re.sub(r'[\\/:*?"<>|]', "_", info.get("title") or "frame").strip()[:80]
        h, m, s = int(secs // 3600), int(secs % 3600 // 60), int(secs % 60)
        stamp = f"{h:02d}m{m:02d}s{s:02d}" if h else f"{m:02d}m{s:02d}s"
        if info.get("id"):
            name += f" [{info['id']}]"
        out_path = os.path.join(outdir, f"{name} {stamp}.jpg")

        job["percent"] = 90
        ff = [ffmpeg, "-y", "-ss", f"{secs - start:.3f}", "-i", seg,
              "-frames:v", "1", "-q:v", "2", out_path]
        res = subprocess.run(ff, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", env=env,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if res.returncode != 0 or not os.path.exists(out_path):
            job["status"] = "error"
            job["error"] = "ffmpeg 截帧失败"
            return

        job["file"] = out_path
        job["title"] = os.path.basename(out_path)
        job["speed"] = ""
        job["percent"] = 100.0
        job["status"] = "done"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _run_remix(job):
    """用上传的图片/视频替换画面，音轨取自源视频。"""
    cfg = load_config()
    outdir = cfg.get("outdir") or DEFAULT_CONFIG["outdir"]
    asset = job.get("asset") or ""

    try:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            job["status"] = "error"
            job["error"] = "找不到 ffmpeg，请确认已安装并在 PATH 中"
            return
        os.makedirs(outdir, exist_ok=True)

        info = probe_media(job.get("source") or "")
        if not info["acodec"]:
            job["status"] = "error"
            job["error"] = "源视频没有音轨"
            return
        if job.get("kind") == "video" and not probe_media(asset)["width"]:
            job["status"] = "error"
            job["error"] = "素材不是有效的视频"
            return

        w = info["width"] or 1920
        h = info["height"] or 1080
        base = os.path.splitext(os.path.basename(job["source"]))[0]
        out_path = os.path.join(outdir, f"{base} [换画面].mp4")
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p")

        cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1"]
        if job.get("kind") == "image":
            cmd += ["-loop", "1", "-framerate", "2", "-i", asset]
        else:
            cmd += ["-stream_loop", "-1", "-i", asset]
        cmd += ["-i", job["source"], "-map", "0:v", "-map", "1:a", "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
        if job.get("kind") == "image":
            cmd += ["-r", "2", "-tune", "stillimage"]
        if info["acodec"] in AUDIO_COPY_OK:
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "192k"]
        cmd += ["-shortest", "-movflags", "+faststart", out_path]

        job["status"] = "downloading"
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", env=env,
        )
        total = info["duration"]
        for line in proc.stdout:
            line = line.strip()
            m = re.match(r"(?:out_time_us|out_time_ms)=(\d+)", line)
            if m and total:
                job["percent"] = min(99.0, round(int(m.group(1)) / 1e6 / total * 100, 1))
            elif line.startswith("speed="):
                val = line.split("=", 1)[1]
                if val and val != "N/A":
                    job["speed"] = val
            elif line == "progress=end":
                job["percent"] = 100.0
            elif "Error" in line or "Invalid" in line:
                job["error"] = line[:200]

        code = proc.wait()
        if code == 0 and os.path.isfile(out_path):
            job.update(status="done", percent=100.0, speed="",
                       file=out_path, title=os.path.basename(out_path))
        else:
            job["status"] = "error"
            job["error"] = job["error"] or f"ffmpeg 退出码 {code}"
            try:
                if os.path.isfile(out_path):
                    os.remove(out_path)
            except OSError:
                pass
    finally:
        # 素材用完即删，目录空了顺手移除
        try:
            if asset and os.path.isfile(asset):
                os.remove(asset)
        except OSError:
            pass
        try:
            if os.path.isdir(UPLOAD_DIR) and not os.listdir(UPLOAD_DIR):
                os.rmdir(UPLOAD_DIR)
        except OSError:
            pass


DL_PAGE = """<!doctype html>
<meta charset="utf-8">
<title>{title}</title>
<style>
  body {{ margin: 0; height: 100vh; display: grid; place-items: center;
         background: #0f1115; color: #e8eaed;
         font: 14px "Segoe UI", "Microsoft YaHei", sans-serif; }}
  .box {{ text-align: center; }}
  .icon {{ font-size: 30px; }}
</style>
<div class="box"><div class="icon">{icon}</div><p>{msg}</p></div>
<script>setTimeout(function () {{ window.close(); }}, 1500);</script>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "yt-downloader-local"

    def log_message(self, fmt, *args):
        pass

    # ---------- 工具 ----------
    def _send(self, code, ctype, body):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False))

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def _handle_upload(self):
        """接收原始二进制素材（文件名放在 X-Filename），流式写盘。"""
        name = unquote(self.headers.get("X-Filename") or "").strip()
        ext = os.path.splitext(name)[1].lower()
        kind = "image" if ext in IMAGE_EXTS else "video" if ext in VIDEO_EXTS else ""
        if not kind:
            self._json({"ok": False, "error": "只支持图片（jpg/png/webp/gif）或视频（mp4/mov/mkv/webm）"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._json({"ok": False, "error": "空文件"})
            return
        if length > 4 * 1024 ** 3:
            self._json({"ok": False, "error": "素材超过 4GB"})
            return

        os.makedirs(UPLOAD_DIR, exist_ok=True)
        dest = os.path.join(UPLOAD_DIR, uuid.uuid4().hex[:8] + ext)
        remaining = length
        try:
            with open(dest, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
        except OSError as exc:
            try:
                os.remove(dest)
            except OSError:
                pass
            self._json({"ok": False, "error": str(exc)})
            return
        if remaining > 0:
            try:
                os.remove(dest)
            except OSError:
                pass
            self._json({"ok": False, "error": "上传中断"})
            return
        self._json({"ok": True, "asset": dest, "kind": kind})

    # ---------- GET ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            try:
                with open(INDEX_PATH, "r", encoding="utf-8") as f:
                    self._send(200, "text/html; charset=utf-8", f.read())
            except OSError:
                self._send(500, "text/plain; charset=utf-8", "index.html 缺失")
            return

        if path == "/api/jobs":
            with _LOCK:
                jobs = sorted(_JOBS, key=lambda j: j["created"], reverse=True)[:60]
            self._json({"jobs": jobs, "config": load_config(), "port": PORT})
            return

        if path == "/api/files":
            outdir = load_config().get("outdir") or DEFAULT_CONFIG["outdir"]
            files = []
            try:
                with os.scandir(outdir) as it:
                    for entry in it:
                        if not entry.is_file():
                            continue
                        if os.path.splitext(entry.name)[1].lower() not in SOURCE_EXTS:
                            continue
                        st = entry.stat()
                        files.append({"name": entry.name, "path": entry.path,
                                      "size": st.st_size, "mtime": st.st_mtime})
            except OSError:
                pass
            files.sort(key=lambda f: f["mtime"], reverse=True)
            self._json({"files": files})
            return

        if path == "/api/preview":
            url = (parse_qs(parsed.query).get("url") or [""])[0].strip()
            if not re.match(r"^https?://", url, re.I):
                self._json({"ok": False, "error": "链接无效"})
                return
            try:
                info = preview_info(url)
                self._json({"ok": True, **info})
            except subprocess.TimeoutExpired:
                self._json({"ok": False, "error": "解析超时"})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)})
            return

        if path == "/api/card-thumb":
            jid = (parse_qs(parsed.query).get("id") or [""])[0]
            with _LOCK:
                job = next((j for j in _JOBS if j["id"] == jid and j.get("file")), None)
            fp = (job or {}).get("file", "")
            if not fp or not fp.lower().endswith(".jpg") or not os.path.isfile(fp):
                self._send(404, "text/plain; charset=utf-8", "not found")
                return
            with open(fp, "rb") as f:
                data = f.read()
            self._send(200, "image/jpeg", data)
            return

        if path == "/api/thumb":
            src = (parse_qs(parsed.query).get("src") or [""])[0]
            if not re.match(r"^https?://", src, re.I):
                self._send(404, "text/plain", "bad src")
                return
            try:
                data, ctype = fetch_image(src)
                self._send(200, ctype, data)
            except Exception:
                self._send(502, "text/plain; charset=utf-8", "cover fetch failed")
            return

        if path == "/dl":
            url = (parse_qs(parsed.query).get("url") or [""])[0].strip()
            if not re.match(r"^https?://", url, re.I):
                self._send(200, "text/html; charset=utf-8",
                           DL_PAGE.format(title="链接无效", icon="!", msg="没有收到有效的视频链接"))
                return
            add_jobs(url, (parse_qs(parsed.query).get("mode") or ["video"])[0])
            self._send(200, "text/html; charset=utf-8",
                       DL_PAGE.format(title="已加入", icon="\u2713", msg="已加入下载队列，可以关闭本窗口"))
            return

        self._send(404, "text/plain; charset=utf-8", "not found")

    # ---------- POST ----------
    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/upload":
            self._handle_upload()
            return
        body = self._read_json()

        if path == "/api/remix":
            src_raw = (body.get("source") or "").strip()
            asset_raw = (body.get("asset") or "").strip()
            kind = (body.get("kind") or "").strip()
            outdir = os.path.realpath(load_config().get("outdir") or DEFAULT_CONFIG["outdir"])
            src = os.path.realpath(src_raw) if src_raw else ""
            asset = os.path.realpath(asset_raw) if asset_raw else ""
            uploads = os.path.realpath(UPLOAD_DIR)
            if not src or not src.startswith(outdir + os.sep) or not os.path.isfile(src):
                self._json({"ok": False, "error": "源文件不在保存目录中"})
                return
            if not asset or not asset.startswith(uploads + os.sep) or not os.path.isfile(asset):
                self._json({"ok": False, "error": "素材无效，请重新上传"})
                return
            if kind not in ("image", "video"):
                self._json({"ok": False, "error": "素材类型无效"})
                return
            job = {
                "id": uuid.uuid4().hex[:8],
                "url": "file://" + src,
                "title": "换画面 · " + os.path.basename(src),
                "mode": "remix",
                "source": src,
                "asset": asset,
                "kind": kind,
                "status": "queued",
                "percent": 0.0,
                "speed": "",
                "file": "",
                "error": "",
                "created": time.time(),
            }
            with _COND:
                _JOBS.append(job)
                _QUEUE.append(job)
                _COND.notify()
            self._json({"ok": True, "id": job["id"]})
            return

        if path == "/api/download":
            ids = add_jobs(body.get("urls") or body.get("url") or "", body.get("mode") or "video")
            self._json({"added": ids})
            return

        if path == "/api/frame":
            url = (body.get("url") or "").strip()
            try:
                ts = float(body.get("ts") or 0)
            except (TypeError, ValueError):
                ts = -1
            if not re.match(r"^https?://", url, re.I) or ts < 0:
                self._json({"ok": False, "error": "链接或时间点无效"})
                return
            h, m, s = int(ts // 3600), int(ts % 3600 // 60), int(ts % 60)
            stamp = f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
            job = {
                "id": uuid.uuid4().hex[:8],
                "url": url,
                "title": f"截帧 {stamp} · {url}",
                "mode": "frame",
                "ts": ts,
                "status": "queued",
                "percent": 0.0,
                "speed": "",
                "file": "",
                "error": "",
                "created": time.time(),
            }
            with _COND:
                _JOBS.append(job)
                _QUEUE.append(job)
                _COND.notify()
            self._json({"ok": True, "id": job["id"]})
            return

        if path == "/api/config":
            cfg = load_config()
            for key in ("proxy", "outdir", "format"):
                val = (body.get(key) or "").strip()
                if val:
                    cfg[key] = val
            for key in ("cookies_browser", "cookies_file"):
                if key in body:
                    cfg[key] = (body.get(key) or "").strip()
            save_config(cfg)
            self._json({"ok": True, "config": cfg})
            return

        if path == "/api/save-thumb":
            url = (body.get("url") or "").strip()
            if not re.match(r"^https?://", url, re.I):
                self._json({"ok": False, "error": "链接无效"})
                return
            try:
                saved = save_thumbnail(url)
                self._json({"ok": True, "name": os.path.basename(saved)})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)})
            return

        if path == "/api/open":
            outdir = load_config().get("outdir") or DEFAULT_CONFIG["outdir"]
            os.makedirs(outdir, exist_ok=True)
            if os.name == "nt":
                os.startfile(outdir)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", outdir])
            self._json({"ok": True})
            return

        if path == "/api/clear":
            with _COND:
                _JOBS[:] = [j for j in _JOBS if j["status"] in ("queued", "downloading")]
            self._json({"ok": True})
            return

        if path == "/api/quit":
            self._json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._send(404, "text/plain; charset=utf-8", "not found")


class Server(ThreadingHTTPServer):
    # Windows 下 SO_REUSEADDR 允许多个进程绑定同一端口，导致请求随机落到旧实例；
    # 关掉它，重复启动时会正常报「端口已被占用」。
    allow_reuse_address = os.name != "nt"


def main():
    url = f"http://{HOST}:{PORT}/"
    try:
        server = Server((HOST, PORT), Handler)
    except OSError:
        print(f"端口 {PORT} 已被占用，可能程序已经在运行，正在打开浏览器…")
        webbrowser.open(url)
        return

    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    threading.Thread(target=_worker, daemon=True).start()
    print(f"yt-downloader 已启动：{url}")
    print("关闭这个窗口（或点网页上的「退出」）即可停止。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
