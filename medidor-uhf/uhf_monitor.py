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

import numpy as np

import isdbt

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
    def __init__(self, freq, rate, gain, cal, ppm=0, device=0, log_path=None,
                 sim=False, sim_cn=26.0):
        self.freq, self.rate, self.gain_cfg, self.cal = freq, rate, gain, cal
        self.ppm, self.device, self.sim, self.sim_cn = ppm, device, sim, sim_cn
        self.log_path = log_path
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
        self.log_file = self.log_writer = None
        if log_path:
            os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
            new = not os.path.exists(log_path)
            self.log_file = open(log_path, "a", newline="")
            self.log_writer = csv.writer(self.log_file)
            if new:
                self.log_writer.writerow(
                    ["data_hora", "canal", "freq_hz", "ganho_db", "nivel_dbm", "nivel_dbuv_75ohm",
                     "cn_db", "mer_db", "ber_qpsk", "ber_16qam", "ber_64qam", "modo", "gi",
                     "desvio_hz", "clipping_pct", "fonte"])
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
            self.event("Modo demonstração ligado" if self.sim else "Modo demonstração desligado — usando o receptor")
            self.status = SIMULACAO if self.sim else AGUARDANDO
        if "freq" in p:
            self.freq = p["freq"]
            self.history.clear()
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
        if "cal_ref_dbm" in p and self.state.get("metrics"):
            self.cal = p["cal_ref_dbm"] - self.state["metrics"]["power_dbfs"]
            self.event(f"Calibrado com referência {p['cal_ref_dbm']} dBm → offset {self.cal:.2f} dB")

    # ---- receptor ----------------------------------------------------------
    def _close_source(self):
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
            if self.src is None:
                self.src = self._open_source()
                if self.src is None:
                    self._publish(None)
                    time.sleep(2)
                    continue
                self.collect_since = time.time()
                self.n_meas = 0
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
            self.n_meas += 1
            self.n_meas_total += 1
            self.last_meas = time.time()
            self._publish(r)
            self._log_csv(r)

    def _log_csv(self, r):
        if not self.log_writer:
            return
        mer = r["mer"]
        b = r["ber"] or {}
        self.log_writer.writerow(
            [time.strftime("%Y-%m-%d %H:%M:%S"), isdbt.freq_to_channel(self.freq), self.freq,
             self.src.gain if self.src else None, r["power_dbm"], r["level_dbuv_75"], r["cn_db"],
             mer.get("mer_db"), b.get("QPSK"), b.get("16QAM"), b.get("64QAM"), mer.get("mode"),
             mer.get("gi"), mer.get("cfo_hz"), r["clipping_pct"], "simulacao" if self.sim else "receptor"])
        self.log_file.flush()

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
        if self.log_path and os.path.exists(self.log_path):
            size = os.path.getsize(self.log_path)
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
        if self.log_file:
            self.log_file.close()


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

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                with open(os.path.join(HERE, "static", "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/api/data":
                self._send(200, json.dumps(mon.snapshot()), "application/json")
            elif path == "/api/status":
                self._send(200, json.dumps(mon.system_info()), "application/json")
            elif path == "/api/csv":
                if mon.log_path and os.path.exists(mon.log_path):
                    with open(mon.log_path, "rb") as f:
                        self._send(200, f.read(), "text/csv; charset=utf-8",
                                   {"Content-Disposition": 'attachment; filename="medicoes_uhf.csv"'})
                else:
                    self._send(404, "nenhuma medição gravada ainda", "text/plain; charset=utf-8")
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
    p.add_argument("--log", help="arquivo CSV para gravar as medições")
    p.add_argument("--sim", action="store_true", help="inicia em modo demonstração (sinal simulado)")
    p.add_argument("--sim-cn", type=float, default=26.0, help="C/N do sinal simulado (dB)")
    a = p.parse_args()

    freq = isdbt.channel_to_freq(a.canal) if a.canal else (a.freq or isdbt.channel_to_freq(30))
    if not FMIN <= freq <= FMAX:
        p.error("frequência fora da faixa 300–1766 MHz")
    gain = None if str(a.gain).lower() == "auto" else float(a.gain)

    mon = Monitor(freq, a.rate, gain, a.cal, a.ppm, a.device, a.log, a.sim, a.sim_cn)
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
