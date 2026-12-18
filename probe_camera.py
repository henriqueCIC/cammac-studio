#!/usr/bin/env python3
"""
Diagnostico offline read-only para identificar camera Wi-Fi conectada ao Mac.
Salva camera_report.txt e camera_report.json no diretorio atual.
"""

import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent

KNOWN_CAMERA_IPS = [
    "192.168.1.254",
    "192.168.1.1",
    "192.168.0.1",
    "192.168.10.1",
    "192.168.25.1",
    "192.168.43.1",
    "192.168.100.1",
    "192.168.169.1",
    "192.168.179.1",
    "192.168.201.1",
]

PORTS_TO_SCAN = [
    80, 554, 1935, 2222, 3333, 6666, 7878, 8080, 8081, 8082, 8192, 8554, 8787, 8888, 9999
]

# Apenas endpoints de leitura/identificacao (nunca format, reset, reboot, delete)
HTTP_PROBES = [
    (80, "/"),
    (80, "/?custom=1&cmd=3012"),
    (80, "/?custom=1&cmd=3014"),
    (80, "/?custom=1&cmd=3015"),
    (80, "/?custom=1&cmd=3035"),
    (80, "/app/getproductinfo"),
    (80, "/app/getdeviceattr"),
    (80, "/app/capability"),
    (80, "/app/getfilelist"),
    (80, "/ini.htm?cmd=getiniconfig"),
    (80, "/ini.htm?cmd=commonvideolist"),
    (80, "/cgi-bin/Config.cgi?action=get&property=Net.WIFI_AP.SSID"),
    (80, "/mnt/spiflash/res/dev_desc.txt"),
    (8080, "/"),
    (8080, "/mnt/spiflash/res/dev_desc.txt"),
    (8082, "/api/getdeviceinfo/?custom=1&cmd=2001"),
]


def run_cmd(cmd: list[str], timeout: int = 5) -> str:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (res.stdout or "") + (res.stderr or "")
    except Exception as exc:
        return f"<error: {exc}>"


def get_network_context() -> dict:
    en0_summary = run_cmd(["ipconfig", "getsummary", "en0"])
    routes = run_cmd(["netstat", "-rn", "-f", "inet"])
    arp = run_cmd(["arp", "-a"])
    wifi_ip = run_cmd(["ipconfig", "getifaddr", "en0"]).strip()
    router_ip = run_cmd(["ipconfig", "getoption", "en0", "router"]).strip()

    candidates = []
    if router_ip and re.match(r"^\d+\.\d+\.\d+\.\d+$", router_ip):
        candidates.append(router_ip)
    if wifi_ip and re.match(r"^\d+\.\d+\.\d+\.\d+$", wifi_ip):
        prefix = ".".join(wifi_ip.split(".")[:3])
        for last in ("1", "254"):
            ip = f"{prefix}.{last}"
            if ip != wifi_ip and ip not in candidates:
                candidates.append(ip)
    for ip in KNOWN_CAMERA_IPS:
        if ip not in candidates:
            candidates.append(ip)

    return {
        "wifi_ip_en0": wifi_ip,
        "dhcp_router_en0": router_ip,
        "candidate_ips": candidates,
        "en0_summary": en0_summary,
        "routes_inet": routes,
        "arp_table": arp,
    }


def check_tcp_port(ip: str, port: int, timeout: float = 0.6) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex((ip, port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def probe_http(ip: str, port: int, path: str, timeout: float = 1.5) -> dict:
    url = f"http://{ip}:{port}{path}" if port != 80 else f"http://{ip}{path}"
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "CameraProbe/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(4096)
            return {
                "url": url,
                "status": resp.status,
                "headers": dict(resp.headers),
                "body_preview": body.decode("utf-8", errors="replace"),
            }
    except urllib.error.HTTPError as err:
        body = b""
        try:
            body = err.read(1024)
        except Exception:
            pass
        return {
            "url": url,
            "status": err.code,
            "headers": dict(err.headers) if err.headers else {},
            "body_preview": body.decode("utf-8", errors="replace"),
        }
    except Exception as exc:
        return {"url": url, "error": str(exc)}


def probe_rtsp_options(ip: str, port: int, timeout: float = 1.2) -> dict:
    paths = ["/", "/liveRTSP/v1", "/liveRTSP/av4", "/livestream/1", "/live/ch00_0", "/ch01"]
    results = {}
    for p in paths:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect((ip, port))
            msg = f"OPTIONS rtsp://{ip}:{port}{p} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: CameraProbe/1.0\r\n\r\n"
            s.sendall(msg.encode("ascii"))
            data = s.recv(2048).decode("utf-8", errors="replace")
            results[p] = data.strip()
        except Exception as exc:
            results[p] = f"<error: {exc}>"
        finally:
            s.close()
    return results


def scan_all_tcp_ports(ip: str, timeout: float = 0.35) -> list[int]:
    open_ports = []

    def _check(p: int) -> int | None:
        return p if check_tcp_port(ip, p, timeout=timeout) else None

    with ThreadPoolExecutor(max_workers=256) as ex:
        futures = [ex.submit(_check, p) for p in range(1, 65536)]
        for fut in as_completed(futures):
            res = fut.result()
            if res is not None:
                open_ports.append(res)
    return sorted(open_ports)


def main() -> int:
    print("== Coletando informacoes de rede do MacBook ==")
    net = get_network_context()
    print(f"Wi-Fi IP (en0): {net['wifi_ip_en0'] or '(nenhum)'}")
    print(f"Roteador/Gateway (en0): {net['dhcp_router_en0'] or '(nenhum)'}")

    router_ip = net["dhcp_router_en0"]
    ping_out = ""
    if router_ip:
        print(f"\n== Pingando gateway {router_ip} ==")
        ping_out = run_cmd(["ping", "-c", "2", "-t", "2", router_ip], timeout=6)
        print(ping_out.strip())

    active_hosts = {}
    print("\n== Testando IPs e portas da camera ==")
    if router_ip and re.match(r"^\d+\.\d+\.\d+\.\d+$", router_ip):
        print(f"Varrendo todas as portas TCP (1-65535) em {router_ip} (pode levar ~15-30s)...")
        all_open = scan_all_tcp_ports(router_ip, timeout=0.3)
        if all_open:
            print(f"[ENCONTRADO] {router_ip} -> portas TCP abertas: {all_open}")
            active_hosts[router_ip] = {"open_ports": all_open, "http_probes": [], "rtsp": {}}

    for ip in net["candidate_ips"]:
        if ip in active_hosts:
            continue
        open_ports = []
        for port in PORTS_TO_SCAN:
            if check_tcp_port(ip, port, timeout=0.45):
                open_ports.append(port)
        if open_ports:
            print(f"[ENCONTRADO] {ip} -> portas abertas: {open_ports}")
            active_hosts[ip] = {"open_ports": open_ports, "http_probes": [], "rtsp": {}}

    if not active_hosts:
        print("Nenhum IP conhecido respondeu nas portas TCP testadas.")

    for ip, info in active_hosts.items():
        open_set = set(info["open_ports"])
        for port, path in HTTP_PROBES:
            if port in open_set:
                res = probe_http(ip, port, path)
                info["http_probes"].append(res)
        for rtsp_port in (554, 8080, 8554):
            if rtsp_port in open_set:
                info["rtsp"][str(rtsp_port)] = probe_rtsp_options(ip, rtsp_port)

    # Atualiza ARP apos probes
    net["arp_table_after"] = run_cmd(["arp", "-a"])

    report = {
        "timestamp": datetime.now().isoformat(),
        "network": net,
        "ping_router": ping_out,
        "active_hosts": active_hosts,
    }

    json_path = OUT_DIR / "camera_report.json"
    txt_path = OUT_DIR / "camera_report.txt"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    lines = [
        f"Timestamp: {report['timestamp']}",
        f"Wi-Fi IP (en0): {net['wifi_ip_en0']}",
        f"DHCP Router (en0): {net['dhcp_router_en0']}",
        "",
        "=== PING ROUTER ===",
        ping_out.strip(),
        "",
        "=== ACTIVE HOSTS ===",
    ]
    if not active_hosts:
        lines.append("(nenhum host encontrado)")
    for ip, info in active_hosts.items():
        lines.append(f"\nHost: {ip}")
        lines.append(f"Open ports: {info['open_ports']}")
        for hp in info["http_probes"]:
            if "error" in hp:
                continue
            lines.append(f"  [HTTP {hp.get('status')}] {hp['url']}")
            preview = (hp.get("body_preview") or "").strip()
            if preview:
                lines.append(f"    Body: {preview[:500]}")
        for rp, rdata in info["rtsp"].items():
            lines.append(f"  [RTSP :{rp}]")
            for p, resp in rdata.items():
                lines.append(f"    {p} -> {resp[:200]}")

    lines.extend([
        "",
        "=== EN0 SUMMARY ===",
        net["en0_summary"],
        "=== ROUTES ===",
        net["routes_inet"],
        "=== ARP ===",
        net["arp_table_after"],
    ])
    txt_path.write_text("\n".join(lines), encoding="utf-8")

    print(f"\nPronto! Relatorios salvos em:\n- {txt_path}\n- {json_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
