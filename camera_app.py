#!/usr/bin/env python3
"""
Servidor Web App local para camera Generalplus (192.168.25.1) no MacBook.
- Lock exclusivo na porta 8081 (GPSOCKET)
- Controle unico de processo ffmpeg na porta 8080 (RTSP/UDP -> MJPEG)
- Telemetria completa de cliques da UI, HTTP, ffmpeg e pacotes GPSOCKET em ./captures/
"""

import argparse
import concurrent.futures
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from gp_camera import (
    DEFAULT_CMD_PORT,
    DEFAULT_IP,
    DEFAULT_STREAM_PORT,
    MODE_PLAYBACK,
    MODE_RECORD,
    GPSocketClient,
    TelemetryLogger,
)

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
DOWNLOADS_DIR = Path.home() / "Desktop" / "Camera Mac Videos"
CAPTURES_DIR = BASE_DIR / "captures"
THUMB_DIR = CAPTURES_DIR / "thumbs"
PREVIEWS_DIR = CAPTURES_DIR / "previews"
M1_STABILIZE_BIN = BASE_DIR / "bin" / "m1_stabilize"
STUDIO_PRESETS_PATH = CAPTURES_DIR / "studio_presets.json"


def _format_file_item(
    *,
    index: int,
    file_num: int,
    ftype: int,
    name: str,
    timestamp: str,
    size_kb: int,
    local_only: bool,
) -> dict:
    safe_name = Path(name).name
    local_file = DOWNLOADS_DIR / safe_name
    downloaded = local_file.exists() and local_file.stat().st_size > 0
    is_photo = safe_name.upper().endswith((".JPG", ".JPEG", ".PNG", ".GIF"))

    # Extrai dia (DD/MM/AAAA) e horario (HH:MM:SS) a partir de "YYYY-MM-DD HH:MM:SS"
    day_str = "--/--/----"
    time_str = "--:--:--"
    if len(timestamp) >= 19 and " " in timestamp:
        d_part, t_part = timestamp.split(" ", 1)
        parts = d_part.split("-")
        if len(parts) == 3:
            day_str = f"{parts[2]}/{parts[1]}/{parts[0]}"
        time_str = t_part[:8]

    if size_kb >= 1024 * 1024:
        size_display = f"{size_kb / (1024 * 1024):.2f} GB"
    elif size_kb >= 1024:
        size_display = f"{size_kb / 1024:.1f} MB"
    else:
        size_display = f"{size_kb} KB"

    hd_thumb = THUMB_DIR / f"{safe_name}.hd.jpg"
    thumb_hd = hd_thumb.is_file() and hd_thumb.stat().st_size > 0
    ver = int(hd_thumb.stat().st_mtime) if thumb_hd else 2

    return {
        "index": index,
        "file_num": file_num,
        "type": ftype,
        "kind": "photo" if is_photo else "video",
        "name": safe_name,
        "timestamp": timestamp,
        "day": day_str,
        "time": time_str,
        "size_kb": size_kb,
        "size_display": size_display,
        "downloaded": downloaded,
        "local_only": local_only,
        "thumb_hd": thumb_hd,
        "local_url": f"/downloads/{urllib.parse.quote(safe_name)}" if downloaded else None,
        "thumb_url": f"/api/thumb/{max(0, file_num)}?name={urllib.parse.quote(safe_name)}&v={ver}",
    }

TRANSLATIONS = {
    "系统设置": "Configurações do Sistema",
    "循环录像": "Gravação em Loop",
    "录像声音": "Áudio da Gravação",
    "时间水印": "Marca d'Água (Data/Hora)",
    "格式化内存卡": "Formatar Cartão SD",
    "版本信息": "Versão do Firmware",
    "1分钟": "1 min",
    "2分钟": "2 min",
    "3分钟": "3 min",
    "5分钟": "5 min",
    "10分钟": "10 min",
    "关": "Desligado",
    "开": "Ligado",
}


def tr(text: str) -> str:
    t = (text or "").strip()
    return TRANSLATIONS.get(t, t)


def parse_menu_xml(xml_bytes: bytes) -> list[dict]:
    settings: list[dict] = []
    root = ET.fromstring(xml_bytes.decode("utf-8", errors="replace"))
    for st in root.findall(".//Setting"):
        raw_name = (st.findtext("Name") or "").strip()
        raw_id = (st.findtext("ID") or "").strip()
        raw_type = (st.findtext("Type") or "").strip()
        raw_default = (st.findtext("Default") or "").strip()
        values = []
        for val in st.findall("./Values/Value"):
            vname = (val.findtext("Name") or "").strip()
            vid = (val.findtext("ID") or "").strip()
            values.append(
                {"id": vid, "id_int": int(vid, 0) if vid else 0, "name": tr(vname), "raw_name": vname}
            )
        settings.append(
            {
                "id": raw_id,
                "id_int": int(raw_id, 0) if raw_id else 0,
                "name": tr(raw_name),
                "raw_name": raw_name,
                "type": raw_type,
                "default": raw_default,
                "values": values,
            }
        )
    return settings


class CameraController:
    def __init__(self, ip: str = DEFAULT_IP, port: int = DEFAULT_CMD_PORT, rtsp_url_override: str | None = None):
        self.ip = ip
        self.port = port
        self.rtsp_url_override = rtsp_url_override
        self.lock = threading.RLock()
        self.stream_lock = threading.Lock()
        self.active_ffmpeg: subprocess.Popen | None = None

        CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        PREVIEWS_DIR.mkdir(parents=True, exist_ok=True)
        for stale in DOWNLOADS_DIR.glob(".tmp_*"):
            stale.unlink(missing_ok=True)
        self.events_log_path = CAPTURES_DIR / "webapp_events.log"
        self.ffmpeg_log_path = CAPTURES_DIR / "ffmpeg_live.log"

        self.logger = TelemetryLogger("webapp")
        self.client: GPSocketClient | None = None
        self.connected = False
        self.last_error = ""
        self.firmware = ""
        self.recording = False
        self.current_mode = MODE_RECORD
        self.live_streaming = False
        self.live_frames = 0
        self.cached_settings: list[dict] = []
        self.cached_files: list[dict] = []
        self.events: list[str] = []
        self.jobs_lock = threading.Lock()
        self.presets_lock = threading.Lock()
        self.enhance_jobs: dict[str, dict] = {}
        self.job_procs: dict[str, list[subprocess.Popen]] = {}
        self.active_download: dict | None = None
        self._thermal_cache: tuple[float, dict] = (
            0.0,
            {"state": "nominal", "level": 0, "ceiling": "fair", "low_power": False},
        )
        self._stop_event = threading.Event()
        self._hb_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self._hb_thread.start()
        self.add_event(f"Servidor CamMac iniciado (target={ip}:{port})")

    def add_event(self, msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] {msg}"
        self.events.append(line)
        if len(self.events) > 150:
            self.events = self.events[-150:]
        try:
            with open(self.events_log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def stop_active_stream(self) -> None:
        with self.stream_lock:
            proc = self.active_ffmpeg
            self.active_ffmpeg = None
            self.live_streaming = False
        if proc is not None and proc.poll() is None:
            self.add_event("Encerrando stream ffmpeg ativo...")
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            time.sleep(0.25)

    def _is_camera_network_active(self) -> bool:
        if self.ip in ("127.0.0.1", "localhost"):
            return True
        try:
            router_ip = subprocess.run(
                ["ipconfig", "getoption", "en0", "router"], capture_output=True, text=True, timeout=0.6
            ).stdout.strip()
            return router_ip == self.ip
        except Exception:
            return False

    def _disconnect_locked(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None
        self.connected = False

    def _ensure_connected_locked(self) -> GPSocketClient:
        if not self._is_camera_network_active():
            self._disconnect_locked()
            raise RuntimeError(f"Mac fora do Wi-Fi da camera ({self.ip})")
        if self.client is not None and self.connected:
            return self.client
        self._disconnect_locked()
        c = GPSocketClient(self.ip, self.port, timeout=4.0, logger=self.logger)
        c.connect()
        self.client = c
        self.connected = True
        self.last_error = ""
        self.add_event(f"Conectado em {self.ip}:{self.port}")
        return c

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.is_set():
            time.sleep(1.5)
            with self.lock:
                if not self.connected or self.client is None:
                    continue
                if not self._is_camera_network_active():
                    self.add_event("Wi-Fi da camera desconectado; encerrando sessao 8081")
                    self._disconnect_locked()
                    continue
                try:
                    self.client.get_status()
                except Exception as exc:
                    self.last_error = str(exc)
                    self.add_event(f"Conexao perdida no heartbeat: {exc}")
                    self._disconnect_locked()

    def get_local_downloads(self) -> list[dict]:
        items = []
        for p in sorted(DOWNLOADS_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if not p.is_file() or p.name.startswith("."):
                continue
            size_kb = max(1, p.stat().st_size // 1024)
            ts = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            items.append(
                _format_file_item(
                    index=-1,
                    file_num=-1,
                    ftype=0,
                    name=p.name,
                    timestamp=ts,
                    size_kb=size_kb,
                    local_only=True,
                )
            )
        return items

    def _get_thermal_status(self, *, force: bool = False) -> dict:
        now = time.time()
        ts_last, cached = self._thermal_cache
        if not force and (now - ts_last) < 1.2:
            return dict(cached)
        if M1_STABILIZE_BIN.is_file():
            try:
                r = subprocess.run(
                    [str(M1_STABILIZE_BIN), "--thermal-status"],
                    capture_output=True, text=True, timeout=1.2,
                )
                if r.returncode == 0 and r.stdout.strip().startswith("{"):
                    data = json.loads(r.stdout.strip())
                    data.setdefault("ceiling", "fair")
                    self._thermal_cache = (now, data)
                    return dict(data)
            except Exception:
                pass
        return dict(cached)

    def get_state(self) -> dict:
        # Nao bloqueia em self.lock (socket da camera pode estar ocupada baixando arquivo grande)
        wifi_ip = ""
        router_ip = ""
        try:
            wifi_ip = subprocess.run(
                ["ipconfig", "getifaddr", "en0"], capture_output=True, text=True, timeout=1.0
            ).stdout.strip()
            router_ip = subprocess.run(
                ["ipconfig", "getoption", "en0", "router"], capture_output=True, text=True, timeout=1.0
            ).stdout.strip()
        except Exception:
            pass

        active_job = None
        last_finished_job = None
        active_dl = None
        now = time.time()
        with self.jobs_lock:
            if self.active_download is not None:
                active_dl = dict(self.active_download)
            for j in reversed(list(self.enhance_jobs.values())):
                if j.get("status") == "running" and active_job is None:
                    active_job = dict(j)
                    active_job["elapsed_s"] = round(now - active_job["started_at"], 1)
                elif j.get("status") in ("done", "error", "cancelled") and last_finished_job is None:
                    finished_at = j.get("finished_at", 0)
                    if finished_at and (now - finished_at) <= 25:
                        last_finished_job = dict(j)

        return {
            "connected": self.connected,
            "camera_ip": self.ip,
            "cmd_port": self.port,
            "stream_port": DEFAULT_STREAM_PORT,
            "wifi_ip": wifi_ip,
            "wifi_router": router_ip,
            "on_camera_wifi": router_ip == self.ip,
            "firmware": self.firmware,
            "recording": self.recording,
            "mode": self.current_mode,
            "live_streaming": self.live_streaming,
            "live_frames": self.live_frames,
            "last_error": self.last_error,
            "active_download": active_dl,
            "active_job": active_job,
            "last_finished_job": last_finished_job,
            "thermal": self._get_thermal_status(),
            "events": list(self.events[-60:]),
        }

    def connect_and_prepare(self) -> dict:
        with self.lock:
            try:
                c = self._ensure_connected_locked()
                if self.current_mode != MODE_RECORD:
                    try:
                        c.set_mode(MODE_RECORD)
                        self.current_mode = MODE_RECORD
                    except Exception as exc:
                        self.add_event(f"Aviso set_mode(0): {exc}")
                if not self.cached_settings:
                    try:
                        self._load_settings_locked(c)
                    except Exception as exc:
                        self.add_event(f"Aviso ao ler Menu.xml inicial: {exc}")
                return {"ok": True, "state": self.get_state()}
            except Exception as exc:
                self.last_error = str(exc)
                self._disconnect_locked()
                self.add_event(f"Falha ao conectar: {exc}")
                return {"ok": False, "error": str(exc), "state": self.get_state()}

    def _load_settings_locked(self, c: GPSocketClient) -> list[dict]:
        xml_bytes = c.get_parameter_file()
        parsed = parse_menu_xml(xml_bytes)
        for st in parsed:
            if st["id_int"] == 0x209 and st["values"]:
                self.firmware = st["values"][0]["name"]
            try:
                raw = c.get_parameter(st["id_int"])
                st["current_int"] = int.from_bytes(raw, "little") if raw else None
                st["current_hex"] = raw.hex(" ")
            except Exception as exc:
                st["current_int"] = None
                st["error"] = str(exc)
        self.cached_settings = parsed
        self.add_event(f"Configuracoes carregadas ({len(parsed)} itens, FW={self.firmware or '?'})")
        return parsed

    def get_settings(self) -> dict:
        with self.lock:
            try:
                c = self._ensure_connected_locked()
                settings = self._load_settings_locked(c)
                return {"ok": True, "firmware": self.firmware, "settings": settings}
            except Exception as exc:
                self.last_error = str(exc)
                self._disconnect_locked()
                self.add_event(f"Erro em get_settings: {exc}")
                return {"ok": False, "error": str(exc), "settings": self.cached_settings}

    def set_setting(self, param_id: int, value_int: int) -> dict:
        with self.lock:
            try:
                c = self._ensure_connected_locked()
                c.set_parameter(param_id, bytes([value_int & 0xFF]))
                self.add_event(f"Parametro {hex(param_id)} alterado para {hex(value_int)}")
                settings = self._load_settings_locked(c)
                return {"ok": True, "settings": settings}
            except Exception as exc:
                self.last_error = str(exc)
                self.add_event(f"Erro ao alterar {hex(param_id)}: {exc}")
                return {"ok": False, "error": str(exc)}

    def toggle_record(self) -> dict:
        with self.lock:
            try:
                c = self._ensure_connected_locked()
                if self.current_mode != MODE_RECORD:
                    c.set_mode(MODE_RECORD)
                    self.current_mode = MODE_RECORD
                c.record_toggle()
                self.recording = not self.recording
                self.add_event("Gravacao alternada: " + ("GRAVANDO" if self.recording else "PARADA"))
                return {"ok": True, "recording": self.recording}
            except Exception as exc:
                self.last_error = str(exc)
                self.add_event(f"Erro em toggle_record: {exc}")
                return {"ok": False, "error": str(exc)}

    def take_photo(self) -> dict:
        self.stop_active_stream()
        with self.lock:
            try:
                c = self._ensure_connected_locked()
                c.capture_picture()
                self.current_mode = MODE_RECORD
                self.add_event("Foto capturada com sucesso")
                return {"ok": True}
            except Exception as exc:
                self.last_error = str(exc)
                self.add_event(f"Erro em take_photo: {exc}")
                try:
                    c.set_mode(MODE_RECORD)
                    self.current_mode = MODE_RECORD
                except Exception:
                    pass
                return {"ok": False, "error": str(exc)}

    def list_files(self) -> dict:
        # Encerra stream RTSP antes de entrar em Playback (camera nao suporta ambos juntos)
        self.stop_active_stream()
        if not self._is_camera_network_active():
            with self.lock:
                self._disconnect_locked()
            return {
                "ok": True,
                "local_fallback": True,
                "files": self.get_local_downloads(),
            }
        with self.lock:
            try:
                c = self._ensure_connected_locked()
                c.set_mode(MODE_PLAYBACK)
                self.current_mode = MODE_PLAYBACK
                time.sleep(0.25)
                files = c.get_file_list()
                items = [
                    _format_file_item(
                        index=f.index,
                        file_num=f.file_num,
                        ftype=f.file_type,
                        name=f.name,
                        timestamp=f.timestamp,
                        size_kb=f.size_kb,
                        local_only=False,
                    )
                    for f in files
                ]
                sd_names = {item["name"] for item in items}
                for local_item in self.get_local_downloads():
                    if local_item["name"] not in sd_names:
                        items.append(local_item)
                self.cached_files = items
                self.add_event(f"Listados {len(items)} arquivos do cartao SD")
                return {"ok": True, "files": items}
            except Exception as exc:
                self.last_error = str(exc)
                self._disconnect_locked()
                self.add_event(f"Erro ao listar SD ({exc}); exibindo arquivos locais")
                local_items = self.get_local_downloads()
                return {
                    "ok": False,
                    "error": str(exc),
                    "files": self.cached_files or local_items,
                    "local_fallback": True,
                }
            finally:
                if self.connected and self.client is not None:
                    try:
                        self.client.set_mode(MODE_RECORD)
                        self.current_mode = MODE_RECORD
                    except Exception:
                        pass

    def _extract_local_thumbnail(self, local_file: Path, thumb_path: Path) -> bool:
        tmp_path = thumb_path.with_suffix(".tmp.jpg")
        try:
            ffmpeg_bin = shutil.which("ffmpeg")
            if local_file.suffix.upper() in (".JPG", ".JPEG", ".PNG") and not ffmpeg_bin:
                shutil.copyfile(local_file, tmp_path)
                tmp_path.replace(thumb_path)
                return True
            if not ffmpeg_bin:
                return False
            for seek_args in (["-ss", "00:00:00.5"], []):
                cmd = [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    *seek_args,
                    "-i",
                    str(local_file),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=960:-1:flags=lanczos,cas=strength=0.35",
                    "-q:v",
                    "2",
                    str(tmp_path),
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
                if res.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                    tmp_path.replace(thumb_path)
                    return True
        except Exception as exc:
            self.add_event(f"Erro ao gerar thumb local de {local_file.name}: {exc}")
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        return False

    def _enhance_camera_thumbnail(self, src_jpg: Path, dst_jpg: Path) -> bool:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return False
        tmp_out = dst_jpg.with_suffix(".enh.jpg")
        try:
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src_jpg),
                "-frames:v",
                "1",
                "-vf",
                "scale=640:480:flags=lanczos,hqdn3d=1.5:1.5:4:4,cas=strength=0.45",
                "-q:v",
                "2",
                str(tmp_out),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
            if res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                tmp_out.replace(dst_jpg)
                return True
        except Exception:
            pass
        finally:
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)
        return False

    def get_thumbnail(self, file_num: int, name: str) -> dict:
        safe_name = Path(name or f"FILE{max(0, file_num):04d}.MOV").name
        hd_thumb = (THUMB_DIR / f"{safe_name}.hd.jpg").resolve()
        cam_thumb = (THUMB_DIR / f"{max(0, file_num)}_{safe_name}.v2.jpg").resolve()
        legacy_cam_thumb = (THUMB_DIR / f"{max(0, file_num)}_{safe_name}.jpg").resolve()
        thumbs_root = str(THUMB_DIR.resolve())
        if not str(hd_thumb).startswith(thumbs_root) or not str(cam_thumb).startswith(thumbs_root):
            return {"ok": False, "error": "Nome invalido"}

        # 1) Prioriza miniatura HD extraida do arquivo 1080p local
        if hd_thumb.is_file() and hd_thumb.stat().st_size > 0:
            return {"ok": True, "path": hd_thumb, "source": "cache_hd", "hd": True}

        local_file = (DOWNLOADS_DIR / safe_name).resolve()
        if (
            str(local_file).startswith(str(DOWNLOADS_DIR.resolve()))
            and local_file.is_file()
            and local_file.stat().st_size > 0
        ):
            if self._extract_local_thumbnail(local_file, hd_thumb):
                self.add_event(f"Miniatura HD local gerada: {safe_name}")
                return {"ok": True, "path": hd_thumb, "source": "local_ffmpeg_hd", "hd": True}

        # 2) Cache ja aprimorado da miniatura da camera
        if cam_thumb.is_file() and cam_thumb.stat().st_size > 0:
            return {"ok": True, "path": cam_thumb, "source": "cache_v2", "hd": False}

        # 3) Aproveita cache antigo 320x240 aplicando upscale + limpeza sem precisar da camera
        if legacy_cam_thumb.is_file() and legacy_cam_thumb.stat().st_size > 0:
            if self._enhance_camera_thumbnail(legacy_cam_thumb, cam_thumb):
                return {"ok": True, "path": cam_thumb, "source": "enhanced_legacy", "hd": False}
            return {"ok": True, "path": legacy_cam_thumb, "source": "legacy", "hd": False}

        if file_num <= 0:
            return {"ok": False, "error": "Arquivo sem ID no cartao SD"}

        self.stop_active_stream()
        tmp_path = cam_thumb.with_suffix(".cam.tmp")
        with self.lock:
            if cam_thumb.is_file() and cam_thumb.stat().st_size > 0:
                return {"ok": True, "path": cam_thumb, "source": "cache_v2", "hd": False}
            try:
                c = self._ensure_connected_locked()
                if self.current_mode != MODE_PLAYBACK:
                    c.set_mode(MODE_PLAYBACK)
                    self.current_mode = MODE_PLAYBACK
                    time.sleep(0.25)
                written = c.get_file_thumbnail(file_num, tmp_path)
                if written <= 0 or not tmp_path.is_file():
                    raise RuntimeError("Camera retornou miniatura vazia")
                raw = tmp_path.read_bytes()
                soi = raw.find(b"\xff\xd8")
                if soi < 0:
                    raise RuntimeError(f"Cabecalho JPEG ausente ({len(raw)} bytes)")
                if soi > 0:
                    raw = raw[soi:]
                eoi = raw.rfind(b"\xff\xd9")
                if eoi > 0 and len(raw) > eoi + 2:
                    raw = raw[: eoi + 2]
                tmp_path.write_bytes(raw)
                if not self._enhance_camera_thumbnail(tmp_path, cam_thumb):
                    tmp_path.replace(cam_thumb)
                self.add_event(f"Miniatura recebida e aprimorada: {safe_name} ({cam_thumb.stat().st_size} B)")
                return {"ok": True, "path": cam_thumb, "source": "camera", "hd": False}
            except Exception as exc:
                self.last_error = str(exc)
                self.add_event(f"Erro miniatura {safe_name} (#{file_num}): {exc}")
                return {"ok": False, "error": str(exc)}
            finally:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

    def download_file(self, file_num: int, name: str) -> dict:
        self.stop_active_stream()
        safe_name = Path(name).name
        dest = DOWNLOADS_DIR / safe_name
        expected_kb = 0
        for cf in self.cached_files:
            if cf.get("file_num") == file_num or cf.get("name") == safe_name:
                expected_kb = int(cf.get("size_kb") or 0)
                break
        total_expected = max(0, expected_kb * 1024)
        t0 = time.time()

        with self.jobs_lock:
            self.active_download = {
                "name": safe_name,
                "file_num": file_num,
                "bytes_done": 0,
                "total_bytes": total_expected,
                "pct": 0,
                "speed_mbps": 0.0,
                "elapsed_s": 0.0,
            }

        def on_chunk(written_bytes: int) -> None:
            dt = max(0.05, time.time() - t0)
            pct = min(99, int(written_bytes * 100 / total_expected)) if total_expected > 0 else 0
            speed = round((written_bytes / (1024 * 1024)) / dt, 2)
            with self.jobs_lock:
                if self.active_download is not None:
                    self.active_download["bytes_done"] = written_bytes
                    self.active_download["pct"] = pct
                    self.active_download["speed_mbps"] = speed
                    self.active_download["elapsed_s"] = round(dt, 1)

        with self.lock:
            try:
                c = self._ensure_connected_locked()
                c.set_mode(MODE_PLAYBACK)
                self.current_mode = MODE_PLAYBACK
                time.sleep(0.25)
                written = c.download_file(file_num, dest, progress_cb=on_chunk)
                hd_thumb = THUMB_DIR / f"{safe_name}.hd.jpg"
                thumb_hd = self._extract_local_thumbnail(dest, hd_thumb)
                ver = int(hd_thumb.stat().st_mtime) if thumb_hd and hd_thumb.exists() else int(time.time())
                self.add_event(f"Baixado {safe_name} ({written / (1024 * 1024):.2f} MB)")
                return {
                    "ok": True,
                    "name": safe_name,
                    "bytes": written,
                    "thumb_hd": thumb_hd,
                    "local_url": f"/downloads/{urllib.parse.quote(safe_name)}",
                    "thumb_url": f"/api/thumb/{max(0, file_num)}?name={urllib.parse.quote(safe_name)}&v={ver}",
                }
            except Exception as exc:
                self.last_error = str(exc)
                self.add_event(f"Erro ao baixar {safe_name}: {exc}")
                return {"ok": False, "error": str(exc)}
            finally:
                with self.jobs_lock:
                    self.active_download = None
                if self.connected and self.client is not None:
                    try:
                        self.client.set_mode(MODE_RECORD)
                        self.current_mode = MODE_RECORD
                    except Exception:
                        pass

    def delete_file(self, *, file_num: int, index: int, name: str, scope: str = "sd") -> dict:
        safe_name = Path(name).name
        if scope == "local" or file_num <= 0:
            local_file = (DOWNLOADS_DIR / safe_name).resolve()
            if not str(local_file).startswith(str(DOWNLOADS_DIR.resolve())) or not local_file.is_file():
                return {"ok": False, "error": "Arquivo local nao encontrado"}
            local_file.unlink(missing_ok=True)
            (THUMB_DIR / f"{safe_name}.hd.jpg").unlink(missing_ok=True)
            self.cached_files = [f for f in self.cached_files if f.get("name") != safe_name]
            self.add_event(f"Excluido do Mac: {safe_name}")
            return {"ok": True, "deleted": safe_name, "scope": "local"}

        self.stop_active_stream()
        target_slot = (index + 1) if index >= 0 else file_num
        with self.lock:
            try:
                c = self._ensure_connected_locked()
                if self.current_mode != MODE_PLAYBACK:
                    c.set_mode(MODE_PLAYBACK)
                    self.current_mode = MODE_PLAYBACK
                    time.sleep(0.25)
                pkt = c.delete_file(target_slot)
                if len(pkt.payload) >= 2 and (pkt.payload[0] | pkt.payload[1]) != 0:
                    raise RuntimeError(f"Camera recusou exclusao (payload={pkt.payload.hex()})")
                for tp in THUMB_DIR.glob(f"*_{safe_name}*"):
                    tp.unlink(missing_ok=True)
                if scope == "both":
                    local_file = DOWNLOADS_DIR / safe_name
                    local_file.unlink(missing_ok=True)
                    (THUMB_DIR / f"{safe_name}.hd.jpg").unlink(missing_ok=True)
                self.cached_files = [f for f in self.cached_files if f.get("name") != safe_name]
                self.add_event(f"Excluido do cartao SD: {safe_name} (slot #{target_slot})")
                return {"ok": True, "deleted": safe_name, "scope": scope}
            except Exception as exc:
                self.last_error = str(exc)
                self.add_event(f"Erro ao excluir {safe_name}: {exc}")
                return {"ok": False, "error": str(exc)}
            finally:
                if self.connected and self.client is not None:
                    try:
                        self.client.set_mode(MODE_RECORD)
                        self.current_mode = MODE_RECORD
                    except Exception:
                        pass

    def _resolve_base_stem(self, name: str) -> str:
        stem = Path(name).stem
        m_proc = re.match(r"^PROC_(.+?)_v\d+$", stem)
        if m_proc:
            return m_proc.group(1)
        m_exp = re.match(r"^EXPORT_(?:2k|4k|whatsapp|gif)_(.+)$", stem)
        if m_exp:
            return m_exp.group(1)
        m_enh = re.match(r"^ENHANCED_(?:cinema|night|stabilize)_(.+)$", stem)
        if m_enh:
            return m_enh.group(1)
        return stem

    def _find_original_file(self, base_stem: str) -> Path | None:
        for ext in (".MOV", ".mov", ".MP4", ".mp4", ".AVI", ".avi"):
            cand = DOWNLOADS_DIR / f"{base_stem}{ext}"
            if cand.is_file():
                return cand
        return None

    def _list_proc_versions(self, base_stem: str) -> list[tuple[int, Path]]:
        found: list[tuple[int, Path]] = []
        prefix = f"PROC_{base_stem}_v"
        for p in DOWNLOADS_DIR.iterdir():
            if not p.is_file() or p.suffix.lower() != ".mp4":
                continue
            if p.stem.startswith(prefix):
                tail = p.stem[len(prefix) :]
                if tail.isdigit():
                    found.append((int(tail), p))
        found.sort(key=lambda x: x[0])
        return found

    def get_video_versions(self, name: str) -> dict:
        safe_name = Path(name).name
        base_stem = self._resolve_base_stem(safe_name)
        orig = self._find_original_file(base_stem)
        versions = self._list_proc_versions(base_stem)

        items: list[dict] = []
        if orig and orig.is_file():
            skb = max(1, orig.stat().st_size // 1024)
            items.append(
                {
                    "version": 0,
                    "label": "Original",
                    "name": orig.name,
                    "size_kb": skb,
                    "size_display": f"{skb / 1024:.1f} MB" if skb >= 1024 else f"{skb} KB",
                    "local_url": f"/downloads/{urllib.parse.quote(orig.name)}",
                }
            )
        for ver_num, p in versions:
            skb = max(1, p.stat().st_size // 1024)
            items.append(
                {
                    "version": ver_num,
                    "label": f"v{ver_num}",
                    "name": p.name,
                    "size_kb": skb,
                    "size_display": f"{skb / 1024:.1f} MB" if skb >= 1024 else f"{skb} KB",
                    "local_url": f"/downloads/{urllib.parse.quote(p.name)}",
                }
            )

        next_version = (versions[-1][0] + 1) if versions else 1
        return {
            "ok": True,
            "base_stem": base_stem,
            "has_processed": bool(versions),
            "next_version": next_version,
            "items": items,
        }

    def _build_studio_vf(
        self,
        src: Path,
        params: dict,
        *,
        enforce_initial: bool,
        include_deshake: bool = True,
        include_deband: bool = False,
    ) -> tuple[str, int, int, bool]:
        def clamp(val, lo, hi, default):
            try:
                return max(lo, min(hi, float(val)))
            except (TypeError, ValueError):
                return default

        stab_passes = int(round(clamp(params.get("stab_passes"), 0, 30, 10 if enforce_initial else 0)))
        qual_passes = int(round(clamp(params.get("qual_passes"), 0, 20, 5 if enforce_initial else 1)))
        enforced_initial = False
        if enforce_initial:
            if stab_passes < 10:
                stab_passes = 10
                enforced_initial = True
            if qual_passes < 5:
                qual_passes = 5
                enforced_initial = True

        iso_gain = clamp(params.get("iso_gain"), -0.35, 0.40, 0.00)
        contrast = clamp(params.get("contrast"), 0.65, 1.70, 1.04)
        gamma = clamp(params.get("gamma"), 0.65, 1.70, 0.98)
        saturation = clamp(params.get("saturation"), 0.40, 1.90, 1.05)
        temp = clamp(params.get("temp"), -0.25, 0.25, 0.0)
        sharpness = clamp(params.get("sharpness"), 0.0, 1.0, 0.25)
        denoise = clamp(params.get("denoise"), 0.0, 8.0, 1.5)

        vf_parts: list[str] = []
        wm_filter = self._watermark_filter(str(params.get("watermark", "off")), src)
        if wm_filter:
            vf_parts.append(wm_filter)

        if include_deshake:
            for _ in range(stab_passes):
                vf_parts.append("deshake=x=320:y=100:w=1280:h=680:rx=32:ry=32:blocksize=32:search=less:edge=clamp")

        if include_deband:
            vf_parts.append("deband=1thr=0.015:2thr=0.015:3thr=0.015")

        if qual_passes > 0:
            per_dn = round(max(0.4, min(2.8, (denoise + 0.8) / max(1, qual_passes * 0.75))), 2)
            per_dn_t = round(per_dn * 2.1, 2)
            for _ in range(qual_passes):
                vf_parts.append(f"hqdn3d={per_dn}:{per_dn}:{per_dn_t}:{per_dn_t}")
            # Aplica apenas 1 CAS calibrado no final para nao explodir ruído/tamanho
            final_cas = round(max(0.08, min(0.80, sharpness + min(0.28, qual_passes * 0.022))), 3)
            vf_parts.append(f"cas=strength={final_cas}")
        else:
            if denoise > 0.05:
                dn = round(denoise * 0.6, 2)
                vf_parts.append(f"hqdn3d={dn}:{dn}:{round(dn * 2.2, 2)}:{round(dn * 2.2, 2)}")
            if sharpness > 0.02:
                vf_parts.append(f"cas=strength={round(sharpness, 3)}")

        vf_parts.append(
            f"eq=brightness={iso_gain:.3f}:contrast={contrast:.3f}:gamma={gamma:.3f}:saturation={saturation:.3f}"
        )
        if abs(temp) >= 0.005:
            vf_parts.append(
                f"colorbalance=rs={temp:.3f}:bs={-temp:.3f}:rm={temp * 0.5:.3f}:bm={-temp * 0.5:.3f}"
            )
        return ",".join(vf_parts), stab_passes, qual_passes, enforced_initial

    def _build_studio_gpu_config(
        self,
        params: dict,
        *,
        qual_passes: int,
        hdr_boost: bool,
        bitrate_mbps: float = 18.0,
    ) -> dict:
        def clamp(val, lo, hi, default):
            try:
                return max(lo, min(hi, float(val)))
            except (TypeError, ValueError):
                return default

        sky_default = 0.65 if hdr_boost else 0.0
        sky_rec = clamp(params.get("sky_recovery"), 0.0, 1.0, sky_default)
        return {
            "iso_gain": clamp(params.get("iso_gain"), -0.35, 0.40, 0.00),
            "contrast": clamp(params.get("contrast"), 0.65, 1.70, 1.04),
            "gamma": clamp(params.get("gamma"), 0.65, 1.70, 0.98),
            "saturation": clamp(params.get("saturation"), 0.40, 1.90, 1.05),
            "temp": clamp(params.get("temp"), -0.25, 0.25, 0.0),
            "sharpness": clamp(params.get("sharpness"), 0.0, 1.0, 0.25),
            "denoise": clamp(params.get("denoise"), 0.0, 8.0, 1.5),
            "qual_passes": int(qual_passes),
            "gpu_hdr": bool(hdr_boost),
            "sky_recovery": round(sky_rec, 3),
            "lens_linear": bool(params.get("lens_linear", True)),
            "watermark": str(params.get("watermark", "off")).lower(),
            "bitrate_mbps": float(bitrate_mbps),
        }

    def _has_audio_stream(self, src: Path) -> bool:
        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin:
            return True
        try:
            pr = subprocess.run(
                [ffprobe_bin, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type", "-of", "json", str(src)],
                capture_output=True, text=True, timeout=4,
            )
            return bool(json.loads(pr.stdout).get("streams"))
        except Exception:
            return True

    def _build_studio_audio_args(self, src: Path, params: dict, *, bitrate: str = "256k") -> list[str]:
        if not self._has_audio_stream(src):
            return ["-an"]

        if bool(params.get("audio_copy", False)):
            return ["-c:a", "copy"]

        mode = str(params.get("audio_mode", "voz_motor")).lower()
        if mode == "mute":
            return ["-an"]

        def clamp(val, lo, hi, default):
            try:
                return max(lo, min(hi, float(val)))
            except (TypeError, ValueError):
                return default

        audio_denoise = clamp(params.get("audio_denoise"), 0.0, 24.0, 12.0)
        audio_gain = clamp(params.get("audio_gain"), -12.0, 12.0, 0.0)

        if mode == "original":
            if abs(audio_gain) >= 0.2:
                return ["-af", f"aresample=48000,volume={audio_gain:.1f}dB,alimiter=limit=0.92:level=disabled", "-c:a", "aac", "-b:a", bitrate]
            return ["-c:a", "aac", "-ar", "48000", "-b:a", bitrate]

        if mode == "voz_foco":
            hp = int(170 + audio_denoise * 4.5)
            lp = 7200
            eq = "equalizer=f=1900:width_type=o:width=1.4:g=4.5"
            nr = min(22.0, audio_denoise + 3.0) if audio_denoise >= 1.0 else 0.0
        else:
            # voz_motor: corta vento e pancadas mantendo corpo do motor + clareza da voz
            hp = int(90 + audio_denoise * 3.5)
            lp = 7600
            eq = "equalizer=f=1800:width_type=o:width=1.5:g=3"
            nr = audio_denoise

        parts = ["aresample=48000", "adeclick=t=2:w=55", f"highpass=f={hp}", f"lowpass=f={lp}"]
        if nr >= 1.0:
            parts.append(f"afftdn=nf=-25:nr={nr:.1f}:nt=w")
        parts.append(eq)
        parts.append("dynaudnorm=f=150:g=11:p=0.85:m=8")
        if abs(audio_gain) >= 0.2:
            parts.append(f"volume={audio_gain:.1f}dB")
        parts.append("alimiter=limit=0.89:level=disabled")
        return ["-af", ",".join(parts), "-c:a", "aac", "-b:a", bitrate]

    def render_preview_clip(self, params: dict) -> dict:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return {"ok": False, "error": "ffmpeg nao encontrado no Mac"}
        safe_name = Path(str(params.get("name", ""))).name
        src = (DOWNLOADS_DIR / safe_name).resolve()
        if not str(src).startswith(str(DOWNLOADS_DIR.resolve())) or not src.is_file():
            return {"ok": False, "error": "Video nao encontrado em downloads/"}

        try:
            ts_s = max(0.0, float(params.get("timestamp_s", 0.0)))
        except (TypeError, ValueError):
            ts_s = 0.0

        use_hybrid = M1_STABILIZE_BIN.is_file()
        stab_engine = "v1" if str(params.get("stab_engine", "v2")).strip().lower() == "v1" else "v2"
        hdr_boost = bool(params.get("gpu_hdr", True))
        use_deband = bool(params.get("deband", False))
        vf, stab_passes, qual_passes, _ = self._build_studio_vf(
            src,
            params,
            enforce_initial=False,
            include_deshake=not use_hybrid,
            include_deband=use_deband,
        )
        audio_args = self._build_studio_audio_args(src, params, bitrate="192k")

        out_name = f"prev_{uuid.uuid4().hex[:10]}.mp4"
        dst = PREVIEWS_DIR / out_name
        tmp_dst = dst.with_name(f".tmp_{out_name}")
        tmp_slice = dst.with_name(f".tmp_slice_{out_name}")
        tmp_stab = dst.with_name(f".tmp_stab_{out_name}")
        tmp_cmd = dst.with_name(f".tmp_cmd_{out_name}.txt")
        tmp_cfg = dst.with_name(f".tmp_cfg_{out_name}.json")

        # Mantem apenas as 8 previas mais recentes para nao acumular disco
        existing = sorted(PREVIEWS_DIR.glob("prev_*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in existing[8:]:
            old.unlink(missing_ok=True)

        t0 = time.time()
        try:
            self.add_event(
                f"Gerando previa real 5s ({f'M1 GPU {stab_engine}' if use_hybrid else 'CPU'}) em {safe_name} (t={ts_s:.1f}s, stab={stab_passes}x, qual={qual_passes}x)..."
            )
            vf_full = f"{vf},curves=all='0/0 0.5/0.5 0.85/0.83 1/0.97'" if (use_hybrid and hdr_boost) else vf
            cmd = None
            sky_rec_val = float(params.get("sky_recovery", 0.65 if hdr_boost else 0.0) or 0.0)
            use_gpu_preview = use_hybrid and not use_deband and stab_engine == "v2" and (stab_passes > 0 or sky_rec_val > 0.02)
            if use_hybrid and (stab_passes > 0 or use_gpu_preview):
                smooth_iters = max(12, min(40, stab_passes * 2)) if stab_passes > 0 else 10
                r_sl = subprocess.run(
                    [
                        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-hwaccel", "videotoolbox", "-ss", f"{ts_s:.3f}", "-t", "5.0", "-i", str(src),
                        "-c:v", "h264_videotoolbox", "-b:v", "22M", "-pix_fmt", "yuv420p", "-an", str(tmp_slice),
                    ],
                    capture_output=True, text=True, timeout=30,
                )
                if r_sl.returncode != 0 or not tmp_slice.is_file():
                    raise RuntimeError(r_sl.stderr.strip() or f"slice exit {r_sl.returncode}")

                rx_arg = "40" if stab_passes > 0 else "0"
                ry_arg = "80" if stab_passes > 0 else "0"
                if stab_engine == "v2" and not use_deband:
                    gpu_cfg = self._build_studio_gpu_config(params, qual_passes=qual_passes, hdr_boost=hdr_boost, bitrate_mbps=16.0)
                    tmp_cfg.write_text(json.dumps(gpu_cfg), encoding="utf-8")
                    r_v2 = subprocess.run(
                        [
                            str(M1_STABILIZE_BIN), "--v2-gpu", str(tmp_slice), str(tmp_stab),
                            "0", "0", str(smooth_iters), rx_arg, ry_arg, "1" if hdr_boost else "0", "4.5",
                            "--filters", str(tmp_cfg),
                        ],
                        capture_output=True, text=True, timeout=45,
                    )
                    if r_v2.returncode != 0 or not tmp_stab.is_file():
                        raise RuntimeError(r_v2.stderr.strip() or f"v2-gpu exit {r_v2.returncode}")
                    if audio_args == ["-an"]:
                        tmp_stab.replace(tmp_dst)
                    else:
                        cmd = [
                            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(tmp_stab),
                            "-ss", f"{ts_s:.3f}", "-t", "5.0", "-i", str(src),
                            "-map", "0:v:0", "-map", "1:a:0?",
                            "-c:v", "copy", *audio_args, "-shortest", "-movflags", "+faststart", str(tmp_dst),
                        ]
                elif stab_engine == "v2":
                    r_v2 = subprocess.run(
                        [
                            str(M1_STABILIZE_BIN), "--v2-gpu", str(tmp_slice), str(tmp_stab),
                            "0", "0", str(smooth_iters), "40", "80", "0", "4.5",
                        ],
                        capture_output=True, text=True, timeout=45,
                    )
                    if r_v2.returncode != 0 or not tmp_stab.is_file():
                        raise RuntimeError(r_v2.stderr.strip() or f"v2-gpu exit {r_v2.returncode}")
                    in_stab = tmp_stab
                    stab_vf = vf_full
                else:
                    r_tr = subprocess.run(
                        [str(M1_STABILIZE_BIN), "--track-cmd", str(tmp_slice), str(tmp_cmd), "0", "0", str(smooth_iters), "32", "32"],
                        capture_output=True, text=True, timeout=30,
                    )
                    if r_tr.returncode != 0 or not tmp_cmd.is_file():
                        raise RuntimeError(r_tr.stderr.strip() or f"track exit {r_tr.returncode}")
                    cmd_esc = str(tmp_cmd).replace(":", "\\:")
                    in_stab = tmp_slice
                    stab_vf = f"pad=iw+64:ih+64:32:32,fillborders=left=32:right=32:top=32:bottom=32:mode=smear,sendcmd=f={cmd_esc},crop=iw-64:ih-64:32:32,{vf_full}"

                if cmd is None and not (stab_engine == "v2" and not use_deband):
                    if audio_args == ["-an"]:
                        cmd = [
                            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                            "-hwaccel", "videotoolbox", "-i", str(in_stab),
                            "-vf", stab_vf, "-c:v", "h264_videotoolbox", "-b:v", "16M", "-pix_fmt", "yuv420p",
                            "-an", "-movflags", "+faststart", str(tmp_dst),
                        ]
                    else:
                        cmd = [
                            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                            "-hwaccel", "videotoolbox", "-i", str(in_stab),
                            "-ss", f"{ts_s:.3f}", "-t", "5.0", "-i", str(src),
                            "-map", "0:v:0", "-map", "1:a:0?",
                            "-vf", stab_vf, "-c:v", "h264_videotoolbox", "-b:v", "16M", "-pix_fmt", "yuv420p",
                            *audio_args, "-shortest", "-movflags", "+faststart", str(tmp_dst),
                        ]
            elif use_hybrid:
                cmd = [
                    ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                    "-hwaccel", "videotoolbox", "-ss", f"{ts_s:.2f}", "-t", "5", "-i", str(src),
                    "-vf", vf_full, "-c:v", "h264_videotoolbox", "-b:v", "16M",
                    "-pix_fmt", "yuv420p", *audio_args, "-movflags", "+faststart", str(tmp_dst),
                ]
            else:
                cmd = [
                    ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{ts_s:.2f}", "-t", "5", "-i", str(src),
                    "-vf", vf_full, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                    "-pix_fmt", "yuv420p", *audio_args, "-movflags", "+faststart", str(tmp_dst),
                ]
            if cmd is not None:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                if res.returncode != 0:
                    raise RuntimeError(res.stderr.strip() or f"ffmpeg exit {res.returncode}")
            if not tmp_dst.is_file() or tmp_dst.stat().st_size == 0:
                raise RuntimeError("Falha ao gerar arquivo da previa 5s")
            tmp_dst.replace(dst)
            dt = round(time.time() - t0, 1)
            self.add_event(f"Previa real 5s pronta ({dt}s · {stab_engine}): {out_name}")
            return {
                "ok": True,
                "preview_url": f"/previews/{urllib.parse.quote(out_name)}",
                "orig_name": safe_name,
                "timestamp_s": round(ts_s, 2),
                "stab_passes": stab_passes,
                "qual_passes": qual_passes,
                "stab_engine": stab_engine,
                "elapsed_s": dt,
            }
        except Exception as exc:
            self.add_event(f"Erro na previa real 5s: {exc}")
            return {"ok": False, "error": str(exc)}
        finally:
            for p_tmp in (tmp_dst, tmp_slice, tmp_stab, tmp_cmd, tmp_cfg):
                if p_tmp.exists():
                    p_tmp.unlink(missing_ok=True)

    def start_enhance_job(self, params: dict) -> dict:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return {"ok": False, "error": "ffmpeg nao encontrado no Mac"}

        safe_name = Path(str(params.get("name", ""))).name
        base_stem = self._resolve_base_stem(safe_name)
        use_original = bool(params.get("use_original", False))

        if use_original:
            orig = self._find_original_file(base_stem)
            src = orig if orig is not None else (DOWNLOADS_DIR / safe_name)
        else:
            src = DOWNLOADS_DIR / safe_name

        src = src.resolve()
        if not str(src).startswith(str(DOWNLOADS_DIR.resolve())) or not src.is_file():
            return {"ok": False, "error": "Arquivo de origem nao encontrado em downloads/"}

        versions = self._list_proc_versions(base_stem)
        next_version = (versions[-1][0] + 1) if versions else 1
        is_initial = next_version == 1
        use_hybrid = M1_STABILIZE_BIN.is_file()
        stab_engine = "v1" if str(params.get("stab_engine", "v2")).strip().lower() == "v1" else "v2"
        use_deband = bool(params.get("deband", False))

        sky_only = bool(params.get("sky_only", False))
        vf, stab_passes, qual_passes, enforced_initial = self._build_studio_vf(
            src,
            params,
            enforce_initial=is_initial and not sky_only,
            include_deshake=not use_hybrid,
            include_deband=use_deband,
        )
        audio_args = self._build_studio_audio_args(src, params, bitrate="256k")
        encode_args = [
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-pix_fmt", "yuv420p", *audio_args, "-movflags", "+faststart",
        ]

        with self.jobs_lock:
            for existing in self.enhance_jobs.values():
                if existing.get("status") == "running":
                    return {"ok": False, "error": f"Ja existe um processamento em andamento ({existing.get('out_name')})"}

        out_name = f"PROC_{base_stem}_v{next_version:02d}.mp4"
        dst = DOWNLOADS_DIR / out_name
        job_id = uuid.uuid4().hex[:10]
        self.save_studio_preset(src.name, params)
        self.save_studio_preset(out_name, params)

        therm0 = self._get_thermal_status(force=True)
        job_info = {
            "ok": True,
            "job_id": job_id,
            "status": "running",
            "progress": 0,
            "frames": 0,
            "engine": f"m1_hybrid_{stab_engine}" if use_hybrid else "cpu_ffmpeg",
            "stab_engine": stab_engine,
            "thermal_state": therm0.get("state", "nominal"),
            "thermal_peak": therm0.get("state", "nominal"),
            "source_name": src.name,
            "out_name": out_name,
            "version": next_version,
            "stab_passes": stab_passes,
            "qual_passes": qual_passes,
            "enforced_initial": enforced_initial,
            "started_at": time.time(),
            "elapsed_s": 0.0,
            "error": "",
            "result": None,
        }
        with self.jobs_lock:
            self.enhance_jobs[job_id] = job_info

        if use_hybrid:
            hdr_boost = bool(params.get("gpu_hdr", True))
            gpu_cfg = self._build_studio_gpu_config(
                params, qual_passes=qual_passes, hdr_boost=hdr_boost, bitrate_mbps=18.0
            )
            t = threading.Thread(
                target=self._run_hybrid_enhance_worker,
                args=(
                    job_id, ffmpeg_bin, src, dst, base_stem, next_version,
                    vf, stab_passes, qual_passes, audio_args, hdr_boost,
                    stab_engine, gpu_cfg, use_deband,
                ),
                daemon=True,
            )
        else:
            t = threading.Thread(
                target=self._run_enhance_job_worker,
                args=(job_id, ffmpeg_bin, src, dst, base_stem, next_version, vf, stab_passes, qual_passes, encode_args),
                daemon=True,
            )
        t.start()
        self.add_event(
            f"Job {job_id} ({f'M1 GPU Single-Pass ({stab_engine})' if (use_hybrid and stab_engine == 'v2' and not use_deband) else ('M1 GPU+CPU 80% (' + stab_engine + ')' if use_hybrid else 'CPU')}) iniciado: {src.name} -> {out_name} (stab={stab_passes}x, qual={qual_passes}x, thermal={therm0.get('state', 'nominal')})"
        )
        return dict(job_info)

    def _probe_dimensions(self, src: Path) -> tuple[int, int]:
        ffprobe_bin = shutil.which("ffprobe")
        if ffprobe_bin:
            try:
                pr = subprocess.run(
                    [ffprobe_bin, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", str(src)],
                    capture_output=True, text=True, timeout=5,
                )
                st = json.loads(pr.stdout)["streams"][0]
                return int(st["width"]), int(st["height"])
            except Exception:
                pass
        return 1920, 1080

    def _watermark_filter(self, mode: str, src: Path | None = None) -> str | None:
        if mode == "delogo":
            w, h = self._probe_dimensions(src) if src else (1920, 1080)
            x = max(1, min(w - 20, int(w * 0.006)))
            y = max(1, min(h - 20, int(h * 0.930)))
            dw = max(10, min(w - x - 2, int(w * 0.185)))
            dh = max(10, min(h - y - 2, int(h * 0.056)))
            return f"delogo=x={x}:y={y}:w={dw}:h={dh}"
        if mode == "crop":
            return "crop=iw:ih*0.92:0:0,scale=iw:ih:flags=lanczos"
        return None

    def _load_presets_map_locked(self) -> dict:
        if STUDIO_PRESETS_PATH.is_file():
            try:
                data = json.loads(STUDIO_PRESETS_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def get_studio_preset(self, name: str) -> dict:
        safe_name = Path(str(name)).name
        stem = self._resolve_base_stem(safe_name)
        with self.presets_lock:
            all_p = self._load_presets_map_locked()
            preset = all_p.get(safe_name) or all_p.get(f"__stem__:{stem}") or {}
        return {"ok": True, "name": safe_name, "preset": dict(preset)}

    def save_studio_preset(self, name: str, preset: dict) -> dict:
        safe_name = Path(str(name)).name
        if not safe_name or not isinstance(preset, dict):
            return {"ok": False, "error": "Nome ou preset invalido"}
        allowed_keys = {
            "stab_engine", "stab_passes", "qual_passes", "gpu_hdr", "sky_recovery", "lens_linear", "watermark",
            "iso_gain", "contrast", "gamma", "saturation", "temp", "sharpness",
            "denoise", "audio_mode", "audio_denoise", "audio_gain",
            "trim_start", "trim_end", "use_original",
        }
        clean = {k: preset[k] for k in allowed_keys if k in preset}
        clean["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        stem = self._resolve_base_stem(safe_name)
        with self.presets_lock:
            all_p = self._load_presets_map_locked()
            all_p[safe_name] = clean
            all_p[f"__stem__:{stem}"] = clean
            CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
            STUDIO_PRESETS_PATH.write_text(json.dumps(all_p, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "name": safe_name, "preset": clean}

    def trim_video_file(self, params: dict) -> dict:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return {"ok": False, "error": "ffmpeg nao encontrado no Mac"}
        safe_name = Path(str(params.get("name", ""))).name
        src = (DOWNLOADS_DIR / safe_name).resolve()
        if not str(src).startswith(str(DOWNLOADS_DIR.resolve())) or not src.is_file():
            return {"ok": False, "error": "Arquivo nao encontrado em downloads/"}

        total_dur, _fps = self._probe_video_meta(src)
        try:
            start_s = max(0.0, float(params.get("start_s", 0.0)))
            end_s = float(params.get("end_s", total_dur if total_dur > 0 else 0.0))
        except (TypeError, ValueError):
            return {"ok": False, "error": "Tempos de corte invalidos"}
        if total_dur > 0:
            end_s = min(total_dur, end_s)
        dur_s = end_s - start_s
        if dur_s < 0.25:
            return {"ok": False, "error": "O trecho cortado deve ter pelo menos 0,25s"}

        mode = str(params.get("mode", "new")).strip().lower()
        overwrite = mode == "overwrite"
        preset = params.get("preset")
        if isinstance(preset, dict):
            self.save_studio_preset(safe_name, preset)

        if overwrite:
            dst = src
        else:
            base_stem = self._resolve_base_stem(safe_name)
            t0_i = int(round(start_s))
            t1_i = int(round(end_s))
            cand = DOWNLOADS_DIR / f"CUT_{base_stem}_{t0_i}a{t1_i}s.mp4"
            idx_dup = 2
            while cand.exists():
                cand = DOWNLOADS_DIR / f"CUT_{base_stem}_{t0_i}a{t1_i}s_{idx_dup}.mp4"
                idx_dup += 1
            dst = cand

        tmp_dst = dst.with_name(f".tmp_trim_{uuid.uuid4().hex[:8]}_{dst.name}")
        has_audio = self._has_audio_stream(src)
        t0 = time.time()
        try:
            cmd = [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-hwaccel", "videotoolbox",
                "-ss", f"{start_s:.3f}", "-t", f"{dur_s:.3f}", "-i", str(src),
                "-c:v", "h264_videotoolbox", "-b:v", "18M", "-pix_fmt", "yuv420p",
            ]
            if has_audio:
                cmd.extend(["-c:a", "aac", "-b:a", "256k", "-ar", "48000"])
            else:
                cmd.append("-an")
            cmd.extend(["-movflags", "+faststart", str(tmp_dst)])
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if res.returncode != 0 or not tmp_dst.is_file() or tmp_dst.stat().st_size == 0:
                raise RuntimeError(res.stderr.strip() or f"ffmpeg trim exit {res.returncode}")

            tmp_dst.replace(dst)
            for th in THUMB_DIR.glob(f"*{dst.stem}*"):
                th.unlink(missing_ok=True)

            # Preserva alteracoes memorizadas para o video cortado (zerando apenas os marcadores de corte)
            inherited = dict(preset) if isinstance(preset, dict) else self.get_studio_preset(safe_name).get("preset", {})
            if inherited:
                inherited["trim_start"] = 0.0
                inherited["trim_end"] = 0.0
                self.save_studio_preset(dst.name, inherited)

            skb = max(1, dst.stat().st_size // 1024)
            dt = round(time.time() - t0, 1)
            self.add_event(
                f"Corte {'substituido' if overwrite else 'salvo'} ({start_s:.1f}s -> {end_s:.1f}s em {dt}s): {dst.name}"
            )
            return {
                "ok": True,
                "mode": "overwrite" if overwrite else "new",
                "name": dst.name,
                "duration_s": round(dur_s, 2),
                "size_kb": skb,
                "size_display": f"{skb / 1024:.1f} MB" if skb >= 1024 else f"{skb} KB",
                "local_url": f"/downloads/{urllib.parse.quote(dst.name)}?v={int(time.time())}",
                "thumb_url": f"/api/local-thumb/{urllib.parse.quote(dst.name)}?v={int(time.time())}",
                "elapsed_s": dt,
            }
        except Exception as exc:
            self.add_event(f"Erro ao cortar video {safe_name}: {exc}")
            return {"ok": False, "error": str(exc)}
        finally:
            if tmp_dst.exists():
                tmp_dst.unlink(missing_ok=True)

    def capture_video_snapshot(self, params: dict) -> dict:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return {"ok": False, "error": "ffmpeg nao encontrado no Mac"}
        safe_name = Path(str(params.get("name", ""))).name
        src = (DOWNLOADS_DIR / safe_name).resolve()
        if not str(src).startswith(str(DOWNLOADS_DIR.resolve())) or not src.is_file():
            return {"ok": False, "error": "Video nao encontrado em downloads/"}

        try:
            ts_s = max(0.0, float(params.get("timestamp_s", 0.0)))
        except (TypeError, ValueError):
            ts_s = 0.0

        base_stem = self._resolve_base_stem(safe_name)
        ms_tag = int(round(ts_s * 1000))
        out_name = f"SNAP_{base_stem}_{ms_tag:06d}ms.jpg"
        dst = DOWNLOADS_DIR / out_name
        tmp_dst = dst.with_suffix(".tmp.jpg")

        cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{ts_s:.3f}",
            "-i",
            str(src),
            "-frames:v",
            "1",
            "-strict",
            "unofficial",
            "-vf",
            "scale=in_range=limited:out_range=full,format=yuvj420p",
            "-q:v",
            "1",
            str(tmp_dst),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if res.returncode != 0 or not tmp_dst.is_file() or tmp_dst.stat().st_size == 0:
                raise RuntimeError(res.stderr.strip() or f"ffmpeg exit {res.returncode}")
            tmp_dst.replace(dst)
            hd_thumb = THUMB_DIR / f"{out_name}.hd.jpg"
            self._extract_local_thumbnail(dst, hd_thumb)
            size_kb = max(1, dst.stat().st_size // 1024)
            ver = int(hd_thumb.stat().st_mtime) if hd_thumb.exists() else int(time.time())
            self.add_event(f"Frame 1080p capturado: {out_name} ({size_kb} KB)")
            return {
                "ok": True,
                "name": out_name,
                "kind": "photo",
                "timestamp_s": round(ts_s, 3),
                "size_kb": size_kb,
                "size_display": f"{size_kb / 1024:.1f} MB" if size_kb >= 1024 else f"{size_kb} KB",
                "local_url": f"/downloads/{urllib.parse.quote(out_name)}",
                "thumb_url": f"/api/thumb/0?name={urllib.parse.quote(out_name)}&v={ver}",
            }
        except Exception as exc:
            self.add_event(f"Erro ao capturar frame de {safe_name}: {exc}")
            return {"ok": False, "error": str(exc)}
        finally:
            if tmp_dst.exists():
                tmp_dst.unlink(missing_ok=True)

    def start_export_job(self, params: dict) -> dict:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return {"ok": False, "error": "ffmpeg nao encontrado no Mac"}
        safe_name = Path(str(params.get("name", ""))).name
        src = (DOWNLOADS_DIR / safe_name).resolve()
        if not str(src).startswith(str(DOWNLOADS_DIR.resolve())) or not src.is_file():
            return {"ok": False, "error": "Video nao encontrado em downloads/"}

        fmt = str(params.get("format", "2k")).lower()
        base_stem = self._resolve_base_stem(safe_name)
        wm = self._watermark_filter(str(params.get("watermark", "off")), src)
        wm_prefix = f"{wm}," if wm else ""

        if fmt == "2k":
            out_name = f"EXPORT_2k_{base_stem}.mp4"
            vf = f"{wm_prefix}deband=1thr=0.015:2thr=0.015:3thr=0.015,hqdn3d=2.0:2.0:5.5:5.5,scale=2560:1440:flags=lanczos,cas=strength=0.40"
            audio_args = self._build_studio_audio_args(src, params, bitrate="256k")
            custom_args = [
                "-vf", vf, "-c:v", "h264_videotoolbox", "-b:v", "22M",
                "-pix_fmt", "yuv420p", *audio_args, "-movflags", "+faststart",
            ]
        elif fmt == "4k":
            out_name = f"EXPORT_4k_{base_stem}.mp4"
            vf = f"{wm_prefix}deband=1thr=0.015:2thr=0.015:3thr=0.015,hqdn3d=1.8:1.8:5.0:5.0,scale=3840:2160:flags=lanczos,cas=strength=0.40"
            audio_args = self._build_studio_audio_args(src, params, bitrate="256k")
            custom_args = [
                "-vf", vf, "-c:v", "h264_videotoolbox", "-b:v", "30M",
                "-pix_fmt", "yuv420p", *audio_args, "-movflags", "+faststart",
            ]
        elif fmt == "whatsapp":
            out_name = f"EXPORT_whatsapp_{base_stem}.mp4"
            vf = f"{wm_prefix}hqdn3d=1.5:1.5:4:4,scale=1280:-2:flags=lanczos,cas=strength=0.30"
            audio_args = self._build_studio_audio_args(src, params, bitrate="96k")
            custom_args = [
                "-vf", vf, "-c:v", "h264_videotoolbox", "-b:v", "2200k",
                "-pix_fmt", "yuv420p", *audio_args, "-movflags", "+faststart",
            ]
        elif fmt == "gif":
            out_name = f"EXPORT_gif_{base_stem}.gif"
            fc = f"{wm_prefix}fps=15,scale=640:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse"
            custom_args = ["-filter_complex", fc, "-loop", "0"]
        else:
            return {"ok": False, "error": f"Formato invalido: {fmt}"}

        with self.jobs_lock:
            for existing in self.enhance_jobs.values():
                if existing.get("status") == "running":
                    return {"ok": False, "error": f"Ja existe um processamento em andamento ({existing.get('out_name')})"}

        dst = DOWNLOADS_DIR / out_name
        job_id = uuid.uuid4().hex[:10]
        job_info = {
            "ok": True,
            "job_id": job_id,
            "status": "running",
            "progress": 0,
            "frames": 0,
            "source_name": src.name,
            "out_name": out_name,
            "format": fmt,
            "started_at": time.time(),
            "elapsed_s": 0.0,
            "error": "",
            "result": None,
        }
        with self.jobs_lock:
            self.enhance_jobs[job_id] = job_info

        t = threading.Thread(
            target=self._run_enhance_job_worker,
            args=(job_id, ffmpeg_bin, src, dst, base_stem, 0, "", 0, 0, custom_args),
            daemon=True,
        )
        t.start()
        self.add_event(f"Exportacao ({fmt}) iniciada: {src.name} -> {out_name}")
        return dict(job_info)

    def _register_job_proc(self, job_id: str, proc: subprocess.Popen) -> None:
        with self.jobs_lock:
            self.job_procs.setdefault(job_id, []).append(proc)

    def _unregister_job_proc(self, job_id: str, proc: subprocess.Popen) -> None:
        with self.jobs_lock:
            plist = self.job_procs.get(job_id)
            if plist and proc in plist:
                plist.remove(proc)

    def _is_job_cancelled(self, job_id: str) -> bool:
        with self.jobs_lock:
            return (self.enhance_jobs.get(job_id) or {}).get("status") == "cancelled"

    def _probe_video_meta(self, src: Path) -> tuple[float, float]:
        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin:
            return 0.0, 30.0
        try:
            pr = subprocess.run(
                [ffprobe_bin, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "format=duration:stream=r_frame_rate,duration", "-of", "json", str(src)],
                capture_output=True, text=True, timeout=5,
            )
            data = json.loads(pr.stdout)
            dur = float((data.get("format") or {}).get("duration") or 0.0)
            st = (data.get("streams") or [{}])[0]
            if dur <= 0.0:
                dur = float(st.get("duration") or 0.0)
            rate_str = str(st.get("r_frame_rate") or "30/1")
            if "/" in rate_str:
                num, den = rate_str.split("/", 1)
                fps = float(num) / max(1.0, float(den))
            else:
                fps = float(rate_str)
            return dur, max(1.0, fps)
        except Exception:
            return 0.0, 30.0

    def _finalize_enhance_result(
        self,
        job_id: str,
        dst: Path,
        base_stem: str,
        version: int,
        stab_passes: int,
        qual_passes: int,
    ) -> None:
        hd_thumb = THUMB_DIR / f"{dst.name}.hd.jpg"
        self._extract_local_thumbnail(dst, hd_thumb)
        size_kb = max(1, dst.stat().st_size // 1024)
        ver_ts = int(hd_thumb.stat().st_mtime) if hd_thumb.exists() else int(time.time())
        result = {
            "ok": True,
            "name": dst.name,
            "kind": "photo" if dst.suffix.lower() == ".gif" else "video",
            "base_stem": base_stem,
            "version": version,
            "label": f"v{version}" if version > 0 else dst.stem,
            "stab_passes": stab_passes,
            "qual_passes": qual_passes,
            "size_kb": size_kb,
            "size_display": f"{size_kb / 1024:.1f} MB" if size_kb >= 1024 else f"{size_kb} KB",
            "local_url": f"/downloads/{urllib.parse.quote(dst.name)}",
            "thumb_url": f"/api/thumb/0?name={urllib.parse.quote(dst.name)}&v={ver_ts}",
        }
        with self.jobs_lock:
            j = self.enhance_jobs.get(job_id)
            if j:
                j["status"] = "done"
                j["progress"] = 100
                j["finished_at"] = time.time()
                j["elapsed_s"] = round(time.time() - j["started_at"], 1)
                j["result"] = result
        self.add_event(
            f"Pos-processamento concluido: {dst.name} ({result['size_display']}, {self.enhance_jobs[job_id]['elapsed_s']}s)"
        )

    def _run_managed_subprocess(self, job_id: str, cmd: list[str]) -> None:
        if self._is_job_cancelled(job_id):
            raise RuntimeError("cancelled")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self._register_job_proc(job_id, proc)
        try:
            out, err = proc.communicate()
            if self._is_job_cancelled(job_id):
                raise RuntimeError("cancelled")
            if proc.returncode != 0:
                raise RuntimeError((err or out or "").strip() or f"exit {proc.returncode}")
        finally:
            self._unregister_job_proc(job_id, proc)

    def _run_thermal_bounded_chunks(
        self,
        job_id: str,
        n_chunks: int,
        worker_fn,
        *,
        max_nominal: int = 3,
        max_fair: int = 1,
    ) -> None:
        """Despacha chunks respeitando teto termico .fair (nivel 1) e 8 GB unificados."""
        next_idx = 0
        in_flight: set[concurrent.futures.Future] = set()
        peak_lvl = 0
        order_names = ["nominal", "fair", "serious", "critical"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, max_nominal)) as pool:
            while next_idx < n_chunks or in_flight:
                if self._is_job_cancelled(job_id):
                    break

                th = self._get_thermal_status()
                lvl = int(th.get("level", 0))
                st_name = str(th.get("state", "nominal"))
                low_power = bool(th.get("low_power", False))
                peak_lvl = max(peak_lvl, lvl)

                with self.jobs_lock:
                    j = self.enhance_jobs.get(job_id)
                    if j and j["status"] == "running":
                        j["thermal_state"] = st_name
                        j["thermal_peak"] = order_names[min(3, max(0, peak_lvl))]

                if lvl >= 2:
                    # Acima do teto .fair: nao lanca novo chunk ate resfriar
                    allowed = 0
                elif lvl == 1:
                    # Teto .fair atingido: reduz para no maximo max_fair worker
                    allowed = max(1, max_fair)
                else:
                    allowed = max(1, min(max_nominal, 2 if low_power and max_nominal >= 3 else max_nominal))

                while next_idx < n_chunks and len(in_flight) < allowed:
                    if self._is_job_cancelled(job_id):
                        break
                    in_flight.add(pool.submit(worker_fn, next_idx))
                    next_idx += 1
                    if lvl == 1 and next_idx < n_chunks:
                        time.sleep(0.25)

                if not in_flight:
                    if next_idx < n_chunks:
                        time.sleep(0.8)
                    continue

                done, in_flight = concurrent.futures.wait(
                    in_flight,
                    timeout=0.5,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for fut in done:
                    fut.result()

    def _run_hybrid_enhance_worker(
        self,
        job_id: str,
        ffmpeg_bin: str,
        src: Path,
        dst: Path,
        base_stem: str,
        version: int,
        vf: str,
        stab_passes: int,
        qual_passes: int,
        audio_args: list[str],
        hdr_boost: bool,
        stab_engine: str = "v2",
        gpu_cfg: dict | None = None,
        use_deband: bool = False,
    ) -> None:
        tmp_dst = dst.with_name(f".tmp_{dst.name}")
        work_dir = CAPTURES_DIR / f"_hybrid_{job_id}"
        work_dir.mkdir(parents=True, exist_ok=True)
        caf_proc = None
        try:
            caf_bin = shutil.which("caffeinate")
            if caf_bin:
                try:
                    caf_proc = subprocess.Popen(
                        [caf_bin, "-i", "-w", str(os.getpid())],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    caf_proc = None

            total_dur, _fps = self._probe_video_meta(src)
            if total_dur <= 0.2:
                total_dur = 5.0

            do_audio = audio_args != ["-an"]
            audio_copy = audio_args == ["-c:a", "copy"]
            aud_path = work_dir / "audio.m4a"

            # Divide em segmentos sem reencodar (0.3s) para eliminar seek linear no AVAssetReader
            if total_dur >= 14.0:
                seg_time = max(10, int(round(total_dur / 6.0)))
                seg_pattern = work_dir / "seg_%02d.mp4"
                self._run_managed_subprocess(
                    job_id,
                    [
                        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(src), "-f", "segment", "-segment_time", str(seg_time),
                        "-c:v", "copy", "-an", "-reset_timestamps", "1", str(seg_pattern),
                    ],
                )
                seg_paths = sorted(work_dir.glob("seg_*.mp4"))
                is_temp_segs = True
            else:
                seg_paths = [src]
                is_temp_segs = False

            if not seg_paths:
                raise RuntimeError("Nenhum segmento gerado na divisao")
            n_chunks = len(seg_paths)
            cmd_paths = [work_dir / f"cmd_{i:02d}.txt" for i in range(n_chunks)]
            stab_paths = [work_dir / f"stab_{i:02d}.mp4" for i in range(n_chunks)]
            out_paths = [work_dir / f"out_{i:02d}.mp4" for i in range(n_chunks)]

            sky_rec_val = float((gpu_cfg or {}).get("sky_recovery", 0.0) or 0.0)
            single_pass_v2 = bool(
                gpu_cfg is not None and not use_deband
                and ((stab_engine == "v2" and stab_passes > 0) or (stab_passes == 0 and sky_rec_val > 0.02))
            )
            filters_json_path = work_dir / "filters.json"
            if single_pass_v2 and gpu_cfg is not None:
                filters_json_path.write_text(json.dumps(gpu_cfg), encoding="utf-8")

            smooth_iters = max(16, min(40, stab_passes * 2)) if stab_passes > 0 else 10
            rx_arg = "40" if stab_passes > 0 else "0"
            ry_arg = "80" if stab_passes > 0 else "0"
            vf_base = f"{vf},curves=all='0/0 0.5/0.5 0.85/0.83 1/0.97'" if hdr_boost else vf

            done_s1 = 0
            s1_lock = threading.Lock()

            def run_track_chunk(idx: int) -> None:
                nonlocal done_s1
                if single_pass_v2:
                    cmd = [
                        str(M1_STABILIZE_BIN),
                        "--v2-gpu",
                        str(seg_paths[idx]),
                        str(out_paths[idx]),
                        "0",
                        "0",
                        str(smooth_iters),
                        rx_arg,
                        ry_arg,
                        "1" if hdr_boost else "0",
                        "4.5",
                        "--filters",
                        str(filters_json_path),
                    ]
                    self._run_managed_subprocess(job_id, cmd)
                    if is_temp_segs:
                        seg_paths[idx].unlink(missing_ok=True)
                elif stab_passes > 0:
                    if stab_engine == "v2":
                        cmd = [
                            str(M1_STABILIZE_BIN),
                            "--v2-gpu",
                            str(seg_paths[idx]),
                            str(stab_paths[idx]),
                            "0",
                            "0",
                            str(smooth_iters),
                            "40",
                            "80",
                            "0",
                            "4.5",
                        ]
                    else:
                        cmd = [
                            str(M1_STABILIZE_BIN),
                            "--track-cmd",
                            str(seg_paths[idx]),
                            str(cmd_paths[idx]),
                            "0",
                            "0",
                            str(smooth_iters),
                            "32",
                            "32",
                        ]
                    self._run_managed_subprocess(job_id, cmd)
                with s1_lock:
                    done_s1 += 1
                    pct = (
                        min(94, 4 + int(done_s1 / n_chunks * 90))
                        if single_pass_v2
                        else min(38, 4 + int(done_s1 / n_chunks * 34))
                    )
                with self.jobs_lock:
                    j = self.enhance_jobs.get(job_id)
                    if j and j["status"] == "running":
                        j["progress"] = pct
                        j["elapsed_s"] = round(time.time() - j["started_at"], 1)

            def run_audio_cpu() -> None:
                if not do_audio or audio_copy:
                    return
                cmd = [
                    ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(src), "-vn", *audio_args, str(aud_path),
                ]
                self._run_managed_subprocess(job_id, cmd)

            # Fase 1: GPU/ANE (single-pass v2 ou track) + Audio CPU paralelo sob teto .fair
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as stage1_pool:
                fut_aud = stage1_pool.submit(run_audio_cpu)
                self._run_thermal_bounded_chunks(
                    job_id, n_chunks, run_track_chunk, max_nominal=3, max_fair=1
                )
                fut_aud.result()

            if self._is_job_cancelled(job_id):
                return

            if not single_pass_v2:
                done_s2 = 0
                s2_lock = threading.Lock()

                def run_cpu_chunk(idx: int) -> None:
                    nonlocal done_s2
                    if stab_passes > 0 and stab_engine == "v2" and stab_paths[idx].is_file():
                        in_vid = stab_paths[idx]
                        chunk_vf = vf_base
                    elif stab_passes > 0 and cmd_paths[idx].is_file():
                        in_vid = seg_paths[idx]
                        cmd_esc = str(cmd_paths[idx]).replace(":", "\\:")
                        chunk_vf = (
                            "pad=iw+64:ih+64:32:32,"
                            "fillborders=left=32:right=32:top=32:bottom=32:mode=smear,"
                            f"sendcmd=f={cmd_esc},"
                            "crop=iw-64:ih-64:32:32,"
                            f"{vf_base}"
                        )
                    else:
                        in_vid = seg_paths[idx]
                        chunk_vf = vf_base
                    cmd = [
                        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-hwaccel", "videotoolbox",
                        "-i", str(in_vid),
                        "-vf", chunk_vf,
                        "-c:v", "h264_videotoolbox", "-b:v", "18M",
                        "-pix_fmt", "yuv420p", "-an",
                        str(out_paths[idx]),
                    ]
                    self._run_managed_subprocess(job_id, cmd)
                    if is_temp_segs:
                        seg_paths[idx].unlink(missing_ok=True)
                    stab_paths[idx].unlink(missing_ok=True)
                    cmd_paths[idx].unlink(missing_ok=True)
                    with s2_lock:
                        done_s2 += 1
                        pct = min(94, 38 + int(done_s2 / n_chunks * 56))
                    with self.jobs_lock:
                        j = self.enhance_jobs.get(job_id)
                        if j and j["status"] == "running":
                            j["progress"] = pct
                            j["elapsed_s"] = round(time.time() - j["started_at"], 1)

                # Fase 2 (apenas v1 / deband): workers CPU sob teto termico .fair
                self._run_thermal_bounded_chunks(
                    job_id, n_chunks, run_cpu_chunk, max_nominal=6, max_fair=2
                )

            if self._is_job_cancelled(job_id):
                return

            # Fase 3: concat lossless + mux do audio 48kHz 256k
            concat_txt = work_dir / "concat.txt"
            with open(concat_txt, "w", encoding="utf-8") as fp:
                for p in out_paths:
                    fp.write(f"file '{p}'\n")
            mux_cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_txt)]
            if audio_copy:
                mux_cmd.extend(["-i", str(src), "-map", "0:v:0", "-map", "1:a:0?"])
            elif do_audio and aud_path.is_file():
                mux_cmd.extend(["-i", str(aud_path), "-map", "0:v:0", "-map", "1:a:0"])
            mux_cmd.extend(["-c", "copy", "-movflags", "+faststart", str(tmp_dst)])
            self._run_managed_subprocess(job_id, mux_cmd)

            if self._is_job_cancelled(job_id):
                return
            if not tmp_dst.is_file() or tmp_dst.stat().st_size == 0:
                raise RuntimeError("Falha ao concatenar arquivo final hibrido")

            with self.jobs_lock:
                j = self.enhance_jobs.get(job_id)
                if j:
                    j["progress"] = 99
            tmp_dst.replace(dst)
            self._finalize_enhance_result(job_id, dst, base_stem, version, stab_passes, qual_passes)
        except Exception as exc:
            if self._is_job_cancelled(job_id):
                self.add_event(f"Job {job_id} cancelado pelo usuario")
                return
            with self.jobs_lock:
                j = self.enhance_jobs.get(job_id)
                if j:
                    j["status"] = "error"
                    j["error"] = str(exc)
                    j["finished_at"] = time.time()
                    j["elapsed_s"] = round(time.time() - j["started_at"], 1)
            self.add_event(f"Erro job hibrido {job_id}: {exc}")
        finally:
            if caf_proc is not None and caf_proc.poll() is None:
                try:
                    caf_proc.terminate()
                except Exception:
                    pass
            with self.jobs_lock:
                self.job_procs.pop(job_id, None)
            if tmp_dst.exists():
                tmp_dst.unlink(missing_ok=True)
            shutil.rmtree(work_dir, ignore_errors=True)

    def _run_enhance_job_worker(
        self,
        job_id: str,
        ffmpeg_bin: str,
        src: Path,
        dst: Path,
        base_stem: str,
        version: int,
        vf: str,
        stab_passes: int,
        qual_passes: int,
        custom_args: list[str] | None,
    ) -> None:
        tmp_dst = dst.with_name(f".tmp_{dst.name}")
        duration_s, _ = self._probe_video_meta(src)

        encode_args = (
            custom_args
            if custom_args is not None
            else [
                "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart",
            ]
        )
        cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-progress",
            "pipe:1",
            "-nostats",
            "-i",
            str(src),
            *encode_args,
            str(tmp_dst),
        ]
        caf_proc = None
        stderr_tail = ""
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            caf_bin = shutil.which("caffeinate")
            if caf_bin:
                try:
                    caf_proc = subprocess.Popen(
                        [caf_bin, "-i", "-w", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    caf_proc = None
            self._register_job_proc(job_id, proc)
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("frame="):
                    try:
                        fr = int(line.split("=", 1)[1])
                        with self.jobs_lock:
                            j = self.enhance_jobs.get(job_id)
                            if j:
                                j["frames"] = fr
                                j["elapsed_s"] = round(time.time() - j["started_at"], 1)
                    except ValueError:
                        pass
                elif line.startswith("out_time_us=") and duration_s > 0:
                    try:
                        us = int(line.split("=", 1)[1])
                        pct = min(99, max(1, int((us / 1_000_000.0) / duration_s * 100)))
                        with self.jobs_lock:
                            j = self.enhance_jobs.get(job_id)
                            if j:
                                j["progress"] = pct
                                j["elapsed_s"] = round(time.time() - j["started_at"], 1)
                    except ValueError:
                        pass
                elif line == "progress=end":
                    with self.jobs_lock:
                        j = self.enhance_jobs.get(job_id)
                        if j:
                            j["progress"] = 99
            rc = proc.wait()
            if self._is_job_cancelled(job_id):
                self.add_event(f"Job {job_id} cancelado pelo usuario")
                return
            if proc.stderr:
                stderr_tail = proc.stderr.read().strip()
            if rc != 0 or not tmp_dst.is_file() or tmp_dst.stat().st_size == 0:
                raise RuntimeError(stderr_tail or f"ffmpeg exit {rc}")

            tmp_dst.replace(dst)
            self._finalize_enhance_result(job_id, dst, base_stem, version, stab_passes, qual_passes)
        except Exception as exc:
            with self.jobs_lock:
                j = self.enhance_jobs.get(job_id)
                if j:
                    j["status"] = "error"
                    j["error"] = str(exc)
                    j["finished_at"] = time.time()
                    j["elapsed_s"] = round(time.time() - j["started_at"], 1)
            self.add_event(f"Erro job {job_id}: {exc}")
        finally:
            if caf_proc is not None and caf_proc.poll() is None:
                try:
                    caf_proc.terminate()
                except Exception:
                    pass
            with self.jobs_lock:
                self.job_procs.pop(job_id, None)
            if tmp_dst.exists():
                tmp_dst.unlink(missing_ok=True)

    def cancel_enhance_job(self, job_id: str) -> dict:
        with self.jobs_lock:
            j = self.enhance_jobs.get(job_id)
            procs = list(self.job_procs.get(job_id) or [])
            if not j:
                return {"ok": False, "error": "Job nao encontrado"}
            if j.get("status") != "running":
                return {"ok": True, "status": j.get("status")}
            j["status"] = "cancelled"
            j["finished_at"] = time.time()
        for proc in procs:
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        return {"ok": True, "status": "cancelled"}

    def get_enhance_job(self, job_id: str) -> dict:
        with self.jobs_lock:
            j = self.enhance_jobs.get(job_id)
            if not j:
                return {"ok": False, "error": "Job nao encontrado"}
            copy_j = dict(j)
            if copy_j["status"] == "running":
                copy_j["elapsed_s"] = round(time.time() - copy_j["started_at"], 1)
            return copy_j

    def prepare_live_stream(self) -> str:
        if self.rtsp_url_override:
            return self.rtsp_url_override
        with self.lock:
            c = self._ensure_connected_locked()
            if self.current_mode != MODE_RECORD:
                c.set_mode(MODE_RECORD)
                self.current_mode = MODE_RECORD
                time.sleep(0.2)
        return f"rtsp://{self.ip}:{DEFAULT_STREAM_PORT}/?action=stream"


class CameraHTTPHandler(BaseHTTPRequestHandler):
    controller: CameraController

    def log_message(self, format: str, *args) -> None:
        # Registra chamadas importantes (ignora polling e cache de thumbs)
        path = getattr(self, "path", "")
        if not path.startswith(("/api/state", "/api/thumb/", "/api/enhance/status/")):
            self.controller.add_event(f"HTTP {format % args}")

    def _send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return

        if path == "/" or path == "/index.html":
            index_file = WEB_DIR / "index.html"
            if not index_file.exists():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            data = index_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/state":
            self._send_json(self.controller.get_state())
            return

        if path == "/api/settings":
            res = self.controller.get_settings()
            self._send_json(res, 200 if res.get("ok") else 502)
            return

        if path == "/api/files":
            res = self.controller.list_files()
            self._send_json(res, 200 if res.get("ok") else 502)
            return

        if path == "/api/downloads":
            self._send_json({"ok": True, "files": self.controller.get_local_downloads()})
            return

        if path == "/api/files/versions":
            qs = urllib.parse.parse_qs(parsed.query)
            name = qs.get("name", [""])[0]
            self._send_json(self.controller.get_video_versions(name))
            return

        if path == "/api/files/preset":
            qs = urllib.parse.parse_qs(parsed.query)
            name = qs.get("name", [""])[0]
            self._send_json(self.controller.get_studio_preset(name))
            return

        if path.startswith("/api/enhance/status/"):
            job_id = path[len("/api/enhance/status/") :].strip("/")
            res = self.controller.get_enhance_job(job_id)
            self._send_json(res, 200 if res.get("ok") else 404)
            return

        if path.startswith("/api/thumb/"):
            raw_id = path[len("/api/thumb/") :].strip("/")
            try:
                file_num = int(raw_id)
            except ValueError:
                self._send_json({"ok": False, "error": "ID invalido"}, 400)
                return
            qs = urllib.parse.parse_qs(parsed.query)
            name = qs.get("name", [""])[0]
            res = self.controller.get_thumbnail(file_num, name)
            if not res.get("ok"):
                self._send_json(res, 404)
                return
            thumb_bytes = Path(res["path"]).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(thumb_bytes)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(thumb_bytes)
            return

        if path == "/api/live.mjpg":
            self._handle_mjpeg_stream()
            return

        if path.startswith("/downloads/"):
            fname = urllib.parse.unquote(path[len("/downloads/") :])
            target = (DOWNLOADS_DIR / fname).resolve()
            if not str(target).startswith(str(DOWNLOADS_DIR.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._serve_file_with_range(target)
            return

        if path.startswith("/previews/"):
            fname = urllib.parse.unquote(path[len("/previews/") :])
            target = (PREVIEWS_DIR / fname).resolve()
            if not str(target).startswith(str(PREVIEWS_DIR.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._serve_file_with_range(target)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/ui-event":
            body = self._read_json_body()
            ev = body.get("event", "unknown")
            detail = body.get("detail", "")
            self.controller.add_event(f"UI [{ev}] {detail}".strip())
            self._send_json({"ok": True})
            return

        if path == "/api/connect":
            res = self.controller.connect_and_prepare()
            self._send_json(res, 200 if res.get("ok") else 502)
            return

        if path == "/api/live/stop":
            self.controller.stop_active_stream()
            self._send_json({"ok": True})
            return

        if path == "/api/record":
            res = self.controller.toggle_record()
            self._send_json(res, 200 if res.get("ok") else 502)
            return

        if path == "/api/photo":
            res = self.controller.take_photo()
            self._send_json(res, 200 if res.get("ok") else 502)
            return

        if path == "/api/settings":
            body = self._read_json_body()
            pid = int(str(body.get("id", "0")), 0)
            val = int(str(body.get("value", "0")), 0)
            res = self.controller.set_setting(pid, val)
            self._send_json(res, 200 if res.get("ok") else 502)
            return

        if path == "/api/files/download":
            body = self._read_json_body()
            file_num = int(body["file_num"])
            name = str(body["name"])
            res = self.controller.download_file(file_num, name)
            self._send_json(res, 200 if res.get("ok") else 502)
            return

        if path == "/api/files/delete":
            body = self._read_json_body()
            res = self.controller.delete_file(
                file_num=int(body.get("file_num", -1)),
                index=int(body.get("index", -1)),
                name=str(body.get("name", "")),
                scope=str(body.get("scope", "sd")),
            )
            self._send_json(res, 200 if res.get("ok") else 502)
            return

        if path == "/api/files/enhance":
            body = self._read_json_body()
            res = self.controller.start_enhance_job(body)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path.startswith("/api/enhance/cancel/"):
            job_id = path[len("/api/enhance/cancel/") :].strip("/")
            res = self.controller.cancel_enhance_job(job_id)
            self._send_json(res, 200 if res.get("ok") else 404)
            return

        if path == "/api/files/snapshot":
            body = self._read_json_body()
            res = self.controller.capture_video_snapshot(body)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/files/export":
            body = self._read_json_body()
            res = self.controller.start_export_job(body)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/files/preview-clip":
            body = self._read_json_body()
            res = self.controller.render_preview_clip(body)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/files/preset":
            body = self._read_json_body()
            res = self.controller.save_studio_preset(body.get("name", ""), body.get("preset", body))
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/files/trim":
            body = self._read_json_body()
            res = self.controller.trim_video_file(body)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/open-downloads":
            DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(["open", str(DOWNLOADS_DIR)])
            self._send_json({"ok": True, "path": str(DOWNLOADS_DIR)})
            return

        if path == "/api/open-ffplay":
            self.controller.stop_active_stream()
            ffplay_bin = shutil.which("ffplay")
            if not ffplay_bin:
                self._send_json({"ok": False, "error": "ffplay nao encontrado"}, 404)
                return
            try:
                rtsp_url = self.controller.prepare_live_stream()
                subprocess.Popen(
                    [
                        ffplay_bin,
                        "-rtsp_transport",
                        "tcp",
                        "-fflags",
                        "nobuffer",
                        "-flags",
                        "low_delay",
                        rtsp_url,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.controller.add_event(f"ffplay iniciado para {rtsp_url}")
                self._send_json({"ok": True})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 502)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def _serve_file_with_range(self, target: Path) -> None:
        size = target.stat().st_size
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix.upper() == ".MOV":
            ctype = "video/quicktime"
        ctype = ctype or "application/octet-stream"

        range_hdr = self.headers.get("Range")
        start = 0
        end = size - 1
        status = 200
        if range_hdr and range_hdr.startswith("bytes="):
            m = re.match(r"bytes=(\d+)-(\d*)", range_hdr)
            if m:
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                status = 206

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()

        try:
            with open(target, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _handle_mjpeg_stream(self) -> None:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            self.controller.add_event("Erro live.mjpg: ffmpeg nao encontrado")
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE, "ffmpeg nao encontrado")
            return

        # Garante apenas 1 ffmpeg ativo por vez
        self.controller.stop_active_stream()

        try:
            rtsp_url = self.controller.prepare_live_stream()
        except Exception as exc:
            self.controller.add_event(f"Erro ao preparar live.mjpg: {exc}")
            self.send_error(HTTPStatus.BAD_GATEWAY, str(exc))
            return

        is_rtsp = rtsp_url.startswith("rtsp://")
        cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "warning"]
        if is_rtsp:
            cmd += [
                "-rtsp_transport",
                "tcp",
                "-analyzeduration",
                "2000000",
                "-probesize",
                "2000000",
                "-fflags",
                "nobuffer",
                "-flags",
                "low_delay",
            ]
        else:
            cmd += ["-re", "-stream_loop", "-1"]

        cmd += [
            "-i",
            rtsp_url,
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "5",
            "-r",
            "24",
            "pipe:1",
        ]
        self.controller.add_event(f"Iniciando ffmpeg live: {rtsp_url}")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with self.controller.stream_lock:
            self.controller.active_ffmpeg = proc
            self.controller.live_streaming = True
            self.controller.live_frames = 0

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            try:
                with open(self.controller.ffmpeg_log_path, "a", encoding="utf-8") as flog:
                    flog.write(f"\n=== ffmpeg start {datetime.now().isoformat()} ({rtsp_url}) ===\n")
                    for raw_line in iter(proc.stderr.readline, b""):
                        txt = raw_line.decode("utf-8", errors="replace").strip()
                        if txt:
                            flog.write(txt + "\n")
                            flog.flush()
                            self.controller.add_event(f"ffmpeg: {txt}")
            except Exception:
                pass

        threading.Thread(target=_drain_stderr, daemon=True).start()

        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        buf = bytearray()
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    soi = buf.find(b"\xff\xd8")
                    if soi == -1:
                        buf.clear()
                        break
                    if soi > 0:
                        del buf[:soi]
                    eoi = buf.find(b"\xff\xd9", 2)
                    if eoi == -1:
                        break
                    frame = bytes(buf[: eoi + 2])
                    del buf[: eoi + 2]
                    header = (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                    )
                    self.wfile.write(header + frame + b"\r\n")
                    self.wfile.flush()
                    self.controller.live_frames += 1
                    if self.controller.live_frames == 1:
                        self.controller.add_event("Primeiro frame MJPEG entregue ao navegador!")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.controller.add_event(f"Stream live.mjpg encerrado (frames={self.controller.live_frames})")
            with self.controller.stream_lock:
                if self.controller.active_ffmpeg is proc:
                    self.controller.active_ffmpeg = None
                    self.controller.live_streaming = False
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Servidor Web App da Camera Generalplus")
    parser.add_argument("--ip", default=DEFAULT_IP, help="IP da camera (padrao: 192.168.25.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_CMD_PORT, help="Porta TCP (padrao: 8081)")
    parser.add_argument("--listen-port", type=int, default=8765, help="Porta HTTP local (padrao: 8765)")
    parser.add_argument("--rtsp-override", default=None, help="Fonte de video alternativa para testes locais")
    args = parser.parse_args()

    controller = CameraController(args.ip, args.port, rtsp_url_override=args.rtsp_override)

    class BoundHandler(CameraHTTPHandler):
        pass

    BoundHandler.controller = controller

    server = ThreadingHTTPServer(("127.0.0.1", args.listen_port), BoundHandler)
    print(f"CamMac rodando em http://127.0.0.1:{args.listen_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando CamMac...")
    finally:
        controller.stop_active_stream()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
