#!/usr/bin/env python3
"""
La Fortaleza - Capa 1 (el muro) + ganchos para la Capa 3/4 (lapa y trampa).
Web deliberadamente BLINDADA para practicar defensa en entorno seguro.
Autor: Daniel Garrucho Garcia
Dependencias: solo Flask.  Hashing: hashlib.scrypt (libreria estandar).
"""
import hashlib, hmac, os, sqlite3, time, logging, re, threading, secrets, html, ipaddress, json
from collections import defaultdict
from urllib.parse import unquote_plus
from flask import Flask, request, jsonify, Response, g
from almacen import crear_almacen
import geo
try:
    import agentes                         # identidad cripto de los 4 agentes + canal C2
except Exception as _e:
    agentes = None
    print(f"[C2] canal de ordenes desactivado: {_e}")

APP_DIR  = os.path.dirname(os.path.abspath(__file__))
DB_PATH  = os.path.join(APP_DIR, "fortaleza.db")
LOG_PATH = os.path.join(APP_DIR, "fortaleza_seguridad.log")

app = Flask(__name__)

# Estado compartido entre workers (Redis en produccion, memoria en desarrollo)
ALM, BACKEND = crear_almacen()

# Proxies de confianza (nginx). Solo DETRAS de ellos se cree el X-Forwarded-For,
# porque nuestro nginx lo reescribe con la IP real del cliente (no se puede
# falsear). Sin proxy (desarrollo), la identidad es la IP de la conexion.
PROXIES_CONFIANZA = set(filter(None, os.environ.get("TRUSTED_PROXIES", "").split(",")))

# Si se define LOG_TRAFICO, se registra CADA peticion real (para el corpus de la
# IA entrenada con trafico real, no sintetico).
TRAFICO_LOG = os.environ.get("LOG_TRAFICO")

# Geo-blocking: paises cuyo trafico se corta en la frontera (codigos ISO, ej "RU,CN")
PAISES_BLOQUEADOS = set(filter(None, os.environ.get("BLOQUEAR_PAISES", "").upper().split(",")))

# ---- Log de seguridad (lo lee fail2ban en la Capa 3) --------------------
# Logger propio y aislado: SOLO lineas SECURITY, sin ruido de Flask.
sec = logging.getLogger("fortaleza")
sec.setLevel(logging.INFO)
sec.propagate = False
_h = logging.FileHandler(LOG_PATH)
_h.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
sec.addHandler(_h)

def alerta(motivo, extra=""):
    """Escribe una linea que fail2ban sabra parsear: ... ip=<IP> ..."""
    ip = _ip()   # IP real del cliente (detras de proxy, via XFF de confianza)
    sec.info(f"SECURITY intruso ip={ip} motivo={motivo} path={request.path} {extra}".strip())

# ---- Hashing fuerte (scrypt, con sal por usuario) -----------------------
def hash_pw(password, salt=None):
    salt = salt or os.urandom(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return salt.hex() + "$" + h.hex()

def verify_pw(password, stored):
    try:
        salt_hex, h_hex = stored.split("$")
        calc = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex),
                              n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(calc.hex(), h_hex)   # comparacion en tiempo constante
    except Exception:
        return False

# Hash señuelo: se verifica cuando el usuario NO existe, para que el login
# tarde lo mismo exista o no (evita enumerar usuarios por tiempo).
DUMMY_HASH = hash_pw("senuelo-tiempo-constante")

# ---- Base de datos (consultas SIEMPRE parametrizadas) -------------------
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d: d.close()

def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE, pw TEXT, rol TEXT)")
    if not con.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        con.executemany("INSERT INTO users(email,pw,rol) VALUES(?,?,?)", [
            ("daniel@fortaleza.lab",  hash_pw("Pa$$w0rd-Fuerte-2026!"), "admin"),
            ("cliente@fortaleza.lab", hash_pw("Cliente-2026-Segura!"),  "user"),
        ])
    con.commit(); con.close()

# ---- Rate limiting por IP (frena el fuerza bruta) -----------------------
MAX_INTENTOS, VENTANA = 5, 60  # 5 intentos por minuto (contador en el almacen)

def rate_limited(ip):
    return ALM.incr(f"rl:{ip}", ttl=VENTANA) > MAX_INTENTOS

# ---- WAF + Lapa (auto-baneo del IP intruso) -----------------------------
# Inspecciona cada peticion. Al intruso que insiste, le corta el acceso solo
# (403 + tarpit). Baneo EN LA APP = dentro de nuestro perimetro = legal.
def normaliza(s):
    """Desarma la ofuscacion ANTES de inspeccionar: minusculas, quita
    comentarios /* */ y colapsa espacios. Asi UNION/**/SELECT y uNiOn  SeLeCt
    acaban siendo lo mismo: 'union select'. (La misma idea del forense.)"""
    s = s.lower()
    s = re.sub(r"/\*.*?\*/", " ", s, flags=re.S)   # comentarios -> espacio
    s = re.sub(r"\s+", " ", s)                       # colapsa espacios/tabs/saltos
    return s

WAF = [
    ("sqli", re.compile(
        r"union\s+select"                       # volcado
        r"|\b(or|and)\s+\d+\s*=\s*\d+"          # or 1=1, and 2=2...
        r"|\b(or|and)\s+'[^']*'\s*=\s*'"        # or 'a'='a'
        r"|\|\|\s*\d"                            # 1 || 1=1
        r"|sleep\s*\(|pg_sleep|benchmark\s*\(|waitfor\s+delay"  # time-based
        r"|information_schema|\bfrom\s+users\b")),  # enumeracion
    ("xss",  re.compile(r"<script|onerror\s*=|onload\s*=|javascript:|<svg|<img[^>]+src")),
    ("traversal", re.compile(r"\.\./|\.\.\\|/etc/passwd|/etc/shadow")),
    # Inyeccion de comandos: metacaracter de shell seguido de un comando, o
    # sustitucion de comando $(...) / `...`. Exige el comando -> pocos FP.
    ("cmdi", re.compile(
        r"[;|&]\s*(cat|ls|id|whoami|pwd|uname|wget|curl|nc|bash|sh|ping|chmod|rm|echo)\b"
        r"|\$\([^)]+\)|`[^`]+`", re.I)),
    # SSTI (inyeccion de plantilla): {{...}} {%...%} ${...} <%...%>
    ("ssti", re.compile(r"\{\{.{0,60}\}\}|\{%.{0,60}%\}|\$\{.{0,60}\}|<%.{0,60}%>")),
]
SCANNERS = re.compile(r"sqlmap|nikto|nmap|dirbuster|gobuster|masscan|hydra|wpscan|acunetix|nuclei", re.I)
# ---- Tercer cerebro: expediente por IP ("no me fio de ti") --------------
# Cada accion sospechosa suma 'sospecha' segun su GRAVEDAD. Al cruzar el
# umbral, el IP es EXPULSADO. El expediente alimenta el mapa de ataques.
PESOS = {
    "honeytoken": 3, "scanner": 3,
    "waf_sqli": 2, "waf_xss": 2, "waf_traversal": 2,
    "ia_anomalia": 2, "csrf_bloqueado": 2, "acceso_denegado": 2,
    "login_fallido": 1, "rate_limit": 1, "entrada_invalida": 1, "stream_saturado": 1,
}
UMBRAL_EXPULSION = 5     # sospecha a partir de la cual se expulsa
BAN_SEG = 300            # duracion de la expulsion
EXP_TTL = 3600           # cuanto se guarda un expediente sin actividad

def _ip():
    # Identidad del cliente. Solo se cree el X-Forwarded-For si la conexion
    # viene de un proxy de confianza (nuestro nginx, que lo reescribe); si no,
    # se usa la IP de la conexion TCP (no se confia en cabeceras del cliente).
    ra = request.remote_addr or "desconocido"
    if ra in PROXIES_CONFIANZA:
        xff = request.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[-1].strip()
    return ra

def es_https():
    # True si la peticion llega por HTTPS (directo o via proxy nginx)
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "") == "https"

# ---- Cuarta capa: "Extranjeria" (control fronterizo por ORIGEN) ----------
# Cuando se expulsa a un IP, investiga su ORIGEN (subred) y, si de ese mismo
# origen vienen varias expulsiones, CIERRA LA FRONTERA a toda la subred: el
# atacante no vuelve ni cambiando de IP dentro de su rango.
FRONTERA_UMBRAL = 2        # expulsiones desde un origen para cerrar su frontera
FRONTERA_SEG = 86400       # bloqueo fronterizo: 24 h

def es_privada(ip):
    try:
        a = ipaddress.ip_address(ip)
        return a.is_private or a.is_loopback or a.is_link_local
    except ValueError:
        return True   # IP rara -> no cerramos fronteras por ella

def subred(ip):
    """Origen del atacante: /24 en IPv4, /64 en IPv6."""
    try:
        a = ipaddress.ip_address(ip)
        pref = 24 if a.version == 4 else 64
        return str(ipaddress.ip_network(f"{ip}/{pref}", strict=False))
    except ValueError:
        return ip

def extranjeria(ip, motivo):
    """Al expulsar: marca el origen; si reincide, cierra la frontera (subred)."""
    if es_privada(ip):
        return                                   # no se cierran fronteras a la LAN propia
    red = subred(ip)
    f = ALM.jget(f"front:{red}") or {"subred": red, "ips": [], "expulsiones": 0,
                                     "desde": time.time(), "bloqueada": False, "hasta": 0}
    f["expulsiones"] += 1
    if ip not in f["ips"]:
        f["ips"].append(ip)
    if f["expulsiones"] >= FRONTERA_UMBRAL and not f["bloqueada"]:
        f["bloqueada"] = True
        f["hasta"] = time.time() + FRONTERA_SEG
        alerta("FRONTERA_CERRADA", f"origen={red} motivo={motivo} ips={len(f['ips'])}")
    ALM.jset(f"front:{red}", f, ttl=FRONTERA_SEG)

def frontera_cerrada(ip):
    if es_privada(ip):
        return False
    f = ALM.jget(f"front:{subred(ip)}")
    return bool(f and f.get("bloqueada") and time.time() < f["hasta"])

def strike(motivo, extra=""):
    """Actualiza el expediente del IP (ATOMICO) y lo expulsa si cruza el umbral.
    sospecha -> contador incrby; eventos -> lista lpush; baneo -> clave con TTL.
    Sin lee-modifica-escribe -> sin carreras de concurrencia."""
    ip = _ip(); now = time.time()
    # Objetivo: ruta + query (donde viaja el payload), recortado para el panel.
    ruta = request.full_path[:-1] if request.full_path.endswith("?") else request.full_path
    ruta = ruta[:160]
    sosp = ALM.incrby(f"susp:{ip}", PESOS.get(motivo, 1), ttl=EXP_TTL)
    ALM.lpush(f"ev:{ip}", json.dumps({"t": now, "motivo": motivo,
              "path": ruta, "extra": extra}), maxlen=50, ttl=EXP_TTL)
    alerta(motivo, extra)
    if sosp >= UMBRAL_EXPULSION and not ALM.get(f"ban:{ip}"):
        ALM.set(f"ban:{ip}", "1", ttl=BAN_SEG)   # el TTL gestiona la 2a oportunidad
        alerta("EXPULSADO", f"sospecha={sosp}")
        extranjeria(ip, motivo)                  # investiga el origen y cierra frontera si reincide

# ---- Cerebro IA: deteccion de anomalias (complementa al WAF por firmas) ---
try:
    import cerebro_ia
    MODELO_IA = cerebro_ia.cargar()     # entrena solo la 1a vez
except Exception as _e:
    MODELO_IA = None                    # si falta sklearn, la app sigue sin IA
    print(f"[IA] desactivada: {_e}")

@app.before_request
def guardia():
    # El panel de monitorizacion siempre es accesible (si no, al atacar desde
    # el mismo equipo te bloquearias el mapa a ti mismo). En produccion iria
    # en una interfaz separada y protegida por rol admin.
    if request.path in ("/mapa", "/api/ataques", "/c2"):
        return
    # Registro de trafico REAL (corpus) si esta activado
    if TRAFICO_LOG:
        try:
            cuerpo = request.get_data(as_text=True)[:500]
            with open(TRAFICO_LOG, "a", encoding="utf-8") as fh:
                fh.write((request.full_path + " " + cuerpo).replace("\n", " ").strip() + "\n")
        except Exception:
            pass
    ip = _ip()
    # La LAN/loopback PROPIA nunca se bloquea ni recibe tarpit: no te bloqueas a
    # ti mismo (el panel sigue respondiendo). El bloqueo persistente es para IPs
    # externas. (Las firmas/IA de abajo si se aplican a todos, por peticion.)
    if not es_privada(ip):
        # 0a) Geo-blocking: paises bloqueados -> cortados en la frontera
        if PAISES_BLOQUEADOS:
            g = geo.geolocalizar(ip)
            if g and g.get("pais") in PAISES_BLOQUEADOS:
                time.sleep(2)
                return jsonify(error="Pais bloqueado"), 403
        # 0b) Frontera cerrada a su ORIGEN -> cortado en la frontera (ni entra)
        if frontera_cerrada(ip):
            time.sleep(2)
            return jsonify(error="Origen bloqueado en frontera"), 403
        # 1) ¿ya expulsado? (clave ban con TTL; al expirar, 2a oportunidad sola)
        if ALM.get(f"ban:{ip}"):
            time.sleep(2)
            return jsonify(error="IP expulsada"), 403
    # 2) herramienta de ataque por el User-Agent
    ua = request.headers.get("User-Agent", "")
    if SCANNERS.search(ua):
        strike("scanner", f"ua={ua[:40]!r}")
        return jsonify(error="Peticion rechazada"), 403
    # 3) firma de ataque en ruta + query + cuerpo
    crudo = request.path + " " + request.query_string.decode("latin1", "ignore")
    # El cuerpo del login NO se inspecciona: la contrasena va a consulta
    # parametrizada + scrypt (ya es segura) y una clave fuerte lleva simbolos
    # que el WAF/IA confundiria con un ataque. El email se valida aparte.
    if request.path != "/login":
        try:
            crudo += " " + request.get_data(as_text=True)[:8000]
        except Exception:
            pass
    # des-encodar REPETIDO: mata la doble/triple codificacion URL (%2520)
    for _ in range(3):
        d = unquote_plus(crudo)
        if d == crudo:
            break
        crudo = d
    objetivo = normaliza(crudo)                # desarma la ofuscacion
    for nombre, rx in WAF:
        if rx.search(objetivo):
            strike(f"waf_{nombre}", f"patron en {request.path}")
            return jsonify(error="Peticion rechazada por el WAF"), 403
    # 4) Cerebro IA: anomalia sin firma conocida (lo que la regex no ve)
    if MODELO_IA is not None and MODELO_IA.es_anomalo(crudo):
        strike("ia_anomalia", f"path={request.path}")
        return jsonify(error="Peticion rechazada (anomalia detectada por IA)"), 403

# ---- Validacion de entrada ----------------------------------------------
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}$")

# ---- Sesiones (token opaco aleatorio, estado en el SERVIDOR) -------------
# El rol vive en el servidor, no en el cliente: el navegador solo tiene un
# token aleatorio imposible de adivinar. Se emite uno nuevo en cada login
# (evita fijacion de sesion).
SESION_TTL = 3600        # la sesion vive en el almacen (compartida entre workers)

def nueva_sesion(email, rol, csrf):
    token = secrets.token_urlsafe(32)
    ALM.jset(f"ses:{token}", {"email": email, "rol": rol, "csrf": csrf}, ttl=SESION_TTL)
    return token

def sesion_actual():
    token = request.cookies.get("session")
    return ALM.jget(f"ses:{token}") if token else None   # el TTL lo gestiona el almacen

# ---- Cabeceras de seguridad en TODAS las respuestas ---------------------
@app.after_request
def cabeceras(resp):
    if request.path == "/mapa":
        # CSP a medida solo para el panel: permite sus estilos/scripts y Leaflet
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
            "script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
            "img-src 'self' data: https://*.tile.openstreetmap.org; "
            "connect-src 'self'")
    else:
        resp.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
    resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    resp.headers.pop("Server", None)
    return resp

# ---- Rutas --------------------------------------------------------------
@app.route("/")
def home():
    return Response(
        "<!doctype html><meta charset=utf-8><title>La Fortaleza</title>"
        "<h1>🏰 La Fortaleza</h1><p>Web blindada. Intenta entrar.</p>"
        "<form method=post action=/login>"
        "email <input name=email> clave <input name=password type=password>"
        "<button>Entrar</button></form>", mimetype="text/html")

# ---- Limite de conexiones /stream (anti-DoS de recurso) -----------------
# Contador en el almacen: el limite es GLOBAL entre todos los workers.
MAX_STREAMS = 10

@app.route("/stream")
def stream():
    """Conexion larga para medir clock skew: manda un chunk cada 0.2s ~120s.
    Limitada a MAX_STREAMS concurrentes (contador compartido) para no agotar."""
    if ALM.incr("streams") > MAX_STREAMS:
        ALM.decr("streams")
        strike("stream_saturado", f"max={MAX_STREAMS}")
        return jsonify(error="Demasiadas conexiones de streaming"), 503
    def gen():
        try:
            for _ in range(600):
                yield "keepalive\n"
                time.sleep(0.2)
        finally:
            ALM.decr("streams")
    return Response(gen(), mimetype="text/plain")

@app.route("/login", methods=["POST"])
def login():
    ip = _ip()                                     # IP real (coherente tras proxy)
    if rate_limited(ip):
        strike("rate_limit")                       # demasiados intentos -> sospechoso
        return jsonify(error="Demasiados intentos. Espera."), 429

    email = (request.form.get("email") or "").strip()
    password = request.form.get("password") or ""

    if not EMAIL_RE.match(email):                  # validacion: ni intento con basura
        strike("entrada_invalida", f"email={email[:40]!r}")
        return jsonify(error="Datos invalidos"), 400

    # Consulta PARAMETRIZADA: el ' OR 1=1-- es solo texto, no rompe nada.
    row = db().execute("SELECT pw, rol FROM users WHERE email = ?", (email,)).fetchone()

    # Tiempo constante: ejecuta scrypt EXISTA o no el usuario (anti-enumeracion)
    ok = verify_pw(password, row["pw"] if row else DUMMY_HASH)
    if row and ok:
        csrf = secrets.token_urlsafe(16)         # token anti-CSRF ligado a la sesion
        token = nueva_sesion(email, row["rol"], csrf)
        resp = jsonify(ok=True, msg=f"Bienvenido ({row['rol']})", rol=row["rol"], csrf=csrf)
        # Cookie: HttpOnly + SameSite=Strict + Secure (solo HTTPS, en produccion)
        resp.set_cookie("session", token, httponly=True, samesite="Strict",
                        secure=es_https(), max_age=SESION_TTL)
        return resp
    alerta("login_fallido", f"email={email!r}")   # solo log; el freno es el rate-limit
    return jsonify(error="Credenciales incorrectas"), 401

@app.route("/admin")
def admin():
    """Zona protegida: requiere sesion valida Y rol admin (autorizacion en servidor)."""
    s = sesion_actual()
    if not s:
        return jsonify(error="No autenticado"), 401
    if s["rol"] != "admin":
        strike("acceso_denegado", f"email={s['email']} rol={s['rol']} intento=/admin")
        return jsonify(error="Prohibido: requiere rol admin"), 403
    return jsonify(ok=True, panel="ADMIN", email=s["email"],
                   datos="Aqui irian los datos sensibles de la tienda")

@app.route("/logout", methods=["POST"])
def logout():
    s = sesion_actual()
    # Anti-CSRF: exige la cabecera X-CSRF-Token (una web cruzada con un <form>
    # no puede ponerla, y no puede leer el token). Defensa fiable, no depende
    # del navegador como SameSite.
    if not s or not hmac.compare_digest(
            request.headers.get("X-CSRF-Token", ""), s.get("csrf", "")):
        strike("csrf_bloqueado", "path=/logout")
        return jsonify(error="CSRF: token ausente o invalido"), 403
    ALM.delete(f"ses:{request.cookies.get('session')}")
    resp = jsonify(ok=True, msg="Sesion cerrada")
    resp.delete_cookie("session")
    return resp

# ---- Muro de mensajes (sitio donde probar XSS almacenado) ----------------
# Los mensajes viven en el almacen (compartido entre workers, acotado a 50).

@app.route("/muro", methods=["GET", "POST"])
def muro():
    if request.method == "POST":
        autor = (request.form.get("autor") or "anon")[:40]
        msg = (request.form.get("mensaje") or "")[:500]
        ALM.lpush("mensajes", json.dumps([autor, msg]), maxlen=50)
        return jsonify(ok=True)
    # GET: se renderiza ESCAPANDO la salida (html.escape) -> el contenido del
    # usuario se muestra como TEXTO, nunca como HTML/JS ejecutable.
    msgs = [json.loads(x) for x in ALM.lrange("mensajes")]
    filas = "".join(
        f"<li><b>{html.escape(a)}</b>: {html.escape(m)}</li>" for a, m in msgs)
    return Response(
        "<!doctype html><meta charset=utf-8><title>Muro</title>"
        "<h1>Muro de mensajes</h1><ul>" + filas + "</ul>", mimetype="text/html")

# ---- Mapa de ataques: datos (JSON) + panel (HTML) ------------------------
def monitor_permitido():
    # El panel/datos de monitorizacion: solo desde la LAN propia o siendo admin.
    # Asi un atacante remoto no puede leer el estado de la defensa.
    return es_privada(_ip()) or (sesion_actual() or {}).get("rol") == "admin"

@app.route("/api/ataques")
def api_ataques():
    if not monitor_permitido():
        return jsonify(error="Solo admin o red local"), 403
    now = time.time()
    datos = []
    for k in ALM.keys("susp:"):
        ip = k.split("susp:", 1)[1]
        sosp = int(ALM.get(k) or 0)
        evs = [json.loads(x) for x in ALM.lrange(f"ev:{ip}")]   # mas nuevo primero
        ult = evs[0] if evs else None
        g = geo.geolocalizar(ip) or {}
        datos.append({
            "ip": ip,
            "sospecha": sosp,
            "expulsado": bool(ALM.get(f"ban:{ip}")),
            "origen": subred(ip),
            "frontera_cerrada": frontera_cerrada(ip),
            "pais": g.get("pais"),
            "ciudad": g.get("ciudad"),
            "lat": g.get("lat"),
            "lon": g.get("lon"),
            "n_eventos": len(evs),
            "ultimo": ult["motivo"] if ult else None,
            "objetivo": ult.get("path") if ult else None,   # ruta atacada
            "hace_seg": round(now - ult["t"]) if ult else 0,
            "eventos": evs[:8],
        })
    datos.sort(key=lambda d: -d["sospecha"])
    return jsonify(datos)

# ---- Cuadro de ordenes (C2): SOLO ordenes cifradas y firmadas por el llavero -
ORDENES_VALIDAS = {"BAN", "DESBAN", "CERRAR_FRONTERA", "BLOQUEAR_PAIS",
                   "DESBLOQUEAR_PAIS", "REENTRENAR", "ESTADO"}

@app.route("/c2", methods=["POST"])
def c2():
    if agentes is None:
        return jsonify(error="C2 no disponible (falta agentes.py)"), 503
    sobre = request.get_json(silent=True)
    if not isinstance(sobre, dict):
        return jsonify(error="sobre invalido"), 400
    try:
        orden = json.loads(agentes.descifrar(sobre))   # verifica firma del bus; lanza si no cuadra
    except Exception:
        sec.warning(f"SECURITY c2 orden RECHAZADA (firma invalida) ip={_ip()}")
        return jsonify(error="orden rechazada: firma invalida"), 403
    accion = (orden.get("accion") or "").upper()
    arg = orden.get("arg")
    ts = orden.get("ts", 0); nonce = orden.get("nonce", "")
    if abs(time.time() - ts) > 120:                    # anti-replay: caducidad
        return jsonify(error="orden caducada"), 403
    if not nonce or ALM.get(f"c2nonce:{nonce}"):       # anti-replay: nonce unico
        return jsonify(error="nonce repetido o ausente"), 403
    ALM.set(f"c2nonce:{nonce}", "1", ttl=300)
    if accion not in ORDENES_VALIDAS:
        return jsonify(error=f"orden desconocida: {accion}"), 400
    res = ejecutar_orden(accion, arg)
    sec.info(f"SECURITY c2 orden EJECUTADA accion={accion} arg={arg!r}")
    return jsonify(ok=True, accion=accion, resultado=res)

def ejecutar_orden(accion, arg):
    global MODELO_IA
    if accion == "ESTADO":
        return {"baneados": len(ALM.keys("ban:")), "fronteras": len(ALM.keys("front:")),
                "paises_bloqueados": sorted(PAISES_BLOQUEADOS)}
    if accion == "BAN" and arg:
        ALM.set(f"ban:{arg}", "1", ttl=BAN_SEG); return f"{arg} baneado {BAN_SEG}s"
    if accion == "DESBAN" and arg:
        ALM.delete(f"ban:{arg}"); return f"{arg} desbaneado"
    if accion == "CERRAR_FRONTERA" and arg:
        f = ALM.jget(f"front:{arg}") or {"subred": arg, "ips": [], "expulsiones": 0, "desde": time.time()}
        f.update(bloqueada=True, hasta=time.time() + FRONTERA_SEG)
        ALM.jset(f"front:{arg}", f, ttl=FRONTERA_SEG); return f"frontera {arg} cerrada"
    if accion == "BLOQUEAR_PAIS" and arg:
        PAISES_BLOQUEADOS.add(arg.upper()); return f"pais {arg.upper()} bloqueado"
    if accion == "DESBLOQUEAR_PAIS" and arg:
        PAISES_BLOQUEADOS.discard(arg.upper()); return f"pais {arg.upper()} desbloqueado"
    if accion == "REENTRENAR":
        try:
            import cerebro_ia
            cerebro_ia.entrenar(); MODELO_IA = cerebro_ia.cargar(); return "IA reentrenada"
        except Exception as e:
            return f"no se pudo reentrenar: {e}"
    return "sin efecto (falta argumento)"

@app.route("/mapa")
def mapa():
    if not monitor_permitido():
        return Response("<!doctype html><meta charset=utf-8><title>Mapa</title>"
                        "<p style='font-family:sans-serif'>Inicia sesion como "
                        "<b>administrador</b> para ver el panel de ataques.</p>",
                        mimetype="text/html", status=403)
    ruta = os.path.join(APP_DIR, "dashboard.html")
    try:
        with open(ruta, encoding="utf-8") as fh:
            return Response(fh.read(), mimetype="text/html")
    except FileNotFoundError:
        return jsonify(error="dashboard.html no encontrado"), 404

# ---- TRAMPA (Capa 4): cebos que nadie legitimo toca jamas ----------------
TRAMPAS = ["/.env", "/wp-login.php", "/admin.php", "/backup.sql",
           "/phpmyadmin", "/.git/config", "/config.php.bak"]

@app.route("/<path:ruta>")
def honeytoken(ruta):
    p = "/" + ruta
    if p in TRAMPAS:
        strike("honeytoken", f"cebo={p}")          # tocar esto = intruso 100% seguro (suma strike)
        return jsonify(error="Not found"), 404      # le respondemos normal, pero ya esta marcado
    return jsonify(error="Not found"), 404

init_db()              # tambien bajo gunicorn (que no ejecuta el bloque __main__)
print(f"[Fortaleza] almacen={BACKEND}  proxies={PROXIES_CONFIANZA or 'ninguno'}")

if __name__ == "__main__":
    # BIND_HOST=0.0.0.0 para que sea accesible desde el exterior (otras maquinas)
    host = os.environ.get("BIND_HOST", "127.0.0.1")
    app.run(host=host, port=8000, threaded=True)
