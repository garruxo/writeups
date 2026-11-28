#!/usr/bin/env python3
"""
cuadro_ordenes.py - CUADRO DE ORDENES (C2) de La Fortaleza.

Cuando TU emites una orden, se EMPAQUETA en JSON, se CIFRA (Fernet/AES si esta
cryptography) y se FIRMA con el codigo binario unico del llavero de los agentes.
Solo la Fortaleza, que tiene ese mismo llavero, puede descifrarla y verificarla.
Un extraño que mande una orden al /c2 sin el llavero es RECHAZADO.

Uso:
  python3 cuadro_ordenes.py ESTADO
  python3 cuadro_ordenes.py BAN 185.220.101.4
  python3 cuadro_ordenes.py DESBAN 185.220.101.4
  python3 cuadro_ordenes.py CERRAR_FRONTERA 103.21.44.0/24
  python3 cuadro_ordenes.py BLOQUEAR_PAIS RU
  python3 cuadro_ordenes.py REENTRENAR
  python3 cuadro_ordenes.py --demo      # muestra el cifrado y que una orden falsa se rechaza
"""
import sys, json, time, secrets, urllib.request, urllib.error
import agentes

URL = "http://localhost:8000/c2"

def enviar(sobre):
    req = urllib.request.Request(URL, data=json.dumps(sobre).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(req, timeout=10).read().decode()
    except urllib.error.HTTPError as e:
        return f"[{e.code}] " + e.read().decode()
    except Exception as e:
        return f"error de conexion: {e} (¿esta arrancada la Fortaleza?)"

def emitir(accion, arg=None):
    orden = {"accion": accion, "arg": arg, "ts": time.time(), "nonce": secrets.token_hex(8)}
    sobre = agentes.cifrar(json.dumps(orden).encode())    # cifra + firma con el llavero
    return sobre, enviar(sobre)

def demo():
    print("\n=== CUADRO DE ORDENES · demostracion de blindaje ===\n")
    print("Agentes y su codigo binario unico (huella):")
    for a in agentes.AGENTES:
        print(f"  {a:<7} {agentes.codigo_binario(a)}  {agentes.ROLES[a]}")
    print(f"\nCifrado: {'Fernet/AES real' if agentes.cifrado_disponible() else 'solo firma (sin cryptography)'}\n")

    print("[1] Emito una orden legitima: BLOQUEAR_PAIS RU")
    sobre, resp = emitir("BLOQUEAR_PAIS", "RU")
    print("    Orden cifrada que viaja por el canal (ilegible sin el llavero):")
    print("      " + json.dumps(sobre)[:110] + "...")
    print("    Respuesta de la Fortaleza:", resp, "\n")

    print("[2] Un ATACANTE intenta colar una orden FALSA (sin el llavero):")
    falsa = {"modo": "fernet" if agentes.cifrado_disponible() else "claro",
             "carga": "ordenPirata", "firma": "00"*32}
    print("    Respuesta de la Fortaleza:", enviar(falsa))
    print("\n  -> La orden legitima se ejecuta; la falsa se RECHAZA por firma invalida.\n")

def main():
    if len(sys.argv) < 2:
        print(__doc__); return
    if sys.argv[1] == "--demo":
        demo(); return
    accion = sys.argv[1].upper()
    arg = sys.argv[2] if len(sys.argv) > 2 else None
    _, resp = emitir(accion, arg)
    print(resp)

if __name__ == "__main__":
    main()
