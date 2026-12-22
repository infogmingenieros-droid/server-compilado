"""Revisa si las carátulas tienen el diseño de la plantilla que se está usando.

revisar() solo lee: descarga, compara y avisa. No cambia nada en Drive.
corregir() cambia, dentro de un compilado o un tomo, solo la hoja de la carátula
que tiene otro diseño (ver más abajo).

  modo "caratulas"   cada PDF es una carátula: se compara su primera página.
  modo "documentos"  compilados y tomos: se buscan las carátulas página por página.

Cómo compara: dibuja la plantilla y la página en pequeño, tapa el texto que
cambia de una carátula a otra (el nombre de la carpeta) y mira si lo demás
(logos, marcos, colores y textos fijos) es igual.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import threading
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

import fitz
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

log = logging.getLogger(__name__)

MAX_ARCHIVOS = 6000
MAX_PLANTILLAS = 15
REINTENTOS = 5
TROZO = 8 * 1024 * 1024

ANCHO = 120               # Ancho en píxeles de la imagen pequeña que se compara.
TOLERANCIA_PAGINA = 0.02  # Diferencia admitida en el tamaño de la hoja.
DIFERENCIA_COLOR = 48     # Desde aquí (0-255) un píxel cuenta como distinto.
CASI_BLANCO = 235
TINTA_MINIMA = 25         # Menos píxeles con dibujo que esto: no hay qué comparar.
LIMITE_IGUAL = 0.03       # Hasta 3 % del dibujo distinto: mismo diseño.
LIMITE_DUDA = 0.10        # Hasta 10 %: hay que mirarla.
MAX_PALABRAS_CARATULA = 60
MAX_PALABRAS_DUDA = 40
MIN_LETRAS_NOMBRE = 8
MIN_LETRAS_FIJAS = 10     # Textos fijos más cortos no bastan para reconocer una plantilla.

_MARCADOR = re.compile(r"[XY]{4,}", re.IGNORECASE)

# MuPDF no trabaja en varios hilos a la vez: las descargas van en paralelo y
# la lectura de los PDF, de uno en uno.
_candado_pdf = threading.Lock()


def _plano(texto: Any) -> str:
    sin_tildes = unicodedata.normalize("NFD", str(texto or "").lower())
    return re.sub(r"[^a-z0-9]+", "", "".join(c for c in sin_tildes if not unicodedata.combining(c)))


def _dibujar(pagina: fitz.Page) -> tuple[bytes, int, int]:
    escala = ANCHO / max(1.0, pagina.rect.width)
    imagen = pagina.get_pixmap(matrix=fitz.Matrix(escala, escala), colorspace=fitz.csRGB, alpha=False, annots=False)
    datos = imagen.samples
    if imagen.stride != imagen.width * 3:
        datos = b"".join(datos[f * imagen.stride:f * imagen.stride + imagen.width * 3] for f in range(imagen.height))
    return datos, imagen.width, imagen.height


def _estilo(pagina: fitz.Page, es_variable: Callable[[str], bool]) -> tuple[Any, ...] | None:
    """Letra, color y altura del texto variable. Solo se usa para desempatar."""
    letras: Counter[tuple[str, int]] = Counter()
    arriba, abajo = 1.0, 0.0
    for bloque in pagina.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE).get("blocks") or []:
        for linea in bloque.get("lines") or []:
            for tramo in linea.get("spans") or []:
                if tramo["text"].strip() and es_variable(tramo["text"]):
                    fuente = re.sub(r"^[A-Z]{6}\+", "", tramo["font"]).split("-")[0].lower()
                    letras[(fuente, tramo["color"])] += len(tramo["text"])
                    arriba = min(arriba, tramo["bbox"][1] / pagina.rect.height)
                    abajo = max(abajo, tramo["bbox"][3] / pagina.rect.height)
    if not letras:
        return None
    return letras.most_common(1)[0][0], (arriba + abajo) / 2


def _mismo_estilo(uno: tuple[Any, ...] | None, otro: tuple[Any, ...] | None) -> bool:
    return bool(uno and otro) and uno[0] == otro[0] and abs(uno[1] - otro[1]) <= 0.12


class Diseno:
    """Lo que no cambia de una plantilla: dibujo, tamaño de hoja y textos fijos."""

    def __init__(self, identificador: str, nombre: str, pagina: fitz.Page) -> None:
        self.id = identificador
        self.nombre = nombre
        self.ancho, self.alto = pagina.rect.width, pagina.rect.height
        self.pixeles, self.w, self.h = _dibujar(pagina)
        self.variables: list[tuple[float, float, float, float]] = []
        self.fijas: Counter[str] = Counter()
        for x0, y0, x1, y1, palabra, *_ in pagina.get_text("words"):
            if _MARCADOR.search(palabra):
                self.variables.append((x0, y0, x1, y1))
            elif _plano(palabra):
                self.fijas[_plano(palabra)] += 1
        self.estilo = _estilo(pagina, lambda texto: bool(_MARCADOR.search(texto)))

    def mismo_tamano(self, pagina: fitz.Page) -> bool:
        return (abs(pagina.rect.width - self.ancho) <= self.ancho * TOLERANCIA_PAGINA
                and abs(pagina.rect.height - self.alto) <= self.alto * TOLERANCIA_PAGINA)

    def diferencia(self, vista: "Vista") -> float:
        """0 = igual, 1 = nada que ver."""
        if not self.mismo_tamano(vista.pagina):
            return 1.0
        if self.fijas:
            faltan = sum((self.fijas - vista.palabras).values())
            if faltan > max(0, sum(self.fijas.values()) * 0.1):
                return 1.0

        pixeles, w, h = vista.dibujo()
        if abs(w - self.w) > 2 or abs(h - self.h) > 3:
            return 1.0
        ancho, alto = min(w, self.w), min(h, self.h)
        escala = ANCHO / self.ancho
        tapado = bytearray(ancho * alto)
        for x0, y0, x1, y1 in self.variables + vista.variables(self.fijas):
            for fila in range(max(0, int(y0 * escala) - 2), min(alto, int(y1 * escala) + 3)):
                desde, hasta = max(0, int(x0 * escala) - 2), min(ancho, int(x1 * escala) + 3)
                if hasta > desde:
                    tapado[fila * ancho + desde:fila * ancho + hasta] = b"\x01" * (hasta - desde)

        tinta = distintos = 0
        for fila in range(alto):
            a, b = fila * self.w * 3, fila * w * 3
            if self.pixeles[a:a + ancho * 3] == pixeles[b:b + ancho * 3]:
                linea = self.pixeles[a:a + ancho * 3]
                if min(linea) >= CASI_BLANCO:
                    continue
            for columna in range(ancho):
                if tapado[fila * ancho + columna]:
                    continue
                p, q = a + columna * 3, b + columna * 3
                uno, otro = self.pixeles[p:p + 3], pixeles[q:q + 3]
                if min(uno) >= CASI_BLANCO and min(otro) >= CASI_BLANCO:
                    continue
                tinta += 1
                if max(abs(uno[0] - otro[0]), abs(uno[1] - otro[1]), abs(uno[2] - otro[2])) > DIFERENCIA_COLOR:
                    distintos += 1
        if tinta < TINTA_MINIMA:
            # Plantilla sin dibujos: solo se puede distinguir por sus textos fijos.
            return 0.0 if self.fijas else (LIMITE_IGUAL + LIMITE_DUDA) / 2
        return distintos / tinta


class Vista:
    """Una página de un PDF; el dibujo y el estilo se calculan solo si hacen falta."""

    def __init__(self, pagina: fitz.Page) -> None:
        self.pagina = pagina
        self.lista = [(p[0], p[1], p[2], p[3], p[4]) for p in pagina.get_text("words")]
        self.palabras: Counter[str] = Counter(filter(None, (_plano(p[4]) for p in self.lista)))
        self.texto = " ".join(p[4] for p in self.lista)[:400]
        self._dibujo: tuple[bytes, int, int] | None = None

    def dibujo(self) -> tuple[bytes, int, int]:
        if self._dibujo is None:
            self._dibujo = _dibujar(self.pagina)
        return self._dibujo

    def variables(self, fijas: Counter[str]) -> list[tuple[float, float, float, float]]:
        quedan = Counter(fijas)
        cajas = []
        for x0, y0, x1, y1, palabra in self.lista:
            clave = _plano(palabra)
            if quedan[clave] > 0:
                quedan[clave] -= 1
            else:
                cajas.append((x0, y0, x1, y1))
        return cajas

    def estilo(self, fijas: Counter[str]) -> tuple[Any, ...] | None:
        return _estilo(self.pagina, lambda texto: any(p and p not in fijas for p in map(_plano, texto.split())))


def comparar(vista: Vista, actual: Diseno, otras: list[Diseno]) -> tuple[str, str]:
    """Devuelve (igual | distinta | por_revisar | ninguna, plantilla a la que se parece)."""
    diferencia = actual.diferencia(vista)
    parecidas = [d for d in otras if d.diferencia(vista) <= LIMITE_IGUAL]
    # Entre dos plantillas con el mismo dibujo manda la que tiene más textos fijos.
    parecidas.sort(key=lambda d: sum(d.fijas.values()), reverse=True)

    if diferencia <= LIMITE_IGUAL:
        propias = sum(actual.fijas.values())
        if parecidas and sum(parecidas[0].fijas.values()) > propias:
            return "distinta", parecidas[0].nombre
        rivales = [d for d in parecidas if sum(d.fijas.values()) == propias]
        if rivales:
            estilo = vista.estilo(actual.fijas)
            if not _mismo_estilo(estilo, actual.estilo):
                gemela = next((d for d in rivales if _mismo_estilo(estilo, d.estilo)), None)
                if gemela:
                    return "por_revisar", gemela.nombre
        return "igual", actual.nombre
    if parecidas:
        return "distinta", parecidas[0].nombre
    return ("por_revisar" if diferencia <= LIMITE_DUDA else "ninguna"), ""


def plantilla_de_origen(vista: Vista, disenos: list[Diseno]) -> Diseno | None:
    """Plantilla de la que salió la página, aunque después se haya editado su dibujo.

    Al mover el logo o cambiar un color, las carátulas de antes ya no se parecen
    a la plantilla, pero siguen teniendo todos sus textos fijos.
    """
    posibles = [d for d in disenos
                if sum(map(len, d.fijas.elements())) >= MIN_LETRAS_FIJAS and not d.fijas - vista.palabras]
    return max(posibles, key=lambda d: sum(d.fijas.values()), default=None)


def _version_anterior(diseno: Diseno) -> str:
    return f"{diseno.nombre} (versión anterior)"


def revisar_caratula(documento: fitz.Document, actual: Diseno, otras: list[Diseno]) -> dict[str, Any]:
    vista = Vista(documento[0])
    estado, plantilla = comparar(vista, actual, otras)
    if estado == "ninguna":
        origen = plantilla_de_origen(vista, [actual, *otras])
        plantilla = _version_anterior(origen) if origen else ""
    # Una carátula que no se parece a ninguna viene de una plantilla borrada o cambiada.
    return {"estado": "distinta" if estado == "ninguna" else estado, "plantilla": plantilla, "texto": vista.texto}


def _nombre_en_pagina(vista: Vista, disenos: list[Diseno], nombres: set[str]) -> bool:
    """¿El texto de la página es, sobre todo, el nombre de una carátula conocida?"""
    # Se descuentan los textos fijos (razón social, proyecto...). Primero solo los de
    # su plantilla: otra puede tener fija una palabra del nombre, como «de».
    palabras = [_plano(palabra[4]) for palabra in vista.lista]
    origen = plantilla_de_origen(vista, disenos)
    for fijas in (set(origen.fijas) if origen else set(), set().union(*(d.fijas for d in disenos))):
        pagina = "".join(p for p in palabras if p not in fijas)
        if pagina and any(n in pagina and len(n) >= len(pagina) * 0.5 for n in nombres):
            return True
    return False


def _tiene_marca(vista: Vista, origen: Diseno) -> bool:
    """¿Lleva un código de plantilla, como «PLANTILLA_SLIDES_V1»? Una hoja normal no lo tiene."""
    return any("_" in p[4] and len(_plano(p[4])) >= MIN_LETRAS_FIJAS and _plano(p[4]) in origen.fijas
               for p in vista.lista)


def revisar_documento(documento: fitz.Document, actual: Diseno, otras: list[Diseno], nombres: set[str],
                      saltar_primera: bool, cada_pagina: Callable[[int], None] | None = None) -> dict[str, Any]:
    disenos = [actual, *otras]
    halladas = 0
    avisos: list[dict[str, Any]] = []
    for indice in range(documento.page_count):
        if cada_pagina and indice % 50 == 0:
            cada_pagina(indice)
        if saltar_primera and indice == 0:
            continue
        pagina = documento[indice]
        if not any(d.mismo_tamano(pagina) for d in disenos):
            continue
        vista = Vista(pagina)
        if not 0 < len(vista.lista) <= MAX_PALABRAS_CARATULA:
            continue

        estado, plantilla = comparar(vista, actual, otras)
        if estado in ("ninguna", "por_revisar") and not plantilla:
            # No coincide con ninguna plantilla de hoy. Solo se avisa si parece
            # una carátula; si no, es una hoja normal del expediente.
            origen = plantilla_de_origen(vista, disenos)
            primera = indice == 0 and not saltar_primera
            if len(vista.lista) > MAX_PALABRAS_DUDA or not (
                    primera or (origen and _tiene_marca(vista, origen)) or _nombre_en_pagina(vista, disenos, nombres)):
                continue
            if estado == "ninguna" and origen:
                estado, plantilla = "distinta", _version_anterior(origen)
            else:
                estado = "por_revisar"
        halladas += 1
        if estado != "igual":
            avisos.append({"pagina": indice + 1, "estado": estado, "plantilla": plantilla, "texto": vista.texto})
    return {"paginas": documento.page_count, "caratulas": halladas, "avisos": avisos}


class Revision:
    def __init__(self, token: str, payload: dict[str, Any]) -> None:
        self.token = token
        self.payload = payload
        self.local = threading.local()
        self.datos: dict[str, dict[str, Any]] = {}

    # El cliente de Google no es seguro entre hilos: uno propio por hilo.
    def drive(self):
        if not hasattr(self.local, "drive"):
            self.local.drive = build("drive", "v3", credentials=Credentials(token=self.token), cache_discovery=False)
        return self.local.drive

    def descargar(self, identificador: str, carpeta: str) -> str:
        descriptor, ruta = tempfile.mkstemp(suffix=".pdf", dir=carpeta)
        try:
            with os.fdopen(descriptor, "wb") as salida:
                pedido = self.drive().files().get_media(fileId=identificador, supportsAllDrives=True)
                descarga = MediaIoBaseDownload(salida, pedido, chunksize=TROZO)
                terminado = False
                while not terminado:
                    _, terminado = descarga.next_chunk(num_retries=REINTENTOS)
        except Exception:
            os.unlink(ruta)
            raise
        return ruta

    def diseno(self, identificador: str, nombre: str) -> Diseno:
        pdf = self.drive().files().export_media(
            fileId=identificador, mimeType="application/pdf"
        ).execute(num_retries=REINTENTOS)
        with _candado_pdf, fitz.open(stream=pdf, filetype="pdf") as documento:
            return Diseno(identificador, nombre, documento[0])

    def disenos(self) -> tuple[Diseno, list[Diseno], list[str]]:
        actual = self.diseno(str(self.payload["plantilla_id"]), str(self.payload.get("plantilla_nombre") or ""))
        otras, avisos = [], []
        for plantilla in (self.payload.get("otras_plantillas") or [])[:MAX_PLANTILLAS]:
            identificador = str(plantilla.get("id") or "")
            if not identificador or identificador == actual.id:
                continue
            try:
                otras.append(self.diseno(identificador, str(plantilla.get("name") or "")))
            except Exception as exc:
                log.warning("Plantilla %s no disponible: %s", plantilla.get("name"), exc)
                avisos.append(f"No se pudo leer la plantilla «{plantilla.get('name')}».")
        return actual, otras, avisos


    def reemplazar(self, identificador: str, ruta: str) -> dict[str, Any]:
        """Sube el PDF corregido y solo después manda el anterior a la papelera."""
        archivos = self.drive().files()
        nuevo = archivos.create(
            body={"name": self.datos[identificador]["name"], "parents": self.datos[identificador]["parents"][:1]},
            media_body=MediaFileUpload(ruta, mimetype="application/pdf", resumable=True, chunksize=TROZO),
            fields="id,name,webViewLink", supportsAllDrives=True,
        ).execute(num_retries=REINTENTOS)
        try:
            self.papelera(identificador)
        except Exception as exc:
            # Nunca dos versiones: se retira la nueva y queda la de antes.
            self.papelera(nuevo["id"])
            raise RuntimeError(f"No se pudo retirar el PDF anterior; quedó como estaba. {exc}") from exc
        return nuevo

    def papelera(self, identificador: str) -> None:
        self.drive().files().update(
            fileId=identificador, body={"trashed": True}, fields="id", supportsAllDrives=True,
        ).execute(num_retries=REINTENTOS)

    def comprobar_reemplazable(self, identificador: str) -> None:
        datos = self.drive().files().get(
            fileId=identificador, fields="id,name,parents,trashed,capabilities(canTrash)", supportsAllDrives=True,
        ).execute(num_retries=REINTENTOS)
        if datos.get("trashed"):
            raise ValueError("Ese PDF ya no está: vuelve a revisar.")
        if (datos.get("capabilities") or {}).get("canTrash") is False:
            raise ValueError("No hay permiso para retirar el PDF anterior (es de otra cuenta). No se cambió nada.")
        if not datos.get("parents"):
            raise ValueError("Drive no indicó en qué carpeta está el PDF. No se cambió nada.")
        self.datos[identificador] = datos


def revisar(token: str, payload: dict[str, Any], hilos: int,
            progreso: Callable[..., None] | None = None) -> dict[str, Any]:
    revision = Revision(token, payload)
    archivos = list(payload["items"])
    en_documentos = payload.get("modo") == "documentos"
    saltar_primera = bool(payload.get("saltar_primera"))
    nombres = {n for n in map(_plano, payload.get("nombres") or []) if len(n) >= MIN_LETRAS_NOMBRE}

    def avisar(**datos: Any) -> None:
        if progreso:
            progreso(**datos)

    avisar(stage="plantillas", total_files=len(archivos))
    actual, otras, avisos = revision.disenos()

    # Las copias exactas de una carátula se descargan y comparan una sola vez.
    grupos: dict[str, list[dict[str, Any]]] = {}
    for archivo in archivos:
        clave = str(archivo.get("md5") or "") if not en_documentos else ""
        grupos.setdefault(clave or str(archivo["id"]), []).append(archivo)

    detalle: list[dict[str, Any]] = []
    errores: list[dict[str, Any]] = []
    totales = Counter(revisadas=0, iguales=0, distintas=0, por_revisar=0, paginas=0)

    def trabajar(grupo: list[dict[str, Any]], carpeta: str) -> dict[str, Any]:
        ruta = revision.descargar(str(grupo[0]["id"]), carpeta)
        try:
            with _candado_pdf, fitz.open(ruta) as documento:
                if documento.needs_pass or documento.page_count == 0:
                    raise ValueError("El PDF está vacío o protegido con contraseña.")
                if not en_documentos:
                    return revisar_caratula(documento, actual, otras)
                return revisar_documento(
                    documento, actual, otras, nombres, saltar_primera,
                    lambda pagina: avisar(archivo=str(grupo[0].get("name") or ""), pagina=pagina,
                                          paginas=documento.page_count),
                )
        finally:
            os.unlink(ruta)

    # En compilados y tomos los PDF pesan mucho: pocos a la vez para no llenar el disco.
    trabajadores = max(1, min(hilos, 2) if en_documentos else hilos)
    hechos = 0
    with tempfile.TemporaryDirectory(prefix="revision_") as carpeta, \
            ThreadPoolExecutor(max_workers=trabajadores, thread_name_prefix="revision") as pool:
        futuros = {pool.submit(trabajar, grupo, carpeta): grupo for grupo in grupos.values()}
        for futuro in as_completed(futuros):
            grupo = futuros[futuro]
            hechos += len(grupo)
            try:
                resultado = futuro.result()
            except Exception as exc:
                log.warning("Revisión de %s: %s", grupo[0].get("name"), exc)
                errores.extend({**archivo, "detalle": str(exc)[:300]} for archivo in grupo)
            else:
                if en_documentos:
                    malas = [a for a in resultado["avisos"] if a["estado"] == "distinta"]
                    totales["revisadas"] += resultado["caratulas"]
                    totales["paginas"] += resultado["paginas"]
                    totales["distintas"] += len(malas)
                    totales["por_revisar"] += len(resultado["avisos"]) - len(malas)
                    totales["iguales"] += resultado["caratulas"] - len(resultado["avisos"])
                    if resultado["avisos"]:
                        detalle.append({**grupo[0], "paginas": resultado["avisos"]})
                else:
                    totales["revisadas"] += len(grupo)
                    totales[{"igual": "iguales", "distinta": "distintas"}.get(resultado["estado"], "por_revisar")] += len(grupo)
                    if resultado["estado"] != "igual":
                        detalle.extend({**archivo, **resultado} for archivo in grupo)
            avisar(stage="revisando", processed_files=hechos, total_files=len(archivos))

    orden = {str(archivo["id"]): posicion for posicion, archivo in enumerate(archivos)}
    detalle.sort(key=lambda dato: orden[str(dato["id"])])
    return {"status": "partial" if errores else "success", "message": "Revisión terminada.",
            "totales": dict(totales), "archivos": len(archivos), "detalle": detalle,
            "errores": errores, "avisos": avisos}


# ================================================================
# CORREGIR: cambiar solo la hoja de la carátula distinta
# ================================================================
# No genera carátulas: usa las que ya están en Drive. Una hoja se cambia solo si
#   - todavía tiene otro diseño (se vuelve a comprobar), y
#   - hay una carátula de la plantilla elegida que dice exactamente lo mismo.
# El PDF queda con las mismas páginas y en el mismo orden.

def _exacto(texto: str) -> str:
    """Sin tildes ni mayúsculas, pero con los puntos: «1.1» no es «11»."""
    normal = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in normal if not unicodedata.combining(c) and not c.isspace())


def _texto_variable(vista: Vista, fijas: Counter[str]) -> tuple[str, ...]:
    """Lo que dice la carátula, sin los textos fijos de su plantilla."""
    quedan = Counter(fijas)
    palabras = []
    for *_, palabra in vista.lista:
        clave = _plano(palabra)
        if not clave:  # Un guion suelto no es parte del nombre.
            continue
        if quedan[clave] > 0:
            quedan[clave] -= 1
        else:
            palabras.append(_exacto(palabra))
    return tuple(palabras)


def _dicen_lo_mismo(una: tuple[str, ...], otra: tuple[str, ...]) -> bool:
    # Unidas, porque un nombre largo puede partirse en otro sitio al cambiar de renglón.
    return bool(una) and ("".join(una) == "".join(otra) or Counter(una) == Counter(otra))


def _huellas(documento: fitz.Document, menos: set[int]) -> list[str]:
    return [hashlib.md5(documento[i].read_contents()).hexdigest()
            for i in range(documento.page_count) if i not in menos]


def corregir_documento(ruta: str, paginas: list[int], caratulas: list[tuple[tuple[str, ...], bytes]],
                       actual: Diseno, otras: list[Diseno]) -> tuple[str, list[int], list[dict[str, Any]]]:
    """Devuelve (PDF corregido, páginas cambiadas, páginas que quedaron igual y por qué)."""
    todas: Counter[str] = Counter()
    for diseno in (actual, *otras):
        todas |= diseno.fijas

    cambios: dict[int, bytes] = {}
    quedan: list[dict[str, Any]] = []
    with fitz.open(ruta) as documento:
        if documento.needs_pass or documento.page_count == 0:
            raise ValueError("El PDF está vacío o protegido con contraseña.")
        total = documento.page_count
        for numero in sorted(set(paginas)):
            if not 1 <= numero <= total:
                quedan.append({"pagina": numero, "motivo": "El PDF cambió desde la revisión; vuelve a revisar."})
                continue
            vista = Vista(documento[numero - 1])
            estado, plantilla = comparar(vista, actual, otras)
            if estado == "igual":
                quedan.append({"pagina": numero, "motivo": "Ya tiene el diseño correcto."})
                continue
            igual_a = next((d for d in otras if plantilla and d.nombre == plantilla), None)
            origen = igual_a or plantilla_de_origen(vista, [actual, *otras])
            # Sin plantilla conocida se prueba quitando los textos fijos de todas, y sin quitar nada.
            textos = [_texto_variable(vista, f) for f in ([origen.fijas] if origen else [todas, Counter()])]
            nueva = next((pdf for texto in textos for dice, pdf in caratulas if _dicen_lo_mismo(texto, dice)), None)
            if nueva is None:
                quedan.append({"pagina": numero, "motivo": "No hay una carátula de la plantilla elegida que diga lo mismo. "
                                                             "Rehazla primero en Carátulas."})
                continue
            cambios[numero - 1] = nueva
        if not cambios:
            return "", [], quedan

        antes = _huellas(documento, set(cambios))
        for indice, pdf in cambios.items():
            with fitz.open(stream=pdf, filetype="pdf") as caratula:
                documento.insert_pdf(caratula, from_page=0, to_page=0, start_at=indice)
            documento.delete_page(indice + 1)
        salida = ruta + ".nuevo.pdf"
        documento.save(salida, garbage=1, deflate=True, use_objstms=1)

    # Antes de subirlo se comprueba lo que quedó escrito en el archivo.
    try:
        with fitz.open(salida) as documento:
            if documento.page_count != total or _huellas(documento, set(cambios)) != antes:
                raise RuntimeError("Al comprobar el PDF nuevo, las demás páginas no quedaron iguales. No se cambió nada.")
            for indice in cambios:
                if comparar(Vista(documento[indice]), actual, otras)[0] != "igual":
                    raise RuntimeError("Al comprobar el PDF nuevo, la carátula no quedó bien. No se cambió nada.")
    except Exception:
        os.unlink(salida)
        raise
    return salida, [indice + 1 for indice in cambios], quedan


def corregir(token: str, payload: dict[str, Any], hilos: int,
             progreso: Callable[..., None] | None = None) -> dict[str, Any]:
    revision = Revision(token, payload)
    documentos = list(payload["items"])

    def avisar(**datos: Any) -> None:
        if progreso:
            progreso(**datos)

    avisar(stage="plantillas", total_files=len(documentos))
    actual, otras, avisos = revision.disenos()
    resultados: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="correccion_") as carpeta:
        def leer_caratula(dato: dict[str, Any]) -> tuple[tuple[str, ...], bytes] | None:
            try:
                ruta = revision.descargar(str(dato["id"]), carpeta)
                try:
                    with open(ruta, "rb") as archivo:
                        pdf = archivo.read()
                finally:
                    os.unlink(ruta)
                with _candado_pdf, fitz.open(stream=pdf, filetype="pdf") as documento:
                    if documento.page_count != 1:
                        return None
                    vista = Vista(documento[0])
                    if comparar(vista, actual, otras)[0] != "igual":
                        return None
                    return _texto_variable(vista, actual.fijas), pdf
            except Exception as exc:
                log.warning("Carátula %s no disponible: %s", dato.get("name"), exc)
                return None

        with ThreadPoolExecutor(max_workers=max(1, hilos), thread_name_prefix="correccion") as pool:
            caratulas = [c for c in pool.map(leer_caratula, payload.get("caratulas") or []) if c]

        # De uno en uno: los tomos pesan mucho y cada uno se sube antes de seguir.
        for hechos, item in enumerate(documentos):
            identificador, nombre = str(item["id"]), str(item.get("name") or "")
            avisar(stage="corrigiendo", processed_files=hechos, total_files=len(documentos), archivo=nombre)
            resultado: dict[str, Any] = {"anterior": identificador, "name": nombre, "id": "", "url": "",
                                         "cambiadas": [], "quedan": []}
            rutas: list[str] = []
            try:
                revision.comprobar_reemplazable(identificador)
                rutas.append(revision.descargar(identificador, carpeta))
                with _candado_pdf:
                    salida, cambiadas, resultado["quedan"] = corregir_documento(
                        rutas[0], [int(p) for p in item.get("paginas") or []], caratulas, actual, otras)
                if salida:
                    rutas.append(salida)
                    nuevo = revision.reemplazar(identificador, salida)
                    resultado.update(id=nuevo["id"], url=nuevo.get("webViewLink", ""), cambiadas=cambiadas)
            except Exception as exc:
                log.warning("Corrección de %s: %s", nombre, exc)
                resultado["error"] = str(exc)[:300]
            finally:
                for ruta in rutas:
                    if os.path.exists(ruta):
                        os.unlink(ruta)
            resultados.append(resultado)
            avisar(stage="corrigiendo", processed_files=hechos + 1, total_files=len(documentos))

    incompleto = any(r.get("error") or r["quedan"] for r in resultados)
    return {"status": "partial" if incompleto else "success", "message": "Corrección terminada.",
            "resultados": resultados, "avisos": avisos}
