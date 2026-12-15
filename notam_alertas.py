#!/usr/bin/env python3
"""
Alertas de NOTAM de cierre (pista / aeródromo) para aeródromos chilenos.

Fuente: portal IFIS de la DGAC (https://aipchile.dgac.gob.cl/notam).
Revisa los aeródromos de config.json, detecta NOTAM nuevos cuyo código Q
esté en la lista de códigos a vigilar y envía un correo con ellos.
Los NOTAM ya avisados se guardan en estado/vistos.json para no repetir.

Variables de entorno para el correo:
  SMTP_HOST, SMTP_PORT (465 = SSL, 587 = STARTTLS), SMTP_USER, SMTP_PASSWORD,
  MAIL_FROM (opcional, por defecto SMTP_USER), MAIL_TO (lista separada por comas), MAIL_CC (opcional, en copia)

Uso:
  python notam_alertas.py            # revisa y envía correo si hay novedades
  python notam_alertas.py --dry-run  # muestra lo que enviaría, sin correo ni guardar estado
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import smtplib
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import gantt
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import requests
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup

BASE_URL = "https://aipchile.dgac.gob.cl/notam"
AQUI = Path(__file__).resolve().parent
CONFIG_PATH = AQUI / "config.json"
ESTADO_PATH = AQUI / "estado" / "vistos.json"
# Seguimiento entre revisiones: cierres vigentes (para avisar cuando se levantan), fallas seguidas de cada
# fuente y pistas temporales ya sugeridas.
SEGUIMIENTO_PATH = AQUI / "estado" / "seguimiento.json"
PREFIJO_ASUNTO = ""  # p. ej. "[Marcha Blanca]" (config.json → "prefijo_asunto")
FALLA_PRIMARIA: set[str] = set()  # aeródromos cuya fuente principal no respondió en esta revisión
DIAS_RETENCION = 120  # cuánto tiempo recordar un NOTAM ya avisado
MAX_PAGINAS = 10      # el portal muestra 20 NOTAM por página

HEADERS = {
    "User-Agent": "notam-alertas/1.0 (aviso interno de NOTAM de cierre)",
    "Accept-Language": "es-CL,es;q=0.9",
}


@dataclass
class Notam:
    id: str             # p. ej. C5410/26
    tipo: str           # N (nuevo), R (reemplazo), C (cancelación)
    reemplaza: str      # id reemplazado/cancelado, si aplica
    aerodromo: str      # A) p. ej. SCNT
    codigo_q: str       # p. ej. QMRLC
    descripcion: str    # glosa del código, p. ej. "Pista (especificar pista) / Cerrado"
    desde: str          # Comienzo validez (UTC, como lo muestra el portal)
    hasta: str          # Término validez
    texto: str          # NOTAM completo en una línea por campo


# --------------------------------------------------------------------------- #
# Lectura del portal
# --------------------------------------------------------------------------- #

def _texto_limpio(td) -> str:
    """Texto del NOTAM respetando los <br> como saltos de línea."""
    marca = "\x00"
    for br in td.find_all("br"):
        br.replace_with(marca)
    # El HTML trae saltos e indentación entre etiquetas: solo los <br> son
    # saltos de línea reales del NOTAM.
    plano = re.sub(r"\s+", " ", td.get_text())
    lineas = [l.strip() for l in plano.split(marca)]
    texto = "\n".join(l for l in lineas if l)
    # El campo E) viene en un <div> aparte; lo pegamos a su etiqueta.
    return re.sub(r"E\)\s*\n", "E) ", texto)


def parsear_pagina(html: str) -> tuple[list[Notam], bool]:
    """Devuelve los NOTAM de una página y si hay página siguiente."""
    soup = BeautifulSoup(html, "html.parser")
    notams: list[Notam] = []

    for td in soup.select("tr.notam_raw td.codificacion"):
        texto = _texto_limpio(td)
        primera = texto.split("\n", 1)[0]
        m = re.match(r"([A-Z]\d{4}/\d{2})\s+NOTAM([NRC])(?:\s+([A-Z]\d{4}/\d{2}))?", primera)
        if not m:
            continue
        mq = re.search(r"Q\)\s*[A-Z]{4}/(Q[A-Z]{4})/", texto)
        ma = re.search(r"A\)\s*([A-Z]{4})", texto)

        # Campos de detalle: filas siguientes hasta la próxima notam_raw.
        detalle = {}
        fila = td.find_parent("tr").find_next_sibling("tr")
        while fila is not None and "notam_raw" not in (fila.get("class") or []):
            celdas = fila.find_all("td")
            if len(celdas) == 2:
                clave = celdas[0].get_text(strip=True)
                if clave:
                    detalle[clave] = re.sub(r"\s+", " ", celdas[1].get_text()).strip()
            fila = fila.find_next_sibling("tr")

        notams.append(Notam(
            id=m.group(1),
            tipo=m.group(2),
            reemplaza=m.group(3) or "",
            aerodromo=ma.group(1) if ma else "",
            codigo_q=mq.group(1) if mq else "",
            descripcion=detalle.get("Código", ""),
            desde=detalle.get("Comienzo validez", ""),
            hasta=detalle.get("Término validez", ""),
            texto=texto,
        ))

    return notams, _hay_mas(soup.get_text())


def _hay_mas(texto: str) -> bool:
    m = re.search(r"Se encontraron (\d+) resultados\. Mostrando resultados del \d+ al (\d+)", texto)
    return bool(m) and int(m.group(2)) < int(m.group(1))


def obtener_notams(sesion: requests.Session, aerodromo: str) -> list[Notam]:
    todos: list[Notam] = []
    total = None
    for pagina in range(1, MAX_PAGINAS + 1):
        params = {"designador": aerodromo, "metodo": "aerodromo", "c": 1, "nop": 20, "page": pagina}
        html = _get_con_reintentos(sesion, params)
        notams, hay_siguiente = parsear_pagina(html)
        if total is None:
            m = re.search(r"Se encontraron (\d+) resultados", BeautifulSoup(html, "html.parser").get_text())
            total = int(m.group(1)) if m else None
        todos.extend(notams)
        if not hay_siguiente:
            break
        time.sleep(1)
    # Control de formato: si la página dice que hay NOTAM y no se pudo leer ninguno (o faltan muchos),
    # lo más probable es que la DGAC cambió el diseño de IFIS. Se trata como falla, no como "sin NOTAM".
    if total and total <= MAX_PAGINAS * 20 and len(todos) < 0.8 * total:
        raise RuntimeError(f"IFIS indica {total} NOTAM para {aerodromo} pero solo se pudieron leer {len(todos)} "
                           "(posible cambio en la página de la DGAC)")
    return todos


FAA_URL = "https://notams.aim.faa.gov/notamSearch/search"
OBJETO = {"FA": "Aeródromo", "SP": "Aproximación (APP)", "SF": "AFIS", "ST": "Torre de control", "SB": "Oficina ARO", "FM": "Servicio MET",
          "OA": "Servicio AIS", "MR": "Pista", "MX": "Calle de rodaje", "MN": "Plataforma", "FF": "SSEI"}
CONDICION = {"AH": "Horas de servicio", "LC": "Cerrado", "LT": "Limitado", "XX": "Lenguaje claro",
             "AS": "No utilizable", "AU": "No disponible", "CH": "Cambiado"}


def _fecha_notam(s: str) -> str:
    """'2610091320' -> '09/10/26 13:20' (mismo formato que el portal de la DGAC)."""
    return f"{s[4:6]}/{s[2:4]}/{s[0:2]} {s[6:8]}:{s[8:10]}" if re.fullmatch(r"\d{10}", s) else s


def obtener_notams_faa(sesion: requests.Session, aerodromo: str) -> list[Notam]:
    """NOTAM vigentes desde el buscador de NOTAM de la FAA (incluye NOTAM internacionales en formato OACI).
    Se usa para aeródromos que el portal de la DGAC no publica, como los alternos en Argentina."""
    out, offset = [], 0
    for _ in range(MAX_PAGINAS):
        error = None
        for i in range(3):
            try:
                r = sesion.post(FAA_URL, data={"searchType": 0, "designatorsForLocation": aerodromo, "offset": offset,
                                               "notamsOnly": "false", "radius": 10}, headers=HEADERS, timeout=60)
                r.raise_for_status()
                j = r.json()
                break
            except (requests.RequestException, ValueError) as e:
                error = e
                time.sleep(5 * (i + 1))
        else:
            raise RuntimeError(f"No se pudo consultar {aerodromo} en la FAA: {error}")
        lista = j.get("notamList") or []
        for x in lista:
            texto = (x.get("icaoMessage") or "").replace("\r", "").strip()
            m = re.match(r"([A-Z]\d{4}/\d{2})\s+NOTAM([NRC])(?:\s+([A-Z]\d{4}/\d{2}))?", texto)
            ma = re.search(r"A\)\s*([A-Z]{4})", texto)
            if not m or (ma and ma.group(1) != aerodromo):
                continue
            mq = re.search(r"Q\)\s*[A-Z]{4}/(Q[A-Z]{4})/", texto)
            q = mq.group(1) if mq else ""
            b = re.search(r"B\)\s*(\d{10})", texto)
            c = re.search(r"C\)\s*(\d{10}|PERM)", texto)
            desc = " / ".join(v for v in (OBJETO.get(q[1:3], ""), CONDICION.get(q[3:5], "")) if v)
            if any(o.id == m.group(1) for o in out):
                continue
            out.append(Notam(id=m.group(1), tipo=m.group(2), reemplaza=m.group(3) or "", aerodromo=aerodromo,
                             codigo_q=q, descripcion=desc,
                             desde=_fecha_notam(b.group(1)) if b else "",
                             hasta=("Permanente" if c and c.group(1) == "PERM" else _fecha_notam(c.group(1)) if c else ""),
                             texto=texto))
        offset += len(lista)
        if not lista or offset >= int(j.get("totalNotamCount") or 0):
            break
    return out


ANAC_URL = "https://ais.anac.gob.ar/notam/pib"     # consulta (solo POST)
ANAC_PAGINA = "https://ais.anac.gob.ar/notam"      # página del formulario (cookies y token)
import threading
ANAC_LOCK = threading.Lock()  # la ANAC limita las consultas seguidas (429): de a una, con pausa


def inferir_q(e: str) -> str:
    """Código Q aproximado a partir del texto, para NOTAM que la ANAC publica sin campo Q)."""
    t = e.upper()
    reglas = [
        (r"\bTWR\b.*\bHR\b", "QSTAH"), (r"\bAPP\b.*\bHR\b", "QSPAH"), (r"\bAFIS\b.*\bHR\b", "QSFAH"),
        (r"\bARO\b.*\bHR\b", "QSBAH"), (r"\bAIS\b.*\bHR\b", "QOAAH"), (r"\b(?:OMA|MET)\b.*\bHR\b", "QFMAH"),
        (r"\bCUST\b.*\bHR\b", "QFZAH"), (r"\bAD\b.*\bHR\b", "QFAAH"),
        (r"\bAD\s+(?:IS\s+)?CLSD\b", "QFALC"), (r"\bRWY\b[\s\d/LRC]*\bCLSD\b", "QMRLC"),
        # correcciones de cartas de aproximación/salida (no son fallas de radioayudas ni de pista)
        (r"\bIAC\b|\bSID\b|\bSTAR\b|\bRNP\b.*\bMNM\b", "QPIXX"),
        (r"\bGP\b|GLIDE\s*PATH", "QIGAS"), (r"\bLOC\b|LOCALIZER", "QILAS"), (r"\bILS\b(?!.*\bIAC\b)", "QICAS"),
        (r"\bVOR\s*/\s*DME\b", "QNMAS"), (r"\bVOR\b", "QNVAS"), (r"\bNDB\b", "QNBAS"), (r"\bDME\b", "QNDAS"),
        (r"\bRFF\b|\bSSEI\b|\bSEI\b|FIRE\s*FIGHTING|SALVAMENTO\s+Y\s+EXTINCI", "QFFXX"),
        (r"\bFUEL\b|COMBUSTIBLE|\bAVGAS\b|\bJET\s*A-?1\b|\bJP-?1\b|\b100\s*LL\b", "QFUXX"),
        (r"\bRWY\b", "QMRXX"), (r"\bTWY\b", "QMXXX"),
    ]
    for patron, q in reglas:
        if re.search(patron, t):
            return q
    return "QXXXX"


def obtener_notams_anac(sesion: requests.Session, aerodromo: str, local: str) -> list[Notam]:
    """NOTAM activos publicados por la ANAC (ais.anac.gob.ar), por designador local (p. ej. ECA = SAWC).
    La ANAC no publica los campos Q) ni D): el código Q se infiere del texto y el horario queda en E)."""
    ultimo = None
    with ANAC_LOCK:
        for i in range(3):
            try:
                # Primero se abre la página del formulario (cookies de sesión y, si hay, token CSRF)
                datos = {"indicador": local}
                cab = dict(HEADERS, Referer=ANAC_PAGINA, **{"X-Requested-With": "XMLHttpRequest"})
                try:
                    g = sesion.get(ANAC_PAGINA, headers=HEADERS, timeout=60)
                    tok = re.search(r'name="csrf-token"\s+content="([^"]+)"', g.text) or \
                        re.search(r'name="_token"\s+(?:type="hidden"\s+)?value="([^"]+)"', g.text)
                    if tok:
                        datos["_token"] = tok.group(1)
                        cab["X-CSRF-TOKEN"] = tok.group(1)
                except requests.RequestException:
                    pass  # sin la página igual se intenta la consulta
                time.sleep(2)
                r = sesion.post(ANAC_URL, data=datos, headers=cab, timeout=60)
                if r.status_code == 500 and "notice" in r.text:
                    time.sleep(3)
                    return []  # la ANAC responde así cuando el lugar no tiene NOTAM activos
                if r.status_code == 429:  # demasiadas consultas: esperar lo que pida y reintentar
                    espera = int(r.headers.get("Retry-After", "0") or 0) or 20 * (i + 1)
                    ultimo = requests.HTTPError(f"429 Too Many Requests (espera {espera} s)")
                    time.sleep(min(espera, 45))
                    continue
                r.raise_for_status()
                time.sleep(3)
                break
            except requests.RequestException as e:
                ultimo = e
                time.sleep(5 * (i + 1))
        else:
            raise RuntimeError(f"No se pudo consultar {aerodromo} en la ANAC: {ultimo}")
    sopa = BeautifulSoup(r.text, "html.parser")
    out = []
    for tr in sopa.select("tbody tr"):
        celdas = tr.find_all("td")
        if len(celdas) < 2:
            continue
        lugar = [p.get_text(" ", strip=True) for p in celdas[0].find_all("p")]
        info = [p for p in celdas[1].find_all("p")]
        m = re.match(r"([A-Z])(\d{4})/(\d{2})(\d{2})", lugar[0] if lugar else "")
        if not m or len(info) < 3:
            continue
        nid = f"{m.group(1)}{m.group(2)}/{m.group(4)}"
        desde = re.sub(r"\s+", " ", info[0].get_text(" ", strip=True)).replace("Desde:", "").strip()
        hasta = re.sub(r"\s+", " ", info[1].get_text(" ", strip=True)).replace("Hasta:", "").strip()
        corte = info[2].find(id="versionbreak")
        if corte:
            for x in list(corte.next_siblings):
                x.extract()
            corte.extract()
        e = re.sub(r"\s+", " ", info[2].get_text(" ", strip=True))

        def fmt(f):  # '2026-11-26 08:00:00' -> ('2611260800', '26/11/26 08:00')
            mm = re.match(r"(\d{2})(\d{2})-(\d{2})-(\d{2}) (\d{2}):(\d{2})", f)
            if not mm:
                return None, ("Permanente" if f.upper().startswith("PERM") else f)
            return f"{mm.group(2)}{mm.group(3)}{mm.group(4)}{mm.group(5)}{mm.group(6)}", \
                f"{mm.group(4)}/{mm.group(3)}/{mm.group(2)} {mm.group(5)}:{mm.group(6)}"
        b10, desde_txt = fmt(desde)
        c10, hasta_txt = fmt(hasta)
        q = inferir_q(e)
        texto = (f"{nid} NOTAMN\nQ) SAVF/{q}/IV/BO/A/000/999/\nA) {aerodromo}\n"
                 f"B) {b10 or ''} C) {c10 or 'PERM'}\nE) {e}")
        out.append(Notam(id=nid, tipo="N", reemplaza="", aerodromo=aerodromo, codigo_q=q,
                         descripcion=" / ".join(v for v in (OBJETO.get(q[1:3], ""), CONDICION.get(q[3:5], "")) if v),
                         desde=desde_txt, hasta=hasta_txt, texto=texto))
    return out


def obtener_notams_argentina(sesion: requests.Session, aerodromo: str, local: str) -> list[Notam]:
    """Fuente oficial: la ANAC. Cada NOTAM se completa con su texto OACI completo (campos Q y D)
    desde el buscador de la FAA cuando está ahí. Si la ANAC no responde, se usa solo la FAA."""
    try:
        anac = obtener_notams_anac(sesion, aerodromo, local)
    except RuntimeError as e:
        print(f"{e} · se usa el buscador de la FAA", file=sys.stderr)
        FALLA_PRIMARIA.add(aerodromo)
        return obtener_notams_faa(sesion, aerodromo)
    try:
        faa = {n.id: n for n in obtener_notams_faa(sesion, aerodromo)}
    except RuntimeError:
        faa = {}
    return [faa.get(n.id, n) for n in anac]


def _get_con_reintentos(sesion: requests.Session, params: dict, intentos: int = 3) -> str:
    ultimo_error = None
    for i in range(intentos):
        try:
            r = sesion.get(BASE_URL, params=params, headers=HEADERS, timeout=60)
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:
            ultimo_error = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"No se pudo consultar {params.get('designador')}: {ultimo_error}")


# --------------------------------------------------------------------------- #
# Estado
# --------------------------------------------------------------------------- #

def cargar_estado() -> dict[str, str]:
    if ESTADO_PATH.exists():
        return json.loads(ESTADO_PATH.read_text(encoding="utf-8"))
    return {}


def cargar_seguimiento() -> dict | None:
    """None si es la primera revisión (no hay con qué comparar)."""
    if SEGUIMIENTO_PATH.exists():
        return json.loads(SEGUIMIENTO_PATH.read_text(encoding="utf-8"))
    return None


def guardar_seguimiento(seg: dict) -> None:
    SEGUIMIENTO_PATH.parent.mkdir(parents=True, exist_ok=True)
    SEGUIMIENTO_PATH.write_text(json.dumps(seg, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8")


def guardar_estado(vistos: dict[str, str]) -> None:
    limite = datetime.now(timezone.utc) - timedelta(days=DIAS_RETENCION)
    vistos = {k: v for k, v in vistos.items() if datetime.fromisoformat(v) >= limite}
    ESTADO_PATH.parent.mkdir(parents=True, exist_ok=True)
    ESTADO_PATH.write_text(json.dumps(vistos, indent=2, sort_keys=True), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Correo
# --------------------------------------------------------------------------- #

PATRONES_CIERRE = [re.compile(p, re.IGNORECASE) for p in (
    r"\bAD\s+(?:IS\s+)?CLSD\b", r"\bRWY\b[\s\d/LRC]*\bCLSD\b",
    r"\bCERRAD[OA]S?\b", r"\bCLOSURE\b", r"\bCIERRE\b",
)]


NEGACION = re.compile(r"\b(?:NO|NOT|SIN|UNLESS|EXC)\b(?:\W+\w+){0,4}\W*$", re.IGNORECASE)


def busca_afirmativo(patron: re.Pattern, texto: str):
    """Coincidencias que no están negadas ("NO SE ENCUENTRE RWY 10/28 CLSD" no es un cierre)."""
    return [m for m in patron.finditer(texto) if not NEGACION.search(texto[max(0, m.start() - 40):m.start()])]


def es_cierre(n: Notam) -> bool:
    """Cierre: código Q de cierre (..LC) o texto que lo menciona (sin negación)."""
    if n.codigo_q.endswith("LC"):
        return True
    e = campo_e(n.texto)
    return any(busca_afirmativo(p, e) for p in PATRONES_CIERRE)


def _inicio(n: Notam) -> str:
    """Campo B) (AAMMDDHHMM): sirve para ordenar cronológicamente."""
    m = re.search(r"B\)\s*(\d{10})", n.texto)
    return m.group(1) if m else "9999999999"


def _resumen_e(n: Notam, largo: int = 70) -> str:
    e = re.sub(r"\s+", " ", campo_e(n.texto)).strip()
    return e if len(e) <= largo else e[: largo - 1] + "…"


# --------------------------------------------------------------------------- #
# Evaluación de pistas: ¿el cierre deja el aeródromo sin pista utilizable?
# --------------------------------------------------------------------------- #

_PISTA = r"(\d{2}[LRC]?(?:/\d{2}[LRC]?)?)"
RWY_RE = re.compile(r"\bRWY\s*" + _PISTA, re.IGNORECASE)
# Solo la pista que está junto a la palabra de cierre ("RWY 07/25 CLSD", "CLOSURE OF RWY 07/25"),
# no otras pistas mencionadas en el texto ("NOT INCLUDED INT WITH RWY 01/19").
RWY_CERRADA = [
    re.compile(r"\bRWY\s*" + _PISTA + r"\s*,?\s*(?:IS\s+)?(?:CLSD|CLOSED|CERRAD[AO])", re.IGNORECASE),
    re.compile(r"\b(?:CLOSURE|CIERRE)\s+(?:OF\s+|DE\s+(?:LA\s+)?)?(?:RWY|PISTA)\s*" + _PISTA, re.IGNORECASE),
    re.compile(r"\bPISTA\s*" + _PISTA + r"\s*,?\s*CERRAD[AO]", re.IGNORECASE),
    # orden invertido: "RWY CLSD 11/29", "PISTA CERRADA 10/28"
    re.compile(r"\b(?:RWY|PISTA)\s+(?:IS\s+)?(?:CLSD|CLOSED|CERRAD[AO])\s+(?:RWY\s*)?" + _PISTA, re.IGNORECASE),
]


def _extremos(rwy: str) -> set[str]:
    return {x.strip().upper() for x in rwy.split("/")}


def _intervalo(n: Notam) -> tuple[str, str]:
    b = re.search(r"B\)\s*(\d{10})", n.texto)
    c = re.search(r"C\)\s*(\d{10}|PERM)", n.texto)
    ini = b.group(1) if b else "0000000000"
    fin = "9999999999" if (not c or c.group(1) == "PERM") else c.group(1)
    return ini, fin


def pistas_cerradas(n: Notam):
    """'AD' si cierra el aeródromo completo; conjunto de cabeceras cerradas; vacío si no aplica."""
    e = campo_e(n.texto)
    if n.codigo_q == "QFALC" or re.search(r"\bAD\s+(?:IS\s+)?CLSD\b", e, re.I) \
            or re.search(r"\bAER[OÓ]DROMO\s+CERRADO\b", e, re.I):
        return "AD"
    if not es_cierre(n):
        return set()
    cab = set()
    for rx in RWY_CERRADA:
        for m in busca_afirmativo(rx, e):
            cab |= _extremos(m.group(1))
    if not cab and n.codigo_q == "QMRLC":  # "pista cerrada" sin la frase estándar: primera pista mencionada
        primera = RWY_RE.search(e) or re.search(r"\b(\d{2}[LRC]?/\d{2}[LRC]?)\b", e)
        if primera:
            cab = _extremos(primera.group(1))
    return cab


_RWY_COMPLETA = r"(\d{2}[LRC]?/\d{2}[LRC]?)"
RWY_HABILITADA = [
    re.compile(r"\b(?:ESTABLISHMENT|ESTABLECIMIENTO|HABILITACI[OÓ]N|ACTIVATION|ACTIVACI[OÓ]N|OPENING|APERTURA)\s+"
               r"(?:OF\s+(?:THE\s+)?|DE\s+(?:LA\s+)?)?(?:NEW\s+|NUEVA\s+)?(?:TEMPORARY\s+|TEMPORAL\s+)?(?:RWY|PISTA)\s*"
               + _RWY_COMPLETA, re.IGNORECASE),
    re.compile(r"\b(?:NEW|NUEVA|TEMPORARY|TEMPORAL)\s+(?:RWY|PISTA)\s*" + _RWY_COMPLETA, re.IGNORECASE),
    re.compile(r"\b(?:RWY|PISTA)\s*" + _RWY_COMPLETA + r"\s*,?\s*(?:IS\s+|SE\s+ENCUENTRA\s+)?"
               r"(?:AVBL|AVAILABLE|OPEN|ENABLED|HABILITADA|OPERATIVA|IN\s+SER(?:VICE)?)\b"
               r"(?!\s+(?:ONLY\s+)?(?:FOR\s+TAXI|PARA\s+RODAJE))", re.IGNORECASE),
]


def pistas_habilitadas(n: Notam) -> set[str]:
    """Pistas que el NOTAM habilita o declara disponibles (p. ej. 'ESTABLISHMENT OF RWY 08/26')."""
    e = campo_e(n.texto)
    cerradas = pistas_cerradas(n)
    out = set()
    for rx in RWY_HABILITADA:
        for m in busca_afirmativo(rx, e):
            p = m.group(1).upper()
            if cerradas == "AD" or (cerradas and _extremos(p) <= cerradas):
                continue
            out.add(p)
    return out


def _se_superponen(a, b) -> bool:
    return any(s1 < e2 and s2 < e1 for s1, e1 in a for s2, e2 in b)


def es_radioayuda(n: Notam) -> bool:
    """Radioayudas: VOR, DME, NDB, VOR/DME, VORTAC (QN..), ILS, LOC, GP (QI..)."""
    return n.codigo_q[:2] in ("QN", "QI")


def es_horario(n: Notam) -> bool:
    """NOTAM de horas de servicio (QxxAH): aeródromo, torre, ARO, MET, AIS."""
    return n.codigo_q.endswith("AH")


# Condición de pista y combustible: se configuran en config.json ("condicion_pista", "combustible").
# Cada regla: códigos Q que cuentan siempre, y códigos Q que cuentan solo si el texto calza con un patrón.
REGLAS_EXTRA: dict[str, tuple[list[str], list[str], list[re.Pattern]]] = {}


def _cumple_regla(n: Notam, nombre: str) -> bool:
    regla = REGLAS_EXTRA.get(nombre)
    if not regla:
        return False
    codigos, codigos_texto, patrones = regla
    if _calza_codigo(n.codigo_q, codigos):
        return True
    if _calza_codigo(n.codigo_q, codigos_texto):
        e = campo_e(n.texto)
        return any(busca_afirmativo(p, e) for p in patrones)
    return False


def es_combustible(n: Notam) -> bool:
    """Disponibilidad de combustible (QFU.. o texto que menciona FUEL, COMBUSTIBLE, AVGAS, JET A1...)."""
    return _cumple_regla(n, "combustible")


def es_condicion_pista(n: Notam) -> bool:
    """Condición de la superficie de la pista (QMRH..: agua, nieve, hielo, frenado, fricción, RWYCC...)."""
    return _cumple_regla(n, "condicion_pista")


SSEI_MINIMA = 5  # categoría mínima de salvamento y extinción de incendios (config.json → "ssei")
_ROMANO = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10}


def es_ssei(n: Notam) -> bool:
    """Servicio de salvamento y extinción de incendios (SSEI / SEI / RFF): QFF.. o texto que lo menciona."""
    return _cumple_regla(n, "ssei")


def categoria_ssei(n: Notam) -> int | None:
    """Categoría SSEI que queda vigente según el NOTAM (la última que menciona el texto); 0 si no hay servicio."""
    e = campo_e(n.texto).upper()
    if re.search(r"\b(?:NOT\s+AVBL|U/S|NO\s+DISPONIBLE|SIN\s+SERVICIO|NIL)\b", e) and not re.search(r"\bCAT", e):
        return 0
    cats = re.findall(r"\bCAT(?:EGOR(?:Y|[IÍ]A))?\.?\s*:?\s*(10|[1-9]|X|IX|VIII|VII|VI|IV|V|III|II|I)\b", e)
    if not cats:
        return None
    c = cats[-1]
    return int(c) if c.isdigit() else _ROMANO.get(c)


def evaluar_ssei(n: Notam) -> tuple[str, str]:
    cat = categoria_ssei(n)
    minimo = f"CAT {SSEI_MINIMA}"
    if cat is None:
        if re.search(r"\bHR\b|HORARIO|HOURS", campo_e(n.texto).upper()):
            return "SSEI", f"cambio de horario del SSEI: fuera de ese horario no hay servicio (mínimo DAP: {minimo})"
        return "SSEI", f"revisar la categoría en el texto (mínimo DAP: {minimo})"
    if cat == 0:
        return "BAJO MÍNIMO", f"sin SSEI · mínimo DAP: {minimo}"
    if cat < SSEI_MINIMA:
        return "BAJO MÍNIMO", f"SSEI CAT {cat} · bajo el mínimo DAP ({minimo})"
    return "CUMPLE", f"SSEI CAT {cat} · cumple el mínimo DAP ({minimo})"


def categoria(n: Notam) -> str:
    """Un solo tipo por NOTAM, en este orden de prioridad."""
    if es_cierre(n):
        return "cierre"
    if es_ssei(n):
        return "ssei"
    if es_radioayuda(n):
        return "radioayuda"
    if es_horario(n):
        return "horario"
    if es_combustible(n):
        return "combustible"
    if es_condicion_pista(n):
        return "condicion"
    return "otro"


def resumen_horario(n: Notam) -> str:
    """Frase corta, p. ej. 'Aeródromo: DLY 0400-1900 UTC · resto: O/R ONLY SAN, HUM AND SAR FLT'."""
    d = gantt.campo_d(n.texto) or "ver texto"
    e = re.sub(r"\s+", " ", campo_e(n.texto)).strip()
    # lo que el campo E) agrega además de "XX HR SER" (días, excepciones, 'REST CLSD', etc.)
    extra = re.sub(r"^.*?\bHR\s+SER\b[.,]?\s*", "", e).strip()
    return f"{OBJETO.get(n.codigo_q[1:3], n.codigo_q)}: {d} UTC" + (f" · {extra}" if extra else "")


def tramos_fuera_de_horario(n: Notam):
    """Para el horario del AERÓDROMO (QFAAH): los tramos fuera de servicio, para la carta Gantt (en rojo)."""
    if n.codigo_q != "QFAAH" or not gantt.campo_d(n.texto):
        return []
    abierto, exacto = gantt.intervalos(n.texto)
    if not exacto:
        return []
    ini, fin = gantt.limites(n.texto)
    fin = min(fin, datetime.now(timezone.utc) + timedelta(days=120))
    out, t = [], ini
    for s, e in sorted(abierto):
        if s > t:
            out.append((t, s, "TOTAL", n.id, True))
        t = max(t, e)
    if t < fin:
        out.append((t, fin, "TOTAL", n.id, True))
    return out


def tramos_evaluados(n: Notam, vigentes: list[Notam], pistas: list[str]):
    """Tramos horarios del cierre, cada uno con su evaluación (para la carta Gantt)."""
    pc = pistas_cerradas(n)
    tramos, exacto = gantt.intervalos(n.texto)
    if pc == "AD" or not pistas:
        etq = "TOTAL" if pc else ""
        return [(s, e, etq, n.id, exacto) for s, e in tramos]
    propias = {p for p in pistas if _extremos(p) & pc}
    if not propias:
        return [(s, e, "SIN IMPACTO", n.id, exacto) for s, e in tramos]
    otros = []
    for o in vigentes:
        if o.id == n.id or o.tipo == "C":
            continue
        po = pistas_cerradas(o)
        if po:
            otros.append((po, gantt.intervalos(o.texto)[0]))
    out = []
    for s, e in tramos:
        # se parte el tramo en los bordes de los otros cierres, para evaluar cada pedazo por separado
        cortes = {s, e}
        for _po, tr in otros:
            for s2, e2 in tr:
                if s < s2 < e:
                    cortes.add(s2)
                if s < e2 < e:
                    cortes.add(e2)
        cortes = sorted(cortes)
        for a, b in zip(cortes, cortes[1:]):
            cerradas = set(propias)
            total_ad = False
            for po, tr in otros:
                if _se_superponen([(a, b)], tr):
                    if po == "AD":
                        total_ad = True
                    else:
                        cerradas |= {p for p in pistas if _extremos(p) & po}
            etq = "TOTAL" if total_ad or len(cerradas) == len(pistas) else "PARCIAL"
            if out and out[-1][2] == etq and out[-1][1] == a:
                out[-1] = (out[-1][0], b, etq, n.id, exacto)  # se junta con el pedazo anterior
            else:
                out.append((a, b, etq, n.id, exacto))
    return out


def evaluar_cierre(n: Notam, vigentes: list[Notam], pistas: list[str]) -> tuple[str, str]:
    """Evaluación del cierre, con su horario (campo D) cuando el cierre no es continuo."""
    etq, det = _evaluar_cierre(n, vigentes, pistas)
    d = gantt.campo_d(n.texto)
    if etq in ("TOTAL", "PARCIAL") and d:
        d = " ".join(d.split())
        det += f" · horario del cierre: {d} UTC" if len(d) <= 45 else " · cierre por horas (ver horario en el texto)"
    return etq, det


def _evaluar_cierre(n: Notam, vigentes: list[Notam], pistas: list[str]) -> tuple[str, str]:
    """Clasifica un cierre: TOTAL, PARCIAL o SIN IMPACTO, con una explicación corta.

    pistas: pistas del aeródromo que sirven a la operación (config "pistas").
    Si el aeródromo no está en esa lista, se asume que tiene una sola pista.
    Los cierres se cruzan hora a hora según su horario (campo D). Si el cierre es TOTAL solo en
    parte de su vigencia (cuando coincide con otro cierre), la explicación dice en qué horas.
    """
    pc = pistas_cerradas(n)
    if pc == "AD":
        return "TOTAL", "aeródromo cerrado"
    if not pc:
        return "", ""
    if not pistas:
        return "TOTAL", "única pista del aeródromo"
    cerradas = {p for p in pistas if _extremos(p) & pc}
    if not cerradas:
        return "SIN IMPACTO", f"la pista cerrada no se usa en la operación; opera RWY {', '.join(pistas)}"
    tramos_n = gantt.intervalos(n.texto)[0]
    for o in vigentes:
        if o.id == n.id or o.tipo == "C":
            continue
        po = pistas_cerradas(o)
        if not po:
            continue
        if _se_superponen(tramos_n, gantt.intervalos(o.texto)[0]):  # cerrados a la misma hora
            if po == "AD":
                return "TOTAL", f"coincide con el cierre del aeródromo ({o.id})"
            cerradas |= {p for p in pistas if _extremos(p) & po}
    libres = [p for p in pistas if p not in cerradas]
    if not libres:
        if len(pistas) == 1:
            return "TOTAL", f"RWY {pistas[0]} es la única pista utilizable"
        # Hora a hora: ¿es TOTAL todo el tiempo o solo cuando coincide con otro cierre?
        tramos = tramos_evaluados(n, vigentes, pistas)
        tot = [(s, e) for s, e, etq, _i, _x in tramos if etq == "TOTAL"]
        par = [t for t in tramos if t[2] == "PARCIAL"]
        if tot and par:
            # pistas abiertas en los ratos PARCIAL (las que quedan libres en todos ellos)
            abiertas = None
            for ps, pe, _etq, _i, _x in par:
                cer = {p for p in pistas if _extremos(p) & pc}
                for o in vigentes:
                    if o.id != n.id and o.tipo != "C":
                        po = pistas_cerradas(o)
                        if po and po != "AD" and _se_superponen([(ps, pe)], gantt.intervalos(o.texto)[0]):
                            cer |= {p for p in pistas if _extremos(p) & po}
                libres_seg = {p for p in pistas if p not in cer}
                abiertas = libres_seg if abiertas is None else (abiertas & libres_seg or abiertas | libres_seg)
            libres_par = [p for p in pistas if p in (abiertas or set())]
            horas = ", ".join(f"{s:%d/%m %H:%M}–{e:%H:%M}" if s.date() == e.date()
                              else f"{s:%d/%m %H:%M}–{e:%d/%m %H:%M}" for s, e in tot[:3])
            mas = f" y {len(tot) - 3} tramo(s) más" if len(tot) > 3 else ""
            return "TOTAL", (f"TOTAL solo cuando coincide con otro cierre: {horas}{mas} UTC; "
                             f"el resto PARCIAL (sigue operativa RWY {', '.join(libres_par)})")
        return "TOTAL", "todas las pistas utilizables tienen cierre a la misma hora"
    return "PARCIAL", "sigue operativa RWY " + ", ".join(libres)


def armar_correo(nuevos: list[Notam], orden: list[str] | None = None,
                 evaluacion: dict | None = None, zonas: dict | None = None) -> tuple[str, str]:
    """orden: lista de aeródromos (p. ej. de norte a sur) que define el orden del correo."""
    orden = orden or sorted({n.aerodromo for n in nuevos})
    evaluacion = evaluacion or {}
    zonas = zonas or {}
    pos = {ad: i for i, ad in enumerate(orden)}
    clave = lambda x: (pos.get(x.aerodromo, len(pos)), x.aerodromo, _inicio(x))
    cierres = sorted((n for n in nuevos if es_cierre(n)), key=clave)
    otros = sorted((n for n in nuevos if not es_cierre(n)), key=clave)
    aerodromos = ", ".join(sorted({n.aerodromo for n in nuevos}, key=lambda a: (pos.get(a, len(pos)), a)))

    conteo = []
    if cierres:
        totales = sum(1 for n in cierres if evaluacion.get(n.id, ("",))[0] == "TOTAL")
        conteo.append(f"{len(cierres)} cierre(s)" + (f", {totales} TOTAL" if totales else ""))
    if otros:
        conteo.append(f"{len(otros)} aviso(s) de pista")
    asunto = f"NOTAM {aerodromos}: {' y '.join(conteo)}"

    def linea(n: Notam) -> str:
        etq, det = evaluacion.get(n.id, ("", ""))
        txt = f"  {n.aerodromo}  {n.id:<9}  {n.desde} → {n.hasta}  {_resumen_e(n)}"
        if etq:
            txt += f"\n      ↳ {etq}: {det}"
        return txt

    def bloque(titulo: str, lista: list[Notam]) -> list[str]:
        if not lista:
            return []
        out, zona_actual = [titulo], None
        for n in lista:
            z = zonas.get(n.aerodromo)
            if z and z != zona_actual:
                out.append(f" {z.upper()}")
                zona_actual = z
            out.append(linea(n))
        return out + [""]

    def detalle(n: Notam) -> str:
        cab = f"{n.aerodromo} — {n.id}"
        if n.tipo == "R":
            cab += f" (reemplaza {n.reemplaza})"
        etq, det = evaluacion.get(n.id, ("", ""))
        ev = f"Evaluación: {etq} ({det})\n" if etq else ""
        return (
            f"{cab}\n"
            f"{n.descripcion}\n"
            f"{ev}"
            f"Vigencia (UTC): {n.desde} → {n.hasta}\n\n"
            f"{n.texto}\n"
            f"{BASE_URL}?designador={n.aerodromo}\n"
        )

    resumen = bloque("CIERRES:", cierres) + bloque("ESTADO DE PISTA:", otros)

    separador = "\n" + "-" * 60 + "\n\n"
    cuerpo = (
        "Resumen (horas UTC):\n\n"
        + "\n".join(resumen)
        + "\n" + "=" * 60 + "\nDETALLE\n" + "=" * 60 + "\n\n"
        + separador.join(detalle(n) for n in cierres + otros)
        + "\n\nAviso automático. Verifique siempre en la fuente oficial (AIP Chile / DGAC)."
    )
    return asunto, cuerpo


def que_se_cierra(n: Notam) -> str:
    """Frase corta: "Aeródromo cerrado", "RWY 07/25 cerrada" o el inicio del texto si no se puede leer."""
    pc = pistas_cerradas(n)
    if pc == "AD":
        return "Aeródromo cerrado"
    e = campo_e(n.texto)
    for rx in RWY_CERRADA:
        ms = busca_afirmativo(rx, e)
        if ms:
            return "RWY " + ", ".join(dict.fromkeys(m.group(1).upper() for m in ms)) + " cerrada"
    return _resumen_e(n, 45)


def armar_correo_corto(nuevos: list[Notam], orden: list[str], evaluacion: dict,
                       ahora: datetime, errores: list[str] | None = None, levantados: list[dict] | None = None,
                       avisos_fuente: list[str] | None = None, sugerencias: list[dict] | None = None) -> tuple[str, str]:
    """Correo breve, siempre (también sin novedades): lo esencial; el detalle va en el PDF adjunto."""
    pos = {ad: i for i, ad in enumerate(orden)}
    clave = lambda x: (pos.get(x.aerodromo, len(pos)), _inicio(x))
    de = lambda cat: sorted((n for n in nuevos if categoria(n) == cat), key=clave)
    cierres, radio, horarios = de("cierre"), de("radioayuda"), de("horario")
    combustible, condicion, otros = de("combustible"), de("condicion"), de("otro")
    ssei = de("ssei")
    ssei_bajo = [n for n in ssei if evaluacion.get(n.id, ("",))[0] == "BAJO MÍNIMO"]
    totales = [n for n in cierres if evaluacion.get(n.id, ("",))[0] == "TOTAL"]
    ads_tot = list(dict.fromkeys(n.aerodromo for n in totales))
    local = ahora.astimezone(ZoneInfo("America/Santiago"))

    partes = []
    if cierres:
        partes.append(f"{len(cierres)} cierre(s) nuevo(s)" + (f" · TOTAL en {', '.join(ads_tot)}" if ads_tot else ""))
    if radio:
        partes.append(f"{len(radio)} radioayuda(s)")
    if horarios:
        partes.append(f"{len(horarios)} horario(s)")
    if ssei:
        partes.append(f"{len(ssei)} de SSEI")
    if condicion:
        partes.append(f"{len(condicion)} condición(es) de pista")
    if combustible:
        partes.append(f"{len(combustible)} de combustible")
    if otros:
        partes.append(f"{len(otros)} aviso(s) de pista")
    levantados = levantados or []
    avisos_fuente = avisos_fuente or []
    sugerencias_nuevas = [x for x in (sugerencias or []) if x.get("nueva")]
    if nuevos:
        asunto = f"NOTAM {local:%d/%m %H:%M} HL · Hay {len(nuevos)} NOTAM nuevo(s)" + \
                 (f" · cierre TOTAL en {', '.join(ads_tot)}" if ads_tot else "")
    else:
        asunto = f"NOTAM {local:%d/%m %H:%M} HL · No hay NOTAMs nuevos"
    if ssei_bajo:
        asunto += f" · SSEI bajo CAT {SSEI_MINIMA} en {', '.join(dict.fromkeys(n.aerodromo for n in ssei_bajo))}"
    if levantados:
        asunto += f" · {len(levantados)} cierre(s) levantado(s)"
    if avisos_fuente or errores:
        asunto += " · FUENTE SIN RESPUESTA"

    # Cuerpo breve: solo dice si hay NOTAM nuevos y de qué tipo; todo el detalle va en el PDF adjunto.
    lineas = [f"Alertas NOTAM · Red DAP · revisión {local:%d/%m/%Y %H:%M} hora de Chile ({ahora:%H:%M} UTC)", ""]
    if errores:
        lineas += ["ATENCIÓN · sin datos de estos aeródromos (revíselos en la fuente oficial):"] + \
                  [f"• {x}" for x in errores] + [""]
    if avisos_fuente:
        lineas += ["ATENCIÓN · fuente sin respuesta:"] + [f"• {a}" for a in avisos_fuente] + [""]
    if not nuevos:
        lineas.append("No hay NOTAMs nuevos desde la revisión anterior.")
    else:
        ads = list(dict.fromkeys(n.aerodromo for n in cierres + radio + horarios + ssei + condicion + combustible + otros))
        lineas.append(f"Hay {len(nuevos)} NOTAM nuevo(s) en {', '.join(ads)}:")
        if cierres:
            lineas.append(f"• {len(cierres)} cierre(s)" + (f", con cierre TOTAL en {', '.join(ads_tot)}" if ads_tot else ""))
        if radio:
            lineas.append(f"• {len(radio)} de radioayudas ({', '.join(dict.fromkeys(n.aerodromo for n in radio))})")
        if horarios:
            lineas.append(f"• {len(horarios)} de horario ({', '.join(dict.fromkeys(n.aerodromo for n in horarios))})")
        if ssei:
            lineas.append(f"• {len(ssei)} de SSEI ({', '.join(dict.fromkeys(n.aerodromo for n in ssei))})"
                          + (f", bajo CAT {SSEI_MINIMA} en {', '.join(dict.fromkeys(n.aerodromo for n in ssei_bajo))}"
                             if ssei_bajo else ""))
        if condicion:
            lineas.append(f"• {len(condicion)} de condición de pista ({', '.join(dict.fromkeys(n.aerodromo for n in condicion))})")
        if combustible:
            lineas.append(f"• {len(combustible)} de combustible ({', '.join(dict.fromkeys(n.aerodromo for n in combustible))})")
        if otros:
            lineas.append(f"• {len(otros)} de estado de pista ({', '.join(dict.fromkeys(n.aerodromo for n in otros))})")
    if levantados:
        lineas.append(f"Cierre(s) levantado(s) antes de su término: "
                      + ", ".join(f"{x['ad']} ({x['id']})" for x in levantados) + ".")
    for x in sugerencias_nuevas:
        lineas.append(f"Posible pista temporal: {x['ad']} RWY {x['pista']} habilitada por {x['id']} "
                      f"(hasta {x['hasta']}); no está entre las pistas utilizables configuradas.")
    lineas.append("")
    lineas += ["El detalle, y un anexo con todos los NOTAM vigentes, está en el PDF adjunto.", "",
               "Aviso automático. Herramienta de apoyo: no reemplaza la consulta oficial de NOTAM."]
    return asunto, "\n".join(lineas)


def enviar_correo(asunto: str, cuerpo: str, imagenes: list[Path] | None = None,
                  adjunto: Path | None = None, urgente: bool = False) -> None:
    host = os.environ["SMTP_HOST"]
    puerto = int(os.environ.get("SMTP_PORT", "465"))
    usuario = os.environ["SMTP_USER"]
    clave = os.environ["SMTP_PASSWORD"]
    remitente = os.environ.get("MAIL_FROM") or usuario
    lista = (os.environ.get("MAIL_TO_URGENTE") or "") if urgente else ""
    destinatarios = [d.strip() for d in (lista or os.environ["MAIL_TO"]).split(",") if d.strip()]
    copia = [d.strip() for d in (os.environ.get("MAIL_CC") or "").split(",") if d.strip()]

    msg = EmailMessage()
    if PREFIJO_ASUNTO and not asunto.startswith(PREFIJO_ASUNTO):
        asunto = f"{PREFIJO_ASUNTO} {asunto}"
    msg["Subject"] = asunto
    if urgente:  # alta prioridad: Outlook y Gmail lo marcan como importante
        msg["X-Priority"] = "1"
        msg["Importance"] = "High"
    msg["From"] = remitente
    msg["To"] = ", ".join(destinatarios)
    if copia:
        msg["Cc"] = ", ".join(copia)
    msg.set_content(cuerpo)
    if adjunto and Path(adjunto).exists():
        msg.add_attachment(Path(adjunto).read_bytes(), maintype="application", subtype="pdf",
                           filename=Path(adjunto).name)
        imagenes = []  # con PDF, el correo va corto y sin imágenes
    imagenes = [Path(i) for i in (imagenes or []) if Path(i).exists()]
    if imagenes:
        import html as _html
        resumen, _, detalle = cuerpo.partition("=" * 60)
        imgs = "".join(f'<p><img src="cid:gantt{k}@notam" alt="Carta Gantt de cierres (UTC)" '
                       f'style="width:100%;max-width:900px;height:auto"></p>' for k in range(len(imagenes)))
        msg.add_alternative(
            '<div style="font-family:Arial,sans-serif;color:#1F1F1F">' + imgs +
            f'<pre style="font-family:Consolas,Courier New,monospace;font-size:12px;white-space:pre-wrap">{_html.escape(resumen)}'
            f'{"=" * 60}{_html.escape(detalle)}</pre></div>', subtype="html")
        for k, im in enumerate(imagenes):
            msg.get_payload()[1].add_related(im.read_bytes(), "image", "png", cid=f"<gantt{k}@notam>")

    contexto = ssl.create_default_context()
    if puerto == 465:
        with smtplib.SMTP_SSL(host, puerto, context=contexto, timeout=60) as s:
            s.login(usuario, clave)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, puerto, timeout=60) as s:
            s.starttls(context=contexto)
            s.login(usuario, clave)
            s.send_message(msg)


# --------------------------------------------------------------------------- #
# Filtro
# --------------------------------------------------------------------------- #

def _calza_codigo(codigo: str, lista: list[str]) -> bool:
    """Acepta códigos exactos (QMRLC) o con comodín (QMR*, QF??C)."""
    return any(fnmatch.fnmatchcase(codigo, patron) for patron in lista)


def campo_e(texto: str) -> str:
    """Texto del campo E) (lo que dice el NOTAM en lenguaje claro)."""
    m = re.search(r"E\)\s*(.*?)(?:\n[FG]\)|$)", texto, re.DOTALL)
    return m.group(1) if m else ""


def es_relevante(n: Notam, codigos: list[str], codigos_texto: list[str],
                 patrones_texto: list[re.Pattern]) -> bool:
    # Regla 1: el código Q indica cierre (p. ej. QMRLC, QFALC).
    if _calza_codigo(n.codigo_q, codigos):
        return True
    # Regla 2: NOTAM de aeródromo/pista en texto libre que menciona un cierre.
    if _calza_codigo(n.codigo_q, codigos_texto):
        e = campo_e(n.texto)
        return any(busca_afirmativo(p, e) for p in patrones_texto)
    return False


# --------------------------------------------------------------------------- #
# Aviso inmediato (revisiones intermedias)
# --------------------------------------------------------------------------- #

URGENTE_PATH = AQUI / "estado" / "urgente.json"


def revision_urgente(args, config: dict, nuevos: list[Notam], evaluacion: dict, todos: dict,
                     pistas_cfg: dict, seg_prev: dict | None) -> int:
    """Aviso inmediato (repositorio aparte): avisa solo los cierres que aparecieron desde la revisión
    anterior, que dejan el aeródromo sin pista (TOTAL) y que rigen ya o dentro de las próximas horas.
    Lleva su propio registro (estado/urgente.json), independiente del informe."""
    cfg = config.get("urgente") or {}
    horas = int(cfg.get("horas_adelante", 48))
    niveles = {"TOTAL"} | ({"PARCIAL"} if cfg.get("incluir_parcial") else set())
    ahora = datetime.now(timezone.utc)
    limite = ahora + timedelta(hours=horas)
    estado = json.loads(URGENTE_PATH.read_text(encoding="utf-8")) if URGENTE_PATH.exists() else None
    primera = estado is None
    vistos_u: dict[str, str] = dict((estado or {}).get("vistos", {}))  # id del cierre -> aeródromo

    actuales = {n.id: n for notams in todos.values() for n in notams if n.tipo != "C" and es_cierre(n)}
    alertas = []
    if not primera:
        for nid, n in actuales.items():
            if nid in vistos_u:
                continue
            tramos = [t for t in tramos_evaluados(n, todos.get(n.aerodromo, []), pistas_cfg.get(n.aerodromo, []))
                      if t[2] in niveles and t[0] < limite and t[1] > ahora]
            if tramos:
                alertas.append((n, tramos))
    # registro: los cierres vigentes de los aeródromos consultados; los de aeródromos sin datos se conservan
    nuevo_registro = {nid: ad for nid, ad in vistos_u.items() if ad not in todos}
    nuevo_registro.update({nid: n.aerodromo for nid, n in actuales.items()})

    def guardar():
        if args.dry_run:
            return
        URGENTE_PATH.parent.mkdir(parents=True, exist_ok=True)
        # la fecha cambia una vez al día: así el repositorio registra actividad y GitHub no pausa el horario
        URGENTE_PATH.write_text(json.dumps({"vistos": nuevo_registro, "ultima_revision": f"{ahora:%Y-%m-%d}"},
                                           indent=2, sort_keys=True), encoding="utf-8")

    if primera:
        print(f"Revisión urgente: primera corrida, se registran {len(actuales)} cierres vigentes sin avisar.")
        guardar()
        return 0
    if not alertas:
        print("Revisión urgente: sin cierres nuevos que avisar.")
        guardar()
        return 0

    tz = ZoneInfo("America/Santiago")
    ads = list(dict.fromkeys(n.aerodromo for n, _ in alertas))
    etqs = {t[2] for _, tr in alertas for t in tr}
    tipo = "TOTAL" if "TOTAL" in etqs else "PARCIAL"
    asunto = f"⚠ URGENTE NOTAM · cierre {tipo} nuevo en {', '.join(ads)}"
    lineas = [f"Aviso inmediato · {ahora.astimezone(tz):%d/%m/%Y %H:%M} hora de Chile ({ahora:%H:%M} UTC)", "",
              f"Cierre(s) nuevo(s) que rigen ahora o en las próximas {horas} horas:", ""]
    for n, tramos in alertas:
        s0, e0, etq, _i, _x = tramos[0]
        ev = evaluacion.get(n.id, ("", ""))[1]
        lineas += [f"{n.aerodromo} · {n.id} · {etq}",
                   f"  Desde {s0:%d/%m %H:%M} UTC ({s0.astimezone(tz):%d/%m %H:%M} hora de Chile)"
                   f" hasta {e0:%d/%m %H:%M} UTC ({e0.astimezone(tz):%d/%m %H:%M} hora de Chile)"
                   + (f" · y {len(tramos) - 1} tramo(s) más" if len(tramos) > 1 else ""),
                   f"  Vigencia del NOTAM: {n.desde} – {n.hasta}" + (f" · {ev}" if ev else ""),
                   f"  {_resumen_e(n, 300)}", ""]
    lineas += ["El informe NOTAM Red DAP (12:00 hora de Chile) trae el detalle de todos los NOTAM vigentes.", "",
               "Aviso automático. Herramienta de apoyo: no reemplaza la consulta oficial de NOTAM."]
    cuerpo = "\n".join(lineas)
    print(f"\n{(PREFIJO_ASUNTO + ' ' + asunto).strip()}\n\n{cuerpo}")
    if not args.dry_run:
        enviar_correo(asunto, cuerpo, urgente=True)
        print("Correo urgente enviado.")
    guardar()
    return 0


# --------------------------------------------------------------------------- #
# Principal
# --------------------------------------------------------------------------- #

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="no envía correo ni guarda estado")
    ap.add_argument("--urgente", action="store_true",
                    help="revisión intermedia: solo envía correo si hay un cierre TOTAL nuevo que rige pronto")
    args = ap.parse_args()

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    global PREFIJO_ASUNTO
    PREFIJO_ASUNTO = (config.get("prefijo_asunto") or "").strip()
    # "aerodromos" puede ser una lista o un diccionario {zona: [aeródromos]} (ordenados de norte a sur)
    zonas: dict[str, str] = {}
    if isinstance(config["aerodromos"], dict):
        aerodromos = []
        for zona, lista in config["aerodromos"].items():
            if zona.startswith("_"):
                continue
            for a in lista:
                aerodromos.append(a.strip().upper())
                zonas[a.strip().upper()] = zona
    else:
        aerodromos = [a.strip().upper() for a in config["aerodromos"]]
    pistas_cfg = {k.upper(): list(v) for k, v in (config.get("pistas") or {}).items() if not k.startswith("_")}
    # Pistas temporales (p. ej. por un AIRAC SUP): cuentan como utilizables solo hasta la fecha indicada.
    hoy = datetime.now(timezone.utc).date().isoformat()
    for ad, lista in (config.get("pistas_temporales") or {}).items():
        if ad.startswith("_"):
            continue
        for t in lista:
            if hoy <= t.get("hasta", "9999-12-31") and t["pista"] not in pistas_cfg.setdefault(ad.upper(), []):
                pistas_cfg[ad.upper()].append(t["pista"])
    codigos = [c.strip().upper() for c in config["codigos_q"]]
    regla_texto = config.get("cierres_en_texto") or {}
    codigos_texto = [c.strip().upper() for c in regla_texto.get("codigos_q", [])]
    patrones_texto = [re.compile(p, re.IGNORECASE) for p in regla_texto.get("patrones", [])]
    incluir_cancelaciones = bool(config.get("avisar_cancelaciones", False))
    fuente_faa = {a.strip().upper() for a in config.get("fuente_faa", [])}
    anac_local = {k.upper(): v for k, v in (config.get("anac_local") or {}).items() if not k.startswith("_")}
    codigos_radio = [c.strip().upper() for c in (config.get("radioayudas") or {}).get("codigos_q", [])]
    cfg_hor = config.get("horarios") or {}
    ads_horario = {a.strip().upper() for a in cfg_hor.get("aerodromos", [])}
    codigos_horario = [c.strip().upper() for c in cfg_hor.get("codigos_q", [])]

    global SSEI_MINIMA
    SSEI_MINIMA = int((config.get("ssei") or {}).get("categoria_minima", SSEI_MINIMA))
    for nombre in ("condicion_pista", "combustible", "ssei"):
        r = config.get(nombre) or {}
        REGLAS_EXTRA[nombre] = ([c.strip().upper() for c in r.get("codigos_q", [])],
                                [c.strip().upper() for c in r.get("codigos_texto", [])],
                                [re.compile(p, re.IGNORECASE) for p in r.get("patrones", [])])

    def relevante(n: Notam) -> bool:
        if es_relevante(n, codigos, codigos_texto, patrones_texto):
            return True
        if es_combustible(n) or es_condicion_pista(n) or es_ssei(n):
            return True
        if _calza_codigo(n.codigo_q, codigos_radio):
            return True
        return n.aerodromo in ads_horario and _calza_codigo(n.codigo_q, codigos_horario)

    vistos = cargar_estado()
    ahora = datetime.now(timezone.utc).isoformat(timespec="seconds")
    nuevos: list[Notam] = []
    errores: list[str] = []
    evaluacion: dict[str, tuple[str, str]] = {}
    filas_cal = []  # (ad, tramos de cierre) para el calendario de 3 meses
    radio_vig: list[Notam] = []  # todas las radioayudas con NOTAM vigente
    vigentes: list[Notam] = []  # todos los NOTAM relevantes vigentes, para el anexo del PDF
    horarios_vig: list[Notam] = []  # todos los NOTAM de horario vigentes, para la 1.ª sección del PDF

    # El portal es lento (~15 s por página): se consultan hasta 3 aeródromos
    # a la vez para que cada revisión dure poco (menos minutos de GitHub).
    # Control de plausibilidad: un aeródromo que tenía varios NOTAM y de pronto devuelve cero suele indicar
    # que la fuente cambió su formato (no que se cancelaron todos). Se compara con la revisión anterior.
    seg_prev = cargar_seguimiento()
    conteo_prev = (seg_prev or {}).get("conteo", {})

    def revisar(ad: str, ns: list[Notam], fuente: str) -> list[Notam]:
        k = conteo_prev.get(ad, 0)
        if k >= 3 and not [n for n in ns if n.tipo != "C"]:
            raise RuntimeError(f"{fuente} devolvió 0 NOTAM para {ad} (la revisión anterior tenía {k}); "
                               "posible cambio en la página de la fuente")
        return ns

    def consultar(ad: str):
        try:
            if ad in anac_local:
                return ad, revisar(ad, obtener_notams_argentina(requests.Session(), ad, anac_local[ad]), "ANAC"), None
            if ad in fuente_faa:
                return ad, revisar(ad, obtener_notams_faa(requests.Session(), ad), "FAA"), None
            try:
                return ad, revisar(ad, obtener_notams(requests.Session(), ad), "IFIS (DGAC)"), None
            except RuntimeError as e:  # IFIS no responde: respaldo con el buscador de la FAA
                FALLA_PRIMARIA.add(ad)
                print(f"{e} · se usa el buscador de la FAA", file=sys.stderr)
                try:
                    return ad, revisar(ad, obtener_notams_faa(requests.Session(), ad), "FAA (respaldo)"), None
                except RuntimeError:
                    return ad, [], str(e)
        except RuntimeError as e:
            FALLA_PRIMARIA.add(ad)
            return ad, [], str(e)

    with ThreadPoolExecutor(max_workers=3) as pool:
        resultados = {ad: (n, e) for ad, n, e in pool.map(consultar, aerodromos)}

    todos: dict[str, list[Notam]] = {}
    for ad in aerodromos:
        notams, error = resultados[ad]
        if error:
            errores.append(error)
            continue
        todos[ad] = notams
        print(f"{ad}: {len(notams)} NOTAM vigentes")
        horarios_vig += [n for n in notams if n.tipo != "C" and _calza_codigo(n.codigo_q, codigos_horario)]
        cierres_ad = [n for n in notams if n.tipo != "C" and es_cierre(n) and relevante(n)]
        tramos = [t for n in cierres_ad for t in tramos_evaluados(n, notams, pistas_cfg.get(ad, []))]
        if tramos:
            filas_cal.append((ad, tramos))
        radio_vig += [n for n in notams if n.tipo != "C" and _calza_codigo(n.codigo_q, codigos_radio)]
        for n in notams:
            if not relevante(n):
                continue
            if n.tipo != "C":
                vigentes.append(n)
                if es_cierre(n) and n.id not in evaluacion:
                    evaluacion[n.id] = evaluar_cierre(n, notams, pistas_cfg.get(ad, []))
                elif categoria(n) == "ssei":
                    evaluacion[n.id] = evaluar_ssei(n)
            if n.tipo == "C" and not incluir_cancelaciones:
                continue
            if n.id in vistos:
                vistos[n.id] = ahora  # sigue vigente: renovamos la fecha
                continue
            nuevos.append(n)
            vistos[n.id] = ahora
            if es_cierre(n):
                evaluacion[n.id] = evaluar_cierre(n, notams, pistas_cfg.get(ad, []))
            elif es_horario(n):
                evaluacion[n.id] = ("HORARIO", resumen_horario(n))

    for e in errores:
        print(f"ERROR: {e}", file=sys.stderr)

    if args.urgente:
        return revision_urgente(args, config, nuevos, evaluacion, todos, pistas_cfg, seg_prev)

    # --- Seguimiento entre revisiones -------------------------------------------------------------
    seg = {"cierres": {}, "fallas": {}, "pistas_sugeridas": [], "conteo": {}}
    ahora_utc = datetime.now(timezone.utc)
    nombre_fuente = lambda ad: "FAA" if ad in fuente_faa else ("ANAC" if ad in anac_local else "IFIS (DGAC)")

    # 1) Fuentes que fallan dos o más revisiones seguidas
    avisos_fuente = []
    for ad in aerodromos:
        if ad in FALLA_PRIMARIA:
            veces = (seg_prev or {}).get("fallas", {}).get(ad, 0) + 1
            seg["fallas"][ad] = veces
            if veces >= 2:
                respaldo = "sin datos" if ad not in todos else "se usaron los datos de la FAA como respaldo"
                avisos_fuente.append(f"{ad}: {nombre_fuente(ad)} no responde hace {veces} revisiones seguidas; {respaldo}")

    # 2) Cierres levantados: estaban vigentes en la revisión anterior y ya no están (antes de su término).
    #    Solo se comparan los aeródromos consultados en su fuente principal (el respaldo puede venir incompleto).
    ok = {ad for ad in todos if ad not in FALLA_PRIMARIA}
    # cierres ya avisados como urgentes: se recuerdan mientras sigan vigentes
    ids_vig = {n.id for n in vigentes}
    seg["urgentes"] = [i for i in (seg_prev or {}).get("urgentes", []) if i in ids_vig]
    for ad in aerodromos:  # NOTAM vigentes por aeródromo, para el control de plausibilidad de la próxima revisión
        if ad in ok:
            seg["conteo"][ad] = sum(1 for n in todos[ad] if n.tipo != "C")
        elif ad in conteo_prev:
            seg["conteo"][ad] = conteo_prev[ad]
    for n in vigentes:
        if es_cierre(n):
            seg["cierres"][n.id] = {"ad": n.aerodromo, "hasta": _intervalo(n)[1],
                                    "eval": evaluacion.get(n.id, ("", ""))[0], "texto": _resumen_e(n, 90)}
    levantados = []
    if seg_prev is not None:
        reemplazados = {n.reemplaza for ad in ok for n in todos[ad] if n.tipo == "R" and n.reemplaza}
        cancelados = {n.reemplaza: n.id for ad in ok for n in todos[ad] if n.tipo == "C" and n.reemplaza}
        ahora_txt = f"{ahora_utc:%y%m%d%H%M}"
        for nid, x in seg_prev.get("cierres", {}).items():
            if x["ad"] not in ok:
                if nid not in seg["cierres"]:
                    seg["cierres"][nid] = x  # sin datos fiables de ese aeródromo: se mantiene
                continue
            if nid in seg["cierres"] or nid in reemplazados or x["hasta"] <= ahora_txt:
                continue  # sigue vigente, fue reemplazado o terminó en su fecha
            levantados.append({**x, "id": nid, "por": cancelados.get(nid, "")})

    # 3) Pistas que un NOTAM habilita y no están entre las utilizables configuradas
    sugerencias, ya = [], set()
    antes = set((seg_prev or {}).get("pistas_sugeridas", []))
    for ad, notams in todos.items():
        conf = pistas_cfg.get(ad, [])
        if not conf:  # sin pistas configuradas (pista única): no hay con qué comparar
            continue
        for n in notams:
            if n.tipo == "C":
                continue
            for p in sorted(pistas_habilitadas(n)):
                if any(_extremos(p) == _extremos(c) for c in conf) or (ad, p) in ya:
                    continue
                ya.add((ad, p))
                clave = f"{ad} {p} {n.id}"
                seg["pistas_sugeridas"].append(clave)
                sugerencias.append({"ad": ad, "pista": p, "id": n.id, "desde": n.desde, "hasta": n.hasta,
                                    "nueva": clave not in antes})

    # Horario normal (AIP) de pista y ATS de cada aeródromo, para la 1.ª sección del PDF
    try:
        import horarios_aip
        horarios_base = horarios_aip.obtener(aerodromos, config.get("horarios_aip") or {}, headers=HEADERS)
    except Exception as e:  # el horario base es un apoyo: si falla, el aviso sale igual
        print(f"No se pudo leer el horario AIP: {e}", file=sys.stderr)
        horarios_base = {}

    # Siempre se envía correo (una revisión al día, a las 12:00); si no hay nada nuevo, el correo lo dice.
    momento = datetime.now(timezone.utc)
    pdf = None
    try:
        import informe_notam
        pdf = AQUI / f"Alertas NOTAM {momento:%Y-%m-%d %H%M}Z.pdf"
        informe_notam.generar(pdf, nuevos, evaluacion, zonas, aerodromos, len(aerodromos), es_cierre, momento,
                              horarios_vig, horarios_base, filas_cal, radio_vig, errores, vigentes,
                              categoria=categoria, levantados=levantados, avisos_fuente=avisos_fuente,
                              sugerencias=sugerencias)
    except Exception as e:  # si el PDF falla, sale igual el correo con el resumen completo en el cuerpo
        print(f"No se pudo generar el PDF: {e}", file=sys.stderr)
        pdf = None
    extra = dict(levantados=levantados, avisos_fuente=avisos_fuente, sugerencias=sugerencias)
    if pdf:
        asunto, cuerpo = armar_correo_corto(nuevos, aerodromos, evaluacion, momento, errores, **extra)
    elif nuevos:
        asunto, cuerpo = armar_correo(nuevos, aerodromos, evaluacion, zonas)
    else:
        asunto, cuerpo = armar_correo_corto(nuevos, aerodromos, evaluacion, momento, errores, **extra)
    print(f"\n{(PREFIJO_ASUNTO + ' ' + asunto).strip()}\n\n{cuerpo}")
    if not args.dry_run:
        enviar_correo(asunto, cuerpo, None, pdf)
        print("Correo enviado.")

    if not args.dry_run:
        guardar_estado(vistos)
        guardar_seguimiento(seg)

    # Si TODOS los aeródromos fallaron, marcar la ejecución como fallida
    # (GitHub avisa por correo al dueño del repositorio).
    return 1 if errores and len(errores) == len(aerodromos) else 0


if __name__ == "__main__":
    sys.exit(main())
