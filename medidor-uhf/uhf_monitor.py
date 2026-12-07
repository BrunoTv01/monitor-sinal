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
    python3 uhf_monitor.py --canais 24,38,39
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
GANHO_FIXO_DB = 0.0          # ganho do receptor: fixo, não pode ser alterado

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
        self.sdr.gain = GANHO_FIXO_DB          # sempre fixo (modo manual, sem AGC)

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
MAX_EMISSORAS = 8


def _emissora_label(e):
    return f"{e['nome']} (canal {e['canal']})" if e.get("nome") else f"canal {e['canal']}"


class SimMulti:
    """Demonstração com várias emissoras: o sinal simulado é reposicionado no
    canal que estiver sintonizado, com nível e C/N diferentes por emissora."""

    def __init__(self, canais, rate, gain, cn):
        self.base = isdbt.ISDBTSimSource(isdbt.channel_to_freq(canais[0]), rate, gain, cn_db=cn)
        self.name = self.base.name
        self.cn = cn
        self.canais = list(canais)
        self.rota_db = 0.0

    def _perfil(self, ch):
        h = (ch * 7919) % 97
        return (h % 13) - 9, self.cn + 2 - (h % 7)      # perda extra (dB), C/N

    def set_freq(self, f):
        self.base.set_freq(f)
        ch = int(round((f - 1e6 / 7 - 473e6) / 6e6)) + 14
        if ch in self.canais and abs(isdbt.channel_to_freq(ch) - f) <= 3.6e6:
            perda, cn = self._perfil(ch)
            self.base.ch_freq = isdbt.channel_to_freq(ch)
            self.base.loss_db = float(np.clip(perda + self.rota_db, -10, 30))
            self.base.cn_db = float(np.clip(cn + 4 - 0.9 * max(self.rota_db + perda, -6), 4, 34))
        else:
            self.base.ch_freq = f + 50e6                 # canal sem emissora: só ruído

    def set_gain(self, g):
        self.base.set_gain(g)

    @property
    def gain(self):
        return self.base.gain

    def read(self, n):
        return self.base.read(n)

    def close(self):
        pass


class Monitor:
    def __init__(self, canais_txt, rate, cal, ppm=0, device=0, pasta_dados=None,
                 sim=False, sim_cn=26.0, gps=None):
        self.rate, self.gain_cfg, self.cal = rate, GANHO_FIXO_DB, cal
        self.ppm, self.device, self.sim, self.sim_cn = ppm, device, sim, sim_cn
        self.gps = gps
        self.reg = registro.Registro(pasta_dados) if pasta_dados else None
        self.cfg_path = os.path.join(pasta_dados, "config.json") if pasta_dados else None
        self.events = collections.deque(maxlen=80)
        self.emissoras = self._carregar_emissoras(canais_txt)
        self.foco = self.emissoras[0]["canal"]
        self.idx = 0
        self.ch = {}                     # estado por canal: medição, histórico, TMCC
        self.medindo = None
        if self.gps:
            self.gps.definir_sim(sim)
        self.src = None
        self.status = SIMULACAO if sim else "iniciando"
        self.status_msg = ""
        self.lock = threading.Lock()
        self.pending = {}
        self.state = {}
        self.started = time.time()
        self.collect_since = None
        self.n_meas = 0
        self.n_meas_total = 0
        self.last_meas = None
        self.running = True
        self.event("Sistema iniciado" + (" em modo demonstração" if sim else "") + " — emissoras: "
                   + ", ".join(_emissora_label(e) for e in self.emissoras))

    # ---- emissoras ------------------------------------------------------------
    @staticmethod
    def validar_emissoras(lista):
        out, vistos = [], set()
        for e in lista:
            c = int(e["canal"] if isinstance(e, dict) else e)
            nome = (e.get("nome", "") if isinstance(e, dict) else "").strip()[:40]
            if not 14 <= c <= 69:
                raise ValueError(f"canal {c} fora da faixa UHF (14–69)")
            if c in vistos:
                raise ValueError(f"canal {c} repetido")
            vistos.add(c)
            out.append({"canal": c, "nome": nome})
        if not 1 <= len(out) <= MAX_EMISSORAS:
            raise ValueError(f"informe de 1 a {MAX_EMISSORAS} emissoras")
        return out

    def _carregar_emissoras(self, canais_txt):
        padrao = self.validar_emissoras([c for c in str(canais_txt).replace(";", ",").split(",") if c.strip()])
        if self.cfg_path and os.path.exists(self.cfg_path):
            try:
                with open(self.cfg_path, encoding="utf-8") as f:
                    cfg = json.load(f)
                # vale o que foi salvo no painel, a não ser que a instalação tenha mudado os canais
                if cfg.get("origem") == canais_txt:
                    return self.validar_emissoras(cfg["emissoras"])
            except Exception:
                pass
        self._salvar_emissoras(padrao, canais_txt)
        return padrao

    def _salvar_emissoras(self, lista, origem=None):
        if not self.cfg_path:
            return
        cfg = {}
        if os.path.exists(self.cfg_path):
            try:
                with open(self.cfg_path, encoding="utf-8") as f:
                    cfg = json.load(f)
            except Exception:
                cfg = {}
        cfg["emissoras"] = lista
        if origem is not None:
            cfg["origem"] = origem
        os.makedirs(os.path.dirname(self.cfg_path), exist_ok=True)
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)

    def _ch(self, canal):
        if canal not in self.ch:
            self.ch[canal] = {"tmcc": None, "tmcc_t": 0.0, "aviso_tmcc": False, "history": [],
                              "metrics": None, "spectrum": None, "constellation": [], "t": None}
        return self.ch[canal]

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
            self.ch.clear()
            if self.gps:
                self.gps.definir_sim(self.sim)
            self.event("Modo demonstração ligado" if self.sim else "Modo demonstração desligado — usando o receptor")
            self.status = SIMULACAO if self.sim else AGUARDANDO
        if "emissoras" in p:
            novas = p["emissoras"]
            antigas = {e["canal"] for e in self.emissoras}
            for c in antigas - {e["canal"] for e in novas}:
                self.ch.pop(c, None)
            self.emissoras, self.idx = novas, 0
            if self.foco not in {e["canal"] for e in novas}:
                self.foco = novas[0]["canal"]
            if isinstance(self.src, SimMulti):
                self.src.canais = [e["canal"] for e in novas]
            self._salvar_emissoras(novas)
            self.event("Emissoras: " + ", ".join(_emissora_label(e) for e in novas), "ok")
        if "foco" in p and p["foco"] in {e["canal"] for e in self.emissoras}:
            self.foco = p["foco"]
        if "cal" in p:
            self.cal = p["cal"]
            self.event(f"Calibração definida: {self.cal:.2f} dB")
        if "trajeto" in p and self.reg:
            acao, nome = p["trajeto"]
            try:
                if acao == "iniciar":
                    t = self.reg.iniciar(nome, self.emissoras)
                    self.event(f"Trajeto iniciado: {t['nome']}", "ok")
                else:
                    t = self.reg.encerrar()
                    self.event(f"Trajeto encerrado: {t['nome']} — {t['pontos']} medições, "
                               f"{t['distancia_m']/1000:.2f} km", "ok")
            except ValueError as e:
                self.event(str(e), "aviso")
        if "gps_manual" in p and self.gps:
            if p["gps_manual"] is None:
                self.gps.usar_automatico()
            else:
                self.gps.definir_manual(*p["gps_manual"])
        if "cal_ref_dbm" in p:
            m = self._ch(self.foco)["metrics"]
            if m:
                self.cal = p["cal_ref_dbm"] - m["power_dbfs"]
                self.event(f"Calibrado com referência {p['cal_ref_dbm']} dBm no canal {self.foco} "
                           f"→ offset {self.cal:.2f} dB")

    # ---- receptor ----------------------------------------------------------
    def _close_source(self):
        for st in self.ch.values():
            st["tmcc"], st["tmcc_t"] = None, 0.0
        if self.src is not None:
            self.src.close()
        self.src = None
        self.collect_since = None

    def _open_source(self):
        f0 = isdbt.channel_to_freq(self.emissoras[0]["canal"])
        if self.sim:
            self.status = SIMULACAO
            return SimMulti([e["canal"] for e in self.emissoras], self.rate, self.gain_cfg, self.sim_cn)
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
            src = RtlSdrSource(f0, self.rate, self.gain_cfg, self.device, self.ppm)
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
                    self._publish(None, None)
                    time.sleep(2)
                    continue
                self.collect_since = time.time()
                self.n_meas = 0
            em = self.emissoras[self.idx % len(self.emissoras)]
            self.idx += 1
            canal = em["canal"]
            fc = isdbt.channel_to_freq(canal)
            self.medindo = canal
            pos = self.gps.posicao() if self.gps else None
            if isinstance(self.src, SimMulti):
                self._perda_simulada(pos)
            try:
                r = isdbt.measure_channel(self.src, fc, self.rate, self.cal)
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
            st = self._ch(canal)
            if r["mer"].get("locked") and time.time() >= st["tmcc_t"]:
                self._ler_tmcc(em)
            r["modulacao"] = self.modulacao(canal)
            self.n_meas += 1
            self.n_meas_total += 1
            self.last_meas = time.time()
            if self.reg:
                try:
                    self.reg.gravar(r, fc, pos, "simulacao" if self.sim else "receptor",
                                    r["modulacao"]["nome"], em.get("nome", ""))
                except Exception as e:
                    self.event(f"Erro ao gravar medição: {e}", "erro")
            self._publish(canal, r)

    def _ler_tmcc(self, em):
        """Lê o TMCC (~0,5 s de sinal) para saber modulação/taxa de cada camada."""
        st = self._ch(em["canal"])
        try:
            x = self.src.read(int(self.rate * 0.55) // 4096 * 4096)
            r = isdbt.decode_tmcc(x, self.rate)
        except Exception:
            r = None                     # se o receptor caiu, a próxima medição detecta
        if r:
            novo = st["tmcc"] is None or st["tmcc"]["camadas"] != r["camadas"]
            r["lido_em"] = time.time()
            st["tmcc"], st["tmcc_t"] = r, time.time() + 300      # confere de novo a cada 5 min
            if novo:
                cams = " · ".join(f"{n}: {c['nome']} ({c['segmentos']} seg)" for n, c in r["camadas"].items() if c)
                self.event(f"Modulação de {_emissora_label(em)} — {cams}", "ok")
        else:
            st["tmcc_t"] = time.time() + 20
            if st["tmcc"] is None and not st["aviso_tmcc"]:
                st["aviso_tmcc"] = True
                self.event(f"Ainda não foi possível ler a modulação de {_emissora_label(em)}; "
                           "usando 64QAM 3/4 até detectar", "aviso")

    def modulacao(self, canal):
        t = self._ch(canal)["tmcc"]
        if t:
            nome = t["modulacao"]
            cam = t["camadas"][t["principal"]]
            return {"nome": nome, "req": isdbt.CN_REQUIRED.get(nome, 20.1), "auto": True,
                    "camada": t["principal"], "segmentos": cam["segmentos"], "tipo": cam["modulacao"]}
        return {"nome": "64QAM 3/4", "req": 20.1, "auto": False, "camada": "B", "segmentos": None, "tipo": "64QAM"}

    def _perda_simulada(self, pos):
        """No modo demonstração, o nível cai com a distância de um transmissor fictício."""
        if not pos:
            self.src.rota_db = 0.0
            return
        d = max(gpsmod.distancia_m(-23.5566, -46.6544, pos["lat"], pos["lon"]), 50)
        self.src.rota_db = float(np.clip(22 * np.log10(d / 250) - 10 + 3 * np.sin(time.time() / 7), -8, 22))

    def _resumo(self, e):
        st = self._ch(e["canal"])
        m = st["metrics"]
        md = self.modulacao(e["canal"])
        out = {"canal": e["canal"], "nome": e.get("nome", ""), "freq_hz": isdbt.channel_to_freq(e["canal"]),
               "t": st["t"], "modulacao": md["nome"], "mod_auto": md["auto"], "req": md["req"]}
        if m:
            mer = m["mer"] if m["mer"].get("locked") else None
            mer_db = mer["mer_db"] if mer else None
            margem = None if mer_db is None else round(mer_db - md["req"], 1)
            out.update({"dbm": m["power_dbm"], "dbuv": m["level_dbuv_75"], "cn": m["cn_db"], "mer": mer_db,
                        "ber": (m["ber"] or {}).get(md["tipo"]), "margem": margem,
                        "qualidade": registro.qualidade(margem), "sinal": registro.classe_nivel(m["power_dbm"])})
        return out

    def _publish(self, canal, r):
        now = time.time()
        with self.lock:
            if r is not None:
                st = self._ch(canal)
                mer = r["mer"]
                st["history"].append([round(now, 2), r["level_dbuv_75"], r["cn_db"], mer.get("mer_db")])
                st["history"] = st["history"][-400:]
                st["spectrum"] = {"f": r.pop("spectrum_f"), "p": r.pop("spectrum_dbm_hz")}
                st["constellation"] = mer.pop("constellation", [])
                st["metrics"], st["t"] = r, now
            if self.foco not in {e["canal"] for e in self.emissoras}:
                self.foco = self.emissoras[0]["canal"]
            fs = self._ch(self.foco)
            self.state = {
                "timestamp": now,
                "status": self.status,
                "status_msg": self.status_msg,
                "source": self.src.name if self.src else None,
                "foco": self.foco,
                "medindo": self.medindo if self.src else None,
                "channel": self.foco,
                "freq_hz": isdbt.channel_to_freq(self.foco),
                "rate_hz": self.rate,
                "gain_db": self.src.gain if self.src else self.gain_cfg,
                "cal_db": round(self.cal, 2),
                "cn_required": isdbt.CN_REQUIRED,
                "max_emissoras": MAX_EMISSORAS,
                "emissoras": [self._resumo(e) for e in self.emissoras],
                "metrics": fs["metrics"],
                "spectrum": fs["spectrum"],
                "constellation": fs["constellation"],
                "history": list(fs["history"]),
                "meas_timestamp": fs["t"],
                "tmcc": fs["tmcc"],
                "modulacao": self.modulacao(self.foco),
                "error": None,
            }

    def espectros(self, pontos=240):
        """Espectro reduzido de todas as emissoras (para a grade do painel)."""
        out = []
        with self.lock:
            for e in self.emissoras:
                st = self._ch(e["canal"])
                sp, m = st["spectrum"], st["metrics"]
                item = {"canal": e["canal"], "nome": e.get("nome", ""), "freq_hz": isdbt.channel_to_freq(e["canal"]),
                        "t": st["t"], "f": [], "p": []}
                if sp and sp["f"]:
                    f, p = np.asarray(sp["f"]), 10 ** (np.asarray(sp["p"]) / 10)
                    k = max(1, len(f) // pontos)
                    n = len(f) // k * k
                    item["f"] = [round(float(v)) for v in f[:n].reshape(-1, k).mean(1)]
                    item["p"] = [round(float(v), 1) for v in 10 * np.log10(p[:n].reshape(-1, k).mean(1))]
                if m:
                    item.update(dbm=m["power_dbm"], cn=m["cn_db"],
                                mer=m["mer"].get("mer_db") if m["mer"].get("locked") else None)
                out.append(item)
        return {"foco": self.foco, "medindo": self.medindo if self.src else None, "espectros": out}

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
            "emissoras": len(self.emissoras),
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
            elif path == "/api/espectros":
                self._send(200, json.dumps(mon.espectros()), "application/json")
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
                if "emissoras" in cfg:
                    kw["emissoras"] = Monitor.validar_emissoras(cfg["emissoras"])
                elif cfg.get("canal") not in (None, ""):
                    kw["emissoras"] = Monitor.validar_emissoras([cfg["canal"]])
                if cfg.get("foco") not in (None, ""):
                    kw["foco"] = int(cfg["foco"])
                # ganho do receptor é fixo (GANHO_FIXO_DB): pedidos de alteração são ignorados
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
    p.add_argument("--canais", help="até 8 canais UHF separados por vírgula, ex.: 24,38,39,42")
    p.add_argument("--canal", type=int, help="um único canal UHF (14–69)")
    p.add_argument("--rate", type=float, default=3.2e6, help="taxa de amostragem (padrão 3.2e6; use 2.4e6 se perder amostras)")
    p.add_argument("--gain", help=argparse.SUPPRESS)        # ignorado: ganho fixo em 0 dB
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

    canais_txt = a.canais or (str(a.canal) if a.canal else "30")
    try:
        Monitor.validar_emissoras([c for c in canais_txt.replace(";", ",").split(",") if c.strip()])
    except ValueError as e:
        p.error(str(e))

    pasta = os.path.dirname(os.path.abspath(a.log)) if a.log else a.dados
    gps = None
    if a.gps.lower() not in ("nao", "não", "no", "off", "0"):
        gps = gpsmod.GPS(None if a.gps == "auto" else a.gps)
        threading.Thread(target=gps.run, daemon=True).start()
    mon = Monitor(canais_txt, a.rate, a.cal, a.ppm, a.device, pasta, a.sim, a.sim_cn, gps)
    threading.Thread(target=mon.loop, daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(mon))
    print("Emissoras: " + ", ".join(_emissora_label(e) for e in mon.emissoras) + f" | {a.rate/1e6:.2f} MS/s | "
          + ("demonstração" if a.sim else "aguardando receptor RTL-SDR"), flush=True)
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
