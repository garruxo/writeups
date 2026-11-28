#!/bin/bash
# Instala la geolocalizacion offline de La Fortaleza:
#   - libreria geoip2
#   - base de datos local gratuita y SIN CLAVE (DB-IP City Lite, formato .mmdb,
#     compatible con MaxMind GeoLite2 que usan CrowdSec / banip / iptables-geo)
cd "$(dirname "$(readlink -f "$0")")" || exit 1
DEST="GeoLite2-City.mmdb"

echo "[*] Instalando libreria geoip2..."
sudo apt install -y python3-geoip2 2>/dev/null || pip install --break-system-packages geoip2 2>/dev/null || pip install geoip2

# DB-IP publica una base nueva cada mes. A principios de mes puede que la del mes
# en curso aun no este -> probamos el mes actual y los 2 anteriores.
descargar(){
  for off in 0 1 2; do
    MES=$(date -d "-${off} month" +%Y-%m 2>/dev/null || date -v-${off}m +%Y-%m)
    URL="https://download.db-ip.com/free/dbip-city-lite-${MES}.mmdb.gz"
    echo "[*] Probando $URL"
    if curl -fsSL "$URL" -o dbip.mmdb.gz; then
      # valida que el .gz es real (> 1 MB) antes de usarlo
      if [ "$(stat -c%s dbip.mmdb.gz 2>/dev/null || stat -f%z dbip.mmdb.gz)" -gt 1000000 ]; then
        gunzip -f dbip.mmdb.gz && mv -f dbip.mmdb "$DEST" && return 0
      fi
    fi
    rm -f dbip.mmdb.gz
  done
  return 1
}

echo "[*] Descargando base geo offline (DB-IP City Lite, gratis, sin registro)..."
if descargar; then
  echo "[*] Base lista: $(pwd)/$DEST"
  echo "[*] Autotest de geolocalizacion:"
  python3 -c "import geo; r=geo.geolocalizar('185.220.101.4'); \
print('    ->', r if r else 'NO resuelve (revisa el .mmdb)')" 2>&1 | sed 's/^/  /'
  echo "[*] Reinicia la Fortaleza (panel: Control > 4) y el mapa situara a los"
  echo "    atacantes por pais/ciudad con coordenadas reales."
else
  echo "[!] No se pudo descargar automaticamente."
  echo "    Descargala a mano (gratis, sin clave), descomprime y guardala como"
  echo "    $(pwd)/$DEST :"
  echo "      https://db-ip.com/db/download/ip-to-city-lite"
  echo "    (Alternativa oficial con cuenta gratuita: MaxMind GeoLite2-City.)"
  exit 1
fi
