# ---------------------------------------------------------------
# Medidor UHF ISDB-Tb — imagem Docker
# Estágio 1: compila o driver RTL-SDR Blog (suporta V3, V4 e V4L)
# ---------------------------------------------------------------
FROM python:3.12-slim AS driver

RUN apt-get update \
 && apt-get install -y --no-install-recommends git cmake build-essential pkg-config libusb-1.0-0-dev ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Certificados extras do servidor (redes com proxy/firewall que inspeciona HTTPS)
COPY certs/ /usr/local/share/ca-certificates/extra/
RUN update-ca-certificates

RUN git clone --depth 1 https://github.com/rtlsdrblog/rtl-sdr-blog /src \
 && cmake -S /src -B /src/build \
        -DCMAKE_INSTALL_PREFIX=/opt/rtl \
        -DINSTALL_UDEV_RULES=OFF \
        -DDETACH_KERNEL_DRIVER=ON \
 && cmake --build /src/build -j"$(nproc)" \
 && cmake --install /src/build

# ---------------------------------------------------------------
# Estágio 2: imagem final, só com o necessário para rodar
# ---------------------------------------------------------------
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends libusb-1.0-0 ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY certs/ /usr/local/share/ca-certificates/extra/
RUN update-ca-certificates

COPY --from=driver /opt/rtl/ /usr/local/
RUN ldconfig

WORKDIR /app
COPY requirements.txt .
RUN PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    pip install --no-cache-dir -r requirements.txt "setuptools<80"

COPY uhf_monitor.py isdbt.py docker-entrypoint.sh ./
COPY static ./static
RUN chmod +x docker-entrypoint.sh && mkdir -p /dados

# Configuração padrão (pode ser trocada no docker-compose.yml ou no comando)
ENV CANAL=30 \
    FREQ="" \
    GANHO=20 \
    CAL=-40 \
    TAXA=3.2e6 \
    PPM=0 \
    SIMULACAO=0 \
    SIM_CN=26 \
    LOG=/dados/medicoes.csv \
    PYTHONUNBUFFERED=1

EXPOSE 8080
VOLUME ["/dados"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import urllib.request,json,sys; d=json.load(urllib.request.urlopen('http://localhost:8080/api/data',timeout=4)); sys.exit(0 if d.get('metrics') else 1)"

ENTRYPOINT ["/app/docker-entrypoint.sh"]
