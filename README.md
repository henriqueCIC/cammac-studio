# CamMac Studio — Engenharia Reversa, App Web/Mac e Pipeline Híbrido M1 para Câmeras Generalplus

Este repositório documenta e entrega a solução completa desenvolvida para substituir o aplicativo nativo **Viidure / 录风者** no macOS, que falhava ao conectar e operar uma câmera de ação **Generalplus (`192.168.25.1`)** no MacBook.

Além do aplicativo local (`Python` + `Swift/Vision/Metal` + `ffmpeg` + interface web em `http://127.0.0.1:8765`), este `README` registra **todo o processo de engenharia reversa, capturas de tela reais, erros encontrados nos logs, benchmarks no Apple M1 e conclusões de desenvolvimento**.

---

## 1. O Problema: App Nativo Quebrado e Falha de Conexão no macOS

A câmera funcionava normalmente no iPhone, mas no MacBook o app oficial **`/Applications/录风者.app`** (**Viidure**, bundle `com.vidure.6zhentan`, versão `3.11.1`) não conectava e não permitia controlar a câmera nem baixar arquivos.

### Captura real do app nativo no macOS

![App nativo Viidure travado no MacBook](docs/images/01-app-nativo-viidure-mac.png)

### Diagnóstico do pacote (`Info.plist` + árvore de acessibilidade)
Ao inspecionar o bundle em `/Applications/录风者.app/Wrapper/录风者.app/Info.plist`, ficou claro o motivo da falha:
- **`LSRequiresIPhoneOS = true`** / **`MinimumOSVersion = 18.0`**: não é um app nativo de macOS; é o app de iPhone empacotado em `WrappedBundle` rodando por camada de compatibilidade iOS-no-Mac.
- **`UIRequiresPersistentWiFi = true`** e **`NSLocalNetworkUsageDescription`**: depende de APIs de Wi-Fi exclusivas do iOS (`NEHotspotConfiguration` / permissões de rede local do iOS) para descobrir e manter o socket com o AP da câmera.
- **Interface inutilizável no Mac:** ao abrir, a janela fixa em proporção retrato corta o modal promocional em chinês (`AI时光流 / 自动同步 / AI智能生成`), escondendo o botão de fechar fora da tela. Mesmo consultando a árvore de acessibilidade por baixo do modal, o estado reportado permanece travado em:
  ```text
  heading Câmara -> text "Não adicionou uma câmara"
  ```
- **Sem Bluetooth:** o usuário desejava parear a câmera via Bluetooth, mas tanto a inspeção do binário quanto o scan de serviços confirmaram que o hardware só expõe interface **Wi-Fi AP (`192.168.25.1`)** — não existe chip/perfil BLE na câmera.

---

## 2. A Solução Construída: CamMac Studio (`127.0.0.1:8765`)

Em vez de depender do wrapper iOS quebrado, foi construído um servidor local dedicado em Python + Swift nativo + `ffmpeg` acelerado no Apple Silicon (`VideoToolbox` + `Vision`), com interface web própria e suporte completo a **modo offline** para editar vídeos salvos em `~/Desktop/Camera Mac Videos`.

| Visor Ao Vivo & Status de Rede | Logs e Telemetria em Tempo Real |
| :---: | :---: |
| ![CamMac Ao Vivo e status offline](docs/images/03-cammac-aovivo-offline.png) | ![CamMac aba de logs e eventos](docs/images/04-cammac-logs.png) |

### Download direto do SD e Estúdio de Pós-Processamento M1

| Download direto do cartão SD (`.MOV` 1080p) | Estúdio Híbrido M1 (Vídeo + Áudio + Comparador) |
| :---: | :---: |
| ![Modal de download do cartão SD](docs/images/02-cammac-modal-sd-download.jpg) | ![Estúdio de Pós-processamento M1](docs/images/05-cammac-estudio-m1.png) |

---

## 3. Engenharia Reversa: Rede, Binário e Protocolo `GPSOCKET`

### Descoberta de Rede e Captura de Pacotes (`tcpdump` + `probe_camera.py`)
Conectado ao Wi-Fi da câmera (`gateway 192.168.25.1`, IP entregue via DHCP ao Mac `192.168.25.101`), a varredura de portas TCP (`1–65535`) em `192.168.25.1` revelou exatamente **2 portas abertas**:
- **`8080/tcp`**: servidor RTSP (`i=goplus`) para stream de preview (`rtsp://192.168.25.1:8080/?action=stream`).
- **`8081/tcp`**: protocolo binário proprietário **`GPSOCKET`** (cabeçalho `GPSOCKET` + `mode` + `cmd_group` + `cmd_id` + payload), aceitando **apenas 1 conexão por vez**.

### Mapeamento de Comandos Extraídos do Binário (`录风者.app`)
Cruzando as strings e símbolos C++/Objective-C do executável (`TVGENERALPLUSCamera`, `21C_GetParameterFileCmd`, etc.) com capturas reais de `tcpdump`:

| Grupo (`cmd`) | Classe no Binário | Função Descoberta | Status no CamMac |
| :--- | :--- | :--- | :--- |
| `(0, 0)` | `SendSetMode` | Alterna `RECORD (0)`, `CAPTURE (1)`, `PLAYBACK (2)`, `MENU (3)` | Implementado |
| `(0, 2)` | `21C_GetParameterFileCmd` | Baixa o `Menu.xml` completo do firmware | Implementado |
| `(0, 3) / (0, 4)` | `20C_GetDevuceStatusCmd` | Status e *heartbeat* do dispositivo | Implementado |
| `(1, 0)` | `11C_RecordCmd` | Inicia/para gravação no cartão SD | Implementado |
| `(2, 0)` | `19C_CapturePictureCmd` / `25C_SendRestartStreamingCmd` | Foto (`CAPTURE`) ou reinício RTSP (`RECORD`) | Implementado |
| `(3, 2) / (3, 3)` | `25C_GetPlaybackFileCountCmd` / `24C_GetPlaybackNameListCmd` | Contagem e listagem de arquivos no SD | Implementado |
| `(3, 4) / (3, 5)` | `25C_GetPlaybackThumbnailCmd` / `27C_GetPlaybackFileRawDataCmd` | Miniatura MJPEG `320×240` e download raw em blocos de `16 KB` | Implementado |
| `(3, 7)` | `23C_GetPlaybackDeleteFile` | Exclui arquivo do cartão SD por índice (`1-based`) | Implementado |
| `(4, 0) / (4, 1)` | `17C_GetParameterCmd` / `17C_SetParameterCmd` | Lê e grava parâmetros de configuração interna | Implementado |
| `(5, *)` | `FirmwareDownloadCmd` / `FirmwareUpgradeCmd` | Atualização de firmware | **Bloqueado por segurança** (risco de *brick*) |

### Especificações Reais Medidas na Câmera (`Menu.xml` + `ffprobe` + `camera_deep_scan.py`)
- **Firmware reportado (`0x209`)**: `202512 8 V2.2.0`
- **Parâmetros do `Menu.xml`**:
  - `0x03` (`循环录像` — Loop): `1/2/3/5/10 min` (padrão lido: `0x02` = **3 min**)
  - `0x05` (`录像声音` — Áudio): Ligado (`0x01`)
  - `0x06` (`时间水印` — Data/Hora na imagem): Ligado (`0x01`)
- **Parâmetros extras fora do `Menu.xml`** que responderam na varredura `(4, 0)`: `0x01=0x06`, `0x202=0x03`, `0x203=0x01`, `0x204=0x01`.
- **Stream ao Vivo RTSP:** `960×540` `H.264 High@L3.1` `30 fps` (sem áudio).
- **Gravação no Cartão SD (`.MOV`):** `1920×1080` `H.264 High@L4.1` `30 fps` (`4,08 Mbps` a `10,02 Mbps`) + áudio `pcm_s16le` (`sowt`) **`16 kHz` mono (`256 kbps`)** + marca d'água amarela no canto inferior esquerdo + RTC interno que reseta sem bateria (`2002-10-29` nos metadados).
- **Taxa média de transferência Wi-Fi:** `~1,5 MB/s` (`FILE0024.MOV` de `109,35 MB` baixado em `~72,8 s`).

---

## 4. Erros Enfrentados, Análise de Logs e Correções

Durante o desenvolvimento, cada falha real foi registrada em `captures/` (`latest_trace.log`, `ffmpeg_live.log`, `full_report_*.txt`, `webapp_events.log`) antes de aplicar a correção definitiva:

### 4.1. Falhas no RTSP e Concorrência na Câmera
**Evidência observada em `full_report_20261217_231039.txt` e `ffmpeg_live.log`:**
```text
RTSP UDP test: rtp_packets=0 rtp_bytes=0
RTSP SETUP: RTSP/1.0 461 Unsupported Transport
HTTP stream probe: RTSP/1.0 501 Not Implemented
[rtsp @ ...] method SETUP failed: 461 (Unsupported Transport)
[in#0/rtsp @ ...] Failed reading RTSP data: End of file
```
- **Causa raiz:** A câmera **não suporta RTSP sobre UDP** (`461 Unsupported Transport`) nem stream HTTP (`501`). Só entrega vídeo em **RTSP sobre TCP (`interleaved=0-1`)**. Além disso, ela não aceita `Live RTSP` e `Playback/Download (MODE_PLAYBACK)` ao mesmo tempo — tentar listar o SD derrubava o stream ao vivo com `End of file`.
- **Solução:** Forçar `-rtsp_transport tcp` no `ffmpeg` e criar um lock exclusivo em `CameraController` que pausa o stream ao vivo antes de abrir `MODE_PLAYBACK` para listar/baixar/excluir no SD, restaurando `MODE_RECORD` no `finally`.

### 4.2. Análise de Trace Binário `GPSOCKET` (`latest_trace.log`)
Trecho real de download e exclusão no SD gravado pelo logger:
```text
[2026-12-18T11:35:13.320931] TX mode=1 cmd=(3,5) err=0 len=2 hex=62 00
[2026-12-18T11:35:13.322914] RX mode=2 cmd=(3,5) err=0 len=16384 hex=4d 4d 4d 4d...
...
[2026-12-18T11:35:13.939949] RX mode=2 cmd=(3,5) err=0 len=0
[2026-12-18T11:35:14.311407] TX mode=1 cmd=(3,7) err=0 len=2 hex=01 00
[2026-12-18T11:35:14.312358] RX mode=2 cmd=(3,7) err=0 len=2 hex=00 00
```
Esse trace confirmou o protocolo de fim de arquivo em `(3,5)` (`len=0` marca EOF após pacotes de `16.384 bytes`) e que `(3,7)` exige índice 1-based em `little-endian uint16` para apagar arquivos do SD.

### 4.3. Erro ao Capturar Foto `1080p` de um Frame (`mjpeg` YUV range)
**Erro real retornado pelo `ffmpeg` no botão 📸 Foto 1080p:**
```text
[mjpeg @ ...] Non full-range YUV is non-standard, set strict_std_compliance to at most unofficial to use it.
[mjpeg @ ...] ff_frame_thread_encoder_init failed
Error while opening encoder - maybe incorrect parameters
```
- **Causa raiz:** Os `.MOV` da câmera usam YUV de faixa limitada (`tv range`), rejeitado pelo encoder `mjpeg` estrito.
- **Solução:** Adicionar `-strict unofficial -vf scale=in_range=limited:out_range=full,format=yuvj420p -q:v 1`.

### 4.4. Explosão de Tamanho (`2,46 GB`) e Travamento de `2h29m`
- **Causa raiz:** No primeiro protótipo de pós-processamento, encadear `15× cas` (filtro de nitidez por contraste adaptativo) amplificou o granulado de alta frequência frame a frame, inflando um vídeo de `221 MB` para **`2.462.580.784 bytes` (`2,46 GB`)** e travando o fluxo por mais de 2 horas quando o Mac entrava em repouso ou saturava 1 núcleo em `deshake`.
- **Solução:** Passar a usar **`caffeinate -i -w`**, limitar a **apenas 1 passada calibrada de `cas` no final** da cadeia temporal (`hqdn3d`), e introduzir feedback de progresso em tempo real com cancelamento seguro e barra fixa no topo.

### 4.5. Perda de Naturalidade na Primeira Versão GPU (`CoreImage`)
Ao auditar lado a lado o frame `t=12s` de `FILE0024.MOV` durante a migração para Metal/CoreImage, detectamos:
1. O `.MOV` não traz tags explícitas de espaço de cor (`color_space` vazio no `ffprobe`), e o `CIContext` padrão converteu gama para `DeviceRGB`, lavando o preto do asfalto para cinza e estourando o céu/carros brancos.
2. `overscan=1.04` (zoom de 4%) cortava parte do texto de data/hora (`2025/07/12`) e fechava o ângulo aberto da câmera de ação.
3. Saturação acumulada (`CIVibrance 0.16` + `saturation 1.12`) deixava paredes e tons verdes artificiais.
- **Solução:** Desabilitar conversão de cor (`workingColorSpace: NSNull()`), manter `overscan=1.0`, calibrar padrões naturais (`ISO +0.00`, `Contraste 1.04`, `Gama 0.98`, `Saturação 1.05`, `CAS 0.25`, `Ruído 1.5`) e revalidar visualmente os frames antes/depois.

### 4.6. Gargalo Oculto de Seek no `AVAssetReader` em Arquivos de 3 Minutos (`180s`)
Ao testar no vídeo completo de 3 minutos (`FILE0003.MOV`, `180,0s` / `5.400 frames`), a Etapa 1 demorou **`283,5s` (`4,7 min`) sozinha** porque:
- Medição isolada mostrou que `m1_stabilize` em `15s` no início (`ss=0s`) levava `15,12s`, mas em `ss=150s` dobrava para **`30,16s`** devido ao custo de seek linear do `AVAssetReader` + dupla leitura + competição de `3 × AVAssetWriter` em `24 Mbps`.
- **Solução (Arquitetura de Codificação Única):**
  1. `ffmpeg -f segment -c:v copy -reset_timestamps 1` divide os `180s` nos *keyframes* em **`0,36s`** sem reencodar.
  2. `m1_stabilize --track-cmd` analisa a ROI da pista em escala `0.25x` (`Vision`, `4,71s` por bloco de `15s`) e gera apenas os comandos de deslocamento suavizados (zero vídeo intermediário).
  3. `6 workers` na CPU+GPU (`ffmpeg` + `h264_videotoolbox 18M`) aplicam `pad + fillborders (smear) + sendcmd + crop + 5× hqdn3d + cas + curves + eq` em **1 única codificação**, enquanto a CPU já limpou o áudio em paralelo.

---

## 5. Benchmarks Reais e Testes (Apple M1, 8 Núcleos)

Todos os tempos abaixo foram medidos diretamente neste hardware (`Apple M1`: `4 Performance + 4 Efficiency`, Metal GPU + Neural Engine + VideoToolbox) usando os arquivos reais `FILE0024.MOV` (`89s`) e `FILE0003.MOV` (`180s` = `3:00` exatos, `5.400 frames`):

### Comparativo de Desempenho de Vídeo (Referência: vídeo completo de 3 min)

| Arquitetura Testada | Uso de Recursos | Tempo Medido | Projeção / Real 3 min | Resultado |
| :--- | :--- | :--- | :--- | :--- |
| Baseline antigo (`10× deshake` + `5× hqdn3d` + `libx264`) | 1 núcleo CPU | `5s = 46,01s` | `~27,6 min` | Muito lento; reamostrava 10× |
| `6 workers` CPU + `VT dec/enc` (`4× deshake` + `5× hqdn3d`) | 6 núcleos (~75% CPU) + VT | `12s = 14,85s` | `~3,71 min` | Bom, mas `deshake` limita nitidez |
| `7 workers` CPU + `VT dec/enc` (mesma carga) | 7 núcleos (~87% CPU) + VT | `12s = 17,26s` | `~4,31 min` | Pior que `6w` por contenção nos núcleos E |
| 2 passadas GPU `m1_stabilize` (`24M`) + CPU `6w` (`FILE0003`) | 2 codificações H.264 | `40% em 283,5s` | `> 7 min` | Descartado por seek no `AVAssetReader` |
| **Final: Codificação Única Híbrida M1 (`CameraController`)** | **3× Vision (`0.25x`) + 6× CPU/VT + Áudio paralelo (~80%)** | **Prévia 5s: `9,7s`** | **`186,7s` (`3 min 07s`) real** (`5.400f`, `394,1 MB`) | **Dentro dos 4 min sem dupla perda** |

*(Em uso interativo completo no navegador registrado no `webapp_events.log` em `16:51:19`, a geração de `PROC_FILE0003_v01.mp4` concluiu em `240,9s` com `394,0 MB`.)*

### Melhoria e Medição de Áudio (`volumedetect` via `ffmpeg`)
A câmera grava originalmente em `pcm_s16le` `16 kHz` mono com ruído intenso de vento/impacto batendo no teto digital (`0.0 dB`):

| Arquivo Real | Original (`16 kHz PCM`) | Pós-processado (`48 kHz AAC ~244 kbps`, modo `voz_motor`) |
| :--- | :--- | :--- |
| `FILE0001.MOV` | `mean: -38,2 dB` / `max: 0,0 dB` | `mean: -34,5 dB` / `max: -1,6 dB` |
| `FILE0024.MOV` | `mean: -10,2 dB` / `max: 0,0 dB` | `mean: -19,4 dB` / `max: -1,4 dB` |
| `FILE0003.MOV` | `mean: -8,5 dB` / `max: 0,0 dB` | `mean: -16,5 dB` / `max: -1,0 dB` |

Cadeia de áudio aplicada em paralelo sem custo adicional no tempo total:
`aresample=48000` → `adeclick` (remove estalos e pancadas) → `highpass` + `lowpass` (corta vento grave e chiado agudo) → `afftdn` (redução espectral) → `equalizer` (`1800–1900 Hz` para presença vocal mantendo corpo do motor) → `dynaudnorm` → `alimiter`.

---

## 6. Análise Geral como Desenvolvedor

1. **O gargalo raramente está onde parece:** inicialmente tudo indicava que o encoder `libx264` era o vilão; na prática, o verdadeiro culpado era o filtro `deshake` single-thread somado depois ao custo escondido de *seek* linear do `AVAssetReader` em `.MOV` longos e ao `deband` por frame. Medir trecho inicial vs trecho em `150s` (`15s` vs `30s`) revelou isso em segundos.
2. **Qualidade em vídeo vem de menos reamostragens, não de mais passadas de filtro:** substituir `10× deshake` (10 interpolações de pixel) e dupla codificação (`24M → 18M`) por **suavização matemática na trajetória + 1 única codificação** entregou vídeo mais nítido em quase 10× menos tempo.
3. **Nunca confie em filtros cegamente sem inspeção visual:** conferir um frame real lado a lado pegou a conversão dupla de gama no `CoreImage` e o corte de borda por `overscan` que números isolados de `ffprobe` não mostrariam.
4. **Hardware de baixo custo exige fallback offline forte:** câmeras Wi-Fi baratas têm taxa de ~`1,5 MB/s`, RTSP frágil e porta única `8081`. Tornar o app **offline-first** para os arquivos salvos na Mesa transformou o fluxo no Mac em algo prático para uso real.

---

## 7. Como Instalar e Rodar (macOS)

### Requisitos
- macOS (Apple Silicon recomendado para o motor híbrido M1; fallback CPU funciona em Intel)
- Python 3.10+
- `ffmpeg` e `ffprobe` (`brew install ffmpeg`)
- Xcode Command Line Tools (`xcode-select --install`, para `swiftc`)

### Execução rápida
Clique duas vezes em `Abrir Camera.command` ou rode no Terminal:

```zsh
chmod +x "Abrir Camera.command"
./"Abrir Camera.command"
```

Ou manualmente:

```zsh
mkdir -p bin captures
swiftc -O m1_stabilize.swift -o bin/m1_stabilize
python3 -u camera_app.py --listen-port 8765
```

Depois acesse `http://127.0.0.1:8765` no navegador. Os vídeos baixados e processados ficam salvos em `~/Desktop/Camera Mac Videos`.
