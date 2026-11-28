import asyncio
import json
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from mutagen import File as MutagenFile
from mutagen.asf import ASF
from pydantic import BaseModel
from shazamio import Shazam

BASE_DIR = Path(__file__).parent
CACHE_FILE = BASE_DIR / "music_cache.json"
HOST, PORT = "127.0.0.1", 8765

# Formatos soportados (en minúsculas; la comparación ignora mayúsculas)
AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".mp4", ".ogg", ".opus", ".wma"}
AUDIO_MIME = {
    ".mp3": "audio/mpeg", ".flac": "audio/flac", ".m4a": "audio/mp4",
    ".mp4": "audio/mp4", ".ogg": "audio/ogg", ".opus": "audio/ogg",
}
# Formatos que el navegador no puede reproducir: se convierten al vuelo con ffmpeg
TRANSCODE_EXTS = {".wma"}
TAG_KEYS = ("title", "artist", "album", "date")
# Equivalencia de claves "fáciles" de mutagen -> claves de WMA (ASF)
ASF_KEYS = {"title": "Title", "artist": "Author", "album": "WM/AlbumTitle", "date": "WM/Year"}

# Si Shazam devuelve un resultado con un desfase de tiempo/frecuencia mayor a
# este, suele ser una coincidencia equivocada: se marca como "dudoso".
# En pruebas reales los aciertos tenían ~0.0001 y los fallos ~0.01-0.03.
DOUBTFUL_SKEW = 1e-3

# Homebrew (ffmpeg) no siempre está en el PATH al lanzar desde el IDE
for _brew_bin in ("/opt/homebrew/bin", "/usr/local/bin"):
    if Path(_brew_bin).is_dir() and _brew_bin not in os.environ.get("PATH", ""):
        os.environ["PATH"] = f"{_brew_bin}:{os.environ.get('PATH', '')}"

app = FastAPI()
# Sin CORS: el frontend se sirve desde este mismo servidor, así que ninguna otra
# web debe poder leer respuestas. TrustedHost bloquea ataques de DNS rebinding.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


# ---------------------------------------------------------------- caché ----

_cache_lock = threading.Lock()


def load_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8")) if CACHE_FILE.exists() else {}
    except Exception:
        return {}


def _save_cache(cache: dict):
    tmp = CACHE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CACHE_FILE)  # escritura atómica


def update_cache(fn):
    """Lee, modifica (fn(cache)) y guarda la caché de forma atómica y sin carreras."""
    with _cache_lock:
        cache = load_cache()
        fn(cache)
        _save_cache(cache)


# Listado de archivos por carpeta, en memoria, para no recorrer el disco en cada página
_listing: dict[str, list[str]] = {}
_listing_lock = threading.Lock()


def list_audio(folder: Path, refresh: bool) -> list[str]:
    key = str(folder)
    with _listing_lock:
        if refresh or key not in _listing:
            _listing[key] = sorted(
                str(p) for p in folder.rglob("*")
                if p.suffix.lower() in AUDIO_EXTS and p.is_file()
            )
        return _listing[key]


def replace_in_listings(old: str, new: str):
    with _listing_lock:
        for key, files in _listing.items():
            if old in files:
                files.remove(old)
                if new.startswith(key.rstrip(os.sep) + os.sep):
                    files.append(new)
                    files.sort()


# ----------------------------------------------------------------- tags ----

def get_tags(path: str) -> dict:
    try:
        f = MutagenFile(path, easy=True)
        tags = (f.tags if f is not None else None) or {}
        is_asf = isinstance(f, ASF)
        def first(k):
            v = tags.get(ASF_KEYS[k] if is_asf else k)
            return str(v[0]).strip() if v else ""
        return {"title": first("title"), "artist": first("artist"),
                "album": first("album"), "year": first("date")}
    except Exception:
        return {"title": "", "artist": "", "album": "", "year": ""}


def _hidden_startupinfo():
    if platform.system() != "Windows":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return si


def _repair_with_ffmpeg(path: Path) -> bool:
    """Reconstruye el contenedor con ffmpeg (útil si el tag ID3 está dañado)."""
    temp_path = path.parent / f"~temp_clean_{path.name}"
    try:
        result = subprocess.run(
            ["ffmpeg", "-y", "-i", str(path), "-map", "0:a", "-c", "copy", str(temp_path)],
            capture_output=True, text=True, startupinfo=_hidden_startupinfo(), timeout=60,
        )
        if result.returncode == 0 and temp_path.exists() and temp_path.stat().st_size > 0:
            os.replace(temp_path, path)
            return True
    except Exception:
        pass
    if temp_path.exists():
        temp_path.unlink()
    return False


def _open_for_tagging(path: str):
    f = MutagenFile(path, easy=True)
    if f is None:
        raise ValueError("Formato de audio no soportado")
    if f.tags is None:
        f.add_tags()
    return f


def write_tags(path: str, values: dict):
    try:
        f = _open_for_tagging(path)
    except Exception:
        # Tag existente dañado (ej: "Header size not synchsafe"): intentar reparar
        if not _repair_with_ffmpeg(Path(path)):
            raise
        f = _open_for_tagging(path)

    is_asf = isinstance(f, ASF)
    for key in TAG_KEYS:
        k = ASF_KEYS[key] if is_asf else key
        if k in f.tags:
            del f.tags[k]
    for key, val in values.items():
        if val:
            f.tags[ASF_KEYS[key] if is_asf else key] = [val]
    f.save()


# -------------------------------------------------------------- helpers ----

def ffmpeg_install_hint() -> str:
    system = platform.system()
    if system == "Darwin":
        return "brew install ffmpeg"
    if system == "Windows":
        return "winget install ffmpeg"
    return "sudo apt install ffmpeg"


def format_identify_error(exc: Exception) -> str:
    msg = str(exc).strip()
    low = msg.lower()
    if "ffprobe" in low or "ffmpeg" in low or "avconv" in low:
        return (
            "Falta ffmpeg en el sistema. Shazam lo necesita para convertir el audio antes de escucharlo. "
            f"Instálalo en la terminal con: {ffmpeg_install_hint()} — luego reinicia la app."
        )
    return msg or repr(exc)


def parse_shazam(result: dict) -> Optional[dict]:
    track = result.get("track")
    if not track:
        return None
    album, year = "", ""
    for section in track.get("sections", []):
        if section.get("type") == "SONG":
            for m in section.get("metadata", []):
                key = m.get("title", "").lower()
                if "album" in key:
                    album = m.get("text", "")
                elif "released" in key:
                    year = m.get("text", "")
    match = (result.get("matches") or [{}])[0]
    skew = max(abs(match.get("timeskew") or 0), abs(match.get("frequencyskew") or 0))
    return {
        "title": track.get("title", ""),
        "artist": track.get("subtitle", ""),
        "album": album,
        "year": year,
        "cover": track.get("images", {}).get("coverart", ""),
        "doubtful": skew > DOUBTFUL_SKEW,
    }


def unique_path(target: Path, current: Path) -> Path:
    """Si target ya existe (y no es el propio archivo), añade ' (1)', ' (2)'..."""
    if not target.exists() or target.resolve() == current.resolve():
        return target
    counter = 1
    while True:
        candidate = target.with_name(f"{target.stem} ({counter}){target.suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def require_audio_file(path: str) -> Path:
    p = Path(path)
    if p.suffix.lower() not in AUDIO_EXTS:
        raise HTTPException(400, "Tipo de archivo no permitido")
    if not p.is_file():
        raise HTTPException(404, "Archivo no encontrado")
    return p


class ScanReq(BaseModel):
    path: str

class IdentifyReq(BaseModel):
    file_path: str

class UpdateReq(BaseModel):
    file_path: str
    title: str = ""
    artist: str = ""
    album: str = ""
    year: str = ""
    rename: bool = False
    dest_folder: str = ""


def _pick_folder_sync() -> str:
    """Abre el diálogo nativo del sistema para elegir una carpeta."""
    title = "Selecciona la carpeta con tu música"
    system = platform.system()
    if system == "Darwin":
        result = subprocess.run(
            ["osascript", "-e", f'POSIX path of (choose folder with prompt "{title}")'],
            capture_output=True, text=True, timeout=300,
        )
        return result.stdout.strip() if result.returncode == 0 else ""

    if system != "Windows":
        try:
            result = subprocess.run(
                ["zenity", "--file-selection", "--directory", f"--title={title}"],
                capture_output=True, text=True, timeout=300,
            )
            if result.returncode == 0:
                return result.stdout.strip()
            return ""  # el usuario canceló
        except FileNotFoundError:
            pass

    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askdirectory(title=title)
        root.destroy()
        return path or ""
    except Exception:
        return ""


# ------------------------------------------------------------ endpoints ----
# Los endpoints que hacen E/S bloqueante son `def` (FastAPI los ejecuta en un
# hilo aparte) para no congelar el servidor mientras trabajan.

@app.get("/")
def root():
    return HTMLResponse((BASE_DIR / "index.html").read_text(encoding="utf-8"))


@app.post("/pick-folder")
def pick_folder():
    return {"path": _pick_folder_sync()}


@app.post("/scan")
def scan(
    req: ScanReq,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    filter: str = Query("all"),
    refresh: bool = Query(False),
):
    p = Path(req.path).expanduser()
    if not p.is_dir():
        raise HTTPException(404, "Directorio no encontrado")

    cache = load_cache()
    files = []
    counts: dict = {}

    for sp in list_audio(p, refresh):
        cached = cache.get(sp, {})
        status = cached.get("status", "pending")
        counts[status] = counts.get(status, 0) + 1
        if filter == "all" or status == filter:
            files.append({
                "path": sp,
                "filename": Path(sp).name,
                "identified": cached.get("identified"),
                "status": status,
                "error": cached.get("error"),
            })

    total = len(files)
    page = files[offset:offset + limit]
    for f in page:
        f["tags"] = get_tags(f["path"])

    return {"files": page, "total": total, "counts": counts}


_shazam: Optional[Shazam] = None


def _decode_with_ffmpeg(path: str) -> bytes:
    """Convierte el audio a MP3 (primeros 60 s) para formatos que Shazam no lee.
    (No WAV: por tubería ffmpeg no puede escribir el tamaño en la cabecera.)"""
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-t", "60", "-ac", "1", "-f", "mp3", "-b:a", "128k", "-"],
        capture_output=True, startupinfo=_hidden_startupinfo(), timeout=120,
    )
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError("ffmpeg no pudo leer el archivo: " + result.stderr.decode(errors="replace")[-300:])
    return result.stdout


async def recognize(path: str) -> dict:
    global _shazam
    if _shazam is None:
        _shazam = Shazam()  # una sola instancia: evita abrir una sesión HTTP por canción
    try:
        return await _shazam.recognize(path)
    except Exception as e:
        if "no reader" not in str(e) and "unsupported" not in str(e).lower():
            raise
    # Formato que el lector interno no soporta (ej. WMA): decodificar con ffmpeg
    data = await asyncio.to_thread(_decode_with_ffmpeg, path)
    return await _shazam.recognize(data)


@app.post("/identify")
async def identify(req: IdentifyReq):
    require_audio_file(req.file_path)
    try:
        result = await recognize(req.file_path)
        identified = parse_shazam(result)
        status = "identified" if identified else "not_found"
        entry = {"status": status, "identified": identified}
        error_msg = None
    except Exception as e:
        error_msg = format_identify_error(e)
        status = "error"
        identified = None
        entry = {"status": status, "identified": None, "error": error_msg}

    update_cache(lambda c: c.__setitem__(req.file_path, entry))
    return {"status": status, "identified": identified, "error": error_msg}


@app.post("/update")
def update(req: UpdateReq):
    old = require_audio_file(req.file_path)
    try:
        write_tags(req.file_path, {
            "title": req.title, "artist": req.artist,
            "album": req.album, "date": req.year,
        })

        if req.rename and req.title and req.artist:
            safe = re.sub(r'[\\/:*?"<>|]', "", f"{req.artist} - {req.title}").strip()
            target_name = f"{safe}{old.suffix}"
        else:
            target_name = old.name

        dest_dir = Path(req.dest_folder.strip()).expanduser() if req.dest_folder.strip() else old.parent
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = unique_path(dest_dir / target_name, old)

        new_path = req.file_path
        if dest.resolve() != old.resolve():
            # shutil.move funciona también entre discos/particiones distintos
            new_path = str(shutil.move(str(old), str(dest)))
            replace_in_listings(req.file_path, new_path)

        def apply(cache):
            prev = cache.pop(req.file_path, {}) if new_path != req.file_path else cache.get(new_path, {})
            identified = prev.get("identified") or {}
            cache[new_path] = {
                "status": "done",
                "identified": {
                    "title": req.title, "artist": req.artist, "album": req.album,
                    "year": req.year, "cover": identified.get("cover", ""),
                },
            }
        update_cache(apply)
        return {"success": True, "new_path": new_path}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e) or repr(e))


@app.post("/skip")
def skip(req: IdentifyReq):
    require_audio_file(req.file_path)
    update_cache(lambda c: c.setdefault(req.file_path, {}).__setitem__("status", "skipped"))
    return {"success": True}


@app.get("/audio")
def audio(path: str):
    p = require_audio_file(path)
    if p.suffix.lower() in TRANSCODE_EXTS:
        proc = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-i", str(p), "-f", "mp3", "-b:a", "192k", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, startupinfo=_hidden_startupinfo(),
        )

        def stream():
            try:
                while chunk := proc.stdout.read(64 * 1024):
                    yield chunk
            finally:
                proc.kill()
                proc.wait()
        return StreamingResponse(stream(), media_type="audio/mpeg")
    media_type = AUDIO_MIME.get(p.suffix.lower()) or mimetypes.guess_type(p.name)[0] or "audio/mpeg"
    return FileResponse(p, media_type=media_type)


if __name__ == "__main__":
    uvicorn.run("app:app", host=HOST, port=PORT)
