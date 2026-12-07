"""
Gravação das medições e trajetos.

CSV no mesmo padrão dos arquivos do medidor de campo (e do Monitor de Sinal):
  separador ";", decimal ",", UTF-8 com BOM, colunas
  CH;layer;freq;guard interval;NIVEL;C/N;MER;CBER;VBER;Date;Hour;LAT;LONG;SINAL
seguidas de colunas extras (dBµV, qualidade, coordenadas decimais, GPS…).

Pastas:
  dados/medicoes/AAAA-MM-DD.csv        todas as medições do dia
  dados/trajetos/<id>.csv  + <id>.json  cada trajeto gravado
"""

import csv
import io
import json
import os
import re
import threading
import time
import unicodedata

import gps as gpsmod
import isdbt

COLS_PADRAO = ["CH", "layer", "freq", "guard interval", "NIVEL", "C/N", "MER", "CBER", "VBER",
               "Date", "Hour", "LAT", "LONG", "SINAL"]
COLS_EXTRA = ["Emissora", "dBuV_75ohm", "Qualidade", "Margem_dB", "Modulacao", "Modo", "Desvio_Hz", "Lat_graus", "Lon_graus",
              "Velocidade_kmh", "Satelites", "Posicao", "Fonte_sinal", "Trajeto"]
COLUNAS = COLS_PADRAO + COLS_EXTRA

# Classes de nível iguais às do Monitor de Sinal / medidor de campo (dBm)
FAIXAS = [(-58.8, "BOM"), (-68.8, "MEDIO"), (-76.8, "LIMITROFE")]
CLASSES = ["BOM", "MEDIO", "LIMITROFE", "SEM SINAL"]


def classe_nivel(dbm):
    if dbm is None:
        return ""
    for lim, nome in FAIXAS:
        if dbm >= lim:
            return nome
    return "SEM SINAL"


def qualidade(margem):
    if margem is None:
        return "SEM SINAL"
    return "OTIMO" if margem >= 6 else "BOM" if margem >= 3 else "NO LIMITE" if margem >= 0 else "FALHA"


def num(v, casas):
    """Número com vírgula decimal; vazio se None."""
    if v is None:
        return ""
    return f"{v:.{casas}f}".replace(".", ",")


def slug(nome):
    s = unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode()
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s[:40] or "trajeto"


def montar_linha(r, freq, pos, fonte_sinal, trajeto="", modulacao_ref="64QAM 3/4", t=None, emissora=""):
    t = t or time.time()
    mer = r.get("mer") or {}
    ber = r.get("ber") or {}
    ch = isdbt.freq_to_channel(freq)
    mer_db = mer.get("mer_db") if mer.get("locked") else None
    margem = None if mer_db is None else mer_db - isdbt.CN_REQUIRED.get(modulacao_ref, 20.1)
    cber = ber.get(modulacao_ref.split()[0], ber.get("64QAM"))
    lat = pos.get("lat") if pos else None
    lon = pos.get("lon") if pos else None
    lt = time.localtime(t)
    return {
        "CH": f"C{ch}" if ch else "",
        "layer": "B",
        "freq": num(freq / 1e6, 2),
        "guard interval": mer.get("gi", "") if mer.get("locked") else "",
        "NIVEL": num(r["power_dbm"], 2),
        "C/N": num(r.get("cn_db"), 1),
        "MER": num(mer_db, 1),
        "CBER": "" if cber is None else num(max(cber, 1e-5), 5),
        "VBER": "",
        "Date": time.strftime("%d/%m/%Y", lt),
        "Hour": time.strftime("%H:%M:%S", lt),
        "LAT": gpsmod.graus_minutos(lat),
        "LONG": gpsmod.graus_minutos(lon),
        "SINAL": classe_nivel(r["power_dbm"]),
        "Emissora": emissora,
        "dBuV_75ohm": num(r.get("level_dbuv_75"), 1),
        "Qualidade": qualidade(margem),
        "Margem_dB": num(margem, 1),
        "Modulacao": modulacao_ref,
        "Modo": str(mer.get("mode", "")) if mer.get("locked") else "",
        "Desvio_Hz": num(mer.get("cfo_hz"), 0) if mer.get("locked") else "",
        "Lat_graus": num(lat, 6),
        "Lon_graus": num(lon, 6),
        "Velocidade_kmh": num(pos.get("vel_kmh"), 1) if pos and pos.get("vel_kmh") is not None else "",
        "Satelites": str(pos.get("sats", "")) if pos and pos.get("sats") is not None else "",
        "Posicao": {"gps": "GPS", "manual": "MANUAL", "simulado": "SIMULADA"}.get(pos.get("fonte"), "") if pos else "SEM GPS",
        "Fonte_sinal": fonte_sinal,
        "Trajeto": trajeto,
    }


class ArquivoCSV:
    """CSV com cabeçalho padrão; se existir com outro cabeçalho, renomeia o antigo."""

    def __init__(self, caminho):
        self.caminho = caminho
        os.makedirs(os.path.dirname(caminho), exist_ok=True)
        if os.path.exists(caminho):
            with open(caminho, encoding="utf-8-sig") as f:
                cab = f.readline().strip()
            if cab != ";".join(COLUNAS):
                os.rename(caminho, caminho[:-4] + time.strftime("_antigo_%Y%m%d%H%M%S.csv"))
        novo = not os.path.exists(caminho)
        self.f = open(caminho, "a", encoding="utf-8-sig" if novo else "utf-8", newline="")
        self.w = csv.DictWriter(self.f, fieldnames=COLUNAS, delimiter=";", lineterminator="\r\n")
        if novo:
            self.w.writeheader()
            self.f.flush()

    def gravar(self, linha):
        self.w.writerow(linha)
        self.f.flush()

    def fechar(self):
        self.f.close()


class Registro:
    def __init__(self, pasta):
        self.pasta = pasta
        self.pasta_dia = os.path.join(pasta, "medicoes")
        self.pasta_traj = os.path.join(pasta, "trajetos")
        os.makedirs(self.pasta_dia, exist_ok=True)
        os.makedirs(self.pasta_traj, exist_ok=True)
        self.lock = threading.Lock()
        self.dia = None
        self.arq_dia = None
        self.traj = None          # dict do trajeto ativo
        self.arq_traj = None
        self._fechar_trajetos_abertos()

    # ---- medições ------------------------------------------------------------------
    def gravar(self, r, freq, pos, fonte_sinal, modulacao="64QAM 3/4", emissora=""):
        with self.lock:
            hoje = time.strftime("%Y-%m-%d")
            if hoje != self.dia:
                if self.arq_dia:
                    self.arq_dia.fechar()
                self.arq_dia = ArquivoCSV(os.path.join(self.pasta_dia, hoje + ".csv"))
                self.dia = hoje
            nome_traj = self.traj["nome"] if self.traj else ""
            linha = montar_linha(r, freq, pos, fonte_sinal, nome_traj, modulacao, emissora=emissora)
            self.arq_dia.gravar(linha)
            if self.traj:
                self.arq_traj.gravar(linha)
                t = self.traj
                t["pontos"] += 1
                if pos:
                    t["pontos_gps"] += 1
                    if t.get("_ult"):
                        d = gpsmod.distancia_m(t["_ult"][0], t["_ult"][1], pos["lat"], pos["lon"])
                        if d < 2000:                       # ignora saltos de GPS
                            t["distancia_m"] += d
                    t["_ult"] = (pos["lat"], pos["lon"])
                if t["pontos"] % 20 == 0:
                    self._salvar_meta(t)

    # ---- trajetos -------------------------------------------------------------------
    def _meta_path(self, tid):
        return os.path.join(self.pasta_traj, tid + ".json")

    def _salvar_meta(self, t):
        meta = {k: v for k, v in t.items() if not k.startswith("_")}
        with open(self._meta_path(t["id"]), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)

    def _fechar_trajetos_abertos(self):
        for m in self.listar():
            if m.get("fim") is None:
                csvp = os.path.join(self.pasta_traj, m["id"] + ".csv")
                m["fim"] = os.path.getmtime(csvp) if os.path.exists(csvp) else m["inicio"]
                m["obs"] = "encerrado automaticamente (sistema reiniciado)"
                with open(self._meta_path(m["id"]), "w", encoding="utf-8") as f:
                    json.dump(m, f, ensure_ascii=False, indent=1)

    def iniciar(self, nome, emissoras):
        with self.lock:
            if self.traj:
                raise ValueError("já existe um trajeto em andamento")
            nome = (nome or "").strip() or time.strftime("Trajeto %d/%m %H:%M")
            tid = time.strftime("%Y-%m-%d_%H%M%S_") + slug(nome)
            c0 = emissoras[0]["canal"]
            t = {"id": tid, "nome": nome, "inicio": time.time(), "fim": None,
                 "canal": c0, "freq_hz": isdbt.channel_to_freq(c0),
                 "emissoras": [dict(e) for e in emissoras],
                 "pontos": 0, "pontos_gps": 0, "distancia_m": 0.0}
            self.arq_traj = ArquivoCSV(os.path.join(self.pasta_traj, tid + ".csv"))
            self.traj = t
            self._salvar_meta(t)
            return dict(t)

    def encerrar(self):
        with self.lock:
            t = self.traj
            if not t:
                raise ValueError("nenhum trajeto em andamento")
            t["fim"] = time.time()
            self._salvar_meta(t)
            self.arq_traj.fechar()
            self.traj, self.arq_traj = None, None
            return {k: v for k, v in t.items() if not k.startswith("_")}

    def ativo(self):
        with self.lock:
            if not self.traj:
                return None
            d = {k: v for k, v in self.traj.items() if not k.startswith("_")}
            d["duracao_s"] = time.time() - d["inicio"]
            return d

    def listar(self):
        out = []
        for f in sorted(os.listdir(self.pasta_traj), reverse=True):
            if f.endswith(".json"):
                try:
                    with open(os.path.join(self.pasta_traj, f), encoding="utf-8") as fh:
                        out.append(json.load(fh))
                except Exception:
                    pass
        return out

    def arquivos_dia(self):
        out = []
        for f in sorted(os.listdir(self.pasta_dia), reverse=True):
            if f.endswith(".csv"):
                p = os.path.join(self.pasta_dia, f)
                out.append({"nome": f, "bytes": os.path.getsize(p)})
        return out

    def caminho_seguro(self, tipo, nome):
        """Devolve o caminho de um arquivo listado (evita acesso fora das pastas)."""
        if tipo == "dia":
            validos = {a["nome"] for a in self.arquivos_dia()}
            return os.path.join(self.pasta_dia, nome) if nome in validos else None
        validos = {t["id"] for t in self.listar()}
        tid = nome[:-4] if nome.endswith((".csv", ".kml")) else nome
        return os.path.join(self.pasta_traj, tid + ".csv") if tid in validos else None

    def fechar(self):
        with self.lock:
            if self.traj:
                self.traj["fim"] = time.time()
                self._salvar_meta(self.traj)
            if self.arq_dia:
                self.arq_dia.fechar()


# ---------------------------------------------------------------------------------
# Relatório de trajeto
# ---------------------------------------------------------------------------------
def _f(s):
    s = (s or "").strip().replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def ler_pontos(caminho_csv):
    pts = []
    with open(caminho_csv, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f, delimiter=";"):
            pts.append({
                "data": row.get("Date", ""), "hora": row.get("Hour", ""),
                "nivel": _f(row.get("NIVEL")), "dbuv": _f(row.get("dBuV_75ohm")),
                "cn": _f(row.get("C/N")), "mer": _f(row.get("MER")), "cber": _f(row.get("CBER")),
                "sinal": row.get("SINAL", ""), "qualidade": row.get("Qualidade", ""),
                "margem": _f(row.get("Margem_dB")), "modulacao": row.get("Modulacao", ""),
                "lat": _f(row.get("Lat_graus")), "lon": _f(row.get("Lon_graus")),
                "lat_gm": row.get("LAT", ""), "lon_gm": row.get("LONG", ""),
                "vel": _f(row.get("Velocidade_kmh")), "canal": row.get("CH", ""),
                "emissora": row.get("Emissora", ""),
            })
    return pts


def _estat(vals):
    v = [x for x in vals if x is not None]
    if not v:
        return None
    return {"min": round(min(v), 2), "media": round(sum(v) / len(v), 2), "max": round(max(v), 2)}


def _resumo_pontos(pts):
    n = len(pts)
    cont = {c: sum(1 for p in pts if p["sinal"] == c) for c in CLASSES}
    qual = {q: sum(1 for p in pts if p["qualidade"] == q) for q in ["OTIMO", "BOM", "NO LIMITE", "FALHA", "SEM SINAL"]}
    mods = [p["modulacao"] for p in pts if p.get("modulacao")]
    return {
        "pontos": n,
        "modulacao": max(set(mods), key=mods.count) if mods else "64QAM 3/4",
        "nivel_dbm": _estat(p["nivel"] for p in pts),
        "nivel_dbuv": _estat(p["dbuv"] for p in pts),
        "cn_db": _estat(p["cn"] for p in pts),
        "mer_db": _estat(p["mer"] for p in pts),
        "classes": {c: {"n": k, "pct": round(100 * k / n, 1) if n else 0} for c, k in cont.items()},
        "qualidade": {c: {"n": k, "pct": round(100 * k / n, 1) if n else 0} for c, k in qual.items()},
    }


def relatorio(meta, caminho_csv):
    pts = ler_pontos(caminho_csv)
    dist = 0.0
    ant = None
    for p in pts:
        if p["lat"] is not None and p["lon"] is not None:
            if ant and (p["lat"], p["lon"]) != ant:
                d = gpsmod.distancia_m(ant[0], ant[1], p["lat"], p["lon"])
                if d < 2000:
                    dist += d
            ant = (p["lat"], p["lon"])
        p["dist_km"] = round(dist / 1000, 3)
    nomes = {f"C{e['canal']}": e.get("nome", "") for e in meta.get("emissoras", [])}
    presentes = {p["canal"] for p in pts}
    ordem = [f"C{e['canal']}" for e in meta.get("emissoras", []) if f"C{e['canal']}" in presentes]
    ordem += [c for c in dict.fromkeys(p["canal"] for p in pts) if c not in ordem]
    canais = []
    for c in ordem:
        sub = [p for p in pts if p["canal"] == c]
        nome = nomes.get(c) or next((p["emissora"] for p in sub if p.get("emissora")), "")
        canais.append({"canal": c, "nome": nome, "resumo": _resumo_pontos(sub),
                       "piores": sorted([p for p in sub if p["nivel"] is not None], key=lambda p: p["nivel"])[:15]})
    fim = meta.get("fim") or time.time()
    return {
        "meta": meta,
        "geral": {"pontos": len(pts), "pontos_gps": sum(1 for p in pts if p["lat"] is not None),
                  "distancia_km": round(dist / 1000, 2), "duracao_s": round(fim - meta["inicio"])},
        "canais": canais,
        "pontos": pts,
    }


CORES_KML = {"BOM": "ff50b93f", "MEDIO": "ff2299d2", "LIMITROFE": "ff2266f0", "SEM SINAL": "ff4951f8"}


def kml(meta, caminho_csv):
    """KML para o Google Earth: rota + uma pasta por emissora (pontos coloridos pela classe)."""
    pts = [p for p in ler_pontos(caminho_csv) if p["lat"] is not None]
    esc = lambda v: str(v).replace("&", "&amp;").replace("<", "&lt;")
    out = io.StringIO()
    out.write('<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document>\n')
    out.write(f"<name>{esc(meta['nome'])}</name>\n")
    for c, cor in CORES_KML.items():
        out.write(f'<Style id="{c.replace(" ", "_")}"><IconStyle><color>{cor}</color><scale>0.6</scale>'
                  '<Icon><href>http://maps.google.com/mapfiles/kml/shapes/shaded_dot.png</href></Icon></IconStyle></Style>\n')
    out.write('<Style id="rota"><LineStyle><color>ff888888</color><width>2</width></LineStyle></Style>\n')
    if len(pts) > 1:
        coords = " ".join(f"{p['lon']:.6f},{p['lat']:.6f},0" for p in pts)
        out.write(f'<Placemark><name>Rota</name><styleUrl>#rota</styleUrl><LineString><tessellate>1</tessellate>'
                  f'<coordinates>{coords}</coordinates></LineString></Placemark>\n')
    canais = list(dict.fromkeys(p["canal"] for p in pts))
    for ci, canal in enumerate(canais):
        sub = [p for p in pts if p["canal"] == canal]
        nome = next((p["emissora"] for p in sub if p.get("emissora")), "")
        vis = 1 if ci == 0 else 0                     # só a 1ª emissora visível ao abrir
        out.write(f"<Folder><name>{esc(canal)} {esc(nome)}</name><visibility>{vis}</visibility>\n")
        for p in sub:
            desc = (f"{esc(canal)} {esc(nome)}<br/>{p['data']} {p['hora']}<br/>"
                    f"Nível: {p['nivel']} dBm ({p['dbuv']} dBµV)<br/>C/N: {p['cn']} dB<br/>MER: {p['mer']} dB<br/>"
                    f"Sinal: {p['sinal']} · Qualidade: {p['qualidade']}")
            st = (p["sinal"] or "SEM SINAL").replace(" ", "_")
            out.write(f"<Placemark><visibility>{vis}</visibility><name>{esc(p['nivel'])} dBm</name>"
                      f"<styleUrl>#{st}</styleUrl><description><![CDATA[{desc}]]></description>"
                      f"<Point><coordinates>{p['lon']:.6f},{p['lat']:.6f},0</coordinates></Point></Placemark>\n")
        out.write("</Folder>\n")
    out.write("</Document></kml>\n")
    return out.getvalue()
