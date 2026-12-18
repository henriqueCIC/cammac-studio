# CamMac Studio

Aplicativo web local para **macOS (Apple Silicon / Intel)** para controlar câmeras de ação baseadas em **Generalplus Wi-Fi (`GPSOCKET` / RTSP)** diretamente do MacBook e fazer pós-processamento acelerado por **GPU Metal + Neural Engine (`Vision`) + CPU em paralelo**.

## Funcionalidades

- **Conexão direta com a câmera (`192.168.25.1`):**
  - Stream ao vivo (`RTSP :8080` → `MJPEG` no navegador).
  - Controle completo de gravação, foto e parâmetros internos (`GPSOCKET :8081`).
  - Galeria do cartão SD com miniaturas reais, data/hora, tamanho, download com barra de progresso para `~/Desktop/Camera Mac Videos` e exclusão de arquivos.
- **Modo Offline instantâneo:**
  - Funciona mesmo desconectado do Wi-Fi da câmera para assistir, capturar frames `1080p` e pós-processar os vídeos já salvos no Mac.
- **Estúdio de Pós-Processamento M1 (Codificação Única):**
  - **Estabilização via `Vision` + `ffmpeg`:** rastreamento focado na pista/horizonte com suavização bidirecional na trajetória (`10×–40×`) e compensação em 1 única codificação `h264_videotoolbox` (sem dupla compressão e mantendo o campo de visão original).
  - **Qualidade de imagem natural:** limpeza temporal (`hqdn3d` em paralelo), nitidez adaptativa (`cas`), ajuste fino de exposição, contraste, sombras/gama, saturação, temperatura, remoção de marca d'água (`delogo`/`crop`) e perfis rápidos.
  - **Limpeza inteligente de áudio (`48 kHz / 256 kbps AAC`):** remove ruído de vento, pancadas mecânicas (`adeclick`) e chiado (`afftdn`), preservando voz e som do motor — com comparador **Antes × Depois** no player (Cortina e Lado a Lado).
  - **Prévia real de 5s (`ffmpeg`)** e exportações rápidas em **2K, 4K, WhatsApp e GIF**.

## Requisitos (macOS)

- Python 3.10+
- `ffmpeg` e `ffprobe` (`brew install ffmpeg`)
- Xcode Command Line Tools (`swiftc`) para compilar o rastreador nativo `m1_stabilize.swift`

## Como usar

Clique duas vezes em `Abrir Camera.command` ou execute no Terminal:

```zsh
chmod +x "Abrir Camera.command"
./"Abrir Camera.command"
```

Ou inicie manualmente o servidor:

```zsh
mkdir -p bin
swiftc -O m1_stabilize.swift -o bin/m1_stabilize
python3 -u camera_app.py --listen-port 8765
```

Acesse `http://127.0.0.1:8765` no navegador.

## Ferramentas de diagnóstico incluídas

- `gp_camera.py`: cliente `GPSOCKET` + telemetria em linha de comando.
- `camera_deep_scan.py`: varredura read-only de parâmetros e portas da câmera.
- `probe_camera.py` / `probe.sh` / `capture_traffic.sh`: diagnóstico de rede e captura de pacotes.
