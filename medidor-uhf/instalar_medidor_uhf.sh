#!/usr/bin/env bash
# =====================================================================
#  Medidor UHF ISDB-Tb (C/N, MER, BER, dBm, dBµV) — instalação completa
#  em um único comando, para Linux (PC ou Raspberry Pi).
#
#  Opções: --canais 24,38,39  (até 8 emissoras)  --canal N  --ganho DB  --cal DB  --ppm N
#          --porta N  --taxa S/s  --sim  --dir PASTA
#  Depois de instalado, use o comando:  medidor-uhf  (ajuda: medidor-uhf ajuda)
# =====================================================================

main() {
set -euo pipefail

DIR=/opt/medidor-uhf
CANAIS=30; GANHO=20; CAL=-40; PPM=0; PORTA=8081; TAXA=3.2e6; SIMULACAO=0
SO_EXTRAIR=0

msg()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
aviso(){ printf '\033[1;33m[aviso]\033[0m %s\n' "$*"; }
erro() { printf '\033[1;31m[erro]\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --canais) CANAIS="$2"; shift 2 ;;
    --canal) CANAIS="$2"; shift 2 ;;
    --ganho) GANHO="$2"; shift 2 ;;
    --cal) CAL="$2"; shift 2 ;;
    --ppm) PPM="$2"; shift 2 ;;
    --porta) PORTA="$2"; shift 2 ;;
    --taxa) TAXA="$2"; shift 2 ;;
    --sim) SIMULACAO=1; shift ;;
    --dir) DIR="$2"; shift 2 ;;
    --extrair-apenas) SO_EXTRAIR=1; shift ;;
    *) erro "opção desconhecida: $1" ;;
  esac
done

extrair() {
  msg "Instalando arquivos em $DIR"
  mkdir -p "$DIR/dados"
  printf '%s' "$PAYLOAD" | base64 -d | tar -xz -C "$DIR"
  chmod +x "$DIR/docker-entrypoint.sh"
  # certificados do servidor para dentro da imagem (redes com inspeção HTTPS)
  mkdir -p "$DIR/certs"
  if [ -f /etc/ssl/certs/ca-certificates.crt ]; then
    cp /etc/ssl/certs/ca-certificates.crt "$DIR/certs/servidor-ca.crt"
  elif [ -f /etc/pki/tls/certs/ca-bundle.crt ]; then
    cp /etc/pki/tls/certs/ca-bundle.crt "$DIR/certs/servidor-ca.crt"
  fi
  cp /usr/local/share/ca-certificates/*.crt "$DIR/certs/" 2>/dev/null || true
  cat > "$DIR/.env" <<EOF
CANAIS=$CANAIS
GANHO=$GANHO
CAL=$CAL
PPM=$PPM
PORTA=$PORTA
TAXA=$TAXA
SIMULACAO=$SIMULACAO
EOF
}

if [ "$SO_EXTRAIR" = 1 ]; then extrair; msg "Arquivos prontos em $DIR"; return 0; fi

[ "$(id -u)" -eq 0 ] || erro "rode como administrador (sudo)."
[ "$(uname -s)" = Linux ] || erro "este instalador é para Linux (PC ou Raspberry Pi)."

# 1) Ferramentas básicas e Docker
if ! command -v curl >/dev/null 2>&1; then
  msg "Instalando curl…"
  apt-get update -qq </dev/null && apt-get install -y -qq curl </dev/null
fi
if ! command -v docker >/dev/null 2>&1; then
  msg "Instalando Docker (alguns minutos)…"
  curl -fsSL https://get.docker.com -o /tmp/get-docker.sh
  sh /tmp/get-docker.sh </dev/null
fi
systemctl enable --now docker >/dev/null 2>&1 </dev/null || service docker start >/dev/null 2>&1 </dev/null || true
if ! docker compose version >/dev/null 2>&1; then
  msg "Instalando docker compose…"
  apt-get update -qq </dev/null && apt-get install -y -qq docker-compose-plugin </dev/null
fi

# 2) Libera o receptor do driver de TV do Linux
if [ "$SIMULACAO" != 1 ]; then
  { mkdir -p /etc/modprobe.d && echo "blacklist dvb_usb_rtl28xxu" > /etc/modprobe.d/blacklist-rtlsdr.conf; } 2>/dev/null || true
  modprobe -r dvb_usb_rtl28xxu 2>/dev/null || true
  if command -v lsusb >/dev/null 2>&1 && ! lsusb | grep -qiE '0bda:28(38|32)'; then
    aviso "receptor RTL-SDR ainda não conectado. Tudo bem: o painel abre e a coleta começa sozinha quando você conectar."
  fi
fi

# 3) Arquivos do projeto + comando de gerenciamento
extrair
cat > /usr/local/bin/medidor-uhf <<EOF
#!/usr/bin/env bash
# Gerenciador do Medidor UHF ISDB-Tb
DIR="$DIR"
EOF
cat >> /usr/local/bin/medidor-uhf <<'EOF'
set -e
cd "$DIR" || { echo "medidor não instalado em $DIR"; exit 1; }
[ "$(id -u)" -eq 0 ] || exec sudo "$0" "$@"
setvar() { if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi; }
porta() { grep '^PORTA=' .env | cut -d= -f2; }
case "${1:-ajuda}" in
  iniciar)  docker compose up -d ;;
  parar)    docker compose down ;;
  reiniciar) docker compose up -d --force-recreate ;;
  status)   docker compose ps; docker compose logs --tail 20 ;;
  log)      docker compose logs -f ;;
  canal|canais) setvar CANAIS "$2"; docker compose up -d ;;
  ganho)    setvar GANHO "$2"; docker compose up -d ;;
  cal)      setvar CAL "$2"; docker compose up -d ;;
  sim|demo) setvar SIMULACAO "${2:-1}"; docker compose up -d ;;
  estado)   curl -fs "http://localhost:$(porta)/api/status" | python3 -m json.tool 2>/dev/null || echo "painel não respondeu" ;;
  painel)   echo "http://$(hostname -I | awk '{print $1}'):$(porta)" ;;
  relatorio) echo "http://$(hostname -I | awk '{print $1}'):$(porta)/relatorio" ;;
  config)   cat .env ;;
  desinstalar) docker compose down --rmi all || true; rm -f /usr/local/bin/medidor-uhf
               echo "Removido. Medições mantidas em $DIR/dados" ;;
  *) cat <<AJUDA
Uso: medidor-uhf <comando>
  iniciar | parar | reiniciar | status | log
  canais LISTA   emissoras a medir, até 8 (ex.: medidor-uhf canais 24,38,39,42)
                 (também dá para cadastrar com nome pelo painel: ⚙ configurar emissoras)
  ganho DB       ganho do receptor
  cal DB         calibração dBFS→dBm
  demo 1|0       liga/desliga o modo demonstração
  estado         estado da coleta (receptor, medições, eventos)
  painel         mostra o endereço do painel
  relatorio      mostra o endereço dos relatórios de trajeto
  config         mostra a configuração
  desinstalar    remove (mantém medições em $DIR/dados)
AJUDA
  ;;
esac
EOF
chmod +x /usr/local/bin/medidor-uhf

# 4) Monta a imagem e sobe
msg "Montando e iniciando o medidor (a primeira vez demora alguns minutos)…"
(cd "$DIR" && docker compose up -d --build </dev/null)

# 5) Espera a primeira medição
msg "Aguardando o painel responder…"
ok=0; ESTADO=""
for _ in $(seq 1 45); do
  ESTADO=$(curl -fs "http://localhost:$PORTA/api/status" 2>/dev/null | sed -n 's/.*"status": *"\([a-z_]*\)".*/\1/p')
  if [ -n "$ESTADO" ]; then ok=1; break; fi
  sleep 2
done

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo
if [ "$ok" = 1 ]; then
  msg "Medidor UHF em funcionamento!"
  case "$ESTADO" in
    coletando) echo "    Estado:        coletando com o receptor" ;;
    simulacao) echo "    Estado:        modo demonstração" ;;
    *)         echo "    Estado:        aguardando receptor — conecte o RTL-SDR no USB e a coleta começa sozinha" ;;
  esac
else
  aviso "instalado, mas o painel ainda não respondeu. Veja: medidor-uhf status"
fi
echo "    Painel:        http://localhost:$PORTA   ou   http://${IP:-IP-DA-MAQUINA}:$PORTA"
echo "    Relatórios:    http://${IP:-IP-DA-MAQUINA}:$PORTA/relatorio"
echo "    Medições:      $DIR/dados/medicoes/ (um CSV por dia) e $DIR/dados/trajetos/"
echo "    Emissoras:     canais $CANAIS (cadastre nomes e até 8 emissoras pelo painel)"
echo "    Ajuda:         medidor-uhf ajuda"
}

PAYLOAD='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'

main "$@"
