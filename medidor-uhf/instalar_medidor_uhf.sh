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

PAYLOAD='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
iRIlSpQoUaJEif7/9Be0iKAAABgBAA=='

main "$@"
