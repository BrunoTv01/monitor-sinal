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
    aviso "receptor RTL-SDR não encontrado no USB. Conecte-o; o medidor tenta de novo sozinho."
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
  sim)      setvar SIMULACAO "${2:-1}"; docker compose up -d ;;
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
  sim 1|0        liga/desliga simulação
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
msg "Aguardando a primeira medição…"
ok=0
for _ in $(seq 1 60); do
  if curl -fs "http://localhost:$PORTA/api/data" 2>/dev/null | grep -q '"metrics"'; then ok=1; break; fi
  sleep 2
done

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo
if [ "$ok" = 1 ]; then msg "Medidor UHF em funcionamento!"; else aviso "instalado, mas o painel ainda não respondeu. Veja: medidor-uhf status"; fi
echo "    Painel:        http://localhost:$PORTA   ou   http://${IP:-IP-DA-MAQUINA}:$PORTA"
echo "    Medições:      $DIR/dados/medicoes.csv"
echo "    Trocar canal:  medidor-uhf canal 25"
echo "    Ajuda:         medidor-uhf ajuda"
}

PAYLOAD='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'

main "$@"
