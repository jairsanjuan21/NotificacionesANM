import os
import re
import threading
import traceback
from datetime import datetime

import pymupdf as fitz
import requests
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session

from database.database import SessionLocal
from database.models import Cliente, Notificacion, Ejecucion
from mailer.dispatcher import enviar_alertas_pendientes, enviar_alerta_sistema
from servicios.analizador import normalizar
from servicios.plazos import normalizar_fecha_iso, parsear_fecha
from servicios.procesamiento import procesar_notificacion

REGIONALES_ANM = [
    'bogota', 'bucaramanga', 'cartagena', 'valledupar',
    'ibague', 'pasto', 'cali', 'cucuta',
    'manizales', 'medellin', 'nobsa', 'quibdo'
]

URL_BASE = "https://www.anm.gov.co/notificaciones-por-avisos"
URL_COACTIVO = "https://www.anm.gov.co/avisos-cobro-coactivo"
# Notificaciones publicadas antes de esta fecha se guardan, pero NO se envían por correo
# (evita alertas de actos antiguos ya resueltos, por ejemplo al agregar una placa nueva).
FECHA_MINIMA_ALERTAS = os.getenv("FECHA_MINIMA_ALERTAS", "2025-06-01")
FUENTE_COACTIVO_ACTIVA = os.getenv("FUENTE_COACTIVO", "true").lower() in ("1", "true", "si", "sí")

# Evita dos barridos al mismo tiempo (cron + botón manual), que duplicarían registros
LOCK_BARRIDO = threading.Lock()


class BarridoEnCurso(Exception):
    pass


# ======================================================================= Utilidades HTML

def _texto(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def leer_tablas(soup):
    """Convierte cada fila de cada tabla en dict {encabezado_normalizado: celda}."""
    filas = []
    for tabla in soup.find_all("table"):
        encabezados = [normalizar(_texto(th)) for th in tabla.find_all("th")]
        cuerpo = tabla.find("tbody") or tabla
        for tr in cuerpo.find_all("tr"):
            celdas = tr.find_all("td")
            if not celdas:
                continue
            fila = {"_tr": tr}
            for i, td in enumerate(celdas):
                clave = encabezados[i] if i < len(encabezados) else f"col{i}"
                fila[clave] = td
            filas.append(fila)
    return filas


def _celda(fila: dict, *claves):
    """Busca la celda cuyo encabezado contenga alguna de las claves."""
    for k, v in fila.items():
        if k.startswith("_"):
            continue
        if any(c in k for c in claves):
            return v
    return None


def _solo_alnum(t: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (t or "").upper())


def descubrir_formulario(html: str) -> dict:
    """
    Encuentra los nombres reales de los campos de un formulario de filtros de Drupal
    leyendo sus etiquetas (así no hay que adivinar los nombres de los campos).
    """
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id=re.compile("views-exposed-form")) or soup.find("form", attrs={"method": re.compile("get", re.I)})
    if not form:
        return {}
    campos = {}
    for label in form.find_all("label"):
        destino = label.get("for")
        entrada = form.find(id=destino) if destino else None
        if entrada and entrada.get("name"):
            campos[normalizar(_texto(label))] = entrada["name"]
    return campos


# ======================================================================= PDF: enlace exacto de la placa
#
# Cada estado/aviso de la ANM es una tabla: una fila por acto, con la(s) placa(s) en la columna
# "Expediente" y el enlace al acto en la última columna. Hay dos formas de fila:
#   - Normal: una placa y su enlace en la misma línea.
#   - Masiva (titular "VARIOS"): un solo enlace (ej. AUTO-PARB-0725-MASIVO_2026.pdf) y una lista de
#     cientos de placas que sigue por varias páginas. Las placas de las páginas siguientes no tienen
#     ningún enlace al lado: el enlace de su acto es el de la fila que empezó antes.

_TOKEN_PLACA = re.compile(r"^[A-Z0-9]+(-[A-Z0-9]+)*[.,;]?$")


def _es_enlace_de_acto(uri: str) -> bool:
    u = (uri or "").lower()
    return bool(u) and not u.startswith("mailto:") and ".pdf" in u


def _contiene_placa(texto: str, placa: str) -> bool:
    """La placa como código completo: '13922' no debe coincidir dentro de '139220'."""
    return re.search(rf"(?<![A-Z0-9]){re.escape(placa)}(?![A-Z0-9])", (texto or "").upper()) is not None


def _palabras_repetidas(doc_pdf) -> set:
    """Encabezados y pies de página: la misma palabra en la misma altura en varias páginas."""
    conteo = {}
    for pagina in doc_pdf:
        for clave in {(round(w[1]), w[4]) for w in pagina.get_text("words")}:
            conteo[clave] = conteo.get(clave, 0) + 1
    return {k for k, v in conteo.items() if v >= 2} if len(doc_pdf) > 1 else set()


def _es_texto_de_fila(w, limite_x: float, repetidas: set) -> bool:
    """Palabra de las columnas a la izquierda de la lista de placas (ej. 'CONTRATO DE CONCESIÓN')."""
    return w[2] < limite_x and (round(w[1]), w[4]) not in repetidas and not (
        _TOKEN_PLACA.match(w[4].upper()) and re.search(r"\d", w[4]))


def _enlace_de_fila_que_continua(doc_pdf, pagina_placa: int, rect_placa, repetidas: set):
    """
    Placa sin enlace en su línea: busca el último enlace de acto ANTERIOR (en orden de lectura) y lo
    acepta solo si entre ese enlace y la placa no empieza otra fila de la tabla.
    """
    limite_x = rect_placa.x0 - 2
    candidato = None
    for num in range(pagina_placa, -1, -1):
        enlaces = [l for l in doc_pdf[num].get_links() if _es_enlace_de_acto(l.get("uri")) and l.get("from")]
        if num == pagina_placa:
            enlaces = [l for l in enlaces if l["from"].y0 < rect_placa.y0]
        if enlaces:
            candidato = (num, max(enlaces, key=lambda l: l["from"].y0))
            break
    if candidato is None:
        return None
    num_enlace, enlace = candidato

    # Texto propio de la fila del enlace (la modalidad puede ocupar varias líneas, ej. "CONTRATO DE / CONCESIÓN")
    palabras = sorted((w for w in doc_pdf[num_enlace].get_text("words") if _es_texto_de_fila(w, limite_x, repetidas)),
                      key=lambda w: w[1])
    fondo_fila = enlace["from"].y1
    for w in palabras:
        if w[1] < enlace["from"].y0 - 6:
            continue
        if w[1] - fondo_fila > 6:
            break
        fondo_fila = max(fondo_fila, w[3])

    # Si entre el enlace y la placa aparece texto de otra fila, la placa no pertenece a ese enlace
    for num in range(num_enlace, pagina_placa + 1):
        for w in doc_pdf[num].get_text("words"):
            if not _es_texto_de_fila(w, limite_x, repetidas):
                continue
            if num == num_enlace and w[1] <= fondo_fila:
                continue
            if num == pagina_placa and w[1] >= rect_placa.y0:
                continue
            return None
    return enlace.get("uri", "").strip()


def extraer_enlaces_de_placa_en_pdf(doc_pdf, placa: str) -> set:
    """
    Extrae únicamente el enlace del acto que corresponde a la placa:
    1. Si la URL contiene el código de la placa directamente, lo agrega.
    2. Si no (ej. Bogotá AUT-210-7585), toma el enlace alineado con la línea de la placa.
    3. Si la línea no tiene enlace (fila masiva que sigue en otras páginas), toma el enlace con
       que empezó esa fila.
    """
    enlaces_encontrados = set()
    placa_limpia = placa.strip().upper()
    repetidas = None

    for pagina in doc_pdf:
        if not _contiene_placa(pagina.get_text(), placa_limpia):
            continue

        enlaces_validos = []
        match_por_url = False
        for link in pagina.get_links():
            uri = link.get("uri", "").strip()
            if not uri or uri.startswith("mailto:"):
                continue
            enlaces_validos.append(link)
            if _contiene_placa(uri.replace("%20", " "), placa_limpia):
                enlaces_encontrados.add(uri)
                match_por_url = True
        if match_por_url:
            continue

        for r_txt in pagina.search_for(placa_limpia):
            # Descartar coincidencias parciales (la placa dentro de un código más largo)
            if not _contiene_placa(pagina.get_textbox(r_txt + (-4, -1, 4, 1)), placa_limpia):
                continue
            centro_y_placa = (r_txt.y0 + r_txt.y1) / 2.0
            mejor_uri, menor_distancia_y = None, 9999.0
            for link in enlaces_validos:
                rect_link = link.get("from")
                if not rect_link:
                    continue
                distancia_y = abs((rect_link.y0 + rect_link.y1) / 2.0 - centro_y_placa)
                if distancia_y < menor_distancia_y and distancia_y <= 8.5:
                    menor_distancia_y, mejor_uri = distancia_y, link.get("uri", "").strip()
            if not mejor_uri:
                if repetidas is None:
                    repetidas = _palabras_repetidas(doc_pdf)
                mejor_uri = _enlace_de_fila_que_continua(doc_pdf, pagina.number, r_txt, repetidas)
            if mejor_uri:
                enlaces_encontrados.add(mejor_uri)

    return enlaces_encontrados


# ======================================================================= Estado del barrido

class Contexto:
    def __init__(self, db: Session, id_ejecucion: int = None):
        self.db = db
        self.id_ejecucion = id_ejecucion
        self.sesion = requests.Session()
        self.sesion.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36'
        })
        self.cache_pdfs = {}
        self.claves_lote = set()
        self.claves_corregidas = set()
        self.nuevas = []
        self.corregidas = []   # notificaciones que tenían el boletín general y ahora apuntan a su acto
        self.consultas_ok = 0
        self.consultas_error = 0
        self.alertas = []
        self.errores_detalle = []

    def registrar_nueva(self, cliente, url, fecha, fuente, tipo=None, numero=None, url_boletin=None):
        clave = f"{cliente.id_cliente}_{url}"
        if clave in self.claves_lote:
            return
        existe = self.db.query(Notificacion).filter(
            Notificacion.id_cliente == cliente.id_cliente, Notificacion.url_pdf == url).first()
        self.claves_lote.add(clave)
        if existe:
            return
        if url_boletin and url != url_boletin and self._corregir_enlace(cliente, url, url_boletin):
            return
        fecha_iso = normalizar_fecha_iso(fecha)
        minima = parsear_fecha(FECHA_MINIMA_ALERTAS)
        es_antigua = bool(minima and parsear_fecha(fecha_iso) and parsear_fecha(fecha_iso) < minima)
        n = Notificacion(id_cliente=cliente.id_cliente, fecha_aviso=fecha_iso, url_pdf=url,
                         notificacion_enviada=es_antigua, fuente=fuente, tipo_notificacion=tipo or None,
                         numero=numero or None, estado="nueva", id_ejecucion=self.id_ejecucion)
        n.cliente = cliente
        self.db.add(n)
        self.nuevas.append(n)
        print(f"        [+] Nueva ({fuente}): {url.split('/')[-1]}")

    def _corregir_enlace(self, cliente, url, url_boletin) -> bool:
        """
        Antes de reconocer las filas masivas, a estas placas se les guardaba el boletín general
        (el estado completo) en vez de su acto. Si existe ese registro, se corrige en el mismo
        registro para conservar su gestión y notas, y no se vuelve a avisar como si fuera nueva.
        """
        clave = f"{cliente.id_cliente}_{url_boletin}"
        if clave in self.claves_corregidas:
            return False
        vieja = self.db.query(Notificacion).filter(
            Notificacion.id_cliente == cliente.id_cliente, Notificacion.url_pdf == url_boletin).first()
        if vieja is None:
            return False
        self.claves_corregidas.add(clave)
        if vieja.archivo_local:
            try:
                os.remove(vieja.archivo_local)
            except OSError:
                pass
        vieja.url_pdf = url
        vieja.archivo_local, vieja.telegram_file_id, vieja.resumen = None, None, None
        vieja.procesada = False
        vieja.cliente = cliente
        self.corregidas.append(vieja)
        print(f"        [~] Corregida #{vieja.id_notificacion} {cliente.placa}: boletín general → {url.split('/')[-1]}")
        return True

    def get(self, url, **kw):
        try:
            r = self.sesion.get(url, timeout=kw.pop("timeout", 20), **kw)
        except requests.RequestException as e:
            self.consultas_error += 1
            self.errores_detalle.append(f"Red: {url.split('?')[0]} → {e}")
            return None
        if r.status_code != 200:
            self.consultas_error += 1
            self.errores_detalle.append(f"HTTP {r.status_code}: {url.split('?')[0]}")
            return None
        self.consultas_ok += 1
        return r


# ======================================================================= Fuente 1: notificaciones por aviso

def consultar_avisos(ctx: Contexto, cliente: Cliente):
    reg_val = getattr(cliente, 'regional', None) or "bucaramanga"
    partes = [r.strip().lower() for r in reg_val.split(',') if r.strip()]
    regionales = ['All'] if 'all' in partes else partes

    for regional in regionales:
        print(f"\n-> Avisos: {cliente.placa} ({cliente.nombre_empresa}) | Regional: {regional.upper()}...")
        r = ctx.get(URL_BASE, params={
            'field_punto_de_atencion_regional_value': regional,
            'field_fecha_de_publicacion_o_fij_value': '',
            'field_mes_liberacion_de_area_value': 'All',
            'field_pla_tit_min_value': cliente.placa,
        })
        if r is None:
            continue

        if "field_pla_tit_min" not in r.text:
            ctx.alertas.append("La página de avisos de la ANM ya no tiene el filtro de placa esperado: "
                               "es posible que el portal haya cambiado y el scraper necesite ajuste.")
            continue

        soup = BeautifulSoup(r.text, 'html.parser')
        for fila in leer_tablas(soup):
            tr = fila["_tr"]
            td_fecha = tr.find('td', class_='views-field-field-fecha-de-publicacion-o-fij') or _celda(fila, "fecha")
            td_placa = tr.find('td', class_='views-field-field-pla-tit-min') or _celda(fila, "placa")
            enlace = tr.find('a', href=True)
            if not (td_fecha and td_placa and enlace):
                continue

            tipo = _texto(_celda(fila, "tipo") or tr.find('td', class_=re.compile("tipo")))
            numero = _texto(_celda(fila, "numero", "número") or tr.find('td', class_=re.compile("numero|num")))
            fecha = _texto(td_fecha)
            url_boletin = enlace['href']
            if url_boletin.startswith('/'):
                url_boletin = f"https://www.anm.gov.co{url_boletin}"
            print(f"    [*] Boletín: {url_boletin.split('/')[-1]} | {tipo or 'sin tipo'}")

            try:
                if url_boletin not in ctx.cache_pdfs:
                    rp = ctx.get(url_boletin, timeout=30)
                    ctx.cache_pdfs[url_boletin] = rp.content if rp is not None else None
                contenido = ctx.cache_pdfs[url_boletin]
                enlaces = set()
                if contenido and contenido[:4] == b"%PDF":
                    doc = fitz.open(stream=contenido, filetype="pdf")
                    enlaces = extraer_enlaces_de_placa_en_pdf(doc, cliente.placa)
                    doc.close()
                if not enlaces:
                    enlaces = {url_boletin}  # PDF escaneado: se guarda el boletín general
                for url in enlaces:
                    ctx.registrar_nueva(cliente, url, fecha, "avisos", tipo, numero, url_boletin=url_boletin)
            except Exception as e:
                ctx.errores_detalle.append(f"PDF {url_boletin.split('/')[-1]}: {e}")


# ======================================================================= Fuente 2: avisos de cobro coactivo

def consultar_coactivo(ctx: Contexto, clientes, campos: dict):
    campo_palabra = next((v for k, v in campos.items() if "palabra" in k or "clave" in k), None)
    campo_nit = next((v for k, v in campos.items() if "nit" in k), None)
    if not campo_palabra:
        ctx.alertas.append("No se encontró el campo 'Palabra clave' en la página de cobro coactivo de la ANM: "
                           "es posible que el portal haya cambiado.")
        return

    for cliente in clientes:
        busquedas = [(campo_palabra, cliente.placa)]
        if cliente.nit and campo_nit:
            busquedas.append((campo_nit, re.sub(r"\D", "", cliente.nit)))
        for campo, valor in busquedas:
            if not valor:
                continue
            print(f"\n-> Cobro coactivo: {cliente.placa} | {campo}={valor}")
            r = ctx.get(URL_COACTIVO, params={campo: valor})
            if r is None:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for fila in leer_tablas(soup):
                tr = fila["_tr"]
                td_titulo = _celda(fila, "titulo")
                td_nit = _celda(fila, "nit")
                coincide_placa = td_titulo and _solo_alnum(cliente.placa) and _solo_alnum(cliente.placa) in _solo_alnum(_texto(td_titulo))
                coincide_nit = (cliente.nit and td_nit and re.sub(r"\D", "", cliente.nit)
                                and re.sub(r"\D", "", cliente.nit) == re.sub(r"\D", "", _texto(td_nit)))
                if not (coincide_placa or coincide_nit):
                    continue
                enlace = tr.find("a", href=True)
                if not enlace:
                    continue
                url = enlace["href"]
                if url.startswith("/"):
                    url = f"https://www.anm.gov.co{url}"
                fecha = _texto(_celda(fila, "fecha"))
                numero = " / ".join(x for x in [_texto(_celda(fila, "aviso")), _texto(_celda(fila, "proceso"))] if x)
                ctx.registrar_nueva(cliente, url, fecha, "coactivo", "Aviso cobro coactivo", numero)


# ======================================================================= Barrido principal

def _reservar_barrido(origen: str, esperar: bool, id_cliente: int = None) -> int:
    """
    Toma el candado y registra la ejecución como 'en_curso'. Devuelve su id.
    Separado del trabajo pesado para que la API pueda responder de inmediato con el id.
    Quien llame queda a cargo de ejecutar `_ejecutar_barrido`, que es quien libera el candado.
    """
    if not LOCK_BARRIDO.acquire(blocking=esperar, timeout=1800 if esperar else -1):
        raise BarridoEnCurso("Ya hay un barrido en curso. Intente de nuevo en unos minutos.")
    db: Session = SessionLocal()
    try:
        ejec = Ejecucion(inicio=datetime.utcnow(), origen=origen, estado="en_curso", id_cliente=id_cliente)
        db.add(ejec)
        db.commit()
        return ejec.id_ejecucion
    except Exception:
        LOCK_BARRIDO.release()
        raise
    finally:
        db.close()


def _ejecutar_barrido(id_ejecucion: int, id_cliente_especifico: int = None, hc: tuple = None) -> int:
    """Hace el barrido de una ejecución ya reservada. Siempre libera el candado al terminar."""
    print("Iniciando motor de extracción ANM (Avisos + Cobro coactivo)...")
    db: Session = SessionLocal()
    ejec = db.get(Ejecucion, id_ejecucion)
    ctx = Contexto(db, id_ejecucion)

    try:
        query = db.query(Cliente).filter(Cliente.activo == True)
        if id_cliente_especifico is not None:
            query = query.filter(Cliente.id_cliente == id_cliente_especifico)
        clientes = query.all()
        ejec.placas_consultadas = len(clientes)

        if not clientes:
            print("[!] No se encontraron clientes activos para procesar.")
            return 0

        for cliente in clientes:
            consultar_avisos(ctx, cliente)

        if FUENTE_COACTIVO_ACTIVA:
            r = ctx.get(URL_COACTIVO)
            if r is not None:
                consultar_coactivo(ctx, clientes, descubrir_formulario(r.text))

        # Archivar, analizar y calcular plazos de lo nuevo
        db.flush()  # asigna id a las notificaciones nuevas
        contador_ia = [0]
        # Un acto masivo lo comparten muchas placas: se resume una sola vez y se reutiliza
        urls = {n.url_pdf for n in ctx.nuevas + ctx.corregidas}
        resumenes = {u: r for u, r in db.query(Notificacion.url_pdf, Notificacion.resumen)
                     .filter(Notificacion.url_pdf.in_(urls), Notificacion.resumen.isnot(None)).all()} if urls else {}
        for n in ctx.nuevas + ctx.corregidas:
            procesar_notificacion(n, ctx.sesion, ctx.cache_pdfs, usar_ia=True, contador_ia=contador_ia,
                                  cache_resumenes=resumenes)
        if ctx.corregidas:
            print(f"[BARRIDO] {len(ctx.corregidas)} notificación(es) que tenían el boletín general ahora apuntan a su acto.")
        db.commit()
        print(f"\n[OK] Proceso finalizado. {len(ctx.nuevas)} notificaciones nuevas guardadas en BD.")

        # Siempre intentar despachar: también salen las que quedaron pendientes antes
        resultado = enviar_alertas_pendientes(db)
        print(f"[DISPATCHER] Resultado: {resultado}")
        if resultado.get("error"):
            ctx.alertas.append(f"No se pudo enviar el correo de notificaciones: {resultado['error']}")

        total = ctx.consultas_ok + ctx.consultas_error
        if ctx.consultas_error and ctx.consultas_error >= max(3, total * 0.5):
            ctx.alertas.append(f"{ctx.consultas_error} de {total} consultas a la ANM fallaron "
                               "(el portal puede estar caído o bloqueando las consultas).")
        return len(ctx.nuevas)

    except Exception as e:
        print(f"\n[CRITICAL] Error en el motor de extracción: {e}")
        db.rollback()
        ctx.alertas.append(f"El barrido falló: {e}\n{traceback.format_exc()[-1500:]}")
        ejec.estado = "fallida"
        raise
    finally:
        try:
            alertas_unicas = list(dict.fromkeys(ctx.alertas))
            ejec.fin = datetime.utcnow()
            ejec.consultas_ok, ejec.consultas_error = ctx.consultas_ok, ctx.consultas_error
            ejec.nuevas = len(ctx.nuevas) if ejec.estado != "fallida" else 0
            detalle = alertas_unicas + (["Errores puntuales:"] + ctx.errores_detalle[:15] if ctx.errores_detalle else [])
            ejec.alertas = "\n".join(detalle) or None
            if ejec.estado != "fallida":
                ejec.estado = "con_alertas" if alertas_unicas else "ok"
            db.commit()
            # Línea de cierre con el nivel correcto para el registro (FALLIDO = error, [!] = aviso)
            marca = {"fallida": "FALLIDO", "con_alertas": "[!] con alertas"}.get(ejec.estado, "OK")
            print(f"[BARRIDO #{id_ejecucion}] {marca}: {ejec.consultas_ok} consultas bien, "
                  f"{ejec.consultas_error} con falla, {ejec.nuevas} nuevas")
            if alertas_unicas:
                # El correo sigue saliendo; por Telegram ya va incluido en el resumen del barrido
                enviar_alerta_sistema("Problemas en el barrido de la ANM", "\n\n".join(alertas_unicas),
                                      telegram=False)
        except Exception as e_fin:
            print(f"[!] No se pudo registrar la ejecución: {e_fin}")
        finally:
            db.close()
            LOCK_BARRIDO.release()
            if hc:  # (chequeo, run_id) de healthchecks; solo los barridos automáticos lo traen
                try:
                    from servicios import healthchecks
                    db_hc = SessionLocal()
                    try:
                        healthchecks.fin(hc[0], hc[1], *healthchecks.resultado_barrido(db_hc.get(Ejecucion, id_ejecucion)))
                    finally:
                        db_hc.close()
                except Exception as e_hc:
                    print(f"[!] No se pudo reportar el barrido a healthchecks: {e_hc}")
            try:
                from servicios.bot_admin import notificar_fin_barrido
                notificar_fin_barrido(id_ejecucion)
            except Exception as e_tg:
                print(f"[!] No se pudo avisar el fin del barrido por Telegram: {e_tg}")


def ejecutar_scraper(id_cliente_especifico: int = None, origen: str = "manual", esperar: bool = False,
                     chequeo: str = None) -> int:
    """
    Barrido SÍNCRONO (lo usa el cron). Devuelve el número de notificaciones nuevas.
    Si `esperar` es False y hay otro barrido en curso, lanza BarridoEnCurso.
    `chequeo`: nombre del chequeo de healthchecks.io al que se reporta (solo barridos automáticos).
    """
    from servicios import healthchecks
    rid = healthchecks.inicio(chequeo)   # el "start" se envía antes de esperar el candado
    try:
        id_ejecucion = _reservar_barrido(origen, esperar, id_cliente_especifico)
    except Exception as e:
        healthchecks.fin(chequeo, rid, False, f"El barrido no pudo iniciar: {e}")
        raise
    return _ejecutar_barrido(id_ejecucion, id_cliente_especifico, hc=(chequeo, rid) if rid else None)


def iniciar_barrido_en_segundo_plano(id_cliente_especifico: int = None, origen: str = "manual") -> int:
    """
    Barrido ASÍNCRONO (lo usa el botón del panel). Reserva la ejecución, lanza el
    trabajo en un hilo y devuelve el id de inmediato para que el cliente consulte el avance.
    """
    id_ejecucion = _reservar_barrido(origen, esperar=False, id_cliente=id_cliente_especifico)

    def tarea():
        try:
            _ejecutar_barrido(id_ejecucion, id_cliente_especifico)
        except Exception as e:
            # El error ya quedó registrado en la ejecución; aquí solo evitamos que el hilo muera en silencio
            print(f"[BARRIDO {id_ejecucion}] Terminó con error: {e}")

    try:
        threading.Thread(target=tarea, daemon=True, name=f"barrido-{id_ejecucion}").start()
    except Exception:
        # Si el hilo ni siquiera arrancó, no dejar el candado tomado ni la ejecución colgada
        _marcar_fallida(id_ejecucion, "No se pudo iniciar el hilo del barrido.")
        LOCK_BARRIDO.release()
        raise
    return id_ejecucion


def barrido_en_curso():
    """Devuelve la ejecución que está corriendo ahora (o None)."""
    db: Session = SessionLocal()
    try:
        return (db.query(Ejecucion).filter(Ejecucion.estado == "en_curso")
                .order_by(Ejecucion.inicio.desc()).first())
    finally:
        db.close()


def _marcar_fallida(id_ejecucion: int, motivo: str):
    db: Session = SessionLocal()
    try:
        ejec = db.get(Ejecucion, id_ejecucion)
        if ejec:
            ejec.estado, ejec.fin, ejec.alertas = "fallida", datetime.utcnow(), motivo
            db.commit()
    finally:
        db.close()


def cerrar_barridos_huerfanos() -> int:
    """
    Al arrancar el servidor no puede haber ningún barrido corriendo: si quedó alguno
    'en_curso' es porque un reinicio o deploy lo cortó a la mitad. Se marca como fallido.
    """
    db: Session = SessionLocal()
    try:
        huerfanos = db.query(Ejecucion).filter(Ejecucion.estado == "en_curso").all()
        for e in huerfanos:
            e.estado, e.fin = "fallida", e.fin or datetime.utcnow()
            e.alertas = "Interrumpido: el servidor se reinició mientras el barrido estaba en curso."
        db.commit()
        return len(huerfanos)
    finally:
        db.close()


# ======================================================================= Procesar el histórico

def procesar_historico(limite: int = 500, usar_ia: bool = False) -> dict:
    """Archiva, analiza y calcula plazos de notificaciones antiguas aún no procesadas (por lotes)."""
    procesadas, sesion, cache = 0, requests.Session(), {}
    while procesadas < limite:
        with LOCK_BARRIDO:
            db = SessionLocal()
            try:
                lote = (db.query(Notificacion).filter((Notificacion.procesada == False) | (Notificacion.procesada == None))
                        .order_by(Notificacion.id_notificacion.desc()).limit(min(20, limite - procesadas)).all())
                if not lote:
                    break
                for n in lote:
                    procesar_notificacion(n, sesion, cache, usar_ia=usar_ia)
                    n.procesada = True
                db.commit()
                procesadas += len(lote)
                cache.clear()
            finally:
                db.close()
        print(f"[HISTÓRICO] {procesadas} notificaciones procesadas...")
    return {"procesadas": procesadas}


if __name__ == "__main__":
    ejecutar_scraper()
