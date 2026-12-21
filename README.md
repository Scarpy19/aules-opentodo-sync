# aules-opentodo-sync

Sincroniza las entregas de **Aules** (Moodle, FP GVA) con una instancia
**OpenTodo** autoalojada. Una vía: Aules → OpenTodo.

## Qué hace

- Lee el calendario iCal de Aules y crea/actualiza tareas en el proyecto de
  `OPENTODO_PROJECT`, con la fecha como *deadline*, la hora de entrega en el
  origen ("Aules · entrega 23:59") y labels por asignatura.
- Con el token del servicio web móvil de Moodle: enlace directo a cada
  actividad (adjunto "Aules" + origen), marca la tarea completada solo con
  una entrega real (tarea enviada, intento de cuestionario terminado o
  finalización que no sea "solo ver"), la reabre si la entrega vuelve a
  borrador y comenta la nota con su feedback.
- Respeta lo que es tuyo: la descripción (tus notas), la fecha planificada
  (`due`), tus adjuntos y las tareas que borres (no se recrean). Si Aules
  cambia la descripción, llega como comentario.
- Nunca borra: si una entrega futura desaparece de Aules, la tarea recibe la
  etiqueta «Retirado» (`GONE_LABEL`), un comentario y un aviso; si vuelve, se
  le quita. Si desaparecen muchas a la vez (fallo de Aules), no
  marca nada y avisa una vez.
- Exámenes con evento de apertura y cierre: solo se crea el de apertura.
- Aviso por Telegram solo si hay cambios; aviso si falla la sync, cuando se
  recupera o si algún token deja de valer.
- Comandos Telegram: `/sync`, `/pendientes [días]`, `/proxima`,
  `/buscar <texto>`, `/estado`, `/ayuda`.
- Frecuencia: cada hora L-V 8:00-21:00, cada 6 h el resto (sin saltarse
  las 8:00 de un día laborable).
- Estado en `state/` con escritura atómica; healthcheck por latido del bucle.

## Token de Moodle

Aules no muestra las claves de seguridad en Preferencias, así que el token
del servicio web móvil se pide con usuario y contraseña:

```bash
read -p "Usuario Aules: " U; read -s -p "Contraseña: " P; echo
curl -s -X POST https://aules.edu.gva.es/fp/login/token.php \
  --data-urlencode "username=$U" --data-urlencode "password=$P" \
  -d "service=moodle_mobile_app"
# -> {"token":"...","privatetoken":"..."}
```

Copia el valor de `token` a `MOODLE_TOKEN` en tu `.env`. No lo compartas:
equivale a tu sesión de Aules.

## Uso

1. Copia `.env.example` a `.env` y rellena los valores.
2. Ajusta la red externa de `compose.yaml` a la de tu OpenTodo
   (el contenedor habla con `OPENTODO_URL`).
3. `docker compose up -d`

Prueba sin escribir nada: `docker compose run --rm aules-sync python3 /app/sync.py --dry-run`

Sin dependencias: Python 3.12, solo biblioteca estándar. Tests:
`python3 -m unittest discover tests`.
