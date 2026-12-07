#!/usr/bin/env python3
"""
Medidor de Sinal UHF — TV Digital ISDB-Tb
=========================================
Coleta o sinal de uma antena UHF com um receptor SDR (RTL-SDR) e mede:

  - Nível do canal em dBm e dBµV (75 Ω e 50 Ω)
  - C/N, MER e BER (estimado pelo MER)
  - Modo, intervalo de guarda e desvio de frequência detectados

O sistema inicia mesmo SEM o receptor: o painel fica em "aguardando receptor"
e a coleta começa sozinha quando o RTL-SDR é conectado no USB. Se o receptor
for desconectado, volta a aguardar.

Painel web em http://localhost:8080

Uso:
    python3 uhf_monitor.py                        # aguarda o receptor (canal 30)
    python3 uhf_monitor.py --canal 25 --gain 20
    python3 uhf_monitor.py --sim                  # modo demonstração
"""

import argparse
import collections
import csv
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

import numpy as np

import gps as gpsmod
import isdbt
import registro

HERE = os.path.dirname(os.path.abspath(__file__))
FMIN, FMAX = 300e6, 1766e6

# Estados do sistema
AGUARDANDO = "aguardando_receptor"
CONECTANDO = "conectando"
COLETANDO = "coletando"
SIMULACAO = "simulacao"
ERRO_DRIVER = "erro_driver"
ERRO_RECEPTOR = "erro_receptor"


# --------------------------------------------------------------------------
# Receptor RTL-SDR
# --------------------------------------------------------------------------
def rtl_devices():
    """Lista receptores RTL-SDR presentes. None se o driver não estiver instalado."""
    try:
        from rtlsdr.librtlsdr import librtlsdr
    except Exception:
        return None
    try:
        n = int(librtlsdr.rtlsdr_get_device_count())
    except Exception:
        return None
    devs = []
    for i in range(n):
        try:
            name = librtlsdr.rtlsdr_get_device_name(i)
            name = name.decode() if isinstance(name, bytes) else str(name)
        except Exception:
            name = "RTL-SDR"
        devs.append(name or "RTL-SDR")
    return devs


class RtlSdrSource:
    """Receptor RTL-SDR real (requer pyrtlsdr + librtlsdr)."""

    def __init__(self, freq, rate, gain, device_index=0, ppm=0):
        from rtlsdr import RtlSdr

        self.sdr = RtlSdr(device_index=device_index)
        self.sdr.sample_rate = rate
        if ppm:
            self.sdr.freq_correction = int(ppm)
        try:  # filtro de FI do sintonizador próximo da taxa (reduz aliasing)
            self.sdr.bandwidth = int(rate * 0.8)
        except Exception:
            pass
        self.sdr.center_freq = freq
        self.set_gain(gain)
        self.name = "RTL-SDR"
        try:
            from rtlsdr.librtlsdr import librtlsdr
            nm = librtlsdr.rtlsdr_get_device_name(device_index)
            self.name = nm.decode() if isinstance(nm, bytes) else (nm or self.name)
        except Exception:
            pass

    def set_freq(self, f):
        self.sdr.center_freq = f

    def set_gain(self, g):
        self.sdr.gain = "auto" if g is None else g

    @property
    def gain(self):
        try:
            return float(self.sdr.gain)
        except Exception:
            return None

    def read(self, n):
        return self.sdr.read_samples(n).astype(np.complex64)

    def close(self):
        try:
            self.sdr.close()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Laço de coleta
# --------------------------------------------------------------------------
class Monitor:
    def __init__(self, freq, rate, gain, cal, ppm=0, device=0, pasta_dados=None,
                 sim=False, sim_cn=26.0, gps=None):
        self.freq, self.rate, self.gain_cfg, self.cal = freq, rate, gain, cal
        self.ppm, self.device, self.sim, self.sim_cn = ppm, device, sim, sim_cn
        self.gps = gps
        self.tmcc = None                 # camadas detectadas no sinal (TMCC)
        self.tmcc_t = 0.0                # quando tentar ler o TMCC de novo
        self.reg = registro.Registro(pasta_dados) if pasta_dados else None
        if self.gps:
            self.gps.definir_sim(sim)
        self.src = None
        self.status = SIMULACAO if sim else "iniciando"
        self.status_msg = ""
        self.lock = threading.Lock()
        self.pending = {}
        self.state = {}
        self.history = []
        self.events = collections.deque(maxlen=80)
        self.started = time.time()
        self.collect_since = None
        self.n_meas = 0
        self.n_meas_total = 0
        self.last_meas = None
        self.running = True
        self.event("Sistema iniciado" + (" em modo demonstração" if sim else ""))

    # ---- eventos e configuração ------------------------------------------
    def event(self, msg, level="info"):
        self.events.appendleft({"t": time.time(), "nivel": level, "msg": msg})
        print(time.strftime("%H:%M:%S"), f"[{level}]", msg, flush=True)

    def configure(self, **kw):
        with self.lock:
            self.pending.update(kw)

    def _apply_pending(self):
        with self.lock:
            p, self.pending = self.pending, {}
        if not p:
            return
        if "sim" in p and bool(p["sim"]) != self.sim:
            self.sim = bool(p["sim"])
            self._close_source()
            self.history.clear()
            self.state.pop("metrics", None)
            if self.gps:
                self.gps.definir_sim(self.sim)
            self.event("Modo demonstração ligado" if self.sim else "Modo demonstração desligado — usando o receptor")
            self.status = SIMULACAO if self.sim else AGUARDANDO
        if "freq" in p:
            self.freq = p["freq"]
            self.history.clear()
            self.tmcc, self.tmcc_t = None, 0.0
            ch = isdbt.freq_to_channel(self.freq)
            self.event(f"Sintonia alterada para {'canal ' + str(ch) if ch else ''} {self.freq/1e6:.3f} MHz")
            if self.src:
                self.src.set_freq(self.freq)
        if "gain" in p:
            self.gain_cfg = p["gain"]
            self.event(f"Ganho alterado para {'auto' if p['gain'] is None else p['gain']} dB")
            if self.src:
                self.src.set_gain(self.gain_cfg)
        if "cal" in p:
            self.cal = p["cal"]
            self.event(f"Calibração definida: {self.cal:.2f} dB")
        if "trajeto" in p and self.reg:
            acao, nome = p["trajeto"]
            try:
                if acao == "iniciar":
                    t = self.reg.iniciar(nome, self.freq)
                    self.event(f"Trajeto iniciado: {t['nome']}", "ok")
                else:
                    t = self.reg.encerrar()
                    self.event(f"Trajeto encerrado: {t['nome']} — {t['pontos']} pontos, "
                               f"{t['distancia_m']/1000:.2f} km", "ok")
            except ValueError as e:
                self.event(str(e), "aviso")
        if "gps_manual" in p and self.gps:
            if p["gps_manual"] is None:
                self.gps.usar_automatico()
            else:
                self.gps.definir_manual(*p["gps_manual"])
        if "cal_ref_dbm" in p and self.state.get("metrics"):
            self.cal = p["cal_ref_dbm"] - self.state["metrics"]["power_dbfs"]
            self.event(f"Calibrado com referência {p['cal_ref_dbm']} dBm → offset {self.cal:.2f} dB")

    # ---- receptor ----------------------------------------------------------
    def _close_source(self):
        self.tmcc, self.tmcc_t = None, 0.0
        if self.src is not None:
            self.src.close()
        self.src = None
        self.collect_since = None

    def _open_source(self):
        if self.sim:
            src = isdbt.ISDBTSimSource(self.freq, self.rate, self.gain_cfg, cn_db=self.sim_cn)
            self.status = SIMULACAO
            return src
        devs = rtl_devices()
        if devs is None:
            if self.status != ERRO_DRIVER:
                self.status, self.status_msg = ERRO_DRIVER, "driver RTL-SDR (librtlsdr/pyrtlsdr) não encontrado"
                self.event("Driver RTL-SDR não encontrado — instale librtlsdr e pyrtlsdr", "erro")
            return None
        if len(devs) <= self.device:
            if self.status not in (AGUARDANDO,):
                self.event("Aguardando receptor RTL-SDR no USB…", "aviso")
            self.status, self.status_msg = AGUARDANDO, "nenhum receptor RTL-SDR conectado"
            return None
        self.status = CONECTANDO
        try:
            src = RtlSdrSource(self.freq, self.rate, self.gain_cfg, self.device, self.ppm)
        except Exception as e:
            msg = str(e) or e.__class__.__name__
            if self.status_msg != msg:
                self.event(f"Receptor detectado, mas não abriu: {msg}", "erro")
            self.status, self.status_msg = ERRO_RECEPTOR, msg
            return None
        self.status, self.status_msg = COLETANDO, ""
        self.event(f"Receptor conectado: {src.name} — coleta iniciada", "ok")
        return src

    # ---- laço principal -----------------------------------------------------
    def loop(self):
        while self.running:
            self._apply_pending()
            if self.gps:
                for ev in self.gps.pegar_eventos():
                    self.event(ev, "ok" if "conectado em" in ev or "fix" in ev else "aviso" if "desconectado" in ev else "info")
            if self.src is None:
                self.src = self._open_source()
                if self.src is None:
                    self._publish(None)
                    time.sleep(2)
                    continue
                self.collect_since = time.time()
                self.n_meas = 0
            pos = self.gps.posicao() if self.gps else None
            if self.sim and isinstance(self.src, isdbt.ISDBTSimSource):
                self._perda_simulada(pos)
            try:
                r = isdbt.measure_channel(self.src, self.freq, self.rate, self.cal)
            except Exception as e:
                if self.sim:
                    self.event(f"Erro na simulação: {e}", "erro")
                else:
                    self.event(f"Receptor desconectado ou com falha ({e}) — aguardando", "erro")
                self._close_source()
                self.status = SIMULACAO if self.sim else AGUARDANDO
                time.sleep(2)
                continue
            self.status = SIMULACAO if self.sim else COLETANDO
            if r["mer"].get("locked") and time.time() >= self.tmcc_t:
                self._ler_tmcc()
            r["modulacao"] = self.modulacao()
            self.n_meas += 1
            self.n_meas_total += 1
            self.last_meas = time.time()
            if self.reg:
                try:
                    self.reg.gravar(r, self.freq, pos, "simulacao" if self.sim else "receptor",
                                    r["modulacao"]["nome"])
                except Exception as e:
                    self.event(f"Erro ao gravar medição: {e}", "erro")
            self._publish(r)

    def _ler_tmcc(self):
        """Lê o TMCC (~0,5 s de sinal) para saber modulação/taxa de cada camada."""
        try:
            x = self.src.read(int(self.rate * 0.55) // 4096 * 4096)
            r = isdbt.decode_tmcc(x, self.rate)
        except Exception:
            r = None                     # se o receptor caiu, a próxima medição detecta
        if r:
            novo = self.tmcc is None or self.tmcc["camadas"] != r["camadas"]
            r["lido_em"] = time.time()
            self.tmcc = r
            self.tmcc_t = time.time() + 300                       # confere de novo a cada 5 min
            if novo:
                cams = " · ".join(f"{n}: {c['nome']} ({c['segmentos']} seg)" for n, c in r["camadas"].items() if c)
                self.event(f"Modulação detectada no sinal — {cams}", "ok")
        else:
            self.tmcc_t = time.time() + 20                        # tenta de novo em 20 s
            if self.tmcc is None and not getattr(self, "_aviso_tmcc", False):
                self._aviso_tmcc = True
                self.event("Ainda não foi possível ler a modulação no sinal (TMCC); usando 64QAM 3/4 até detectar", "aviso")

    def modulacao(self):
        if self.tmcc:
            nome = self.tmcc["modulacao"]
            cam = self.tmcc["camadas"][self.tmcc["principal"]]
            return {"nome": nome, "req": isdbt.CN_REQUIRED.get(nome, 20.1), "auto": True,
                    "camada": self.tmcc["principal"], "segmentos": cam["segmentos"], "tipo": cam["modulacao"]}
        return {"nome": "64QAM 3/4", "req": 20.1, "auto": False, "camada": "B", "segmentos": None, "tipo": "64QAM"}

    def _perda_simulada(self, pos):
        """No modo demonstração, o nível cai com a distância de um transmissor fictício."""
        if not pos:
            self.src.loss_db, self.src.cn_db = 0.0, self.sim_cn
            return
        d = max(gpsmod.distancia_m(-23.5566, -46.6544, pos["lat"], pos["lon"]), 50)
        perda = 26 * np.log10(d / 250) - 8 + 3 * np.sin(time.time() / 7)
        self.src.loss_db = float(np.clip(perda, -8, 24))
        self.src.cn_db = float(np.clip(self.sim_cn + 6 - 0.9 * self.src.loss_db, 4, 34))

    def _publish(self, r):
        now = time.time()
        with self.lock:
            st = dict(self.state)
            st.update({
                "timestamp": now,
                "status": self.status,
                "status_msg": self.status_msg,
                "source": self.src.name if self.src else None,
                "freq_hz": self.freq,
                "channel": isdbt.freq_to_channel(self.freq),
                "rate_hz": self.rate,
                "gain_db": self.src.gain if self.src else self.gain_cfg,
                "cal_db": round(self.cal, 2),
                "cn_required": isdbt.CN_REQUIRED,
                "tmcc": self.tmcc,
                "modulacao": self.modulacao(),
                "error": None,
            })
            if r is not None:
                mer = r["mer"]
                self.history.append([round(now, 2), r["level_dbuv_75"], r["cn_db"], mer.get("mer_db")])
                self.history = self.history[-600:]
                st["spectrum"] = {"f": r.pop("spectrum_f"), "p": r.pop("spectrum_dbm_hz")}
                st["constellation"] = mer.pop("constellation", [])
                st["metrics"] = r
                st["meas_timestamp"] = now
            st["history"] = list(self.history)
            self.state = st

    def system_info(self):
        size = None
        if self.reg:
            arqs = self.reg.arquivos_dia()
            size = sum(a["bytes"] for a in arqs) if arqs else None
        return {
            "status": self.status,
            "status_msg": self.status_msg,
            "sim": self.sim,
            "receptor": self.src.name if self.src else None,
            "receptores_usb": rtl_devices() if not self.sim else None,
            "uptime_s": round(time.time() - self.started),
            "coletando_desde": self.collect_since,
            "medicoes_sessao": self.n_meas,
            "medicoes_total": self.n_meas_total,
            "ultima_medicao": self.last_meas,
            "csv_bytes": size,
            "eventos": list(self.events)[:40],
            "gps": self.gps.info() if self.gps else None,
            "trajeto": self.reg.ativo() if self.reg else None,
        }

    def snapshot(self):
        with self.lock:
            d = dict(self.state)
        d["sistema"] = self.system_info()
        return d

    def stop(self):
        self.running = False
        time.sleep(0.3)
        self._close_source()
        if self.reg:
            self.reg.fechar()
        if self.gps:
            self.gps.stop()


# --------------------------------------------------------------------------
# Servidor web
# --------------------------------------------------------------------------
def make_handler(mon):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype, extra=None):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _arquivo(self, caminho, ctype, nome):
            with open(caminho, "rb") as f:
                self._send(200, f.read(), ctype,
                           {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(nome)}"})

        def do_GET(self):
            u = urlparse(self.path)
            path, q = u.path, {k: v[0] for k, v in parse_qs(u.query).items()}
            reg = mon.reg
            if path in ("/", "/index.html"):
                with open(os.path.join(HERE, "static", "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif path in ("/relatorio", "/relatorio.html"):
                with open(os.path.join(HERE, "static", "relatorio.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/api/data":
                self._send(200, json.dumps(mon.snapshot()), "application/json")
            elif path == "/api/status":
                self._send(200, json.dumps(mon.system_info()), "application/json")
            elif path == "/api/trajetos" and reg:
                self._send(200, json.dumps({"trajetos": reg.listar(), "ativo": reg.ativo(),
                                            "arquivos": reg.arquivos_dia()}), "application/json")
            elif path == "/api/trajeto" and reg:
                meta = next((t for t in reg.listar() if t["id"] == q.get("id")), None)
                csvp = reg.caminho_seguro("trajeto", q.get("id", ""))
                if not meta or not csvp or not os.path.exists(csvp):
                    return self._send(404, json.dumps({"erro": "trajeto não encontrado"}), "application/json")
                self._send(200, json.dumps(registro.relatorio(meta, csvp)), "application/json")
            elif path == "/api/kml" and reg:
                meta = next((t for t in reg.listar() if t["id"] == q.get("id")), None)
                csvp = reg.caminho_seguro("trajeto", q.get("id", ""))
                if not meta or not csvp:
                    return self._send(404, "trajeto não encontrado", "text/plain; charset=utf-8")
                self._send(200, registro.kml(meta, csvp), "application/vnd.google-earth.kml+xml",
                           {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(meta['id'])}.kml"})
            elif path == "/api/arquivo" and reg:
                tipo, nome = q.get("tipo", "dia"), q.get("nome", "")
                caminho = reg.caminho_seguro(tipo, nome)
                if not caminho or not os.path.exists(caminho):
                    return self._send(404, "arquivo não encontrado", "text/plain; charset=utf-8")
                self._arquivo(caminho, "text/csv; charset=utf-8", os.path.basename(caminho))
            elif path == "/api/csv" and reg:
                arqs = reg.arquivos_dia()
                if not arqs:
                    return self._send(404, "nenhuma medição gravada ainda", "text/plain; charset=utf-8")
                self._arquivo(os.path.join(reg.pasta_dia, arqs[0]["nome"]), "text/csv; charset=utf-8", arqs[0]["nome"])
            else:
                self._send(404, "não encontrado", "text/plain; charset=utf-8")

        def do_POST(self):
            if self.path != "/api/config":
                return self._send(404, "não encontrado", "text/plain; charset=utf-8")
            try:
                n = int(self.headers.get("Content-Length", 0))
                cfg = json.loads(self.rfile.read(n) or b"{}")
                kw = {}
                if cfg.get("canal") not in (None, ""):
                    ch = int(cfg["canal"])
                    if not 14 <= ch <= 69:
                        raise ValueError("canal UHF deve estar entre 14 e 69")
                    kw["freq"] = isdbt.channel_to_freq(ch)
                elif cfg.get("freq_hz") not in (None, ""):
                    f = float(cfg["freq_hz"])
                    if not FMIN <= f <= FMAX:
                        raise ValueError("frequência fora da faixa (300–1766 MHz)")
                    kw["freq"] = f
                if "gain_db" in cfg:
                    g = cfg["gain_db"]
                    kw["gain"] = None if g in (None, "", "auto") else float(g)
                if cfg.get("cal_db") not in (None, ""):
                    kw["cal"] = float(cfg["cal_db"])
                if cfg.get("cal_ref_dbm") not in (None, ""):
                    kw["cal_ref_dbm"] = float(cfg["cal_ref_dbm"])
                if "simulacao" in cfg:
                    kw["sim"] = bool(cfg["simulacao"])
                if cfg.get("trajeto") in ("iniciar", "encerrar"):
                    kw["trajeto"] = (cfg["trajeto"], str(cfg.get("nome", ""))[:80])
                if "gps_manual" in cfg:
                    g = cfg["gps_manual"]
                    if g in (None, "", "auto"):
                        kw["gps_manual"] = None
                    else:
                        lat, lon = float(g[0]), float(g[1])
                        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                            raise ValueError("coordenadas inválidas")
                        kw["gps_manual"] = (lat, lon)
                mon.configure(**kw)
                self._send(200, json.dumps({"ok": True}), "application/json")
            except Exception as e:
                self._send(400, json.dumps({"ok": False, "error": str(e)}), "application/json")

    return H


def main():
    p = argparse.ArgumentParser(description="Medidor de sinal UHF ISDB-Tb (C/N, MER, BER, dBm, dBµV)")
    p.add_argument("--canal", type=int, help="canal UHF brasileiro (14–69)")
    p.add_argument("--freq", type=float, help="frequência central em Hz (alternativa ao --canal)")
    p.add_argument("--rate", type=float, default=3.2e6, help="taxa de amostragem (padrão 3.2e6; use 2.4e6 se perder amostras)")
    p.add_argument("--gain", default="20", help="ganho fixo em dB (padrão 20). 'auto' invalida a calibração")
    p.add_argument("--cal", type=float, default=-40.0, help="offset dBFS→dBm (ver README)")
    p.add_argument("--ppm", type=int, default=0, help="correção de frequência do cristal")
    p.add_argument("--device", type=int, default=0)
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--dados", default="dados", help="pasta onde gravar medições e trajetos (padrão ./dados)")
    p.add_argument("--log", help=argparse.SUPPRESS)          # compatibilidade: usa a pasta do arquivo
    p.add_argument("--gps", default="auto", help="'auto' (procura GPS USB), caminho (/dev/ttyACM0) ou 'nao'")
    p.add_argument("--sim", action="store_true", help="inicia em modo demonstração (sinal simulado)")
    p.add_argument("--sim-cn", type=float, default=26.0, help="C/N do sinal simulado (dB)")
    a = p.parse_args()

    freq = isdbt.channel_to_freq(a.canal) if a.canal else (a.freq or isdbt.channel_to_freq(30))
    if not FMIN <= freq <= FMAX:
        p.error("frequência fora da faixa 300–1766 MHz")
    gain = None if str(a.gain).lower() == "auto" else float(a.gain)

    pasta = os.path.dirname(os.path.abspath(a.log)) if a.log else a.dados
    gps = None
    if a.gps.lower() not in ("nao", "não", "no", "off", "0"):
        gps = gpsmod.GPS(None if a.gps == "auto" else a.gps)
        threading.Thread(target=gps.run, daemon=True).start()
    mon = Monitor(freq, a.rate, gain, a.cal, a.ppm, a.device, pasta, a.sim, a.sim_cn, gps)
    threading.Thread(target=mon.loop, daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(mon))
    ch = isdbt.freq_to_channel(freq)
    print(f"Canal {ch or '-'} | {freq/1e6:.6f} MHz | {a.rate/1e6:.2f} MS/s | "
          f"{'demonstração' if a.sim else 'aguardando receptor RTL-SDR'}", flush=True)
    print(f"Painel: http://localhost:{a.port}   (Ctrl+C para sair)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        mon.stop()
        srv.server_close()


if __name__ == "__main__":
    main()
