# The Unburned in a container (the app).
#   docker build -t unburned .
FROM python:3.12-slim
RUN pip install --no-cache-dir libtorrent coincurve websockets certifi zstandard \
 && useradd -m -u 1000 unburned \
 && mkdir -p /data /downloads \
 && chown unburned:unburned /data /downloads
WORKDIR /app
COPY unburned_nucleo.py unburned.py motor_piezas.py catalog_protocol.py nostr_discovery.py catalog_torrent.py comunidad_nostr.py ui.html ./
COPY pwa ./pwa
COPY tools ./tools
USER unburned
ENV UNBURNED_DATA=/data UNBURNED_HOST=0.0.0.0 PYTHONUNBUFFERED=1
# 8765: the interface · 6891: the piece engine (BitTorrent)
EXPOSE 8765 6891/tcp 6891/udp
CMD ["python", "-I", "unburned.py", "--no-browser"]
