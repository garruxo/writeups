#!/usr/bin/env python3
"""
honeypot.py - EL ANZUELO de La Fortaleza (agente TRAMPA, Capa 4).

Un cebo AISLADO: un servidor que finge ser un objetivo jugoso y vulnerable
(login, /admin, /.env, /phpmyadmin...) pero que NO tiene nada real detras. Su
unico trabajo es REGISTRAR a quien pica: IP, metodo, ruta, parametros, cuerpo y
User-Agent. No comparte codigo ni datos con la Fortaleza real, asi que puedes
ponerlo en la misma VM (o exponerlo el solo, que es mucho menos arriesgado que
exponer la app real) para cazar ataques del exterior.

Cada captura se firma con el codigo binario del agente TRAMPA (agentes.firmar),
para que el aprendizaje confie en que viene del anzuelo y no es inventada.

Uso:
  python3 honeypot.py                 # escucha en 127.0.0.1:8888
  HP_HOST=0.0.0.0 HP_PORT=8888 python3 honeypot.py    # expuesto (solo el cebo)
Las capturas se guardan en honeypot_capturas.jsonl (las lee aprendizaje.py).
"""
import os, json, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import agentes
except Exception:
    agentes = None

DIR = os.path.dirname(os.path.abspath(__file__))
CAPTURAS = os.path.join(DIR, "honeypot_capturas.jsonl")
HOST = os.environ.get("HP_HOST", "127.0.0.1")
PORT = int(os.environ.get("HP_PORT", "8888"))

# Respuestas-cebo: parecen jugosas para mantener al atacante enganchado.
CEBOS = {
    "/.env": "APP_KEY=base64:ZmFrZQ==\nDB_PASSWORD=admin123\n",
    "/admin": "<title>Admin</title><form method=post>user<input name=u>pass<input name=p></form>",
    "/phpmyadmin": "<title>phpMyAdmin</title><h1>Welcome to phpMyAdmin</h1>",
    "/wp-login.php": "<title>WordPress</title><form id=loginform>...</form>",
    "/backup.sql": "-- MySQL dump\nINSERT INTO users VALUES(1,'admin','...');\n",
}

def registrar(ip, metodo, ruta, query, cuerpo, ua):
    captura = {"t": round(time.time(), 3), "ip": ip, "metodo": metodo,
               "ruta": ruta, "query": query, "cuerpo": cuerpo[:500], "ua": ua[:200]}
    # Firmada por el agente TRAMPA: cadena de confianza para el aprendizaje
    registro = agentes.empaquetar("TRAMPA", "INTEL", "captura", captura) if agentes \
        else {"datos": captura, "firma": None}
    with open(CAPTURAS, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(registro) + "\n")

class Anzuelo(BaseHTTPRequestHandler):
    server_version = "Apache/2.4.29"          # cabecera jugosa (parece vieja)
    def _log(self, metodo):
        largo = int(self.headers.get("Content-Length", 0) or 0)
        cuerpo = self.rfile.read(largo).decode("latin1", "ignore") if largo else ""
        ruta, _, query = self.path.partition("?")
        ip = self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[-1].strip()
        registrar(ip, metodo, ruta, query, cuerpo, self.headers.get("User-Agent", ""))
        cuerpo_resp = CEBOS.get(ruta, "<title>Index</title><h1>It works!</h1>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(cuerpo_resp.encode())
    def do_GET(self):  self._log("GET")
    def do_POST(self): self._log("POST")
    def log_message(self, *a): pass           # silencia el log por defecto

def main():
    print(f"[ANZUELO] cebo escuchando en http://{HOST}:{PORT}")
    print(f"[ANZUELO] capturas firmadas -> {CAPTURAS}")
    if agentes is None:
        print("[ANZUELO] aviso: agentes.py no disponible, capturas sin firmar.")
    ThreadingHTTPServer((HOST, PORT), Anzuelo).serve_forever()

if __name__ == "__main__":
    main()
