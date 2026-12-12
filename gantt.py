"""Carta Gantt de cierres en UTC.

- intervalos(n): convierte un NOTAM en tramos (inicio, fin) UTC usando B), C) y, si existe, el horario del campo D).
- dibujar(...): PNG con una fila por aeródromo con cierre en la ventana, de norte a sur.
  Rojo = cierre que impacta (TOTAL); amarillo = PARCIAL; gris = SIN IMPACTO.
"""
from __future__ import annotations

import calendar
import re
from datetime import datetime, timedelta, timezone

MESES = {m: i for i, m in enumerate(['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'], 1)}
DIAS_SEM = {d: i for i, d in enumerate(['MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN'])}
UTC = timezone.utc
COLORES = {'TOTAL': '#C9393A', 'PARCIAL': '#EEB231', 'SIN IMPACTO': '#B5B5B5', '': '#B5B5B5'}


def _fecha(s: str) -> datetime:
    return datetime.strptime(s, '%y%m%d%H%M').replace(tzinfo=UTC)


def limites(texto: str) -> tuple[datetime, datetime]:
    b = re.search(r'B\)\s*(\d{10})', texto)
    c = re.search(r'C\)\s*(\d{10}|PERM)', texto)
    ini = _fecha(b.group(1)) if b else datetime.now(UTC)
    fin = ini + timedelta(days=3650) if (not c or c.group(1) == 'PERM') else _fecha(c.group(1))
    return ini, fin


def campo_d(texto: str) -> str:
    m = re.search(r'\bD\)\s*(.*?)\n?\s*E\)', texto, re.S)
    return re.sub(r'\s+', ' ', m.group(1)).strip() if m else ''


def _parse_d(d: str, ini: datetime, fin: datetime):
    """Horarios del campo D). Devuelve lista de tramos o None si el formato no se reconoce."""
    toks = re.findall(r'\d{4}-\d{4}|\d{2}-\d{2}|\d{2}|[A-Z]+(?:-[A-Z]+)?|,', d.upper())
    anio, mes = ini.year, ini.month
    pendientes: list[datetime] | None = []  # días a los que se aplicará el próximo horario
    dias_sem: set[int] | None = None
    tras_hora = False
    lista_sem = False
    tramos = []

    def todos_los_dias():
        dia = ini.replace(hour=0, minute=0)
        out = []
        while dia <= fin:
            if dias_sem is None or dia.weekday() in dias_sem:
                out.append(dia)
            dia += timedelta(days=1)
        return out

    for t in toks:
        if t in (',', 'BTN', 'AND'):
            continue
        if t in MESES:
            nuevo = MESES[t]
            if nuevo < mes:
                anio += 1
            mes = nuevo
            continue
        if t in ('DLY', 'DAILY'):
            pendientes, tras_hora = None, False
            continue
        sem = t.split('-')
        if all(x in DIAS_SEM for x in sem):
            a, b = DIAS_SEM[sem[0]], DIAS_SEM[sem[-1]]
            nuevos = set(range(a, b + 1)) if a <= b else set(range(a, 7)) | set(range(0, b + 1))
            # 'SUN MON WED AND FRI 1000-2359': los días seguidos se suman; tras un horario, empieza otra lista
            dias_sem = (dias_sem | nuevos) if (dias_sem is not None and lista_sem) else nuevos
            pendientes, tras_hora, lista_sem = None, False, True
            continue
        lista_sem = False
        if re.fullmatch(r'\d{2}(-\d{2})?', t):
            if tras_hora or pendientes is None:
                pendientes, tras_hora = [], False
            a, b = (int(x) for x in (t.split('-') if '-' in t else (t, t)))
            ult = calendar.monthrange(anio, mes)[1]
            if not (1 <= a <= ult and 1 <= b <= ult and a <= b):
                return None
            pendientes += [datetime(anio, mes, x, tzinfo=UTC) for x in range(a, b + 1)]
            continue
        if re.fullmatch(r'\d{4}-\d{4}', t):
            h1, h2 = t.split('-')
            if int(h1[:2]) > 23 or int(h2[:2]) > 24:
                return None
            dias = pendientes if pendientes else todos_los_dias()
            for dia in dias:
                s = dia + timedelta(hours=int(h1[:2]), minutes=int(h1[2:]))
                e = dia + timedelta(hours=int(h2[:2]), minutes=int(h2[2:]))
                if e <= s:
                    e += timedelta(days=1)
                tramos.append((max(s, ini), min(e, fin)))
            tras_hora = True
            continue
        return None  # SR, SS, EXC, H24 u otro formato: no se interpreta
    tramos = [(s, e) for s, e in tramos if e > s]
    return tramos or None


def intervalos(texto: str) -> tuple[list[tuple[datetime, datetime]], bool]:
    """Tramos UTC del NOTAM y si son exactos (True) o solo B)–C) por no poder leer el campo D)."""
    ini, fin = limites(texto)
    d = campo_d(texto)
    if not d:
        return [(ini, fin)], True
    t = _parse_d(d, ini, fin)
    return (t, True) if t else ([(ini, fin)], False)


def dibujar(filas, destino, ahora=None, dias=7):
    """filas: lista ordenada de (aeródromo, [(inicio, fin, evaluación, id, exacto), ...])."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from matplotlib.patches import Patch
    from pathlib import Path
    from matplotlib import font_manager
    fuentes = sorted((Path(__file__).resolve().parent / 'plantilla' / 'fuentes').glob('*.ttf'))
    for f in fuentes:
        font_manager.fontManager.addfont(str(f))
    if fuentes:
        plt.rcParams['font.family'] = 'Inter'

    ahora = ahora or datetime.now(UTC)
    x0 = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    x1 = x0 + timedelta(days=dias)
    filas = [(ad, [t for t in ts if t[1] > x0 and t[0] < x1]) for ad, ts in filas]
    filas = [(ad, ts) for ad, ts in filas if ts]
    if not filas:
        return False
    alto = 1.3 + 0.42 * len(filas)
    fig, ax = plt.subplots(figsize=(9.5, alto), dpi=150)
    for i, (ad, ts) in enumerate(filas):
        y = len(filas) - 1 - i
        ax.axhspan(y - 0.5, y + 0.5, color='#F7F7F7' if i % 2 else 'white', zorder=0, lw=0)
        for s, e, ev, nid, exacto in sorted(ts, key=lambda t: {'TOTAL': 2, 'PARCIAL': 1}.get(t[2], 0)):
            s, e = max(s, x0), min(e, x1)
            alto_barra = 0.5 if ev == 'TOTAL' else 0.36
            ax.barh(y, mdates.date2num(e) - mdates.date2num(s), left=mdates.date2num(s), height=alto_barra,
                    color=COLORES.get(ev, '#B5B5B5'), edgecolor='none', zorder=3,
                    hatch=None if exacto else '///', alpha=1 if exacto else 0.85)
    for k in range(dias + 1 if dias <= 10 else 0):
        ax.axvline(mdates.date2num(x0 + timedelta(days=k)), color='#D0D0D0', lw=0.8, zorder=1)
    for k in range(dias * 4 if dias <= 10 else 0):
        ax.axvline(mdates.date2num(x0 + timedelta(hours=6 * k)), color='#ECECEC', lw=0.5, zorder=1)
    ax.axvline(mdates.date2num(ahora), color='#2F2F2F', lw=1.2, ls='--', zorder=4)
    ax.text(mdates.date2num(ahora), len(filas) - 0.45, ' ahora', fontsize=7, color='#2F2F2F', va='bottom')
    ax.set_yticks(range(len(filas)))
    ax.set_yticklabels([ad for ad, _ in reversed(filas)], fontsize=9, fontweight='bold', color='#2F2F2F')
    ax.set_ylim(-0.5, len(filas) - 0.5 + 0.35)
    ax.set_xlim(mdates.date2num(x0), mdates.date2num(x1))
    if dias <= 10:
        ax.xaxis.set_major_locator(mdates.DayLocator())
        ax.xaxis.set_minor_locator(mdates.HourLocator(byhour=[6, 12, 18]))
        ax.xaxis.set_minor_formatter(mdates.DateFormatter('%H'))
    else:
        ax.xaxis.set_major_locator(mdates.DayLocator(interval=max(1, dias // 10)))
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%d/%m'))
    ax.tick_params(axis='x', which='major', labelsize=8.5, pad=12, colors='#2F2F2F')
    ax.tick_params(axis='x', which='minor', labelsize=6.5, colors='#8C8C8C')
    ax.tick_params(axis='y', length=0)
    for sp in ax.spines.values():
        sp.set_visible(False)
    ax.set_title(f'Cierres, próximos {dias} días (UTC)' + (' · detalle por hora' if dias <= 10 else ' · panorama'), fontsize=10, loc='left', color='#2F2F2F')
    ley = [Patch(color=COLORES['TOTAL'], label='Cierre que impacta (TOTAL)'),
           Patch(color=COLORES['PARCIAL'], label='Parcial: queda otra pista'),
           Patch(color=COLORES['SIN IMPACTO'], label='Sin impacto')]
    if any(not t[4] for _, ts in filas for t in ts):
        ley.append(Patch(facecolor='white', edgecolor='#8C8C8C', hatch='///', label='Horario aproximado (ver D)'))
    ax.legend(handles=ley, loc='lower right', bbox_to_anchor=(1.0, 1.0), ncol=len(ley), fontsize=7.5,
              frameon=False, handlelength=1.4, columnspacing=1.2, borderaxespad=0.2)
    fig.tight_layout()
    fig.savefig(destino, bbox_inches='tight')
    plt.close(fig)
    return True
