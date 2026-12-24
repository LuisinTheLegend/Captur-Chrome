# Captur

![Manifest V3](https://img.shields.io/badge/Chrome-Manifest%20V3-2F7CF6?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square)
![yt-dlp + FFmpeg](https://img.shields.io/badge/Engine-yt--dlp%20%2B%20FFmpeg-22B573?style=flat-square)
![Gemini API](https://img.shields.io/badge/Transcription-Gemini%20API-4285F4?style=flat-square)
![Platform](https://img.shields.io/badge/OS-Windows%2010%2F11-16191E?style=flat-square)

Extensão Manifest V3 para **Chrome, Edge, Brave e Opera** integrada a um servidor local em Python (`yt-dlp` + `FFmpeg`) com inicialização **automática sob demanda** via Chrome Native Messaging.

Baixe vídeos completos, apenas o áudio, apenas o vídeo sem som, thumbnails, frames exatos do player, **grave tela/janela/aba** ou gere **transcrições automáticas (`.txt` / `.md`) via Google Gemini API** — de plataformas populares e sites com players incorporados ou streams HLS/DASH.

---

## Recursos principais

- **6 modos de captura**
  - **Vídeo + Áudio:** qualidade selecionável (até 4K/2160p, 1080p, 720p, etc.) em **MP4** (`H.264/AAC`) ou **MKV**.
  - **Só Áudio:** extração e conversão para **MP3**, **M4A**, **WAV** ou **Opus** com seleção de bitrate (`320`, `192` ou `128 kbps`).
  - **Só Vídeo (sem áudio):** remove completamente a faixa de áudio com `FFmpeg` (`*_sem-audio.mp4` / `.webm`).
  - **Imagem:** captura o **frame exato** em reprodução na aba (ou por timestamp `mm:ss`) em **PNG/JPG/WebP** (inclusive no fallback pelo servidor) e baixa a **thumbnail** na maior resolução disponível.
  - **Transcrição (`.txt` / `.md`):** transcreve aulas e vídeos usando a **API do Google Gemini** (com descoberta dinâmica dos modelos e **persistência do último modelo utilizado**), ou limpa legendas nativas (`.vtt` / `.srt`). Prioriza faixas leves (`bestaudio/best[height<=480]/best`), converte para MP3 mono compacto (`16 kHz / 48 kbps`), divide aulas longas em blocos de 30 minutos, realiza **retentativa automática com backoff** em erros transitórios (`429`/`5xx`/rede) e oferece o botão **Tentar novamente** para retomar sem rebaixar o vídeo nem perder blocos já transcritos. Remove automaticamente extensões de mídia do título final (evitando nomes como `.mp4.txt`).
  - **Gravação de tela (`REC` / `PAU`):** grave **Tela inteira**, **Janela específica** ou **Aba** (com atalho **Aba atual (1 clique)**), escolhendo **MP4** (`H.264/AAC`) ou **WebM**, resolução (`Nativa / 1080p / 720p`), `30 / 60 fps`, **áudio da aba/sistema opcional** e **microfone opcional** (mixados sem eco via `AudioContext`). Roda em `Offscreen Document` com streaming de chunks para o servidor local (fallback automático para `.webm` direto pelo navegador se estiver offline), pausa/retomada e indicador `REC`/`PAU` no ícone da extensão.
- **Nome de arquivo editável e fila prática**
  - Edite o campo **Nome do arquivo** direto no popup antes de iniciar qualquer download, transcrição, captura de imagem ou gravação (com botão **Restaurar automático**).
  - Use **Limpar fila** ao lado de **Abrir pasta** para remover itens concluídos, com erro ou cancelados preservando downloads em andamento.
- **Servidor sob demanda (Native Messaging)**
  - Não consome memória quando ocioso (`0 MB`), não abre janela de terminal e inicia rápido (`lazy import` do `yt-dlp`).
  - Inicia silenciosamente em segundo plano (`pythonw.exe`) ao abrir o popup, sobrevive ao retorno do modo **Suspender** do Windows sem desligar abruptamente e encerra automaticamente após **10 minutos** sem uso (exceto durante downloads ou gravações ativas).
  - O instalador registra Chrome, Edge, Brave, Chromium e Vivaldi e executa um autoteste de `ping` ao final.
- **Detecção multi-camadas**
  - Intercepta streams **HLS (`.m3u8`, priorizando `master.m3u8` sobre variantes de resolução)**, **DASH (`.mpd`)**, **MP4/WebM** e players incorporados (**Vimeo, Wistia, Cloudflare Stream, Mux, Bunny, PandaVideo, Loom**) via `webRequest`, varredura em `<iframe>`s, **Shadow DOM** e `performance.getEntriesByType("resource")`.
  - Dispara downloads via Service Worker (fechar o popup logo após clicar não aborta a requisição) e encaminha headers (`Referer`, `Origin`, `Authorization`, `User-Agent`) e cookies escopados por domínio para plataformas autenticadas.
- **Modo direto no navegador**
  - Vídeos HTML5 diretos, posters e captura de frame via `<canvas>` funcionam diretamente pelo navegador mesmo se o servidor local não estiver em execução.

---

## Arquitetura

```mermaid
flowchart LR
    EXT["Extensão MV3 (Popup + Content + SW)"] -->|"Native Messaging (stdio)"| HOST["native_host.bat / native_host.py"]
    HOST -->|"Inicia silencioso (pythonw)"| SRV["Servidor HTTP (127.0.0.1:9847)"]
    EXT -->|"API JSON + X-Captur-Client"| SRV
    SRV -->|"Extração e muxing"| ENGINE["yt-dlp + FFmpeg"]
    SRV -->|"Transcrição opcional (Files API)"| GEMINI["Google Gemini API"]
```

---

## Estrutura do projeto

```text
Captur-Chrome/
├── extension/
│   ├── icons/
│   │   ├── generate_icons.py
│   │   └── icon{16,32,48,128}.png
│   ├── offscreen/
│   │   ├── offscreen.html
│   │   └── offscreen.js
│   ├── popup/
│   │   ├── popup.html
│   │   ├── popup.css
│   │   └── popup.js
│   ├── recorder/
│   │   ├── mic-permission.html
│   │   └── mic-permission.js
│   ├── background.js
│   ├── content.js
│   └── manifest.json
├── server/
│   ├── downloader.py
│   ├── transcriber.py
│   ├── server.py
│   ├── native_host.py
│   ├── native_host.bat
│   ├── install-native-host.ps1
│   ├── install-native-host.bat
│   ├── uninstall-native-host.ps1
│   ├── setup.ps1
│   ├── start-server.bat
│   └── requirements.txt
├── .gitignore
└── README.md
```

---

## Pré-requisitos

- **Windows 10 ou 11**
- **Python 3.10+** disponível no `PATH`
- Navegador baseado em Chromium (**Google Chrome**, **Microsoft Edge**, **Brave** ou **Opera**)
- *(Opcional, para o modo Transcrição)* Chave da **API do Google Gemini** (criada no Google AI Studio)

---

## Instalação rápida

### 1. Clonar o repositório

```bash
git clone https://github.com/LuisinTheLegend/Captur-Chrome.git
cd Captur-Chrome
```

### 2. Carregar a extensão no navegador

1. Acesse a página de extensões do navegador (`chrome://extensions`, `edge://extensions` ou `brave://extensions`).
2. Ative o **Modo do desenvolvedor**.
3. Clique em **Carregar sem compactação** e selecione a pasta `extension/` dentro do repositório clonado.

> O `manifest.json` possui chave pública fixa (`key`), garantindo sempre o mesmo ID de extensão (`gbfkjdjcamgkdndikamgomhlgapmmiib`) para o Native Messaging.

### 3. Instalar o servidor sob demanda (1 clique, sem Administrador)

Execute o script abaixo uma única vez:

```text
server\install-native-host.bat
```

Ele cria o ambiente virtual `.venv`, instala `yt-dlp` e `imageio-ffmpeg` (FFmpeg empacotado), registra o host `com.captur.host` em `HKEY_CURRENT_USER` para Chrome, Edge, Brave, Chromium e Vivaldi e executa um teste de comunicação (`ping`).

---

## Como usar

1. **Sites públicos (YouTube, Instagram, TikTok, X, Reddit, Vimeo, etc.):**
   - Abra a página do vídeo (ou cole qualquer URL na barra do Captur), escolha o modo desejado e clique em baixar.
2. **Aulas e plataformas autenticadas / players incorporados:**
   - Dê play no vídeo por 1–2 segundos, abra o Captur e clique em **Atualizar** (se necessário) para selecionar o stream detectado em **Fonte detectada**.
   - Caso precise inspecionar o que a página expôs, clique em **Diagnóstico**.
3. **Transcrição de aulas (`.txt` / `.md`):**
   - Clique no ícone de engrenagem, cole sua chave da **API do Google Gemini** e salve.
   - Na aba **Transcrição**, escolha o modelo Gemini (a extensão lembra automaticamente o último modelo usado/selecionado; use **Atualizar** para carregar os modelos da sua conta), o estilo, o formato (`.txt` ou `.md`) e o idioma.
   - Se a API do Gemini oscilar ou atingir limite temporário, o Captur tenta novamente automaticamente e, em caso de erro persistente, exibe **Tentar novamente** na fila para retomar dos blocos já salvos sem rebaixar o vídeo.
   - Quando a página já possuir legendas `.vtt` / `.srt`, você pode marcar a opção de usar legendas nativas para gerar o arquivo instantaneamente sem gastar cota da API.
4. **Gravação de tela, janela ou aba (`Gravar`):**
   - Escolha **Escolher (Tela / Janela / Aba)** ou **Aba atual (1 clique)**, defina formato (`MP4` / `WebM`), resolução (`Nativa / 1080p / 720p`) e FPS (`30 / 60`).
   - Marque ou desmarque **Incluir áudio da aba / sistema** e **Incluir microfone** (na primeira vez com microfone, uma aba auxiliar solicitará permissão).
   - No Windows, o Chrome permite capturar áudio do sistema em **Tela inteira** ou **Aba**, mas não de uma **Janela** isolada.
   - Você pode fechar o popup enquanto grava: o ícone exibe `REC` (ou `PAU` quando pausado). Reabra para pausar, retomar, salvar ou descartar.
5. **Renomear antes de salvar e limpar fila:**
   - Ajuste o campo **Nome do arquivo** logo acima das abas antes de baixar, transcrever ou gravar.
   - Na seção **Downloads**, clique em **Limpar fila** para remover rapidamente os itens finalizados, cancelados ou com erro.
6. **Pasta de downloads e configurações:**
   - Os arquivos são salvos por padrão em `Downloads\Captur` (com fallback automático para `Vídeos\Captur` se `Downloads` estiver restrito).
   - As configurações (`config.json`) e logs (`captur_server.log` e `native_host.log`) ficam armazenados em `%LOCALAPPDATA%\Captur\` (permitindo rodar a extensão mesmo dentro de pastas somente leitura).
   - Clique no ícone de engrenagem no popup para alterar a pasta de destino, configurar a chave da API do Gemini ou encerrar o servidor manualmente.

---

## Segurança e privacidade

- O servidor local aceita conexões apenas em `127.0.0.1:9847`.
- Requisições vindas de páginas web comuns (`http://` / `https://`) são bloqueadas com `403 Forbidden`; apenas origens `chrome-extension://` e `moz-extension://` com o cabeçalho `X-Captur-Client: extension` são aceitas.
- Cookies necessários para streams autenticados são gravados em um `cookies.txt` temporário por tarefa e apagados imediatamente após o download (mesmo quando uma transcrição falha e preserva os chunks `.mp3` para **Tentar novamente**).
- A chave da API do Gemini é salva apenas localmente em `%LOCALAPPDATA%\Captur\config.json` e exibida mascarada na interface.
- Arquivos de áudio temporários enviados à Gemini Files API durante a transcrição são removidos tanto do disco local (após concluir, cancelar, limpar ou encerrar o servidor) quanto dos servidores do Google imediatamente após a conclusão.
- Pastas temporárias de gravação (`.captur_rec_*`) são apagadas automaticamente ao finalizar, descartar ou encerrar o servidor.
- Vídeos protegidos por **DRM** (Widevine, PlayReady, FairPlay) não são descriptografados nem baixados.

---

## Solução de problemas

- **Atualizar o `yt-dlp`** quando alguma plataforma alterar o player:
  ```powershell
  .\server\.venv\Scripts\pip.exe install -U yt-dlp
  ```
- **Executar o servidor manualmente** (com janela de logs visível):
  ```text
  server\start-server.bat
  ```
- **Remover o registro de Native Messaging do Windows:**
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\server\uninstall-native-host.ps1
  ```
