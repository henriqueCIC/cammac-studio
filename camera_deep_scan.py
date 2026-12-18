#!/usr/bin/env python3
"""
Varredura profunda (somente leitura segura) da camera Generalplus (192.168.25.1).

Descobre:
  1. Portas TCP abertas e servicos (HTTP/FTP/Telnet/SSH/RTSP)
  2. Endpoints HTTP/RTSP ocultos (streams secundarios, web admin, DCIM, firmware)
  3. Todos os Parameter IDs via GPSOCKET (4, 0) fora e dentro do Menu.xml
     (ex.: resolucao, exposicao/EV, balanco de branco, data/hora, Wi-Fi, bateria)
  4. Subcomandos seguros de consulta em GPSOCKET (0,x) e (3,x)

Uso:
  python3 camera_deep_scan.py [--ip 192.168.25.1] [--port 8081]
"""

import argparse
import json
import socket
import struct
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CAPTURES_DIR = BASE_DIR / "captures"

sys.path.insert(0, str(BASE_DIR))
from gp_camera import DEFAULT_CMD_PORT, DEFAULT_IP, DEFAULT_STREAM_PORT, GPSocketClient, TelemetryLogger

COMMON_PORTS = [21, 22, 23, 80, 81, 443, 554, 1935, 3000, 5000, 7000, 8000, 8080, 8081, 8082, 8888, 9000, 9999]
HTTP_PATHS = ["/", "/Menu.xml", "/DCIM", "/sd", "/cgi-bin/", "/api", "/status", "/firmware", "/upgrade", "/config"]
RTSP_PATHS = ["/?action=stream", "/stream0", "/stream1", "/live", "/h264", "/playback", "/"]


def scan_ports(ip: str, ports: list[int]) -> list[int]:
    open_ports: list[int] = []
    for port in ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.45)
        try:
            if s.connect_ex((ip, port)) == 0:
                open_ports.append(port)
        finally:
            s.close()
    return open_ports


def probe_http(ip: str, ports: list[int]) -> list[dict]:
    hits: list[dict] = []
    for port in ports:
        if port in (21, 22, 23, 8081):
            continue
        for path in HTTP_PATHS:
            url = f"http://{ip}:{port}{path}"
            try:
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=1.2) as r:
                    body = r.read(300).decode("utf-8", errors="replace")
                    hits.append({"url": url, "status": r.status, "snippet": body[:160]})
            except urllib.error.HTTPError as e:
                hits.append({"url": url, "status": e.code, "snippet": ""})
            except Exception:
                pass
    return hits


def probe_rtsp(ip: str, port: int = DEFAULT_STREAM_PORT) -> list[dict]:
    results: list[dict] = []
    for path in RTSP_PATHS:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.5)
        try:
            s.connect((ip, port))
            s.sendall(f"OPTIONS rtsp://{ip}:{port}{path} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode("ascii"))
            opt = s.recv(1024).decode("utf-8", errors="replace").strip()
            s.sendall(f"DESCRIBE rtsp://{ip}:{port}{path} RTSP/1.0\r\nCSeq: 2\r\nAccept: application/sdp\r\n\r\n".encode("ascii"))
            desc = s.recv(2048).decode("utf-8", errors="replace").strip()
            results.append({"path": path, "options": opt.splitlines()[0] if opt else "", "describe": desc})
        except Exception as exc:
            results.append({"path": path, "error": str(exc)})
        finally:
            s.close()
    return results


def parse_menu_ids(xml_bytes: bytes) -> dict[int, str]:
    ids: dict[int, str] = {}
    cleaned = xml_bytes.split(b"\x00", 1)[0].rstrip(b"\xff \r\n\t")
    try:
        root = ET.fromstring(cleaned.decode("utf-8", errors="replace"))
        for st in root.findall(".//Setting"):
            raw_id = (st.findtext("ID") or "").strip()
            raw_name = (st.findtext("Name") or "").strip()
            if raw_id:
                ids[int(raw_id, 0)] = raw_name
    except Exception:
        pass
    return ids


def scan_gpsocket(ip: str, port: int) -> dict:
    logger = TelemetryLogger("deep_scan")
    client = GPSocketClient(ip, port, timeout=1.5, logger=logger)
    client.connect()

    report: dict = {"menu_xml": "", "menu_ids": {}, "safe_cmds": {}, "params": {}, "hidden_params": {}}
    try:
        try:
            xml_bytes = client.get_parameter_file()
            report["menu_xml"] = xml_bytes.split(b"\x00", 1)[0].rstrip(b"\xff").decode("utf-8", errors="replace")
            report["menu_ids"] = {hex(k): v for k, v in parse_menu_ids(xml_bytes).items()}
        except Exception as exc:
            report["menu_error"] = str(exc)

        # Subcomandos seguros somente leitura (evita formatar, apagar, gravar ou atualizar firmware)
        safe_probes = [(0, sc) for sc in range(0, 16) if sc not in (0, 2)] + [(3, 2)]
        for ct, sc in safe_probes:
            try:
                pkt = client.request(ct, sc)
                report["safe_cmds"][f"{ct},{sc}"] = {
                    "ok": True,
                    "len": len(pkt.payload),
                    "hex": pkt.payload.hex(" "),
                    "ascii": "".join(chr(b) if 32 <= b < 127 else "." for b in pkt.payload),
                }
            except Exception as exc:
                report["safe_cmds"][f"{ct},{sc}"] = {"ok": False, "error": str(exc)}

        # Varre faixas de Parameter IDs (cmd 4, sub 0)
        ranges = list(range(0x000, 0x040)) + list(range(0x100, 0x140)) + list(range(0x200, 0x240)) + list(range(0x300, 0x330))
        known_hex = set(report["menu_ids"].keys())
        for pid in ranges:
            try:
                raw = client.get_parameter(pid)
                entry = {
                    "len": len(raw),
                    "hex": raw.hex(" "),
                    "int_le": int.from_bytes(raw, "little") if raw and len(raw) <= 8 else None,
                    "ascii": "".join(chr(b) if 32 <= b < 127 else "." for b in raw),
                    "in_menu_xml": hex(pid) in known_hex,
                }
                report["params"][hex(pid)] = entry
                if hex(pid) not in known_hex:
                    report["hidden_params"][hex(pid)] = entry
            except Exception:
                pass
    finally:
        client.close()
    return report


def run_scan(ip: str, port: int) -> Path:
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = CAPTURES_DIR / f"deep_scan_{ts}.json"
    txt_path = CAPTURES_DIR / f"deep_scan_{ts}.txt"

    print(f"== Varredura Profunda em {ip} ==")
    open_ports = scan_ports(ip, COMMON_PORTS)
    print(f"Portas TCP abertas: {open_ports}")

    http_hits = probe_http(ip, [p for p in open_ports if p != port])
    rtsp_hits = probe_rtsp(ip, DEFAULT_STREAM_PORT) if DEFAULT_STREAM_PORT in open_ports else []

    gp_report: dict = {}
    if port in open_ports:
        print(f"Varrendo protocolo GPSOCKET na porta {port}...")
        gp_report = scan_gpsocket(ip, port)
    else:
        gp_report = {"error": f"Porta {port} fechada (conecte no Wi-Fi da camera 192.168.25.1)"}

    full = {
        "timestamp": datetime.now().isoformat(),
        "ip": ip,
        "port": port,
        "open_ports": open_ports,
        "http_hits": http_hits,
        "rtsp_hits": rtsp_hits,
        "gpsocket": gp_report,
    }
    json_path.write_text(json.dumps(full, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        f"Varredura Profunda da Camera ({full['timestamp']})",
        f"IP: {ip}:{port}",
        f"Portas TCP abertas: {open_ports}",
        f"Shells (FTP/SSH/Telnet): {[p for p in open_ports if p in (21, 22, 23)] or 'Nenhum aberto'}",
        f"Endpoints HTTP respondendo: {len(http_hits)}",
        f"Paths RTSP testados: {len(rtsp_hits)}",
        "",
        "== Parametros do Menu.xml ==",
        json.dumps(gp_report.get("menu_ids", {}), ensure_ascii=False, indent=2),
        "",
        "== Parametros OCULTOS que responderam fora do Menu.xml ==",
        json.dumps(gp_report.get("hidden_params", {}), ensure_ascii=False, indent=2),
        "",
        "== Todos os Parametros Lidos (4, 0) ==",
        json.dumps(gp_report.get("params", {}), ensure_ascii=False, indent=2),
    ]
    txt_path.write_text("\n".join(lines), encoding="utf-8")

    print(f"\nConcluido!")
    print(f"- Relatorio texto: {txt_path}")
    print(f"- Relatorio JSON : {json_path}")
    if gp_report.get("hidden_params"):
        print(f"- Parametros ocultos encontrados: {list(gp_report['hidden_params'].keys())}")
    return txt_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Varredura profunda segura de camera Generalplus")
    ap.add_argument("--ip", default=DEFAULT_IP)
    ap.add_argument("--port", type=int, default=DEFAULT_CMD_PORT)
    args = ap.parse_args()
    run_scan(args.ip, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
