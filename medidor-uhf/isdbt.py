"""
Medições de TV digital ISDB-Tb (padrão brasileiro) com receptor SDR.

  - Nível do canal (dBFS → dBm → dBµV)     : varredura de 6 MHz em fatias
  - C/N                                      : potência do canal ÷ ruído no
                                               intervalo de guarda entre canais
  - MER                                      : demodulação OFDM do segmento
                                               central (1-seg), método diferencial
  - BER antes do Viterbi (estimado)          : calculado a partir do MER
  - Modo / intervalo de guarda / desvio de frequência detectados

Também contém um simulador de sinal ISDB-T para testes sem hardware.
"""

from fractions import Fraction

import numpy as np
from scipy.signal import resample_poly
from scipy.special import erfc

FS_FULL = 512e6 / 63                     # taxa nominal ISDB-T (8,126984 MHz)
FS_Q = FS_FULL / 4                       # taxa usada na demodulação (2,031746 MHz)
NU_FULL = {1: 2048, 2: 4096, 3: 8192}   # tamanho da FFT por modo
SEG_CARRIERS = {1: 108, 2: 216, 3: 432}  # portadoras por segmento
GIS = (1 / 4, 1 / 8, 1 / 16, 1 / 32)
GI_TXT = {1 / 4: "1/4", 1 / 8: "1/8", 1 / 16: "1/16", 1 / 32: "1/32"}
BW_OCC = 5617 * FS_FULL / 8192           # banda ocupada: 5,5724 MHz
SEG_ORDER = [11, 9, 7, 5, 3, 1, 0, 2, 4, 6, 8, 10, 12]  # ordem no espectro

# C/N mínimo (AWGN) para BER 2e-4 após Viterbi — ARIB STD-B31 / ABNT NBR 15601
CN_REQUIRED = {
    "DQPSK 1/2": 6.2, "DQPSK 2/3": 7.7, "DQPSK 3/4": 8.7, "DQPSK 5/6": 9.6, "DQPSK 7/8": 10.4,
    "QPSK 1/2": 4.9, "QPSK 2/3": 6.6, "QPSK 3/4": 7.5, "QPSK 5/6": 8.5, "QPSK 7/8": 9.1,
    "16QAM 1/2": 11.5, "16QAM 2/3": 13.5, "16QAM 3/4": 14.6, "16QAM 5/6": 15.6, "16QAM 7/8": 16.2,
    "64QAM 1/2": 16.5, "64QAM 2/3": 18.7, "64QAM 3/4": 20.1, "64QAM 5/6": 21.3, "64QAM 7/8": 22.0,
}


def channel_to_freq(ch):
    """Frequência central de um canal UHF no Brasil (ISDB-Tb usa +1/7 MHz)."""
    return (473 + 6 * (ch - 14)) * 1e6 + 1e6 / 7


def freq_to_channel(f):
    ch = int(round((f - 1e6 / 7 - 473e6) / 6e6)) + 14
    return ch if 14 <= ch <= 69 and abs(channel_to_freq(ch) - f) < 50e3 else None


# --------------------------------------------------------------------------
# Espectro e nível
# --------------------------------------------------------------------------
def psd(x, nfft):
    """Potência por raia (soma das raias = potência média do sinal)."""
    x = x - np.mean(x)
    nseg = len(x) // nfft
    w = np.hanning(nfft)
    X = np.fft.fftshift(np.fft.fft(x[: nseg * nfft].reshape(nseg, nfft) * w, axis=1), axes=1)
    return np.mean(np.abs(X) ** 2, axis=0) / (nfft * np.sum(w ** 2))


def sweep_channel(src, fc, rate, n_center, n_edge, nfft=4096, settle=32768):
    """Sintoniza o canal em fatias e monta o espectro de ±3,2 MHz.
    Devolve (freqs relativas, potência por raia, IQ da fatia central)."""
    h = 0.375 * rate                               # meia-largura útil de cada fatia
    k_max = int(np.ceil((3.2e6 - h) / (2 * h)))
    offsets = [0.0] + [s * 2 * h * k for k in range(1, k_max + 1) for s in (-1, 1)]
    f_bins = (np.arange(nfft) - nfft // 2) * rate / nfft
    keep = (f_bins >= -h) & (f_bins < h)
    fs, ps, iq_c = [], [], None
    for off in offsets:
        src.set_freq(fc + off)
        src.read(settle)                           # descarta amostras após trocar a sintonia
        x = src.read(n_center if off == 0 else n_edge)
        if off == 0:
            iq_c = x
        fs.append(f_bins[keep] + off)
        ps.append(psd(x, nfft)[keep])
    src.set_freq(fc)
    f = np.concatenate(fs)
    p = np.concatenate(ps)
    order = np.argsort(f)
    return f[order], p[order], iq_c


# --------------------------------------------------------------------------
# MER por demodulação OFDM do segmento central
# --------------------------------------------------------------------------
def _detect_mode_gi(y):
    """Detecta modo e intervalo de guarda pela correlação do prefixo cíclico."""
    best = None
    for mode, nfull in NU_FULL.items():
        nu = nfull // 4
        if len(y) < 12 * nu:
            continue
        p = (y[:-nu] * np.conj(y[nu:])).astype(np.complex128)
        e = 0.5 * (np.abs(y[:-nu]) ** 2 + np.abs(y[nu:]) ** 2).astype(np.float64)
        cp = np.concatenate([[0], np.cumsum(p)])
        ce = np.concatenate([[0], np.cumsum(e)])
        for gi in GIS:
            ng = int(nu * gi)
            ns = nu + ng
            nsym = (len(p) - ng) // ns
            if nsym < 8:
                continue
            c = (cp[ng: ng + nsym * ns] - cp[: nsym * ns]).reshape(nsym, ns).sum(0)
            en = (ce[ng: ng + nsym * ns] - ce[: nsym * ns]).reshape(nsym, ns).sum(0)
            metric = np.abs(c) / (en + 1e-12)
            i = int(np.argmax(metric))
            if best is None or metric[i] > best["metric"]:
                best = {"metric": float(metric[i]), "mode": mode, "gi": gi,
                        "nu": nu, "ng": ng, "start": i, "corr": c[i]}
    return best


def measure_mer(x, rate, max_points=1500):
    """Estima o MER do segmento central (QPSK/DQPSK) de um sinal ISDB-T."""
    fr = Fraction(512_000_000, 63 * 4 * int(round(rate))).limit_denominator(5000)
    y = resample_poly(x - np.mean(x), fr.numerator, fr.denominator).astype(np.complex64)

    det = _detect_mode_gi(y)
    if det is None or det["metric"] < 0.25:
        return {"locked": False, "reason": "sinal ISDB-T não detectado"}

    nu, ng, mode = det["nu"], det["ng"], det["mode"]
    ns = nu + ng
    spacing = FS_Q / nu
    cfo = -np.angle(det["corr"]) / (2 * np.pi) * spacing
    n = np.arange(len(y))
    y = y * np.exp(-2j * np.pi * cfo * n / FS_Q).astype(np.complex64)

    # Janela da FFT começa um pouco dentro do prefixo cíclico (evita ISI)
    u0 = (det["start"] + ng - ng // 4) % ns
    starts = np.arange(u0, len(y) - nu, ns)
    if len(starts) < 12:
        return {"locked": False, "reason": "captura curta demais"}
    Y = np.fft.fftshift(np.fft.fft(np.stack([y[s: s + nu] for s in starts]), axis=1), axes=1)

    half = SEG_CARRIERS[mode] // 2
    margin = max(2, half // 40)
    bins = np.arange(nu // 2 - half + margin, nu // 2 + half - margin)
    bins = bins[np.abs(bins - nu // 2) > 1]          # evita a raia de DC
    Yc = Y[:, bins]
    P = np.abs(Yc) ** 2
    Pn = P / (np.median(P, axis=0) + 1e-20)

    # Pilotos espalhados (SP): k mod 12 = 3·(n mod 4), amplitude 4/3
    cls = bins % 12
    S = np.stack([Pn[:, cls == c].mean(axis=1) for c in range(12)], axis=1)
    m = np.arange(len(starts))
    best_sp = max(((S[m, (c0 + d * m) % 12].sum(), c0, d) for c0 in range(12) for d in (3, -3)))
    sp_cls = (best_sp[1] + best_sp[2] * m) % 12
    sp = cls[None, :] == sp_cls[:, None]
    sp_contrast = float(Pn[sp].mean() / Pn[~sp].mean())
    if sp_contrast < 1.3:                             # sem SP (ex.: DQPSK): não exclui nada
        sp[:] = False

    Hp = np.array([np.median(P[~sp[:, j], j]) if (~sp[:, j]).any() else np.median(P[:, j])
                   for j in range(len(bins))])
    Z = Yc[1:] * np.conj(Yc[:-1]) / (Hp + 1e-20)
    valid = ~(sp[1:] | sp[:-1])

    # Remove fase comum de cada par de símbolos (ruído de fase / CFO residual)
    z4 = np.where(valid, Z ** 4, 0).sum(axis=1)
    Z = Z * np.exp(-1j * np.angle(z4) / 4)[:, None]
    d = np.exp(1j * np.pi / 2 * np.round(np.angle(Z) / (np.pi / 2)))

    # Ajuste de escala por portadora e descarte de portadoras anômalas
    a = np.array([np.mean(np.real(Z[valid[:, j], j] * np.conj(d[valid[:, j], j])))
                  if valid[:, j].any() else 1.0 for j in range(len(bins))])
    Z = Z / np.where(a > 0, a, 1)[None, :]
    err = np.abs(Z - d) ** 2
    per_car = np.array([err[valid[:, j], j].mean() if valid[:, j].any() else np.inf
                        for j in range(len(bins))])
    good = per_car < 4 * np.median(per_car)
    mask = valid & good[None, :]
    sz2 = float(err[mask].mean())

    r = np.sqrt(1 + sz2) - 1                         # σ² coerente a partir do diferencial
    mer = -10 * np.log10(r)
    pts = Z[mask]
    if len(pts) > max_points:
        pts = pts[np.linspace(0, len(pts) - 1, max_points).astype(int)]

    return {
        "locked": True,
        "mode": mode,
        "gi": GI_TXT[det["gi"]],
        "sync_metric": round(det["metric"], 3),
        "cfo_hz": round(float(cfo), 1),
        "symbols": int(len(starts)),
        "carriers": int(good.sum()),
        "sp_contrast": round(sp_contrast, 2),
        "mer_db": round(float(mer), 2),
        "mer_diff_db": round(float(-10 * np.log10(sz2)), 2),
        "constellation": [[round(float(v.real), 3), round(float(v.imag), 3)] for v in pts],
    }


# --------------------------------------------------------------------------
# TMCC: parâmetros de transmissão enviados pela própria emissora
# --------------------------------------------------------------------------
TMCC_SYNC0 = np.array([int(c) for c in "0011010111101110"])
TMCC_SYNC1 = 1 - TMCC_SYNC0
TMCC_MOD = {0: "DQPSK", 1: "QPSK", 2: "16QAM", 3: "64QAM"}
TMCC_TAXA = {0: "1/2", 1: "2/3", 2: "3/4", 3: "5/6", 4: "7/8"}


def _bits(b):
    v = 0
    for x in b:
        v = (v << 1) | int(x)
    return v


def _parse_tmcc(B):
    """B: 204 bits (B0..B203) de um quadro TMCC. Devolve as camadas ou None."""
    camadas, total = {}, 0
    for i, nome in enumerate("ABC"):
        o = 28 + 13 * i
        mod, taxa, il, seg = _bits(B[o:o + 3]), _bits(B[o + 3:o + 6]), _bits(B[o + 6:o + 9]), _bits(B[o + 9:o + 13])
        if mod == 7 and taxa == 7 and seg == 15:
            camadas[nome] = None                       # camada não usada
            continue
        if mod not in TMCC_MOD or taxa not in TMCC_TAXA or not 1 <= seg <= 13:
            return None
        total += seg
        camadas[nome] = {"modulacao": TMCC_MOD[mod], "taxa": TMCC_TAXA[taxa], "segmentos": seg,
                         "entrelacamento": il, "nome": f"{TMCC_MOD[mod]} {TMCC_TAXA[taxa]}"}
    if total != 13 or not camadas.get("A"):
        return None
    principal = max((n for n in "ABC" if camadas.get(n)), key=lambda n: camadas[n]["segmentos"])
    return {"camadas": camadas, "parcial": bool(B[27]), "principal": principal,
            "modulacao": camadas[principal]["nome"], "sistema": _bits(B[20:22])}


def decode_tmcc(x, rate):
    """Lê o TMCC (precisa de ~0,5 s de sinal para ter um quadro inteiro no modo 3)."""
    fr = Fraction(512_000_000, 63 * 4 * int(round(rate))).limit_denominator(5000)
    y = resample_poly(x - np.mean(x), fr.numerator, fr.denominator).astype(np.complex64)
    det = _detect_mode_gi(y)
    if det is None or det["metric"] < 0.25:
        return None
    nu, ng = det["nu"], det["ng"]
    ns = nu + ng
    cfo = -np.angle(det["corr"]) / (2 * np.pi) * FS_Q / nu
    y = y * np.exp(-2j * np.pi * cfo * np.arange(len(y)) / FS_Q).astype(np.complex64)
    u0 = (det["start"] + ng - ng // 4) % ns
    starts = np.arange(u0, len(y) - nu, ns)
    if len(starts) < 210:
        return None
    Y = np.fft.fftshift(np.fft.fft(np.stack([y[s: s + nu] for s in starts]), axis=1), axes=1)
    k = np.arange(nu)
    Y = Y[:, (np.abs(k - nu // 2) < 0.85 * nu / 2) & (np.abs(k - nu // 2) > 1)]
    Z = Y[1:] * np.conj(Y[:-1])
    Z = Z * np.exp(-1j * np.angle((Z ** 4).sum(axis=1)) / 4)[:, None]    # fase comum
    # portadoras DBPSK (TMCC/AC/CP): diferença sempre sobre o eixo real
    score = np.abs((Z ** 2).mean(axis=0)) / (np.abs(Z) ** 2).mean(axis=0)
    cand = np.where(score > 0.5)[0]
    if len(cand) == 0:
        return None
    bits = (Z[:, cand].real < 0).astype(np.int8).T                       # bit do símbolo n+1
    bits = bits[bits.std(axis=1) > 0.1]                                   # descarta piloto contínuo
    if len(bits) == 0:
        return None
    M = bits.shape[1] + 1
    bs = np.concatenate([np.zeros((len(bits), 1), np.int8), bits], axis=1)  # bs[:, n] = B do símbolo n
    melhor = None
    for s0 in range(0, M - 204 + 1):
        janela = bs[:, s0 + 1: s0 + 17]
        ok = (np.abs(janela - TMCC_SYNC0).sum(axis=1) <= 1) | (np.abs(janela - TMCC_SYNC1).sum(axis=1) <= 1)
        n = int(ok.sum())
        if n and (melhor is None or n > melhor[0]):
            melhor = (n, s0, ok)
    if melhor is None:
        return None
    n, s0, ok = melhor
    quadro = bs[ok, s0: s0 + 204]
    B = (quadro.mean(axis=0) > 0.5).astype(int)                           # voto entre portadoras
    r = _parse_tmcc(B) or _parse_tmcc(1 - B)                              # tolera polaridade invertida
    if r:
        r["portadoras_tmcc"] = n
        r["modo"] = det["mode"]
        r["gi"] = GI_TXT[det["gi"]]
    return r


# --------------------------------------------------------------------------
# BER estimado a partir do MER (AWGN, mapeamento Gray)
# --------------------------------------------------------------------------
def _q(x):
    return 0.5 * erfc(x / np.sqrt(2))


def ber_from_mer(mer_db):
    s = 10 ** (mer_db / 10)
    return {
        "DQPSK": float(_q(np.sqrt(s / 10 ** 0.23))),        # ~2,3 dB pior que QPSK
        "QPSK": float(_q(np.sqrt(s))),
        "16QAM": float(0.75 * _q(np.sqrt(s / 5))),
        "64QAM": float(7 / 12 * _q(np.sqrt(s / 21))),
    }


# --------------------------------------------------------------------------
# Medição completa de um canal
# --------------------------------------------------------------------------
def measure_channel(src, fc, rate, cal_db=0.0, nfft=4096, center_time=0.15, spec_points=900):
    n_center = int(rate * center_time) // nfft * nfft
    n_edge = nfft * 24
    f, p, iq = sweep_channel(src, fc, rate, n_center, n_edge, nfft)
    df = rate / nfft

    inband = np.abs(f) <= BW_OCC / 2
    p_ch = float(p[inband].sum())
    guard = (np.abs(f) >= 2.90e6) & (np.abs(f) <= 3.10e6)
    n0 = float(np.median(p[guard])) / df             # densidade de ruído (por Hz)
    noise_ch = n0 * BW_OCC
    carrier = p_ch - noise_ch
    cn = 10 * np.log10(carrier / noise_ch) if carrier > 0 else None
    flat = float(np.median(p[np.abs(f) <= 2.5e6])) / df
    shoulder_db = 10 * np.log10(flat / n0)            # degrau entre canal e guarda

    p_dbfs = 10 * np.log10(p_ch + 1e-20)
    dbm = p_dbfs + cal_db
    mer = measure_mer(iq, rate)
    ber = ber_from_mer(mer["mer_db"]) if mer.get("locked") else None

    # espectro para exibição: média de potência em grupos de raias, em dBm/Hz
    k = max(1, len(p) // spec_points)
    m = len(p) // k * k
    fd = f[:m].reshape(-1, k).mean(1)
    pd = p[:m].reshape(-1, k).mean(1) / df
    clip = float(np.mean((np.abs(iq.real) > 0.98) | (np.abs(iq.imag) > 0.98)) * 100)

    return {
        "power_dbfs": round(p_dbfs, 2),
        "power_dbm": round(dbm, 2),
        "level_dbuv_75": round(dbm + 108.75, 2),   # dBµV em 75 Ω (TV)
        "level_dbuv_50": round(dbm + 106.99, 2),   # dBµV em 50 Ω
        "cn_db": None if cn is None else round(float(cn), 2),
        "shoulder_db": round(float(shoulder_db), 2),
        "mer": mer,
        "ber": ber,
        "clipping_pct": round(clip, 3),
        "spectrum_f": [round(float(v), 0) for v in fd],
        "spectrum_dbm_hz": [round(float(10 * np.log10(v + 1e-30) + cal_db), 2) for v in pd],
    }


# --------------------------------------------------------------------------
# Simulador de sinal ISDB-T (para testar sem antena)
# --------------------------------------------------------------------------
class ISDBTSimSource:
    """Gera um canal ISDB-Tb modo 3 sintético (1-seg QPSK + 12 segmentos 64QAM)
    com ruído AWGN, eco de multipercurso, desvio de frequência e ADC limitado."""

    def __init__(self, ch_freq, rate, gain=20.0, cn_db=28.0, mode=3, gi=1 / 8,
                 cfo_hz=380.0, echo=(0.2, 1.5e-6), nsym=408, seed=1,
                 camadas=(("QPSK", "2/3", 1), ("64QAM", "3/4", 12))):
        self.name = "Simulação ISDB-T"
        self.ch_freq = ch_freq
        self.freq = ch_freq
        self.rate = rate
        self._gain = 20.0 if gain is None else gain
        self.cn_db = cn_db
        self.cfo = cfo_hz
        self.loss_db = 0.0                       # perda extra (simula o trajeto)
        self.rng = np.random.default_rng(seed)
        self.fs2 = 2 * FS_FULL
        fr = Fraction(int(round(rate)) * 63, 1024_000_000).limit_denominator(5000)
        self.up, self.down = fr.numerator, fr.denominator

        rng = self.rng
        N = 2 * NU_FULL[mode]
        ng = int(N * gi)
        segc = SEG_CARRIERS[mode]
        total = 13 * segc + 1
        k = np.arange(total)
        segpos = np.minimum(k // segc, 12)
        segnum = np.array(SEG_ORDER)[segpos]
        kseg = k % segc
        pos = (k - total // 2) % N
        wk = 1 - 2 * rng.integers(0, 2, total)            # PRBS dos pilotos (BPSK)
        qam64 = (np.arange(8) * 2 - 7) / np.sqrt(42)
        # TMCC: 204 bits por quadro (sincronismo alternado, parâmetros das camadas)
        inv_mod = {v: k for k, v in TMCC_MOD.items()}
        inv_tx = {v: k for k, v in TMCC_TAXA.items()}
        info = [0, 0] + [1, 1, 1, 1] + [0] + [1]          # sistema, contagem, alarme, recepção parcial
        for i in range(3):
            if i < len(camadas):
                m_, t_, sg = camadas[i]
                info += [int(b) for b in f"{inv_mod[m_]:03b}{inv_tx[t_]:03b}{2:03b}{sg:04b}"]
            else:
                info += [1] * 13
        info += info[7:47] + [1] * 15                      # próxima configuração + reservados
        assert len(info) == 102
        quadros = []
        for f in range(int(np.ceil(nsym / 204))):
            sync = TMCC_SYNC0 if f % 2 == 0 else TMCC_SYNC1
            quadros.append(np.array([0] + list(sync) + [1, 1, 1] + info + list(rng.integers(0, 2, 82))))
        tmcc_bits = np.concatenate(quadros)
        tmcc_pos = {3: [70, 133, 233, 410], 2: [35, 79, 163, 206], 1: [10, 49, 61, 85]}[mode]
        ac_pos = {3: [10, 28, 161, 191, 277, 316, 335, 425], 2: [10, 28, 112, 166], 1: [7, 89]}[mode]
        seg_desl = (np.arange(13) * segc)
        tmcc_k = np.concatenate([seg_desl[j] + np.array(tmcc_pos) for j in range(13)])
        ac_k = np.concatenate([seg_desl[j] + np.array(ac_pos) for j in range(13)])
        fase_tmcc = np.ones(len(tmcc_k))
        fase_ac = np.ones(len(ac_k))
        X = np.zeros((nsym, N), np.complex64)
        for n in range(nsym):
            v = np.where(segnum == 0,
                         ((1 - 2 * rng.integers(0, 2, total)) + 1j * (1 - 2 * rng.integers(0, 2, total))) / np.sqrt(2),
                         rng.choice(qam64, total) + 1j * rng.choice(qam64, total))
            sp = kseg % 12 == 3 * (n % 4)
            v = np.where(sp, 4 / 3 * wk, v)
            v[-1] = 4 / 3 * wk[-1]                          # piloto contínuo da borda
            b = tmcc_bits[n]
            fase_tmcc = (2 * wk[tmcc_k] - 1) * 1.0 if n % 204 == 0 else fase_tmcc * (1 - 2 * b)
            fase_ac = (2 * wk[ac_k] - 1) * 1.0 if n % 204 == 0 else fase_ac * (1 - 2 * rng.integers(0, 2, len(ac_k)))
            v[tmcc_k] = 4 / 3 * fase_tmcc
            v[ac_k] = 4 / 3 * fase_ac
            X[n, pos] = v
        x = np.fft.ifft(X, axis=1) * N / np.sqrt(total)
        x = np.concatenate([x[:, -ng:], x], axis=1).ravel()
        if echo:
            a, tau = echo
            dly = int(round(tau * self.fs2))
            x = x + a * np.concatenate([np.zeros(dly), x[:-dly]])
        x /= np.sqrt(np.mean(np.abs(x) ** 2))
        self.buf = x.astype(np.complex64)

    def set_freq(self, f):
        self.freq = f

    def set_gain(self, g):
        self._gain = 20.0 if g is None else g

    @property
    def gain(self):
        return self._gain

    def read(self, n):
        m = int(np.ceil(n * self.down / self.up)) + 512
        s = int(self.rng.integers(0, len(self.buf)))
        src = np.take(self.buf, np.arange(s, s + m), mode="wrap")   # buffer cíclico (2 quadros)
        t = np.arange(m) / self.fs2
        off = self.ch_freq - self.freq + self.cfo
        x = src * np.exp(2j * np.pi * off * t).astype(np.complex64)
        n0 = 1 / (10 ** (self.cn_db / 10) * BW_OCC)       # densidade de ruído
        sig = np.sqrt(n0 * self.fs2 / 2)
        x = x + sig * (self.rng.standard_normal(m) + 1j * self.rng.standard_normal(m))
        y = resample_poly(x, self.up, self.down)[:n]
        y = y * 10 ** ((self._gain - 20 - self.loss_db) / 20) * 10 ** (-22 / 20)
        y = np.clip(y.real, -1, 1) + 1j * np.clip(y.imag, -1, 1)
        q = 1 / 512                                       # ADC efetivo ~10 bits após decimação
        y = np.round(y.real / q) * q + 1j * np.round(y.imag / q) * q
        return y.astype(np.complex64)

    def close(self):
        pass
