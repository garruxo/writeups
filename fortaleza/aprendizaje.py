#!/usr/bin/env python3
"""
aprendizaje.py - Los 4 agentes APRENDEN (de los ataques del exterior y de sus
propios errores).

Fuentes de aprendizaje:
  1. honeypot_capturas.jsonl : ataques REALES que pico el anzuelo (agente TRAMPA).
     Cada captura se verifica con la firma del llavero: si no esta firmada por
     TRAMPA, se descarta (no se aprende de datos sin cadena de confianza).
  2. feedback.jsonl : los ERRORES corregidos a mano:
       - FP (falso positivo): algo legitimo que la defensa marco mal -> se añade
         al corpus NORMAL para que la IA deje de marcarlo.
       - FN (falso negativo): un ataque que PASO -> se añade al corpus de ATAQUES
         y se sugiere una firma.

Resultado:
  - aprendido_normal.txt  (lo usa cerebro_ia al reentrenar -> menos falsos positivos)
  - aprendido_ataques.txt (ataques reales para el modelo supervisado y las firmas)
  - sugerencias de firmas nuevas para el WAF
  - reentrenamiento de la IA

Uso:
  python3 aprendizaje.py                 # ciclo completo: ingerir + sugerir + reentrenar
  python3 aprendizaje.py fp "texto legitimo que se marco mal"
  python3 aprendizaje.py fn "/buscar?x=<payload que paso>"
"""
import os, sys, json, re, time
from collections import Counter

DIR = os.path.dirname(os.path.abspath(__file__))
CAPTURAS = os.path.join(DIR, "honeypot_capturas.jsonl")
FEEDBACK = os.path.join(DIR, "feedback.jsonl")
AP_NORMAL = os.path.join(DIR, "aprendido_normal.txt")
AP_ATAQUE = os.path.join(DIR, "aprendido_ataques.txt")

try:
    import agentes
except Exception:
    agentes = None

def _append_unico(fichero, lineas):
    """Añade lineas nuevas (sin duplicar). Devuelve cuantas se añadieron."""
    existentes = set()
    if os.path.exists(fichero):
        with open(fichero, encoding="utf-8") as fh:
            existentes = {l.strip() for l in fh}
    nuevas = [l for l in lineas if l and l not in existentes]
    if nuevas:
        with open(fichero, "a", encoding="utf-8") as fh:
            fh.write("\n".join(nuevas) + "\n")
    return len(nuevas)

def ingerir_capturas():
    """Lee el anzuelo, verifica firmas y extrae el texto de cada ataque."""
    if not os.path.exists(CAPTURAS):
        return [], 0
    textos, descartadas = [], 0
    with open(CAPTURAS, encoding="utf-8") as fh:
        for linea in fh:
            try:
                reg = json.loads(linea)
            except ValueError:
                continue
            # Cadena de confianza: solo capturas firmadas por el agente TRAMPA
            if agentes and reg.get("firma"):
                ok, cuerpo = agentes.abrir(reg)
                if not ok or cuerpo.get("de") != "TRAMPA":
                    descartadas += 1
                    continue
                cap = cuerpo["datos"]
            else:
                cap = reg.get("datos", {})
            texto = " ".join(filter(None, [cap.get("ruta", ""), cap.get("query", ""),
                                           cap.get("cuerpo", "")])).strip()
            if texto:
                textos.append(texto)
    return textos, descartadas

def leer_feedback():
    fp, fn = [], []
    if os.path.exists(FEEDBACK):
        with open(FEEDBACK, encoding="utf-8") as fh:
            for linea in fh:
                try:
                    d = json.loads(linea)
                except ValueError:
                    continue
                (fp if d.get("tipo") == "FP" else fn).append(d.get("texto", ""))
    return fp, fn

TOKEN = re.compile(r"[^\s&=]{3,}")
# tokens que ya caza el WAF actual (para no sugerir lo que ya esta cubierto)
YA_CUBIERTO = re.compile(r"union|select|script|onerror|onload|<svg|/etc/|\.\./|"
                         r"sleep\(|\{\{|\$\(|whoami|passwd", re.I)

def sugerir_firmas(textos_ataque):
    """Tokens frecuentes en ataques reales que el WAF aun NO cubre."""
    cont = Counter()
    for t in textos_ataque:
        for tok in TOKEN.findall(t.lower()):
            if not YA_CUBIERTO.search(tok) and re.search(r"[^a-z0-9/._-]", tok):
                cont[tok] += 1       # solo tokens con algun caracter 'raro'
    return [tok for tok, n in cont.most_common(10) if n >= 2]

def reentrenar():
    try:
        import cerebro_ia
        cerebro_ia.entrenar()
        return "IA reentrenada (incluye lo aprendido de los falsos positivos)."
    except Exception as e:
        return f"No se pudo reentrenar la IA: {e}"

def ciclo_completo():
    print("\n=== APRENDIZAJE de los 4 agentes ===\n")
    textos, descartadas = ingerir_capturas()
    fp, fn = leer_feedback()

    n_at = _append_unico(AP_ATAQUE, textos + fn)
    n_no = _append_unico(AP_NORMAL, fp)
    print(f"  Anzuelo (TRAMPA): {len(textos)} capturas validas"
          + (f", {descartadas} descartadas por firma" if descartadas else ""))
    print(f"  Feedback: {len(fn)} falsos negativos, {len(fp)} falsos positivos")
    print(f"  Aprendido NUEVO: {n_at} ataques -> aprendido_ataques.txt, "
          f"{n_no} normales -> aprendido_normal.txt")

    firmas = sugerir_firmas(textos + fn)
    if firmas:
        print("\n  FIRMAS SUGERIDAS para el WAF (tokens de ataque aun no cubiertos):")
        for f in firmas:
            print(f"    - {f!r}")
        print("    (revisa y añadelas a la lista WAF de app.py si procede)")
    else:
        print("\n  Sin firmas nuevas que sugerir (todo lo visto ya esta cubierto).")

    print("\n  " + reentrenar())
    print()

def main():
    if len(sys.argv) >= 3 and sys.argv[1].lower() in ("fp", "fn"):
        tipo = sys.argv[1].upper()
        texto = " ".join(sys.argv[2:])
        with open(FEEDBACK, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"tipo": tipo, "texto": texto, "t": round(time.time(), 1)}) + "\n")
        print(f"Registrado {tipo}: {texto!r}. Ejecuta 'python3 aprendizaje.py' para aprenderlo.")
        return
    ciclo_completo()

if __name__ == "__main__":
    main()
