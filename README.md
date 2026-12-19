# ip-camera-pi-nvr

Grava uma câmera IP (RTSP, H.265) **sem recodificar** (`ffmpeg -c copy`) num disco, pendrive, cartão ou pasta do
seu servidor (feito para um Raspberry Pi 3B+), mantém as últimas 72 h e serve uma página web local com:
ao vivo (H.265 direto ou H.264 sob demanda), movimento da câmera (PTZ/ONVIF) com agenda e loop, linha do tempo das
gravações, informações do armazenamento e login. Tudo em containers, sem banco de dados (só arquivos JSON).

**Câmera testada:** ICSee X3-WQ-B (H.265, RTSP, PTZ por ONVIF na porta 8899). Deve funcionar com outras câmeras IP
que entreguem RTSP e, para o movimento, ONVIF; o que muda de modelo para modelo é a URL RTSP (`RTSP_URL`), a porta
ONVIF e o sentido do pan (veja "Movimento"). Se tentar com outro modelo, abra uma issue contando o resultado.

```
Câmera --RTSP--> [recorder]   --mp4 de 10 min--> REC_DIR (HDD, pendrive, cartão ou pasta)
                 [cleaner]    faststart nos trechos fechados; apaga > 72 h / > 60 GB
                 [camera]     ao vivo + PTZ, SOB DEMANDA (ocioso ~0% de CPU)
                 [web+nginx]  http://<ip>:8099  --/api--> [controller]
                 (só modo HDD, host) camera-nvr-hd.path -> hd-ctl.sh   montar/desmontar com segurança
```

## Instalação

Tudo passa por um único script, o `./setup.sh` (rode sem argumentos para ver os comandos):

| Comando | Onde | O que faz |
|---|---|---|
| `./setup.sh deploy` | PC | gera os ícones, confere o repositório, faz backup no servidor, envia o código, valida e sobe os containers |
| `./setup.sh rollback` | PC | volta o servidor ao último backup do deploy |
| `./setup.sh icons` | PC | gera os ícones PNG/ICO (precisa de Python 3 e `pip install pillow`) |
| `./setup.sh hooks` | PC | ativa o guardrail do git (veja "Contribuindo") |
| `./setup.sh host` | servidor | instala a parte do host (SMART e montar/desmontar) |
| `./setup.sh senha` | servidor | cria ou troca a senha de um usuário do login |

Requisitos no servidor: Docker + Compose (e sudo sem senha para o deploy); para o modo HDD também `smartmontools` e systemd.

1. Copie `.env.example` para `.env` (`chmod 600 .env`) e preencha:
   - `RTSP_URL` (usuário/senha da câmera; evite `& ? #` na senha);
   - **onde gravar**: `MEDIA_ROOT`, `MOUNT_POINT` e `REC_DIR` (veja a próxima seção; há exemplos no arquivo);
   - `PUID`/`PGID` (saída de `id`): precisam poder escrever em `REC_DIR`, `./auth` e `./control`.
2. Suba: `docker compose up -d --build`
3. **Só no modo HDD** (para SMART e montar/desmontar): `./setup.sh host` (lê o `.env`; rode de novo se mudar
   `MOUNT_POINT`/`REC_DIR`/`HDD_UUID`/`DEPENDENTS`).
4. Abra `http://<ip-do-servidor>:8099`: é o **primeiro acesso** (veja abaixo).

### Enviar o código de um PC para o servidor

Copie `.deploy.env.example` para `.deploy.env`, ajuste `PI_HOST` e rode `./setup.sh deploy`. Ele:

1. gera os ícones que faltarem e confere o repositório (arquivos obrigatórios, sintaxe dos scripts, Python e JSON);
2. confere o servidor (SSH, Docker, `sudo` sem senha, espaço livre) sem alterar nada;
3. guarda um backup do código atual em `.deploy-backup/` no servidor (os 5 últimos);
4. envia o código (o `.env`, a pasta `auth/` e o estado da agenda **nunca** são enviados);
5. valida no servidor (`docker compose config` e `nginx -t`) **antes** de reiniciar qualquer container; se falhar,
   restaura os arquivos antigos e para;
6. sobe os containers e espera ficarem saudáveis; a página de login precisa responder 200.

Opções: `--dry-run` (mostra o que faria, sem enviar nada), `--no-icons`, `--no-host` e nomes de serviço
(`./setup.sh deploy camera web` mexe só neles, sem recriar o gravador). Se algo der errado depois do envio,
`./setup.sh rollback` volta ao backup. Um deploy completo recria os containers cuja imagem mudou, e a gravação
pausa por alguns segundos; use os nomes de serviço para evitar isso.

**Ícones:** os PNG e o `favicon.ico` não ficam no git (binários), mas o deploy os gera sozinho com
`tools/make-icons.py`. Sem Python/Pillow no PC ele só avisa: o NVR funciona, apenas sem o ícone do iPhone/Android.

## Onde gravar (adaptável)

Tudo vem de 3 variáveis do `.env`; nada de caminho fixo no código:

| Variável | Significado |
|---|---|
| `MEDIA_ROOT` | pasta do host que **contém** o local de gravação; é montada nos containers no mesmo caminho |
| `MOUNT_POINT` | ponto de montagem do disco/pendrive. **Vazio** = pasta comum (sem checagem de montagem) |
| `REC_DIR` | pasta dos vídeos (dentro de `MEDIA_ROOT`) |

- **HDD/SSD ou pendrive montado**: `MEDIA_ROOT` é a pasta *pai* do ponto de montagem (ex.: `/mnt`). Ela é montada com
  propagação `rslave`, para o container enxergar o disco sendo desmontado e remontado.
- **Pasta no cartão SD do Pi**: `MOUNT_POINT=` vazio; crie a pasta antes e deixe-a gravável pelo `PUID`.

No primeiro acesso você escolhe o **modo de armazenamento**, que muda o que a página mostra:

| Modo | A página mostra | Extras |
|---|---|---|
| **HDD ou SSD externo** | temperatura e saúde (SMART via `smartctl -d sat`), horas ligado, espaço | botões montar/desmontar com segurança |
| **Cartão SD, pendrive ou flash** | tipo e modelo da mídia (lido do `/sys`), espaço, **estimativa** de escrita em GB/dia e de regravações completas por ano | aviso de desgaste; eMMC 5.0+ mostra a vida útil consumida se o aparelho informar |
| **Pasta comum** | só espaço usado e livre | |

Cartão SD comum **não expõe saúde nem temperatura** (não existe SMART nele), então no modo flash o app não inventa
"saúde": mostra a estimativa de escrita. Ela soma o dobro dos vídeos do último dia, porque o `cleaner` regrava cada
trecho fechado uma vez (faststart). Gravar 24 h em flash desgasta a mídia; prefira cartão "high endurance" ou um disco.

A escolha fica em `control/config.json`. Instalações antigas (sem o arquivo) são tratadas como modo HDD.

## Primeiro acesso, login e conta

- Sem nenhum usuário, o app entra em **modo de configuração**. Para que a primeira pessoa que alcançar a porta não
  assuma o app, o cadastro exige um **código impresso nos logs**: `docker compose logs controller`
  (formato `XXXX-XXXX`; muda se o controller reiniciar). O assistente pede o código, o usuário, a senha
  (mínimo 10 caracteres) e o modo de armazenamento, e já faz o login.
- Hash **scrypt** em `auth/users.json` (chmod 600). Sessão por cookie aleatório (`HttpOnly`, `SameSite=Strict`). Com
  "Manter conectado" o cookie dura 30 dias; sem ele, some ao fechar o navegador (12 h no servidor). As sessões ficam em
  `auth/sessions.json` (só o hash do token), então reiniciar ou atualizar o controller não desloga ninguém.
  5 senhas erradas do mesmo IP em 10 min bloqueiam por 10 min.
- **Sistema > Conta**: trocar usuário e/ou senha exige a senha atual. Ao salvar, as outras sessões são derrubadas.
  O app é de usuário único (o formato do arquivo já aceita vários; `./setup.sh senha` cria/troca pelo terminal).
- O nginx protege página, `/rec/`, `/live/` e `/api/*` com `auth_request`; o controller também confere a sessão.
- Os POSTs exigem o header `X-NVR` e rejeitam `Origin` de outro site (anti-CSRF).
- **Em HTTP puro a senha trafega sem criptografia.** Use VPN (Tailscale/WireGuard) ou HTTPS na frente
  (`tailscale serve`, Caddy...). O controller já marca o cookie `Secure` quando recebe `X-Forwarded-Proto: https`.
  **Não exponha a porta na internet** e conclua o primeiro acesso antes de abrir a rede.

## Proteção contra remoção do disco

- Sem o disco, o ponto de montagem continua existindo como pasta vazia no SD. Sem proteção, a gravação iria para o SD.
- O `recorder` só roda o ffmpeg se: (1) o `MOUNT_POINT` aparece nas montagens do container (quando configurado),
  (2) o marcador `REC_DIR/.nvr-ok` existe, (3) um teste de escrita (com timeout) funciona, (4) não está pausado.
  Falhou -> mata o ffmpeg. Voltou -> reinicia sozinho.
- O marcador é criado pelo assistente de primeiro acesso, e **só se o local estiver montado**; numa instalação antiga,
  crie-o à mão: `touch $REC_DIR/.nvr-ok`.
- Healthcheck do recorder fica `unhealthy` sem disco. Com arquivo aberto o `umount` falha; por isso o botão
  **Desmontar** primeiro pausa a gravação.

### Botões montar/desmontar (modo HDD)

O container da web **não tem privilégio**. Clicar em *Desmontar* cria `control/paused` e `control/request`; o recorder
solta o disco; `camera-nvr-hd.path` (systemd, host) roda `camera-nvr-hd-ctl` como root, que:

1. espera o recorder pausar **e** o cleaner largar o disco (o cleaner interrompe um faststart em andamento ao ver a pausa);
2. para os containers de `DEPENDENTS` (containers de outros projetos que usam o mesmo disco; eles montam o disco com
   `rprivate` e, se ficassem rodando, continuariam vendo o disco antigo), faz `sync` e desmonta;
3. **para o motor do disco** (`hdparm -y`) e só então diz que pode remover. Remover o cabo com o prato girando faz a
   cabeça estacionar por corte de energia (desgaste). `hdparm` é **opcional** (`sudo apt install hdparm`); sem ele a
   mensagem manda esperar o disco silenciar. O coletor de SMART usa `smartctl -n standby`, então não acorda um disco parado.

*Montar e retomar* monta, **religa os dependentes na hora** (com ou sem o marcador `.nvr-ok`; só a gravação depende dele),
reinicia dependentes que já estavam rodando com a visão antiga do disco (subiram antes da montagem, com bind `rprivate`
cobrindo o disco) e remove `paused`. Falhas ao iniciar um dependente aparecem na mensagem, e o flag fica para nova tentativa.

Detalhes de robustez: o estado em `/run/camera-nvr/state.json` é sempre JSON válido; cada pedido carrega o `boot_id` e um
pedido esquecido de antes de um reinício é descartado; execuções do `hd-ctl` são serializadas com `flock` (isso vale só
para o próprio NVR: **não coordena** com controladores de outros projetos que mexam no mesmo disco). O serviço só aceita as
ações fixas `on` e `off`. Sem a página: `./hd.sh off` / `./hd.sh on`.

Montar/desmontar é feito com `systemctl start/stop <unidade>.mount` (gerada do fstab pelo systemd), **nunca** com
`mount`/`umount` direto: sistemas de arquivos FUSE (ex.: ntfs-3g) usam um daemon que morreria junto com o serviço
`oneshot`, deixando um ponto morto. O `hd-ctl.sh` limpa pontos mortos (`umount -l`) e reconfere o disco 2 s depois. O disco
precisa ter uma entrada no `/etc/fstab` com `noauto` ou normal, para o systemd gerar a unidade.

## Ao vivo (sob demanda)

O `ffmpeg` **só roda enquanto alguém assiste** (heartbeat a cada 10 s; sem ele por 25 s é desligado). Ocioso: ~0% de CPU.

| Modo | Fonte | Processamento | CPU medida (Pi 3B+) |
|---|---|---|---|
| **H.265 · direto** | stream principal | cópia (`-c copy`) | ~3,5% |
| **H.264 · compatível** | substream | converte (`libx264 ultrafast`) | ~70% de um núcleo (Pi 3B+ em Wi-Fi, medido em uso real) |

HLS fMP4 (segmentos de 2 s) num volume tmpfs em RAM. Atraso ~4-5 s. Um modo por vez para todos. Safari/iOS usa HLS
nativo; os demais usam `hls.js` (vendorizado em `web/hls.min.js`, v1.5.17). O modo H.265 depende de o aparelho
decodificar H.265 (no Windows, a extensão HEVC ou uma GPU com suporte). Enquanto o ao vivo está aberto a página
mantém a tela do aparelho acesa (Wake Lock; em HTTP, onde o navegador não oferece essa API, usa um vídeo mudo em loop
escondido, que funciona no iOS na maioria dos casos; com HTTPS é mais confiável).

## Movimento (PTZ)

ONVIF na porta 8899 da câmera (mesmo usuário/senha do RTSP). Segurar a seta move, soltar para
(`ContinuousMove` renovado a cada 600 ms; sem renovação por 1,2 s o servidor manda `Stop`). Velocidades lenta/média/rápida,
zoom e posições salvas (criar, ir, apagar com confirmação). Esta câmera interpreta o pan com o sinal invertido; se a
sua se comportar normalmente, troque os `data-vec` das setas ◀ ▶ em `web/index.html`.

## Agenda: movimentação automática

Aba **Agenda**, com um seletor de modo salvo no servidor (vale com a página fechada e sobrevive a reinício):

- **Desligado**: a câmera só se move pelos controles manuais.
- **Agendada**: programações com horário, posição salva e dias da semana (ex.: 03:00 → posição "Porta"). Se a câmera
  estiver fora do ar no horário, o servidor tenta de novo por 5 min e registra a falha. Criar ou reativar uma
  programação não dispara um horário que já passou.
- **Loop**: passa pelas posições escolhidas a cada X segundos (mínimo 10, para não castigar o motor), com período do dia opcional.

Usar os controles manuais pausa o automático por 10 s. O estado fica em `ptzauto/ptz-auto.json` (pasta própria do
serviço `camera`, com `fsync` e cópia `.bak`); se não houver arquivo legível, o modo volta a **Desligado**.

## Gravações: linha do tempo

Seletor de data + linha do tempo do dia (24 h / 6 h / 1 h). Tocar num horário toca o trecho dali; ao terminar passa ao
próximo. O início de cada trecho vem do nome do arquivo e o fim do `mtime`. O `cleaner` regrava os trechos fechados com
`-movflags +faststart` (cópia, preservando o `mtime`) para o navegador conseguir pular; o trecho em gravação ainda é
fragmentado e não permite pular.

## Retenção

`RETENTION_HOURS` (72) manda; `MAX_GB` (60) é teto de segurança. A ~0,85 Mbps (~8,8 GB/dia) 72 h = ~27 GB; no limite de
1,28 Mbps = ~42 GB.

## Observações

- O vídeo gravado é H.265: o navegador pode não reproduzir. Use "Baixar" + VLC, ou a pasta pela rede.
- Containers: usuário não-root, `cap_drop ALL`, rootfs somente leitura, limites de CPU/memória, redes separadas
  (o controller fica numa rede interna, sem internet).
- As imagens base (`alpine`, `nginx-unprivileged`) usam tags de versão, não digest. Para uso mais rígido, fixe o
  digest (`image: nome@sha256:...`) no `docker-compose.yaml` e no `tools/Dockerfile`.

## Contribuindo e segurança do repositório

Este repositório vem com um guardrail em `.githooks/` que impede commitar segredos e dados pessoais (senhas, tokens,
chaves, IPs, e-mails, `.env`, vídeos). Depois de clonar, ative-o uma vez:

```
./setup.sh hooks
```

Ele também bloqueia mensagens de commit com coautoria de IA e envios para fora da conta do dono do repositório; se for
fazer fork, ajuste a regra de destino em `.githooks/pre-push`. Para linhas legítimas que o scanner confundir com dado
sensível, use o comentário `guardrail:allow` na própria linha. Não use `git commit --no-verify`.
Nunca coloque credenciais reais em issues ou pull requests.

## Licença

Copyright (C) 2026 Rennan Santiago. Este projeto é software livre, distribuído sob a **GNU General Public License <!-- guardrail:allow -->
v3.0** (veja [`LICENSE`](LICENSE)): você pode usar, estudar, modificar e redistribuir, desde que as versões
modificadas que distribuir continuem sob a mesma licença e com o código-fonte disponível. Não há garantia.

Componente de terceiros: `web/hls.min.js` é o [hls.js](https://github.com/video-dev/hls.js) v1.5.17, licença
Apache-2.0 (compatível com a GPLv3), incluído sem alterações.
