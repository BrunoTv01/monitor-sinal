"""
GPS para o medidor UHF.

- GPS USB (NMEA): procura sozinho em /dev/ttyACM*, /dev/ttyUSB* (e /hostdev/…
  dentro do Docker), lê as frases RMC/GGA e reconecta se for desplugado.
- Ponto fixo manual: latitude/longitude digitadas no painel.
- Rota simulada: usada no modo demonstração quando não há GPS real.
"""

import glob
import math
import os
import select
import termios
import threading
import time

PADROES = ["/dev/ttyACM*", "/dev/ttyUSB*", "/hostdev/ttyACM*", "/hostdev/ttyUSB*"]
VALIDADE_S = 5.0          # posição mais velha que isso não é usada


def _checksum_ok(s):
    if "*" not in s:
        return True
    corpo, cs = s[1:].split("*", 1)
    x = 0
    for ch in corpo:
        x ^= ord(ch)
    try:
        return x == int(cs[:2], 16)
    except ValueError:
        return False


def _nmea_coord(v, hemi):
    if not v:
        return None
    p = v.index(".")
    graus = float(v[: p - 2])
    minutos = float(v[p - 2:])
    d = graus + minutos / 60
    return -d if hemi in ("S", "W") else d


def distancia_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def graus_minutos(v):
    """-23.53607 -> '-23°32.1642' (formato dos arquivos do medidor de campo)."""
    if v is None:
        return ""
    s = "-" if v < 0 else ""
    a = abs(v)
    g = int(a)
    m = (a - g) * 60
    if round(m, 4) >= 60:
        g, m = g + 1, 0.0
    return f"{s}{g}°{m:07.4f}"


# Rota de demonstração: volta pela região da Av. Paulista (São Paulo)
ROTA_DEMO = [(-23.5614, -46.6559), (-23.5577, -46.6614), (-23.5543, -46.6660), (-23.5508, -46.6706),
             (-23.5469, -46.6672), (-23.5436, -46.6628), (-23.5468, -46.6571), (-23.5503, -46.6519),
             (-23.5539, -46.6467), (-23.5575, -46.6410), (-23.5617, -46.6457), (-23.5640, -46.6505)]


class GPS:
    def __init__(self, dispositivo=None):
        self.dispositivo_cfg = dispositivo      # caminho fixo, ou None = procurar
        self.lock = threading.Lock()
        self.modo = "auto"                      # auto | manual
        self.sim = False                        # rota simulada (modo demonstração)
        self.manual = None
        self.dev = None
        self.fd = None
        self.status = "sem_gps"
        self.pos = {}
        self.t_pos = 0.0
        self.eventos = []
        self.running = True
        self._sim_t0 = time.time()

    # ---- configuração --------------------------------------------------------
    def definir_manual(self, lat, lon):
        with self.lock:
            self.modo, self.manual = "manual", (float(lat), float(lon))
        self._evento(f"Posição fixa definida: {lat:.5f}, {lon:.5f}")

    def usar_automatico(self):
        with self.lock:
            self.modo, self.manual = "auto", None
        self._evento("GPS em modo automático")

    def definir_sim(self, ligado):
        if ligado and not self.sim:
            self._sim_t0 = time.time()
        self.sim = bool(ligado)

    def _evento(self, msg):
        self.eventos.append(msg)

    def pegar_eventos(self):
        ev, self.eventos = self.eventos, []
        return ev

    # ---- leitura --------------------------------------------------------------
    def _candidatos(self):
        if self.dispositivo_cfg:
            return [self.dispositivo_cfg]
        out = []
        for p in PADROES:
            out += sorted(glob.glob(p))
        return out

    def _abrir(self, caminho, baud):
        fd = os.open(caminho, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            at = termios.tcgetattr(fd)
            vel = {4800: termios.B4800, 9600: termios.B9600, 38400: termios.B38400}[baud]
            at[0] = 0                                  # iflag
            at[1] = 0                                  # oflag
            at[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            at[3] = 0                                  # lflag (modo bruto)
            at[4] = at[5] = vel
            termios.tcsetattr(fd, termios.TCSANOW, at)
            termios.tcflush(fd, termios.TCIFLUSH)
        except termios.error:
            pass
        return fd

    def _parece_gps(self, fd, segundos=3.0):
        buf, fim = b"", time.time() + segundos
        while time.time() < fim:
            r, _, _ = select.select([fd], [], [], 0.5)
            if r:
                try:
                    buf += os.read(fd, 4096)
                except OSError:
                    return False, b""
                if b"$GP" in buf or b"$GN" in buf or b"$GL" in buf or b"$GA" in buf:
                    return True, buf
        return False, b""

    def _procurar(self):
        for c in self._candidatos():
            for baud in (9600, 4800, 38400):
                try:
                    fd = self._abrir(c, baud)
                except OSError:
                    break
                ok, buf = self._parece_gps(fd)
                if ok:
                    self.fd, self.dev = fd, c
                    self.status = "sem_sinal"
                    self._evento(f"GPS conectado em {os.path.basename(c)} ({baud} bps)")
                    return buf
                os.close(fd)
        return None

    def _fechar(self, motivo=None):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        if self.dev and motivo:
            self._evento(f"GPS desconectado ({motivo})")
        self.fd, self.dev = None, None
        self.status = "sem_gps"

    def _processar(self, linha):
        if not linha.startswith("$") or not _checksum_ok(linha):
            return
        c = linha.split("*")[0].split(",")
        tipo = c[0][3:]
        try:
            if tipo == "RMC" and len(c) >= 10:
                if c[2] != "A":
                    self.status = "sem_sinal"
                    return
                lat, lon = _nmea_coord(c[3], c[4]), _nmea_coord(c[5], c[6])
                vel = float(c[7]) * 1.852 if c[7] else None
                with self.lock:
                    self.pos.update(lat=lat, lon=lon, vel_kmh=vel,
                                    rumo=float(c[8]) if c[8] else None)
                    self.t_pos = time.time()
                if self.status != "ok":
                    self.status = "ok"
                    self._evento("GPS com posição (fix)")
            elif tipo == "GGA" and len(c) >= 10:
                with self.lock:
                    self.pos.update(fix=int(c[6] or 0), sats=int(c[7] or 0),
                                    hdop=float(c[8]) if c[8] else None,
                                    alt=float(c[9]) if c[9] else None)
        except (ValueError, IndexError):
            pass

    def run(self):
        buf = b""
        prox_busca = 0.0
        while self.running:
            if self.fd is None:
                if time.time() < prox_busca:
                    time.sleep(0.5)
                    continue
                novo = self._procurar()
                if novo is None:
                    prox_busca = time.time() + 3
                    continue
                buf = novo
            try:
                r, _, _ = select.select([self.fd], [], [], 1.0)
                if r:
                    dados = os.read(self.fd, 4096)
                    if not dados:
                        self._fechar("sem dados")
                        continue
                    buf += dados
            except OSError as e:
                self._fechar(e.strerror or str(e))
                continue
            while b"\n" in buf:
                linha, buf = buf.split(b"\n", 1)
                self._processar(linha.decode("ascii", "ignore").strip())
            if len(buf) > 8192:
                buf = b""
            if self.status == "ok" and time.time() - self.t_pos > 10:
                self.status = "sem_sinal"

    # ---- posição atual ------------------------------------------------------------
    def _pos_sim(self):
        v = float(os.environ.get("GPS_SIM_KMH", "30")) / 3.6   # velocidade da rota simulada
        seg = [(a, b, distancia_m(*a, *b)) for a, b in zip(ROTA_DEMO, ROTA_DEMO[1:] + ROTA_DEMO[:1])]
        total = sum(s[2] for s in seg)
        d = ((time.time() - self._sim_t0) * v) % total
        for a, b, L in seg:
            if d <= L:
                f = d / L
                return {"lat": a[0] + (b[0] - a[0]) * f, "lon": a[1] + (b[1] - a[1]) * f,
                        "vel_kmh": round(v * 3.6, 1), "sats": 9, "hdop": 0.9, "alt": 800.0, "fix": 1}
            d -= L
        return None

    def posicao(self):
        """Posição válida agora (dict com lat, lon, …, fonte) ou None."""
        with self.lock:
            if self.modo == "manual" and self.manual:
                return {"lat": self.manual[0], "lon": self.manual[1], "fonte": "manual"}
            if self.status == "ok" and time.time() - self.t_pos <= VALIDADE_S and self.pos.get("lat") is not None:
                p = dict(self.pos)
                p["fonte"] = "gps"
                return p
        if self.sim:
            p = self._pos_sim()
            if p:
                p["fonte"] = "simulado"
            return p
        return None

    def info(self):
        p = self.posicao()
        if self.modo == "manual":
            st = "manual"
        elif self.status == "ok":
            st = "ok"
        elif self.sim and self.status == "sem_gps":
            st = "simulado"
        else:
            st = self.status
        with self.lock:
            sats = self.pos.get("sats")
        return {"status": st, "dispositivo": self.dev, "posicao": p, "satelites": sats}

    def stop(self):
        self.running = False
        self._fechar()
