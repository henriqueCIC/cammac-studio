#!/bin/zsh
set -e
cd "$(dirname "$0")"
mkdir -p captures
TS=$(date +"%Y%m%d_%H%M%S")
PCAP="captures/camera_${TS}.pcap"
echo "Capturando todo trafego com 192.168.25.1 na interface en0 em: $PCAP"
echo "Pressione Ctrl+C para parar."
sudo tcpdump -i en0 -s 0 -w "$PCAP" host 192.168.25.1
