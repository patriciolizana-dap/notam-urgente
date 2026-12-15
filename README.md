# NOTAM urgente · Red DAP

Aviso inmediato de cierres de aeródromo de la red de Aerovías DAP. Cada hora revisa los NOTAM y
**solo envía correo** si aparece un cierre nuevo que deja un aeródromo sin pista (TOTAL) y que rige
ahora o dentro de las próximas 48 horas. Si no hay novedades, no envía nada.

El informe completo (con PDF, a las 12:00) está en el repositorio privado `notam-alertas`.
Este repositorio es independiente y lleva su propio registro (`estado/urgente.json`).

## Cómo funciona

- Fuentes: DGAC (IFIS) para Chile, ANAC para Argentina y el buscador de la FAA como respaldo.
- Evaluación: un cierre es TOTAL si no queda ninguna pista utilizable (`config.json` → `pistas` y
  `pistas_temporales`), cruzando los horarios de los cierres hora a hora.
- Cada cierre se avisa una sola vez. La primera corrida solo registra los cierres vigentes, sin avisar.
- Correo con prioridad alta y asunto `[Marcha Blanca] ⚠ URGENTE NOTAM · cierre TOTAL nuevo en XXXX`
  (la etiqueta sale de `config.json` → `prefijo_asunto`).
- Revisa a los 20 minutos de cada hora (`cron: "20 * * * *"`), con un límite de 25 minutos por corrida.
- Usa el mismo programa y `config.json` que el informe. El aviso urgente solo considera cierres TOTAL;
  las demás categorías (condición de pista, combustible, SSEI con mínimo CAT V, radioayudas, horarios)
  van en el informe diario de las 12:00.

## Ajustes (`config.json` → `urgente`)

- `horas_adelante`: ventana de aviso (48 horas).
- `incluir_parcial`: `true` para avisar también los cierres PARCIAL (queda otra pista).

Los aeródromos y las pistas se configuran igual que en `notam-alertas`. Si se cambian allá, copiar
`config.json` aquí también.

## Secretos (Settings → Secrets and variables → Actions)

`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM`, `MAIL_TO`.
Los secretos no se ven aunque el repositorio sea público.

## Notas

- La fecha de `estado/urgente.json` cambia una vez al día: así el repositorio registra actividad y
  GitHub no pausa el horario (lo hace en repositorios públicos sin actividad en 60 días).
- Herramienta de apoyo: no reemplaza la consulta oficial de NOTAM.
