#!/usr/bin/env python3
"""
agentes.py - Identidad criptografica de los 4 agentes de La Fortaleza y su
canal de comunicacion blindado.

Cada agente (MURO, OJOS, LAPA, TRAMPA) tiene un "codigo binario unico": una
clave aleatoria de 32 bytes (secrets.token_bytes) generada una vez y guardada
en 'agentes.keys' (permisos 600). Con esa clave:

  - FIRMA sus mensajes con HMAC-SHA256  -> autenticidad e integridad.
  - VERIFICA los de los demas (comparten el llavero, asi se reconocen entre si).

Un mensaje sin firma valida de un agente conocido se RECHAZA: un extraño sin el
llavero no puede firmar ni falsificar un mensaje interno. Eso es, de verdad,
"blindar la comunicacion a solo entre ellos".

Para el CUADRO DE ORDENES se añade cifrado real: si esta 'cryptography', las
ordenes se cifran con Fernet (AES-128-CBC + HMAC) usando una clave derivada del
llavero; sin esa libreria, la orden va al menos FIRMADA (que es la proteccion
que impide falsificarla; el cifrado solo añade confidencialidad).
"""
import os, json, time, hmac, hashlib, secrets, base64

DIR = os.path.dirname(os.path.abspath(__file__))
LLAVERO = os.path.join(DIR, "agentes.keys")

AGENTES = ("MURO", "OJOS", "LAPA", "TRAMPA")
# Rol de cada agente (las 4 capas de la Fortaleza)
ROLES = {
    "MURO":   "Capa 1 · web blindada (hardening, rate-limit, sesiones)",
    "OJOS":   "Capa 2 · WAF + IA (inspecciona y caza)",
    "LAPA":   "Capa 3 · auto-baneo y expediente del intruso",
    "TRAMPA": "Capa 4 · honeytoken y honeypot (cebos)",
}

# ---- Llavero: 'codigo binario unico' por agente ----------------------------
def _cargar_o_crear():
    if os.path.exists(LLAVERO):
        with open(LLAVERO) as fh:
            d = json.load(fh)
        if all(a in d for a in AGENTES):
            return {a: bytes.fromhex(d[a]) for a in AGENTES}
    # Primer arranque: genera una clave aleatoria de 32 bytes por agente
    claves = {a: secrets.token_bytes(32) for a in AGENTES}
    with open(LLAVERO, "w") as fh:
        json.dump({a: claves[a].hex() for a in AGENTES}, fh)
    try:
        os.chmod(LLAVERO, 0o600)       # solo el dueño puede leer el llavero
    except OSError:
        pass
    return claves

_CLAVES = _cargar_o_crear()

def codigo_binario(agente):
    """Huella corta (no la clave) para mostrar en el panel: identifica al agente."""
    return hashlib.sha256(_CLAVES[agente]).hexdigest()[:16]

# ---- Firma / verificacion (autenticidad entre agentes) ---------------------
def firmar(agente, mensaje: bytes) -> str:
    if agente not in _CLAVES:
        raise ValueError(f"agente desconocido: {agente}")
    return hmac.new(_CLAVES[agente], mensaje, hashlib.sha256).hexdigest()

def verificar(agente, mensaje: bytes, firma: str) -> bool:
    if agente not in _CLAVES:
        return False
    esperada = hmac.new(_CLAVES[agente], mensaje, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperada, firma or "")   # tiempo constante

# ---- Sobre de mensaje entre agentes ----------------------------------------
def empaquetar(de, para, tipo, datos):
    """Crea un mensaje firmado de 'de' -> 'para'. Devuelve dict serializable."""
    cuerpo = {"de": de, "para": para, "tipo": tipo, "datos": datos,
              "ts": round(time.time(), 3), "nonce": secrets.token_hex(8)}
    crudo = json.dumps(cuerpo, sort_keys=True, separators=(",", ":")).encode()
    cuerpo["firma"] = firmar(de, crudo)
    return cuerpo

def abrir(mensaje):
    """Verifica la firma del emisor. Devuelve (ok, cuerpo_sin_firma)."""
    if not isinstance(mensaje, dict) or "firma" not in mensaje:
        return False, None
    firma = mensaje.get("firma")
    cuerpo = {k: v for k, v in mensaje.items() if k != "firma"}
    crudo = json.dumps(cuerpo, sort_keys=True, separators=(",", ":")).encode()
    return verificar(cuerpo.get("de"), crudo, firma), cuerpo

# ---- Cifrado del canal de ordenes (confidencialidad) -----------------------
def _clave_bus():
    """Deriva una clave de bus a partir del llavero completo: solo quien tiene
    las 4 claves (los agentes) puede derivarla."""
    material = b"".join(_CLAVES[a] for a in AGENTES)
    bruto = hashlib.sha256(b"fortaleza-bus-v1" + material).digest()
    return base64.urlsafe_b64encode(bruto)      # 32 bytes -> clave Fernet

def cifrado_disponible():
    try:
        import cryptography  # noqa
        return True
    except ImportError:
        return False

def cifrar(datos: bytes) -> dict:
    """Cifra (si hay cryptography) y SIEMPRE firma. Devuelve un sobre."""
    if cifrado_disponible():
        from cryptography.fernet import Fernet
        blob = Fernet(_clave_bus()).encrypt(datos)
        modo, carga = "fernet", blob.decode()
    else:
        modo, carga = "claro", base64.b64encode(datos).decode()
    firma = hmac.new(_clave_bus(), carga.encode(), hashlib.sha256).hexdigest()
    return {"modo": modo, "carga": carga, "firma": firma}

def descifrar(sobre: dict) -> bytes:
    """Verifica la firma del bus y descifra. Lanza si la firma no cuadra."""
    firma_ok = hmac.compare_digest(
        hmac.new(_clave_bus(), (sobre.get("carga") or "").encode(),
                 hashlib.sha256).hexdigest(),
        sobre.get("firma") or "")
    if not firma_ok:
        raise ValueError("firma del bus invalida: orden rechazada")
    if sobre["modo"] == "fernet":
        from cryptography.fernet import Fernet
        return Fernet(_clave_bus()).decrypt(sobre["carga"].encode())
    return base64.b64decode(sobre["carga"])

if __name__ == "__main__":
    print("Agentes de La Fortaleza y su codigo binario unico (huella):\n")
    for a in AGENTES:
        print(f"  {a:<7} {codigo_binario(a)}  {ROLES[a]}")
    print(f"\n  Cifrado de ordenes: {'Fernet/AES (real)' if cifrado_disponible() else 'solo firma (instala cryptography para cifrar)'}")
    print(f"  Llavero: {LLAVERO} (permisos 600)")
