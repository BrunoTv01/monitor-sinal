# Medidor UHF · TV Digital ISDB-Tb

Coleta o sinal de uma antena UHF com um receptor RTL-SDR e mede, a cada ~0,6 s:

| Medida | Como é obtida |
|---|---|
| **Nível (dBm)** | soma da potência nos 5,57 MHz ocupados do canal (varredura em 3 fatias) + calibração |
| **Nível (dBµV)** | dBµV = dBm + 108,75 (75 Ω, padrão de TV) · dBm + 107 (50 Ω) |
| **C/N** | potência do canal ÷ ruído medido no intervalo de guarda entre canais (±2,9–3,1 MHz) |
| **MER** | demodulação OFDM do segmento central (1-seg): sincronismo pelo prefixo cíclico, FFT, exclusão dos pilotos, MER diferencial convertido para MER coerente |
| **BER pré-Viterbi** | estimado a partir do MER (QPSK, 16QAM, 64QAM, canal AWGN) |
| Modo / GI / desvio | detectados automaticamente (modos 1, 2, 3; GI 1/4, 1/8, 1/16, 1/32) |
| Modulação por camada | lida do TMCC: modulação, taxa de código e nº de segmentos das camadas A, B e C |

O painel também mostra espectro do canal, constelação, histórico e uma **margem de qualidade** (MER − C/N mínimo da modulação, tabela ARIB STD-B31 / ABNT NBR 15601).

## Até 8 emissoras

O medidor coleta **até 8 emissoras** com um único receptor: sintoniza cada canal da lista, mede
(nível, C/N, MER, BER, modulação) e passa para o próximo — cerca de 0,7 s por emissora
(uma volta completa com 8 emissoras leva ~6 s). Cada linha do CSV traz o canal (`CH`) e o nome da emissora.

- **Espectro de cada canal**: o painel mostra o espectro de todas as emissoras lado a lado, na mesma escala vertical, com sinal, ruído medido na guarda e bordas do canal (atualiza a cada medição).
- **Pelo painel**: *Emissoras → ⚙ configurar emissoras* — escolha o canal e digite o nome (ex.: Globo, SBT).
  Clique numa emissora da tabela para ver espectro, constelação e histórico dela.
- **Na instalação**: `--canais 24,38,39,42`
- **Depois**: `medidor-uhf canais 24,38,39,42`

A lista salva pelo painel é mantida ao reiniciar; se os canais forem trocados pela instalação ou pelo
`medidor-uhf canais`, vale a nova lista.

A **modulação e a taxa de código de cada camada são lidas automaticamente do próprio sinal** (portadoras TMCC da emissora) — não é preciso escolher nada. A camada com mais segmentos (normalmente B, 64QAM) é usada na margem, no BER e no CSV; a leitura é refeita a cada 5 minutos, separadamente para cada emissora.

![Painel do medidor](painel.png)

![Relatório de trajeto](relatorio.png)

## Funciona sem o receptor conectado

O sistema pode ser instalado **antes** de o receptor chegar:

- Sem receptor, o painel abre em **"Aguardando receptor"** e fica verificando o USB a cada 2 s.
- Ao **conectar** o RTL-SDR, a coleta começa sozinha (sem reiniciar nada).
- Se o receptor for **desconectado**, o sistema volta a aguardar e mantém na tela a última medição (esmaecida).
- O botão **Modo demonstração** mostra o painel funcionando com um sinal ISDB-T simulado.

### Acompanhamento pela web

Além das medições, o painel mostra:

| Área | O que mostra |
|---|---|
| Indicador no topo | Coletando · Aguardando receptor · Demonstração · Erro |
| **Sistema** | receptor em uso, coletando desde, nº de medições, última medição, tamanho do arquivo, tempo ligado |
| **Eventos** | histórico: receptor conectado/desconectado, troca de canal, calibração, erros |
| **Baixar medições** | baixa o CSV completo gravado no servidor |

Também pelo terminal: `medidor-uhf estado`.

## Medições gravadas (CSV organizado)

As medições são gravadas no **mesmo padrão dos arquivos do medidor de campo** (e do Monitor de Sinal):
separador `;`, vírgula decimal, UTF-8 — abre direto no Excel em português.

```
CH;layer;freq;guard interval;NIVEL;C/N;MER;CBER;VBER;Date;Hour;LAT;LONG;SINAL;dBuV_75ohm;Qualidade;Margem_dB;Modulacao;Modo;Desvio_Hz;Lat_graus;Lon_graus;Velocidade_kmh;Satelites;Posicao;Fonte_sinal;Trajeto
C30;B;569,14;1/8;-68,79;24,4;25,0;0,00003;;07/12/2026;14:41:48;-23°33.5763;-46°39.5141;MEDIO;40,0;BOM;4,9;64QAM 3/4;3;380;-23,559604;-46,658569;30,0;9;GPS;receptor;Rota centro
```

- As 14 primeiras colunas são idênticas às do medidor de campo; `SINAL` usa as mesmas faixas
  (BOM ≥ −58,8 dBm · MEDIO ≥ −68,8 · LIMITROFE ≥ −76,8 · SEM SINAL).
- Colunas extras: nível em dBµV, qualidade (ÓTIMO/BOM/NO LIMITE/FALHA pela margem do MER sobre a modulação detectada), modulação da camada principal,
  coordenadas em graus decimais (para Excel/GIS), velocidade, satélites e nome do trajeto.
- `CBER` é o BER pré-Viterbi **estimado** pelo MER para a modulação detectada; `VBER` fica vazio (o medidor não decodifica o Viterbi).
- Arquivos: `dados/medicoes/AAAA-MM-DD.csv` (um por dia) e `dados/trajetos/<trajeto>.csv`.
  Podem ser copiados direto para `dados/entrada/2026/` do Monitor de Sinal.

## GPS e trajetos

- **GPS USB** (ex.: módulo u-blox USB, tipo "VK-172"): conecte a qualquer momento; o sistema acha sozinho
  (`/dev/ttyACM*` ou `/dev/ttyUSB*`) e grava latitude/longitude em cada medição.
  Se usar GPS com chip CH340 no Ubuntu e ele não for encontrado, remova o `brltty`: `sudo apt remove brltty`.
- **Sem GPS**: no painel, em *GPS e trajeto → Definir ponto fixo*, digite a latitude/longitude do local.
- **Trajeto**: no painel, dê um nome e clique **Iniciar trajeto**; ao terminar, **Encerrar**.

## Relatório de trajeto

Em **Relatórios e arquivos** (`http://IP:8081/relatorio`):

- lista de trajetos gravados e dos CSV diários para baixar;
- resumo: distância, duração, nível médio/mín/máx (dBm e dBµV), C/N e MER;
- distribuição por classe de sinal e por qualidade de serviço;
- **mapa** com a rota colorida pelo nível (OpenStreetMap; sem internet, mostra só a rota);
- gráfico de nível e MER ao longo dos km;
- 15 piores pontos com coordenadas e link para o Google Maps;
- botões **CSV**, **KML** (Google Earth) e **Imprimir/PDF**.

## Instalação completa em um comando (Linux / Raspberry Pi)

O arquivo `instalar_medidor_uhf.sh` contém o projeto inteiro. Ele instala o Docker (se faltar),
libera o receptor do driver de TV do Linux, instala em `/opt/medidor-uhf`, sobe o medidor e mostra o endereço do painel:

```bash
sudo bash instalar_medidor_uhf.sh --canais 24,38,39,42
```

Opções: `--canais LISTA` (até 8, ex.: `24,38,39,42`), `--cal DB`, `--ppm N`, `--porta N` (padrão 8081), `--taxa S/s` (use `2.4e6` em máquina virtual), `--sim` (teste sem receptor).

Depois de instalado, administre com o comando `medidor-uhf`:

```bash
medidor-uhf canais 24,38  # trocar as emissoras medidas
medidor-uhf painel       # endereço do painel
medidor-uhf status       # estado e log
medidor-uhf parar | iniciar | desinstalar
```

Para baixar direto do GitHub (repositório privado: use um token com acesso de leitura):

```bash
curl -fsSL -H "Authorization: token SEU_TOKEN" \
  https://raw.githubusercontent.com/BrunoTv01/monitor-sinal/main/medidor-uhf/instalar_medidor_uhf.sh \
  | sudo bash -s -- --canais 24,38,39,42
```

O painel usa a porta **8081** para não conflitar com o Monitor de Sinal (porta 8080) quando os dois rodam na mesma máquina.

## Rodar com Docker manualmente

Se preferir sem o instalador, na pasta do projeto:

```bash
docker compose up -d
```

Pronto: abra **http://localhost:8081** (ou `http://IP-DA-MÁQUINA:8081` de outro computador/celular).
O primeiro `up` compila a imagem (alguns minutos); depois sobe em segundos e reinicia sozinho com a máquina.

Trocar configuração no mesmo comando:
```bash
CANAIS=24,38,39 docker compose up -d   # outras emissoras
SIMULACAO=1 docker compose up -d              # testar sem receptor
```
Ou copie `.env.exemplo` para `.env`, edite e rode `docker compose up -d`.

| Variável | Padrão | Função |
|---|---|---|
| `CANAIS` | 30 | até 8 canais UHF (14–51), separados por vírgula |
| `CAL` | -40 | calibração dBFS→dBm |
| `TAXA` | 3.2e6 | taxa de amostragem (2.4e6 se perder amostras) |
| `PPM` | 0 | correção do cristal |
| `PORTA` | 8081 | porta do painel |
| `SIMULACAO` | 0 | 1 = sinal simulado |

Outros comandos úteis: `docker compose logs -f` (ver log) · `docker compose down` (parar) · medições em `./dados/medicoes/` e trajetos em `./dados/trajetos/`.

**Sistema operacional do host**
- **Linux (PC ou Raspberry Pi 4/5)**: funciona direto. A imagem já traz o driver RTL-SDR Blog (V3, V4 e V4L) e solta sozinha o driver de TV do kernel.
- **Windows**: o Docker Desktop não enxerga USB nativamente. Instale o `usbipd-win` e rode `usbipd bind` / `usbipd attach --wsl` no receptor antes do `docker compose up -d` — ou rode sem Docker (abaixo).
- **macOS**: Docker não acessa USB; rode sem Docker.

## Instalação sem Docker

```bash
pip install -r requirements.txt
```
Driver RTL-SDR: Linux `sudo apt install rtl-sdr librtlsdr-dev` (e `blacklist dvb_usb_rtl28xxu`); Windows: Zadig → WinUSB. O RTL-SDR Blog V4/V4L precisa do driver do RTL-SDR Blog (ou librtlsdr recente).

## Uso

```bash
python3 uhf_monitor.py --sim                  # teste sem hardware (sinal ISDB-T simulado)
python3 uhf_monitor.py --sim --sim-cn 18      # simular sinal ruim
python3 uhf_monitor.py --canais 24,38,39   # RTL-SDR, 3 emissoras
python3 uhf_monitor.py --canal 30 --cal -41.3 --dados ./dados
```
Abra **http://localhost:8080**. Opções: `--canais`, `--canal`, `--rate` (padrão 3,2 MS/s; use 2.4e6 se o USB perder amostras), `--cal`, `--ppm`, `--dados`, `--gps`, `--sim`, `--sim-cn`.

## Calibração do nível (obrigatória para dBm/dBµV reais)
1. O ganho do receptor é **fixo em 0 dB** e não pode ser alterado — a calibração vale sempre.
2. Injete na entrada um sinal de nível conhecido (gerador RF, ou um canal medido com um medidor de campo).
3. Digite o nível real em dBm no campo **Calibrar** do painel (ou passe `--cal`).
4. De preferência, calibre para cada faixa (baixa/alta do UHF).

## Limitações (leia!)
- **BER é estimado**, não contado. BER real exige decodificar todo o fluxo (desentrelaçamento, Viterbi, Reed-Solomon). Em canal com ruído branco o estimado é bom; com interferência impulsiva ou multipercurso forte, o BER real pode ser pior.
- **MER é medido só no segmento central** (o RTL-SDR captura ~2 MHz por vez). Em canal com multipercurso seletivo, outros segmentos podem ter MER diferente. O segmento central deve ser QPSK ou DQPSK (padrão no Brasil para o 1-seg).
- **Teto de medida**: o ADC de 8 bits do RTL-SDR limita MER/C/N a cerca de 30–33 dB. Sinais melhores que isso aparecem como ~30 dB.
- **C/N** usa a guarda entre canais como referência de ruído; se o canal vizinho estiver no ar, o valor fica aproximado (o painel avisa quando o "degrau" é pequeno).
- **Ganho fixo em 0 dB** (sem controle automático): garante medições comparáveis entre si. Se a "Saturação do ADC" passar de 0,2 % (sinal muito forte, ex.: tomada de prédio com amplificador), use um **atenuador fixo** (10 ou 20 dB) e some o valor na calibração. Sinais muito fracos (abaixo de ~−80 dBm) podem precisar de um **LNA** antes do receptor.

## Valores de referência (C/N mínimo, AWGN, BER 2e-4 após Viterbi)
QPSK 2/3: 6,6 dB · 16QAM 3/4: 14,6 dB · 64QAM 3/4: 20,1 dB · 64QAM 5/6: 21,3 dB · 64QAM 7/8: 22,0 dB.
Recomenda-se **margem de 3–6 dB** acima do mínimo. Nível típico bom em tomada de TV: 45–80 dBµV.

## API
- `GET /api/data` → JSON com todas as medidas, espectro, constelação, histórico e estado do sistema.
- `GET /api/espectros` → espectro reduzido de todas as emissoras.
- `GET /api/status` → estado da coleta, receptor, estatísticas e eventos.
- `GET /api/csv` → CSV do dia mais recente.
- `GET /api/trajetos` · `GET /api/trajeto?id=…` · `GET /api/kml?id=…` · `GET /api/arquivo?tipo=dia|trajeto&nome=…`
- `POST /api/config` com `{"trajeto": "iniciar", "nome": "…"}`, `{"trajeto": "encerrar"}`, `{"gps_manual": [-23.55, -46.63]}` ou `{"gps_manual": "auto"}`.
- `POST /api/config` → `{"emissoras": [{"canal": 24, "nome": "Globo"}, …]}`, `{"foco": 24}`, `{"gain_db": 20}`, `{"cal_db": -40}`, `{"cal_ref_dbm": -50}`, `{"simulacao": true}`.
