#!/usr/bin/env python3
"""
Cliente TCP + capturador de telemetria para cameras Generalplus (192.168.25.1:8081)
extraido do binario /Applications/录风者.app (TVGENERALPLUSCamera / TVProtocolAgent).

Toda comunicacao TX/RX e gravada automaticamente em ./captures/ para analise continua.

Uso:
  python3 gp_camera.py status
  python3 gp_camera.py stream [--open]
  python3 gp_camera.py list
  python3 gp_camera.py dump-params
  python3 gp_camera.py download <indice> [--out ./downloads]
  python3 gp_camera.py watch [--interval 3.0]
"""

import argparse
import json
import shutil
import socket
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CAPTURES_DIR = BASE_DIR / "captures"

DEFAULT_IP = "192.168.25.1"
DEFAULT_CMD_PORT = 8081
DEFAULT_STREAM_PORT = 8080

MAGIC = b"GPSOCKET"
PKT_REQ = 1
PKT_ACK = 2
PKT_NAK = 3

MODE_RECORD = 0
MODE_CAPTURE = 1
MODE_PLAYBACK = 2
MODE_MENU = 3

EXT_PREFIX_MAP = {
    0: ("FILE", "MOV"),
    1: ("PICT", "JPG"),
    2: ("SOS", "MOV"),
    ord("A"): ("FILE", "MOV"),
    ord("J"): ("PICT", "JPG"),
    ord("S"): ("SOS", "MOV"),
}


@dataclass
class Packet:
    mode: int
    cmd_type: int
    sub_cmd: int
    error_code: int
    payload: bytes


@dataclass
class CameraFile:
    index: int
    file_num: int
    file_type: int
    name: str
    timestamp: str
    size_kb: int
    extra: bytes


class TelemetryLogger:
    def __init__(self, session_name: str = "session"):
        CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.jsonl_path = CAPTURES_DIR / f"{session_name}_{ts}.jsonl"
        self.latest_log = CAPTURES_DIR / "latest_trace.log"
        self._first_write = True

    def log(self, direction: str, mode: int, cmd_type: int, sub_cmd: int,
            payload: bytes, error_code: int = 0, note: str = "") -> None:
        now = datetime.now().isoformat()
        preview = payload[:512]
        ascii_preview = "".join(chr(b) if 32 <= b < 127 else "." for b in preview)
        rec = {
            "ts": now,
            "dir": direction,
            "mode": mode,
            "cmd": [cmd_type, sub_cmd],
            "err": error_code,
            "len": len(payload),
            "hex": preview.hex(" "),
            "ascii": ascii_preview,
        }
        if note:
            rec["note"] = note

        with open(self.jsonl_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        line = (
            f"[{now}] {direction} mode={mode} cmd=({cmd_type},{sub_cmd}) "
            f"err={error_code} len={len(payload)}"
        )
        if preview:
            line += f" hex={preview[:64].hex(' ')}"
            if len(preview) > 64:
                line += "..."
        if note:
            line += f" ({note})"

        mode_flag = "w" if self._first_write else "a"
        self._first_write = False
        with open(self.latest_log, mode_flag, encoding="utf-8") as f:
            f.write(line + "\n")


class GPSocketClient:
    def __init__(
        self,
        host: str = DEFAULT_IP,
        port: int = DEFAULT_CMD_PORT,
        timeout: float = 8.0,
        logger: TelemetryLogger | None = None,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.logger = logger or TelemetryLogger("session")
        self.sock: socket.socket | None = None

    def connect(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.connect((self.host, self.port))
        self.sock = s

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def __enter__(self) -> "GPSocketClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _recv_exact(self, n: int) -> bytes:
        assert self.sock is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError(f"Conexao encerrada ao ler {n} bytes (recebidos {len(buf)})")
            buf.extend(chunk)
        return bytes(buf)

    def send_packet(self, cmd_type: int, sub_cmd: int, payload: bytes = b"") -> None:
        assert self.sock is not None
        pkt = MAGIC + struct.pack("<HBB", PKT_REQ, cmd_type, sub_cmd) + payload
        self.logger.log("TX", PKT_REQ, cmd_type, sub_cmd, payload)
        self.sock.sendall(pkt)

    def recv_packet(self) -> Packet:
        hdr = self._recv_exact(8)
        while hdr != MAGIC:
            nxt = self._recv_exact(1)
            hdr = hdr[1:] + nxt

        mode, cmd_type, sub_cmd = struct.unpack("<HBB", self._recv_exact(4))
        if mode == PKT_NAK:
            (err_code,) = struct.unpack("<h", self._recv_exact(2))
            self.logger.log("RX", mode, cmd_type, sub_cmd, b"", error_code=err_code)
            return Packet(mode=mode, cmd_type=cmd_type, sub_cmd=sub_cmd, error_code=err_code, payload=b"")
        if mode == PKT_ACK:
            (plen,) = struct.unpack("<H", self._recv_exact(2))
            payload = self._recv_exact(plen) if plen > 0 else b""
            self.logger.log("RX", mode, cmd_type, sub_cmd, payload)
            return Packet(mode=mode, cmd_type=cmd_type, sub_cmd=sub_cmd, error_code=0, payload=payload)
        self.logger.log("RX", mode, cmd_type, sub_cmd, b"", note="unknown mode")
        return Packet(mode=mode, cmd_type=cmd_type, sub_cmd=sub_cmd, error_code=0, payload=b"")

    def request(self, cmd_type: int, sub_cmd: int, payload: bytes = b"") -> Packet:
        self.send_packet(cmd_type, sub_cmd, payload)
        while True:
            pkt = self.recv_packet()
            if pkt.cmd_type == cmd_type and pkt.sub_cmd == sub_cmd:
                if pkt.mode == PKT_NAK:
                    raise RuntimeError(
                        f"Camera retornou NAK para cmd ({cmd_type}, {sub_cmd}): error_code={pkt.error_code}"
                    )
                return pkt

    def get_status(self) -> tuple[tuple[int, int], bytes]:
        for sc in (3, 4):
            try:
                pkt = self.request(0, sc)
                return (0, sc), pkt.payload
            except Exception:
                continue
        raise RuntimeError("Falha ao consultar status em (0,3) e (0,4)")

    def get_parameter_file(self) -> bytes:
        # cmd (0, 2) -> retorna chunks de Menu.xml ate payload vazio (ou padding 0xFF no fim)
        self.send_packet(0, 2)
        buf = bytearray()
        while True:
            pkt = self.recv_packet()
            if pkt.cmd_type != 0 or pkt.sub_cmd != 2:
                continue
            if pkt.mode == PKT_NAK:
                raise RuntimeError(f"GetParameterFile NAK: error_code={pkt.error_code}")
            if not pkt.payload:
                break
            buf.extend(pkt.payload)
        return bytes(buf).rstrip(b"\xff\x00")

    def get_parameter(self, param_id: int) -> bytes:
        # cmd (4, 0) com uint32 LE (confirmado em 0x10026d52c)
        return self.request(4, 0, struct.pack("<I", param_id)).payload

    def set_parameter(self, param_id: int, value: bytes) -> Packet:
        # cmd (4, 1) com uint32 LE param_id + uint8 len + value (confirmado em 0x10026d6c0)
        payload = struct.pack("<IB", param_id, len(value)) + value
        return self.request(4, 1, payload)

    def record_toggle(self) -> Packet:
        # cmd (1, 0) (confirmado em 0x10026c450)
        return self.request(1, 0)

    def capture_picture(self) -> Packet:
        # cmd (2, 0) em MODE_CAPTURE
        self.set_mode(MODE_CAPTURE)
        time.sleep(0.15)
        pkt = self.request(2, 0)
        self.set_mode(MODE_RECORD)
        return pkt

    def set_mode(self, mode: int) -> Packet:
        return self.request(0, 0, bytes([mode & 0xFF]))

    def restart_streaming(self) -> Packet:
        return self.request(2, 0)

    def get_file_count(self) -> int:
        pkt = self.request(3, 2)
        if len(pkt.payload) >= 2:
            return struct.unpack("<H", pkt.payload[:2])[0]
        if len(pkt.payload) == 1:
            return pkt.payload[0]
        return 0

    def get_file_list(self) -> list[CameraFile]:
        total = self.get_file_count()
        files: list[CameraFile] = []
        if total <= 0:
            return files

        start = 0
        while start < total:
            req_payload = struct.pack("<BH", 0, start)
            pkt = self.request(3, 3, req_payload)
            data = pkt.payload
            if not data:
                break
            count = data[0]
            if count == 0:
                break

            rem = len(data) - 1
            extra_len = (rem - 13 * count) // count if count else 0
            stride = 13 + max(extra_len, 0)

            pos = 1
            for i in range(count):
                if pos + 13 > len(data):
                    break
                entry = data[pos : pos + stride]
                pos += stride

                ftype = entry[0]
                file_num = struct.unpack("<H", entry[1:3])[0]
                yy, mm, dd, hh, mi, ss = entry[3:9]
                size_kb = struct.unpack("<I", entry[9:13])[0]
                extra = entry[13:] if len(entry) > 13 else b""

                extra_txt = extra.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
                if extra_txt and any(c.isalnum() for c in extra_txt):
                    name = extra_txt
                else:
                    prefix, ext = EXT_PREFIX_MAP.get(ftype, ("FILE", "MOV"))
                    name = f"{prefix}{file_num:04d}.{ext}"

                ts = f"20{yy:02d}-{mm:02d}-{dd:02d} {hh:02d}:{mi:02d}:{ss:02d}"
                files.append(
                    CameraFile(
                        index=start + i,
                        file_num=file_num,
                        file_type=ftype,
                        name=name,
                        timestamp=ts,
                        size_kb=size_kb,
                        extra=extra,
                    )
                )
            start += count
        return files

    def _download_playback_stream(
        self, sub_cmd: int, index: int, dest_path: Path, progress: bool = False, progress_cb=None
    ) -> int:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        self.send_packet(3, sub_cmd, struct.pack("<H", index))
        total_bytes = 0
        with open(dest_path, "wb") as f:
            while True:
                pkt = self.recv_packet()
                if pkt.cmd_type != 3 or pkt.sub_cmd != sub_cmd:
                    continue
                if pkt.mode == PKT_NAK:
                    raise RuntimeError(f"Playback stream (3,{sub_cmd}) NAK: error_code={pkt.error_code}")
                if not pkt.payload:
                    break
                f.write(pkt.payload)
                total_bytes += len(pkt.payload)
                if progress_cb is not None:
                    progress_cb(total_bytes)
                if progress:
                    print(f"\rBaixando {dest_path.name}: {total_bytes / 1024:.1f} KB", end="", flush=True)
        if progress:
            print()
        return total_bytes

    def download_file(self, index: int, dest_path: Path, progress_cb=None) -> int:
        return self._download_playback_stream(5, index, dest_path, progress=True, progress_cb=progress_cb)

    def get_file_thumbnail(self, index: int, dest_path: Path) -> int:
        """Obtém miniatura JPEG (cmd 3, sub 4 - 25C_GetPlaybackThumbnailCmd) para o arquivo 1-based `index`."""
        return self._download_playback_stream(4, index, dest_path, progress=False)

    def delete_file(self, one_based_index: int) -> Packet:
        """Exclui arquivo do cartao SD (cmd 3, sub 7 - 23C_GetPlaybackDeleteFile)."""
        return self.request(3, 7, struct.pack("<H", one_based_index))


def test_stream_port(host: str, port: int = DEFAULT_STREAM_PORT) -> dict:
    info: dict = {}
    for path in ("/?action=stream", "/"):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(2.5)
        try:
            s.connect((host, port))
            req_opt = f"OPTIONS rtsp://{host}:{port}{path} RTSP/1.0\r\nCSeq: 1\r\n\r\n"
            s.sendall(req_opt.encode("ascii"))
            opt_resp = s.recv(1024).decode("utf-8", errors="replace").strip()

            req_desc = (
                f"DESCRIBE rtsp://{host}:{port}{path} RTSP/1.0\r\n"
                f"CSeq: 2\r\nAccept: application/sdp\r\n\r\n"
            )
            s.sendall(req_desc.encode("ascii"))
            desc_resp = s.recv(4096).decode("utf-8", errors="replace").strip()

            if opt_resp or desc_resp:
                info["path"] = path
                info["options"] = opt_resp
                info["describe"] = desc_resp
                return info
        except Exception as exc:
            info[f"error_{path}"] = str(exc)
        finally:
            s.close()
    return info


def probe_ffprobe(rtsp_url: str) -> str:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return "ffprobe nao encontrado"
    for extra_args in ([], ["-rtsp_transport", "tcp"]):
        try:
            res = subprocess.run(
                [ffprobe, "-v", "error", *extra_args, "-show_streams", "-of", "json", rtsp_url],
                capture_output=True,
                text=True,
                timeout=6,
            )
            out = (res.stdout or res.stderr or "").strip()
            if out and out != "{\n\n}" and out != "{}":
                return out[:1200]
        except Exception as exc:
            last_err = f"ffprobe erro: {exc}"
    return locals().get("last_err", "sem streams no ffprobe")


def dump_all_params(client: GPSocketClient, ip: str) -> dict:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    summary: dict = {"timestamp": datetime.now().isoformat(), "ip": ip}

    try:
        cmd_used, status_raw = client.get_status()
        summary["status_cmd"] = list(cmd_used)
        summary["status_hex"] = status_raw.hex(" ")
        print(f"[STATUS] cmd={cmd_used} ({len(status_raw)} bytes): {status_raw.hex(' ')}", flush=True)
    except Exception as exc:
        summary["status_error"] = str(exc)
        print(f"[STATUS] erro: {exc}", flush=True)

    try:
        xml_bytes = client.get_parameter_file()
        xml_path = CAPTURES_DIR / f"camera_menu_{ts}.xml"
        xml_path.write_bytes(xml_bytes)
        summary["menu_xml_path"] = str(xml_path)
        summary["menu_xml_len"] = len(xml_bytes)
        print(f"[MENU.XML] salvo em {xml_path} ({len(xml_bytes)} bytes)", flush=True)
    except Exception as exc:
        summary["menu_xml_error"] = str(exc)
        print(f"[MENU.XML] erro: {exc}", flush=True)

    try:
        client.set_mode(MODE_PLAYBACK)
        time.sleep(0.25)
        files = client.get_file_list()
        summary["file_count"] = len(files)
        summary["files"] = [
            {
                "index": f.index,
                "num": f.file_num,
                "type": f.file_type,
                "name": f.name,
                "ts": f.timestamp,
                "size_kb": f.size_kb,
                "extra_hex": f.extra.hex(" "),
            }
            for f in files
        ]
        print(f"[FILES] {len(files)} arquivo(s) encontrado(s)", flush=True)
    except Exception as exc:
        summary["files_error"] = str(exc)
        print(f"[FILES] erro: {exc}", flush=True)
    finally:
        # Volta para modo Record/Live para nao bloquear streaming RTSP na porta 8080
        try:
            client.set_mode(MODE_RECORD)
        except Exception:
            pass

    summary["stream_probe"] = test_stream_port(ip)
    snap_path = CAPTURES_DIR / f"snapshot_{ts}.json"
    snap_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[SNAPSHOT] salvo em {snap_path}", flush=True)
    return summary


def probe_http_stream(host: str, port: int = DEFAULT_STREAM_PORT) -> dict:
    import urllib.request

    url = f"http://{host}:{port}/?action=stream"
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "GoPlusProbe/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            chunk = resp.read(512)
            return {
                "url": url,
                "status": resp.status,
                "headers": dict(resp.headers),
                "first_bytes_hex": chunk[:64].hex(" "),
                "bytes_read": len(chunk),
            }
    except Exception as exc:
        return {"url": url, "error": str(exc)}


def run_full_capture(client: GPSocketClient, ip: str) -> dict:
    import xml.etree.ElementTree as ET

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    report: dict = {"timestamp": datetime.now().isoformat(), "ip": ip, "network": {}, "status": {}, "parameters": {}}

    # 1. Rede do MacBook
    for key, cmd in (
        ("en0_ip", ["ipconfig", "getifaddr", "en0"]),
        ("en0_router", ["ipconfig", "getoption", "en0", "router"]),
        ("en0_summary", ["ipconfig", "getsummary", "en0"]),
        ("routes", ["netstat", "-rn", "-f", "inet"]),
        ("arp", ["arp", "-a"]),
        ("ping", ["ping", "-c", "2", "-t", "2", ip]),
    ):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            report["network"][key] = (r.stdout or r.stderr or "").strip()
        except Exception as exc:
            report["network"][key] = f"<err: {exc}>"

    # 2. Status em (0,3) e (0,4)
    for sc in (3, 4):
        try:
            pkt = client.request(0, sc)
            report["status"][f"0_{sc}"] = {"len": len(pkt.payload), "hex": pkt.payload.hex(" ")}
        except Exception as exc:
            report["status"][f"0_{sc}"] = {"error": str(exc)}

    # 3. Menu.xml + leitura de parametros via (4, 0)
    xml_ids: list[int] = []
    try:
        xml_bytes = client.get_parameter_file()
        xml_path = CAPTURES_DIR / f"camera_menu_{ts}.xml"
        xml_path.write_bytes(xml_bytes)
        report["menu_xml_path"] = str(xml_path)
        report["menu_xml_len"] = len(xml_bytes)
        try:
            root = ET.fromstring(xml_bytes.decode("utf-8", errors="replace"))
            for elem in root.findall(".//Setting/ID"):
                if elem.text:
                    xml_ids.append(int(elem.text.strip(), 0))
        except Exception as exc:
            report["menu_xml_parse_error"] = str(exc)
    except Exception as exc:
        report["menu_xml_error"] = str(exc)

    probe_ids = sorted(set(xml_ids) | set(range(0x00, 0x10)) | set(range(0x200, 0x20C)))
    for pid in probe_ids:
        try:
            val = client.get_parameter(pid)
            report["parameters"][hex(pid)] = {
                "len": len(val),
                "hex": val.hex(" "),
                "ascii": "".join(chr(b) if 32 <= b < 127 else "." for b in val),
            }
        except Exception as exc:
            if pid in xml_ids:
                report["parameters"][hex(pid)] = {"error": str(exc)}

    # 4. Playback: lista completa e download de 1 amostra leve (< 2 MB)
    files: list[CameraFile] = []
    try:
        client.set_mode(MODE_PLAYBACK)
        time.sleep(0.25)
        files = client.get_file_list()
        report["file_count"] = len(files)
        report["files"] = [
            {
                "index": f.index,
                "num": f.file_num,
                "type": f.file_type,
                "name": f.name,
                "ts": f.timestamp,
                "size_kb": f.size_kb,
                "extra_hex": f.extra.hex(" "),
            }
            for f in files
        ]
        # Baixa a menor imagem/arquivo abaixo de 2048 KB (usa file_num 1-based)
        candidates = [f for f in files if 0 < f.size_kb <= 2048]
        if candidates:
            sample = min(candidates, key=lambda x: x.size_kb)
            sample_path = CAPTURES_DIR / f"sample_{ts}_{sample.name}"
            written = client.download_file(sample.file_num, sample_path)
            report["sample_download"] = {
                "index": sample.index,
                "file_num": sample.file_num,
                "name": sample.name,
                "expected_kb": sample.size_kb,
                "written_bytes": written,
                "path": str(sample_path),
            }
    except Exception as exc:
        report["files_error"] = str(exc)
    finally:
        try:
            client.set_mode(MODE_RECORD)
            time.sleep(0.2)
        except Exception:
            pass

    # 5. Live stream: ativa e testa RTSP UDP + HTTP + ffprobe mantendo socket 8081 aberto
    try:
        client.restart_streaming()
    except Exception as exc:
        report["restart_streaming_error"] = str(exc)

    report["rtsp_udp_test"] = run_rtsp_udp_test(ip, DEFAULT_STREAM_PORT, duration=3.0)
    report["http_stream_probe"] = probe_http_stream(ip, DEFAULT_STREAM_PORT)
    report["ffprobe"] = probe_ffprobe(f"rtsp://{ip}:{DEFAULT_STREAM_PORT}/?action=stream")

    json_path = CAPTURES_DIR / f"full_report_{ts}.json"
    txt_path = CAPTURES_DIR / f"full_report_{ts}.txt"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    summary_lines = [
        f"Timestamp: {report['timestamp']}",
        f"IP: {ip}",
        f"Status: {report['status']}",
        f"Menu XML len: {report.get('menu_xml_len')}",
        f"Parameters read: {report['parameters']}",
        f"File count: {report.get('file_count')}",
        f"Sample download: {report.get('sample_download')}",
        f"RTSP UDP test: rtp_packets={report['rtsp_udp_test'].get('rtp_packets')} rtp_bytes={report['rtsp_udp_test'].get('rtp_bytes')}",
        f"RTSP SETUP: {report['rtsp_udp_test'].get('setup')}",
        f"RTSP PLAY: {report['rtsp_udp_test'].get('play')}",
        f"HTTP stream probe: {report['http_stream_probe']}",
        f"ffprobe: {report['ffprobe']}",
    ]
    txt_path.write_text("\n".join(summary_lines), encoding="utf-8")
    print(f"[FULL-CAPTURE] Dossie salvo em:\n- {txt_path}\n- {json_path}", flush=True)
    return report


def run_watch(ip: str, port: int, interval: float, full: bool = False) -> int:
    logger = TelemetryLogger("watch")
    print(f"== Monitor continuo iniciado para {ip}:{port} (full={full}) ==", flush=True)
    print(f"Logs em: {logger.jsonl_path}", flush=True)
    print("Modo nao-exclusivo: fecha a porta 8081 apos cada coleta para nao bloquear seus comandos.", flush=True)
    print("Pressione Ctrl+C para encerrar.\n", flush=True)

    connected_once = False
    waiting_logged = False

    while True:
        try:
            if not connected_once:
                with GPSocketClient(ip, port, timeout=4.0, logger=logger) as client:
                    waiting_logged = False
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] Camera conectada! Coletando dados...", flush=True)
                    if full:
                        run_full_capture(client, ip)
                    else:
                        dump_all_params(client, ip)
                    connected_once = True
            else:
                with GPSocketClient(ip, port, timeout=2.5, logger=logger) as client:
                    client.get_status()
            time.sleep(max(interval, 10.0))
        except KeyboardInterrupt:
            print("\nMonitor encerrado pelo usuario.")
            return 0
        except Exception as exc:
            if connected_once:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] Camera desconectou ({exc}). Aguardando reconexao...", flush=True)
                waiting_logged = True
            elif not waiting_logged:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] Aguardando camera em {ip}:{port} ({exc})...", flush=True)
                waiting_logged = True
            connected_once = False
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                print("\nMonitor encerrado pelo usuario.")
                return 0


def _bind_rtp_pair() -> tuple[socket.socket, socket.socket, int, int]:
    for _ in range(40):
        s_rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_rtp.bind(("0.0.0.0", 0))
        rtp_port = s_rtp.getsockname()[1]
        if rtp_port % 2 != 0:
            s_rtp.close()
            continue
        s_rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s_rtcp.bind(("0.0.0.0", rtp_port + 1))
            return s_rtp, s_rtcp, rtp_port, rtp_port + 1
        except OSError:
            s_rtp.close()
            s_rtcp.close()
    # Fallback se nao achar par consecutivo
    s_rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s_rtp.bind(("0.0.0.0", 0))
    s_rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s_rtcp.bind(("0.0.0.0", 0))
    return s_rtp, s_rtcp, s_rtp.getsockname()[1], s_rtcp.getsockname()[1]


def run_rtsp_udp_test(host: str, port: int = DEFAULT_STREAM_PORT, duration: float = 3.0) -> dict:
    """Executa OPTIONS -> DESCRIBE -> SETUP (UDP) -> PLAY e conta pacotes RTP recebidos."""
    import re as _re

    path = "/?action=stream"
    rtp_sock, rtcp_sock, rtp_port, rtcp_port = _bind_rtp_pair()
    rtp_sock.settimeout(0.3)

    ctrl = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ctrl.settimeout(3.0)
    result: dict = {"rtp_local_port": rtp_port, "rtcp_local_port": rtcp_port, "rtp_packets": 0, "rtp_bytes": 0}
    try:
        ctrl.connect((host, port))
        base_url = f"rtsp://{host}:{port}{path}"

        ctrl.sendall(f"OPTIONS {base_url} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode("ascii"))
        result["options"] = ctrl.recv(2048).decode("utf-8", errors="replace").strip()

        ctrl.sendall(f"DESCRIBE {base_url} RTSP/1.0\r\nCSeq: 2\r\nAccept: application/sdp\r\n\r\n".encode("ascii"))
        desc = ctrl.recv(4096).decode("utf-8", errors="replace").strip()
        result["describe"] = desc

        m_ctrl = _re.search(r"a=control:(\S+)", desc)
        track = m_ctrl.group(1) if m_ctrl else "streamid=0"
        setup_url = f"{base_url}/{track}" if not track.startswith("rtsp://") else track

        ctrl.sendall(
            f"SETUP {setup_url} RTSP/1.0\r\n"
            f"CSeq: 3\r\n"
            f"Transport: RTP/AVP;unicast;client_port={rtp_port}-{rtcp_port}\r\n\r\n".encode("ascii")
        )
        setup_resp = ctrl.recv(2048).decode("utf-8", errors="replace").strip()
        result["setup"] = setup_resp

        m_sess = _re.search(r"Session:\s*([^\r\n;]+)", setup_resp, _re.IGNORECASE)
        sess = m_sess.group(1).strip() if m_sess else ""
        sess_hdr = f"Session: {sess}\r\n" if sess else ""

        ctrl.sendall(
            f"PLAY {base_url} RTSP/1.0\r\n"
            f"CSeq: 4\r\n{sess_hdr}Range: npt=0.000-\r\n\r\n".encode("ascii")
        )
        result["play"] = ctrl.recv(2048).decode("utf-8", errors="replace").strip()

        deadline = time.time() + duration
        first_pkt_hex = ""
        while time.time() < deadline:
            try:
                pkt, addr = rtp_sock.recvfrom(4096)
                result["rtp_packets"] += 1
                result["rtp_bytes"] += len(pkt)
                if not first_pkt_hex:
                    first_pkt_hex = pkt[:24].hex(" ")
                    result["rtp_source"] = f"{addr[0]}:{addr[1]}"
            except socket.timeout:
                continue
        if first_pkt_hex:
            result["first_rtp_hex"] = first_pkt_hex

        if sess:
            try:
                ctrl.sendall(f"TEARDOWN {base_url} RTSP/1.0\r\nCSeq: 5\r\n{sess_hdr}\r\n".encode("ascii"))
            except Exception:
                pass
    except Exception as exc:
        result["error"] = str(exc)
    finally:
        ctrl.close()
        rtp_sock.close()
        rtcp_sock.close()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Cliente + Telemetria Generalplus (192.168.25.1:8081)")
    parser.add_argument("--ip", default=DEFAULT_IP, help="IP da camera (padrao: 192.168.25.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_CMD_PORT, help="Porta de comando (padrao: 8081)")

    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="Consulta status da camera")

    p_stream = sub.add_parser("stream", help="Ativa modo live/stream e exibe URLs")
    p_stream.add_argument("--open", action="store_true", help="Abre no VLC/ffplay mantendo heartbeat na 8081")

    sub.add_parser("live-test", help="Executa handshake RTSP UDP completo (SETUP/PLAY) e mede pacotes RTP recebidos")
    sub.add_parser("list", help="Entra em Playback e lista arquivos do cartao SD")
    sub.add_parser("dump-params", help="Coleta status, Menu.xml, lista de arquivos e stream probe")
    sub.add_parser("full-capture", help="Captura dossie completo: rede, XML, parametros, lista, amostra, RTSP UDP e HTTP")

    p_dl = sub.add_parser("download", help="Baixa um arquivo pelo indice da listagem")
    p_dl.add_argument("index", type=int, help="Indice do arquivo (como mostrado em 'list')")
    p_dl.add_argument("--out", default="./downloads", help="Pasta de destino")

    p_watch = sub.add_parser("watch", help="Monitora e captura continuamente sempre que a camera conectar")
    p_watch.add_argument("--interval", type=float, default=3.0, help="Intervalo de polling em segundos")
    p_watch.add_argument("--full", action="store_true", help="Executa full-capture a cada nova conexao")

    args = parser.parse_args()

    if args.cmd == "watch":
        return run_watch(args.ip, args.port, args.interval, full=args.full)

    logger = TelemetryLogger(args.cmd)
    try:
        with GPSocketClient(args.ip, args.port, logger=logger) as client:
            if args.cmd == "status":
                cmd_used, raw = client.get_status()
                print(f"Conectado em {args.ip}:{args.port}!")
                print(f"Status cmd={cmd_used} ({len(raw)} bytes): {raw.hex(' ')}")
                print(f"Trace salvo em: {logger.jsonl_path}")
                return 0

            if args.cmd == "dump-params":
                dump_all_params(client, args.ip)
                print(f"Trace salvo em: {logger.jsonl_path}")
                return 0

            if args.cmd == "full-capture":
                run_full_capture(client, args.ip)
                print(f"Trace salvo em: {logger.jsonl_path}")
                return 0

            if args.cmd == "live-test":
                try:
                    client.set_mode(MODE_RECORD)
                except Exception as exc:
                    print(f"Aviso set_mode(0): {exc}")
                try:
                    client.restart_streaming()
                except Exception as exc:
                    print(f"Aviso restart_streaming: {exc}")

                res = run_rtsp_udp_test(args.ip, DEFAULT_STREAM_PORT, duration=3.0)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                out_path = CAPTURES_DIR / f"live_test_{ts}.json"
                out_path.write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
                print(json.dumps(res, indent=2, ensure_ascii=False))
                print(f"\nSalvo em: {out_path}")
                return 0

            if args.cmd == "stream":
                try:
                    client.set_mode(MODE_RECORD)
                except Exception as exc:
                    print(f"Aviso set_mode(0): {exc}")
                try:
                    client.restart_streaming()
                except Exception as exc:
                    print(f"Aviso restart_streaming: {exc}")

                rtsp_url = f"rtsp://{args.ip}:{DEFAULT_STREAM_PORT}/?action=stream"
                http_url = f"http://{args.ip}:{DEFAULT_STREAM_PORT}/?action=stream"
                print("Stream ativo! URLs:")
                print(f"  RTSP: {rtsp_url}")
                print(f"  HTTP: {http_url}")

                if args.open:
                    vlc_bin = shutil.which("vlc") or (
                        "/Applications/VLC.app/Contents/MacOS/VLC"
                        if Path("/Applications/VLC.app/Contents/MacOS/VLC").exists()
                        else None
                    )
                    ffplay_bin = shutil.which("ffplay")
                    if vlc_bin:
                        proc = subprocess.Popen([vlc_bin, rtsp_url])
                    elif ffplay_bin:
                        proc = subprocess.Popen([
                            ffplay_bin,
                            "-rtsp_transport", "tcp",
                            "-fflags", "nobuffer",
                            "-flags", "low_delay",
                            "-analyzeduration", "1000000",
                            "-probesize", "1000000",
                            rtsp_url,
                        ])
                    else:
                        print("VLC/ffplay nao encontrado.")
                        return 0

                    print("Mantendo heartbeat na porta 8081 enquanto o player estiver aberto (Ctrl+C para fechar)...")
                    try:
                        while proc.poll() is None:
                            time.sleep(1.0)
                            try:
                                client.get_status()
                            except Exception:
                                pass
                    except KeyboardInterrupt:
                        proc.terminate()
                    print(f"Trace salvo em: {logger.jsonl_path}")
                    return 0

                print(f"Probe porta {DEFAULT_STREAM_PORT}: {test_stream_port(args.ip)}")
                print(f"ffprobe: {probe_ffprobe(rtsp_url)}")
                print(f"Trace salvo em: {logger.jsonl_path}")
                return 0

            if args.cmd == "list":
                try:
                    client.set_mode(MODE_PLAYBACK)
                    time.sleep(0.3)
                except Exception as exc:
                    print(f"Aviso set_mode(2): {exc}")

                files = client.get_file_list()
                if not files:
                    print("Nenhum arquivo encontrado no cartao SD.")
                    return 0
                print(f"Total: {len(files)} arquivo(s)\n")
                print(f"{'IDX':>4}  {'NOME':<20} {'DATA/HORA':<19} {'TAMANHO':>10}")
                print("-" * 60)
                for f in files:
                    print(f"{f.index:>4}  {f.name:<20} {f.timestamp:<19} {f.size_kb:>7} KB")
                print(f"\nTrace salvo em: {logger.jsonl_path}")
                return 0

            if args.cmd == "download":
                try:
                    client.set_mode(MODE_PLAYBACK)
                    time.sleep(0.3)
                except Exception:
                    pass

                files = client.get_file_list()
                match = next((f for f in files if f.index == args.index), None)
                fname = match.name if match else f"file_{args.index:04d}.mov"
                target_id = match.file_num if match else args.index
                dest = Path(args.out) / fname
                written = client.download_file(target_id, dest)
                print(f"Salvo em {dest} ({written} bytes)")
                print(f"Trace salvo em: {logger.jsonl_path}")
                return 0

    except Exception as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
