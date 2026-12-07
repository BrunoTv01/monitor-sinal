#!/usr/bin/env bash
# =====================================================================
#  Medidor UHF ISDB-Tb (C/N, MER, BER, dBm, dBµV) — instalação completa
#  em um único comando, para Linux (PC ou Raspberry Pi).
#
#  Opções: --canal N  --freq HZ  --ganho DB  --cal DB  --ppm N
#          --porta N  --taxa S/s  --sim  --dir PASTA
#  Depois de instalado, use o comando:  medidor-uhf  (ajuda: medidor-uhf ajuda)
# =====================================================================

main() {
set -euo pipefail

DIR=/opt/medidor-uhf
CANAL=30; FREQ=""; GANHO=20; CAL=-40; PPM=0; PORTA=8081; TAXA=3.2e6; SIMULACAO=0
SO_EXTRAIR=0

msg()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
aviso(){ printf '\033[1;33m[aviso]\033[0m %s\n' "$*"; }
erro() { printf '\033[1;31m[erro]\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --canal) CANAL="$2"; shift 2 ;;
    --freq) FREQ="$2"; shift 2 ;;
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
CANAL=$CANAL
FREQ=$FREQ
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
  canal)    setvar CANAL "$2"; setvar FREQ ""; docker compose up -d ;;
  freq)     setvar FREQ "$2"; docker compose up -d ;;
  ganho)    setvar GANHO "$2"; docker compose up -d ;;
  cal)      setvar CAL "$2"; docker compose up -d ;;
  sim|demo) setvar SIMULACAO "${2:-1}"; docker compose up -d ;;
  estado)   curl -fs "http://localhost:$(porta)/api/status" | python3 -m json.tool 2>/dev/null || echo "painel não respondeu" ;;
  painel)   echo "http://$(hostname -I | awk '{print $1}'):$(porta)" ;;
  config)   cat .env ;;
  desinstalar) docker compose down --rmi all || true; rm -f /usr/local/bin/medidor-uhf
               echo "Removido. Medições mantidas em $DIR/dados" ;;
  *) cat <<AJUDA
Uso: medidor-uhf <comando>
  iniciar | parar | reiniciar | status | log
  canal N        trocar canal UHF (ex.: medidor-uhf canal 25)
  freq HZ        frequência manual
  ganho DB       ganho do receptor
  cal DB         calibração dBFS→dBm
  demo 1|0       liga/desliga o modo demonstração
  estado         estado da coleta (receptor, medições, eventos)
  painel         mostra o endereço do painel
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
echo "    Medições:      $DIR/dados/medicoes.csv"
echo "    Trocar canal:  medidor-uhf canal 25"
echo "    Ajuda:         medidor-uhf ajuda"
}

PAYLOAD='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'

main "$@"
