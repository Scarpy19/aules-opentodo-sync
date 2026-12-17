# aules-opentodo-sync

Sincroniza las entregas de **Aules** (Moodle, FP GVA) con una instancia
**OpenTodo** autoalojada. Una vía: Aules → OpenTodo.

## Qué hace

- Lee el calendario iCal de Aules y crea/actualiza/borra tareas en el
  proyecto de `OPENTODO_PROJECT`, con la fecha como *deadline* y labels por asignatura.
- Con el token del servicio web móvil de Moodle: enlace directo a cada
  actividad (adjunto + origen), marca la tarea completada al entregar,
  la reabre si la entrega vuelve a borrador y anota la nota con feedback
  en la descripción y en un comentario.
- Exámenes con evento de apertura y cierre: solo se crea el de apertura.
- Aviso por Telegram solo si hay cambios; aviso si falla la sync o si
  algún token deja de valer.
- Comandos Telegram: `/sync`, `/pendientes [días]`, `/proxima`,
  `/buscar <texto>`, `/estado`, `/ayuda`.
- Frecuencia: cada hora L-V 8:00-21:00, cada 6 h el resto.

## Uso

1. Copia `.env.example` a `.env` y rellena los valores.
2. Ajusta la red externa de `compose.yaml` a la de tu OpenTodo
   (el contenedor habla con `OPENTODO_URL`).
3. `docker compose up -d`

Sin dependencias: Python 3.12, solo biblioteca estándar.
