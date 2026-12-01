"""
Análisis del documento notificado: archivo del PDF, tipo de acto, término,
urgencia por palabras clave y resumen opcional con IA gratuita (Gemini).
"""
import os
import re
import time
from collections import Counter
import unicodedata

import pymupdf as fitz
import requests

# ---------------------------------------------------------------- Archivo de PDFs

def _directorio_archivo() -> str:
    d = os.getenv("ARCHIVO_DIR")
    if not d:
        db_path = os.getenv("DB_PATH")
        base = os.path.dirname(db_path) if db_path else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        d = os.path.join(base, "archivo_pdfs")
    os.makedirs(d, exist_ok=True)
    return d


def archivar_pdf(id_notificacion: int, url: str, contenido: bytes) -> str:
    nombre = re.sub(r"[^A-Za-z0-9._-]+", "_", url.split("/")[-1].split("?")[0])[:120] or "documento.pdf"
    if not nombre.lower().endswith(".pdf"):
        nombre += ".pdf"
    ruta = os.path.join(_directorio_archivo(), f"{id_notificacion}_{nombre}")
    with open(ruta, "wb") as f:
        f.write(contenido)
    return ruta


# ---------------------------------------------------------------- Texto

def normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFD", texto or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", t.lower())


def extraer_texto_pdf(contenido: bytes, max_paginas: int = 15) -> str:
    try:
        doc = fitz.open(stream=contenido, filetype="pdf")
        partes = [doc[i].get_text() for i in range(min(len(doc), max_paginas))]
        doc.close()
        return "\n".join(partes)
    except Exception:
        return ""


def fragmento_de_placa(texto: str, placa: str, ventana: int = 1500) -> str:
    """En boletines generales (muchas placas), quedarse solo con el texto cercano a la placa."""
    t_up = texto.upper()
    p = placa.strip().upper()
    trozos, i = [], t_up.find(p)
    while i != -1 and len(trozos) < 5:
        trozos.append(texto[max(0, i - ventana): i + ventana])
        i = t_up.find(p, i + len(p))
    return "\n...\n".join(trozos)


# ---------------------------------------------------------------- Clasificación

PALABRAS_ALTA = [
    ("caducidad", "caducidad"), ("multa", "multa"), ("sancion", "sanción"), ("so pena", "so pena"),
    ("desistimiento", "desistimiento"), ("rechaz", "rechazo"), ("terminacion", "terminación"),
    ("mandamiento de pago", "mandamiento de pago"), ("cobro coactivo", "cobro coactivo"),
    ("amparo administrativo", "amparo administrativo"), ("suspension", "suspensión"),
    ("cancelacion", "cancelación"), ("revoca", "revocatoria"),
]
PALABRAS_MEDIA = [
    ("requiere", "requerimiento"), ("requerir", "requerimiento"), ("requerimiento", "requerimiento"),
    ("termino de", "término"), ("plazo", "plazo"), ("traslado", "traslado"), ("allegar", "allegar documentos"),
    ("pagar", "pago"), ("presentar", "presentar"),
]


def detectar_tipo_acto(texto_norm: str, url: str) -> str:
    nombre = url.split("/")[-1].upper()
    # 1. El nombre del archivo de la ANM ya lo dice (AUTO-PARB-0725-MASIVO_2026.pdf, RES-...)
    if re.match(r"(AUTO|AUT)[-_ ]", nombre):
        return "Auto"
    if re.match(r"(RES|RESOLUCION)[-_ ]", nombre):
        return "Resolución"
    # 2. El título del acto ("AUTO PARB No. 0725", "RESOLUCIÓN VSC No. 123"): gana el que aparece primero.
    #    Antes bastaba con que el texto citara "la Resolución No. 206" en los considerandos para
    #    clasificar un auto como resolución.
    inicio = texto_norm[:800]
    titulo = re.search(r"\b(auto|resolucion)\b[\w .-]{0,20}?\bno\b\.?\s*\d", inicio)
    if titulo:
        return "Auto" if titulo.group(1) == "auto" else "Resolución"
    if "resolucion" in inicio:
        return "Resolución"
    if re.search(r"\bauto\b", inicio):
        return "Auto"
    if nombre.startswith("RES") or "RESOLUCION" in nombre:
        return "Resolución"
    if nombre.startswith("AUT"):
        return "Auto"
    if "BOLETIN" in nombre or "AVISO" in nombre:
        return "Aviso"
    return None


def detectar_termino(texto_norm: str):
    m = re.search(r"(?:termino|plazo)[^.;]{0,50}?\((\d{1,3})\)\s*dias", texto_norm)
    if not m:
        m = re.search(r"(?:termino|plazo)\s+(?:perentorio\s+)?de\s+(\d{1,3})\s+dias", texto_norm)
    if m:
        n = int(m.group(1))
        if 0 < n <= 365:
            return n
    return None


def clasificar_urgencia(texto_norm: str, fuente: str = "avisos", tipo_notificacion: str = None):
    if fuente == "coactivo":
        return "alta", "cobro coactivo"
    if tipo_notificacion and "liberaci" in tipo_notificacion.lower():
        return "baja", "liberación de área"
    if len(texto_norm.strip()) < 80:
        return "revisar", "PDF sin texto (posiblemente escaneado)"
    altas = sorted({etq for clave, etq in PALABRAS_ALTA if clave in texto_norm})
    if altas:
        return "alta", ", ".join(altas)
    medias = sorted({etq for clave, etq in PALABRAS_MEDIA if clave in texto_norm})
    if medias:
        return "media", ", ".join(medias)
    return "baja", "sin palabras de riesgo"


# ---------------------------------------------------------------- Resumen con IA gratuita (opcional)

_ultimo_llamado_ia = [0.0]


MODELO_PRINCIPAL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
# Si el principal está saturado o sin cupo, se prueban estos (también tienen capa gratuita)
MODELOS_RESPALDO = [m.strip() for m in os.getenv("GEMINI_MODELOS_RESPALDO", "gemini-3.1-flash-lite,gemini-3.6-flash").split(",") if m.strip()]
ESPERAS_REINTENTO = [3, 8]  # segundos entre reintentos cuando el modelo está saturado (503/500)


def _llamar_gemini(modelo: str, clave: str, prompt: str):
    """Una llamada a un modelo. Devuelve (resumen, codigo_http, detalle)."""
    espera = 4.5 - (time.time() - _ultimo_llamado_ia[0])  # respetar el límite por minuto
    if espera > 0:
        time.sleep(espera)
    _ultimo_llamado_ia[0] = time.time()
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
        headers={"x-goog-api-key": clave, "content-type": "application/json"},
        json={"contents": [{"parts": [{"text": prompt}]}],
              "generationConfig": {"temperature": 0.2, "maxOutputTokens": 200}},
        timeout=30,
    )
    if r.status_code != 200:
        return None, r.status_code, r.text[:300]
    candidatos = r.json().get("candidates") or []
    if not candidatos:
        return None, 200, "Gemini no devolvió respuesta (posible bloqueo de contenido)."
    partes = candidatos[0].get("content", {}).get("parts", [])
    texto = " ".join(p.get("text", "") for p in partes).strip()
    return (texto or None), 200, ("" if texto else "Respuesta vacía.")


def generar_resumen_ia(texto: str):
    """
    Llama a la capa gratuita de Google Gemini. Devuelve (resumen, error).
    Si el modelo está saturado (503/500) reintenta; si sigue saturado, sin cupo (429)
    o no existe (404), prueba los modelos de respaldo.
    Nota: en la capa gratuita Google puede usar los textos para mejorar sus
    productos; los actos de la ANM ya son públicos.
    """
    clave = os.getenv("GEMINI_API_KEY")
    if not clave:
        return None, "No está configurada la variable GEMINI_API_KEY."
    if len((texto or "").strip()) < 80:
        return None, "El PDF no tiene texto legible (posiblemente es un documento escaneado)."

    prompt = (
        "Eres asistente de un ingeniero de minas en Colombia. Resume en máximo 2 frases, en español, "
        "este acto administrativo de la Agencia Nacional de Minería: qué decide o qué le exigen al titular, "
        "y el plazo si lo menciona. Sin introducciones.\n\n" + texto[:12000]
    )
    intentos = []
    for modelo in dict.fromkeys([MODELO_PRINCIPAL] + MODELOS_RESPALDO):
        for n_intento in range(len(ESPERAS_REINTENTO) + 1):
            try:
                resumen, codigo, detalle = _llamar_gemini(modelo, clave, prompt)
            except Exception as e:
                resumen, codigo, detalle = None, 0, str(e)
            if resumen:
                if intentos:
                    print(f"    [IA] Resumen generado con {modelo} tras: {'; '.join(intentos)}")
                return resumen, None
            intentos.append(f"{modelo} → {codigo or 'sin conexión'}")
            print(f"    [IA] {modelo} respondió {codigo}: {detalle[:200]}")
            if codigo in (400, 401, 403):  # clave inválida o sin permiso: no sirve reintentar
                return None, f"Gemini rechazó la clave (HTTP {codigo}). Revise GEMINI_API_KEY. Detalle: {detalle}"
            if codigo in (500, 503, 0) and n_intento < len(ESPERAS_REINTENTO):
                time.sleep(ESPERAS_REINTENTO[n_intento])  # saturado: esperar y reintentar el mismo modelo
                continue
            break  # 404, 429, 200 vacío o saturación persistente: pasar al siguiente modelo

    codigos = ", ".join(f"{k} (x{v})" if v > 1 else k for k, v in dict(Counter(intentos)).items())
    if all(" 503" in x or " 500" in x for x in intentos):
        motivo = "Los modelos gratuitos de Gemini están saturados en este momento. Intente de nuevo en unos minutos."
    elif any(" 429" in x for x in intentos):
        motivo = "Se agotó el cupo gratuito de Gemini por ahora. Intente más tarde."
    else:
        motivo = "Gemini no pudo generar el resumen."
    return None, f"{motivo} (Intentos: {codigos})"


def resumir_con_ia(texto: str):
    """Versión silenciosa para el barrido: devuelve el resumen o None (nunca detiene el proceso)."""
    if not os.getenv("GEMINI_API_KEY"):
        return None
    resumen, _ = generar_resumen_ia(texto)
    return resumen
