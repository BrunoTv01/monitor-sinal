#!/usr/bin/env python3
"""
Medidor de Sinal UHF — TV Digital ISDB-Tb
=========================================
Coleta o sinal de uma antena UHF com um receptor SDR (RTL-SDR) e mede:

  - Nível do canal em dBm e dBµV (75 Ω e 50 Ω)
  - C/N  (portadora/ruído)
  - MER  (taxa de erro de modulação)
  - BER  antes do Viterbi, estimado a partir do MER (QPSK / 16QAM / 64QAM)
  - Modo, intervalo de guarda e desvio de frequência detectados
  - Espectro do canal, constelação e histórico

Painel web em http://localhost:8080

Uso:
    python3 uhf_monitor.py --sim                  # simulação (sem hardware)
    python3 uhf_monitor.py --canal 30 --gain 20   # RTL-SDR no canal UHF 30
    python3 uhf_monitor.py --freq 551.142857e6 --cal -42.5 --log medicoes.csv
"""

import argparse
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
        self.sdr.close()


class Monitor:
    def __init__(self, src, freq, rate, cal, log_path=None):
        self.src, self.freq, self.rate, self.cal = src, freq, rate, cal
        self.lock = threading.Lock()
        self.pending = {}
        self.state = {}
        self.history = []
        self.running = True
        self.log_file = self.log_writer = None
        if log_path:
            new = not os.path.exists(log_path)
            self.log_file = open(log_path, "a", newline="")
            self.log_writer = csv.writer(self.log_file)
            if new:
                self.log_writer.writerow(
                    ["data_hora", "canal", "freq_hz", "ganho_db", "nivel_dbm", "nivel_dbuv_75ohm",
                     "cn_db", "mer_db", "ber_qpsk", "ber_16qam", "ber_64qam", "modo", "gi",
                     "desvio_hz", "clipping_pct"])

    def configure(self, **kw):
        with self.lock:
            self.pending.update(kw)

    def _apply_pending(self):
        with self.lock:
            p, self.pending = self.pending, {}
        if "freq" in p:
            self.freq = p["freq"]
            self.src.set_freq(self.freq)
            self.history.clear()
        if "gain" in p:
            self.src.set_gain(p["gain"])
        if "cal" in p:
            self.cal = p["cal"]
        if "cal_ref_dbm" in p and self.state.get("metrics"):
            self.cal = p["cal_ref_dbm"] - self.state["metrics"]["power_dbfs"]

    def loop(self):
        while self.running:
            try:
                self._apply_pending()
                r = isdbt.measure_channel(self.src, self.freq, self.rate, self.cal)
                now = time.time()
                mer = r["mer"]
                self.history.append([round(now, 2), r["level_dbuv_75"], r["cn_db"],
                                     mer.get("mer_db")])
                self.history = self.history[-600:]
                spec = {"f": r.pop("spectrum_f"), "p": r.pop("spectrum_dbm_hz")}
                const = mer.pop("constellation", [])
                with self.lock:
                    self.state = {
                        "timestamp": now,
                        "source": self.src.name,
                        "freq_hz": self.freq,
                        "channel": isdbt.freq_to_channel(self.freq),
                        "rate_hz": self.rate,
                        "gain_db": self.src.gain,
                        "cal_db": round(self.cal, 2),
                        "metrics": r,
                        "spectrum": spec,
                        "constellation": const,
                        "history": list(self.history),
                        "cn_required": isdbt.CN_REQUIRED,
                        "error": None,
                    }
                if self.log_writer:
                    b = r["ber"] or {}
                    self.log_writer.writerow(
                        [time.strftime("%Y-%m-%d %H:%M:%S"), isdbt.freq_to_channel(self.freq),
                         self.freq, self.src.gain, r["power_dbm"], r["level_dbuv_75"], r["cn_db"],
                         mer.get("mer_db"), b.get("QPSK"), b.get("16QAM"), b.get("64QAM"),
                         mer.get("mode"), mer.get("gi"), mer.get("cfo_hz"), r["clipping_pct"]])
                    self.log_file.flush()
            except Exception as e:
                with self.lock:
                    self.state["error"] = str(e)
                time.sleep(1)

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def stop(self):
        self.running = False
        time.sleep(0.2)
        if self.log_file:
            self.log_file.close()
        self.src.close()


def make_handler(mon):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "static", "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif self.path == "/api/data":
                self._send(200, json.dumps(mon.snapshot()), "application/json")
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
    p.add_argument("--sim", action="store_true", help="usa sinal ISDB-T simulado")
    p.add_argument("--sim-cn", type=float, default=26.0, help="C/N do sinal simulado (dB)")
    a = p.parse_args()

    freq = isdbt.channel_to_freq(a.canal) if a.canal else (a.freq or isdbt.channel_to_freq(30))
    if not FMIN <= freq <= FMAX:
        p.error("frequência fora da faixa 300–1766 MHz")
    gain = None if str(a.gain).lower() == "auto" else float(a.gain)
    if gain is None:
        print("Aviso: com ganho automático o nível em dBm/dBµV não é confiável.")

    if a.sim:
        print("Gerando sinal ISDB-T simulado…")
        src = isdbt.ISDBTSimSource(freq, a.rate, gain, cn_db=a.sim_cn)
    else:
        try:
            src = RtlSdrSource(freq, a.rate, gain, a.device, a.ppm)
        except ImportError:
            raise SystemExit("Pacote 'pyrtlsdr' não encontrado: pip install pyrtlsdr  (ou use --sim)")
        except Exception as e:
            raise SystemExit(f"Não foi possível abrir o RTL-SDR: {e}\nVerifique cabo/driver ou use --sim")

    mon = Monitor(src, freq, a.rate, a.cal, a.log)
    threading.Thread(target=mon.loop, daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(mon))
    ch = isdbt.freq_to_channel(freq)
    print(f"Fonte: {src.name} | canal {ch or '-'} | {freq/1e6:.6f} MHz | {a.rate/1e6:.2f} MS/s")
    print(f"Painel: http://localhost:{a.port}   (Ctrl+C para sair)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        mon.stop()
        srv.server_close()


if __name__ == "__main__":
    main()
