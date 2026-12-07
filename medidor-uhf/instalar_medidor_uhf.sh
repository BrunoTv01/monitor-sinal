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
  relatorio) echo "http://$(hostname -I | awk '{print $1}'):$(porta)/relatorio" ;;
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
echo "    Trocar canal:  medidor-uhf canal 25"
echo "    Ajuda:         medidor-uhf ajuda"
}

PAYLOAD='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
ACgAMAIA'

main "$@"
