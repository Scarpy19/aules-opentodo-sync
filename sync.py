#!/usr/bin/env python3
"""Aules (iCal + servicio web de Moodle) -> OpenTodo, con avisos y comandos por Telegram.

  sync.py            bucle continuo (y bot de Telegram si está configurado)
  sync.py --once     una sincronización y sale
  sync.py --dry-run  una sincronización sin escribir nada (ni OpenTodo, ni Telegram, ni estado)
"""
import hashlib, html, json, os, re, sys, threading, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ICAL_URL = os.environ.get("AULES_ICAL_URL", "")
OT_URL = os.environ.get("OPENTODO_URL", "").rstrip("/")
OT_TOKEN = os.environ.get("OPENTODO_TOKEN", "")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
MOODLE_TOKEN = os.environ.get("MOODLE_TOKEN", "")
MOODLE_URL = os.environ.get("MOODLE_URL", "https://aules.edu.gva.es/fp").rstrip("/")
TZ = ZoneInfo(os.environ.get("TZ") or "Europe/Madrid")
PROJECT = os.environ.get("OPENTODO_PROJECT", "Aules")
INTERVAL = int(os.environ.get("SYNC_INTERVAL_SECONDS", "21600"))
STATE_DIR = os.environ.get("STATE_DIR", "/state")
LOOKBACK_DAYS = 30          # eventos con fecha más antigua se ignoran
LINK_NAME = "Aules"         # nombre del adjunto-enlace que gestiona el bot
GONE_LABEL = os.environ.get("GONE_LABEL", "Retirado")  # etiqueta de lo que Aules quita
UA = "aules-opentodo-sync/2.0"
DRY_RUN = "--dry-run" in sys.argv
UNGRADED = ("sin calificar", "sense qualificar", "not graded")
STATE_KEYS = ("tasks", "done", "grade", "desc", "time", "link", "gone", "dismissed")
SYNC_LOCK = threading.Lock()


def log(*a):
    print(*a, flush=True)


# ---------- HTTP ----------

def request(method, url, data=None, headers=None, form=False, tries=3):
    """Petición con reintentos ante errores de red, 5xx y 429."""
    h = {"User-Agent": UA, **(headers or {})}
    body = None
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            h["Content-Type"] = "application/json"
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=body, method=method, headers=h)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if (e.code < 500 and e.code != 429) or attempt == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == tries - 1:
                raise
        time.sleep(2 * 2 ** attempt)


def request_json(*a, **kw):
    raw = request(*a, **kw)
    return json.loads(raw) if raw else {}


def ot(method, path, data=None, idem=None):
    if DRY_RUN and method != "GET":
        log(f"[dry-run] {method} {path} {json.dumps(data, ensure_ascii=False)[:300] if data else ''}")
        return {}
    h = {"Authorization": f"Bearer {OT_TOKEN}"}
    if idem:
        h["Idempotency-Key"] = idem
    try:
        return request_json(method, OT_URL + path, data, h)
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode(errors="replace")
        raise RuntimeError(f"OpenTodo {method} {path}: HTTP {e.code} {detail}") from None


def collection(path, key):
    d = ot("GET", path)
    return d.get(key, []) if isinstance(d, dict) else d


def comment(task_id, text, idem=None):
    ot("POST", f"/api/v1/tasks/{task_id}/comments", {"body": text}, idem=idem)


def tg_send(text):
    if not (TG_TOKEN and TG_CHAT):
        return
    if DRY_RUN:
        log("[dry-run] Telegram:", text)
        return
    try:
        request_json("POST", f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                     {"chat_id": TG_CHAT, "text": text[:4000], "disable_web_page_preview": True},
                     tries=2)
    except Exception as e:
        log("Telegram sendMessage:", repr(e))


# ---------- Estado ----------

def state_path(name):
    return os.path.join(STATE_DIR, name)


def read_file(name):
    try:
        with open(state_path(name)) as f:
            return f.read().strip()
    except OSError:
        return None


def write_file(name, text):
    """Escritura atómica: un corte a medias nunca deja el fichero truncado."""
    if DRY_RUN:
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = state_path(name) + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, state_path(name))


def remove_file(name):
    if not DRY_RUN and os.path.exists(state_path(name)):
        os.remove(state_path(name))


def load_state():
    raw = read_file("state.json")
    try:
        raw = json.loads(raw) if raw else {}
    except ValueError:
        log("state.json corrupto: se guarda como state.json.corrupt y se empieza de cero")
        if not DRY_RUN:
            os.replace(state_path("state.json"), state_path("state.json.corrupt"))
        raw = {}
    if raw.get("version") == 2:
        st = raw
    else:  # v1: claves planas uid, done:uid, grade:uid, link5:uid
        st = {"version": 2, **{k: {} for k in STATE_KEYS}}
        for k, v in raw.items():
            for prefix, key in (("done:", "done"), ("grade:", "grade"), ("link5:", "link")):
                if k.startswith(prefix):
                    st[key][k[len(prefix):]] = v
                    break
            else:  # ignora prefijos antiguos (link:, link2:…)
                if isinstance(v, str) and not re.match(r"^[a-z]+\d*:", k):
                    st["tasks"][k] = v
    for k in STATE_KEYS:
        st.setdefault(k, {})
    return st


def save_state(st):
    write_file("state.json", json.dumps(st, ensure_ascii=False, indent=1))


# ---------- iCal ----------

def unescape(s):
    return re.sub(r"\\([\\,;nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), s).strip()


def parse_ical(text):
    text = re.sub(r"\r?\n[ \t]", "", text)  # unfold
    events = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        ev = {}
        for line in block.strip().splitlines():
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            ev[key.split(";")[0].upper()] = val.strip()
            if key.upper().startswith("DTSTART"):
                ev["_dtstart_raw"] = (key, val.strip())
        if ev.get("UID") and ev.get("SUMMARY"):
            events.append(ev)
    return events


def fetch_ical():
    text = request("GET", ICAL_URL).decode("utf-8", errors="replace")
    if "BEGIN:VCALENDAR" not in text:
        raise RuntimeError("Aules no ha devuelto un calendario (¿authtoken del iCal caducado o Aules caído?)")
    return parse_ical(text)


def due_of(ev):
    _, val = ev.get("_dtstart_raw", ("", ""))
    m = re.match(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})?(Z)?)?", val)
    if not m:
        return None
    y, mo, d, hh, mm, ss, z = m.groups()
    if hh is None:
        return {"date": f"{y}-{mo}-{d}"}
    dt = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0),
                  tzinfo=timezone.utc if z else TZ).astimezone(TZ)
    return {"date": dt.strftime("%Y-%m-%d"), "time": dt.strftime("%H:%M")}


def subject_of(ev):
    return re.split(r"'-'|\s{2,}", unescape(ev.get("CATEGORIES", "")))[0].strip()


PREFIX_RE = re.compile(r"^(Vencimiento|Venciment|Fecha de vencimiento|Data de venciment) de\s+", re.I)
SUFFIX_RE = re.compile(r"\s+(s'obri|es tanca|se abre|se cierra|opens|closes)( el)?\s*$", re.I)


def clean_title(ev):
    return SUFFIX_RE.sub("", PREFIX_RE.sub("", unescape(ev["SUMMARY"])))


def norm(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower())
                   if not unicodedata.combining(c)).strip()


def digest(text):
    squashed = re.sub(r"[^0-9A-Za-zÀ-ÿ]+", "", text or "")
    return hashlib.sha256(squashed.encode()).hexdigest()[:16]


def idem_key(*parts):
    return "aules-" + hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:40]


DAYS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def fmt_when(deadline, hhmm=None):
    if not deadline:
        return "sin fecha"
    d = date.fromisoformat(deadline)
    return f"{DAYS[d.weekday()]} {d:%d/%m}" + (f" {hhmm}" if hhmm else "")


LABEL_MAP = {norm(k): v for k, v in json.loads(os.environ.get("LABEL_MAP") or "{}").items()}


def dedupe_exams(events):
    """Los exámenes tienen evento de apertura y de cierre: solo se queda la apertura."""
    groups = {}
    for ev in events:
        groups.setdefault((norm(clean_title(ev)), subject_of(ev)), []).append(ev)
    drop = set()
    for (t, _), evs in groups.items():
        if len(evs) > 1 and re.search(r"examen|qüestionari|cuestionario|quiz", t, re.I):
            evs.sort(key=lambda e: (due_of(e) or {}).get("date") or "9999")
            drop.update(e["UID"] for e in evs[1:])
    if drop:
        log("Eventos duplicados descartados:", len(drop))
    return [e for e in events if e["UID"] not in drop]


# ---------- Moodle ----------

def moodle(function, **params):
    out = json.loads(request("POST", MOODLE_URL + "/webservice/rest/server.php",
                             {"wstoken": MOODLE_TOKEN, "wsfunction": function,
                              "moodlewsrestformat": "json", **params}, form=True))
    if isinstance(out, dict) and out.get("exception"):
        raise RuntimeError(f"Moodle {function}: {out.get('errorcode')} {out.get('message')}")
    return out


def strip_html(s):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s or "")).split())


def moodle_status(event_ids):
    """event_id -> {url, done, grade}. done = entrega real, nunca "solo visto"."""
    if not event_ids:
        return {}
    events = moodle("core_calendar_get_calendar_events",
                    **{f"events[eventids][{i}]": eid for i, eid in enumerate(event_ids)}).get("events", [])
    userid = moodle("core_webservice_get_site_info").get("userid")
    courses = sorted({e["courseid"] for e in events if e.get("courseid")})
    by_course = {f"courseids[{i}]": c for i, c in enumerate(courses)}
    cmid_of, completed = {}, set()
    if courses:
        try:
            for c in moodle("mod_assign_get_assignments", **by_course).get("courses", []):
                for a in c.get("assignments", []):
                    cmid_of[("assign", a["id"])] = a["cmid"]
        except Exception as e:
            log("Moodle tareas:", e)
        try:
            for q in moodle("mod_quiz_get_quizzes_by_courses", **by_course).get("quizzes", []):
                cmid_of[("quiz", q["id"])] = q["coursemodule"]
        except Exception as e:
            log("Moodle cuestionarios:", e)
    for cid in courses:
        try:
            st = moodle("core_completion_get_activities_completion_status", courseid=cid, userid=userid)
        except Exception as e:
            log("Moodle finalización", cid, e)
            continue
        for a in st.get("statuses", []):
            rules = {d.get("rulename") for d in a.get("details") or []}
            if a.get("state", 0) >= 1 and not (rules and rules <= {"completionview"}):
                completed.add(a["cmid"])
    result = {}
    for e in events:
        mod, inst = e.get("modulename"), e.get("instance")
        cmid = cmid_of.get((mod, inst))
        url = e.get("url") or (f"{MOODLE_URL}/mod/{mod}/view.php?id={cmid}" if cmid and mod else None)
        done, grade = bool(cmid and cmid in completed), None
        if mod == "assign" and inst:
            try:
                sub = moodle("mod_assign_get_submission_status", assignid=inst)
                last = sub.get("lastattempt") or {}
                status = (last.get("submission") or last.get("teamsubmission") or {}).get("status")
                if status == "submitted":
                    done = True
                elif status == "draft":
                    done = False
                fb = sub.get("feedback") or {}
                shown = strip_html(fb.get("gradefordisplay"))
                if shown and not any(u in shown.lower() for u in UNGRADED):
                    notes = [strip_html(f.get("text")) for p in fb.get("plugins", [])
                             for f in p.get("editorfields", []) if f.get("text")]
                    grade = "\n".join([shown] + [n for n in notes if n])
            except Exception as ex:
                log("Moodle entrega", e.get("id"), ex)
        elif mod == "quiz" and inst and not done:
            try:
                done = bool(moodle("mod_quiz_get_user_attempts", quizid=inst,
                                   status="finished").get("attempts"))
            except Exception as ex:
                log("Moodle intentos", e.get("id"), ex)
        result[str(e["id"])] = {"url": url, "done": done, "grade": grade}
    return result


def moodle_or_empty(events):
    ids = [ev["UID"].split("@")[0] for ev in events if ev["UID"].split("@")[0].isdigit()]
    try:
        if not MOODLE_TOKEN:
            raise RuntimeError("MOODLE_TOKEN vacío")
        m = moodle_status(ids)
    except Exception as e:
        log("Moodle WS no disponible:", e)
        if read_file("moodle_fail") is None:
            write_file("moodle_fail", str(e))
            tg_send(f"⚠️ MOODLE_TOKEN no válido o Moodle caído: {e}\n"
                    "La sync sigue sin enlaces directos, entregas ni notas. "
                    "Regenera el token y actualiza MOODLE_TOKEN en el .env.")
        return {}
    if read_file("moodle_fail") is not None:
        remove_file("moodle_fail")
        tg_send("✅ MOODLE_TOKEN vuelve a funcionar")
    log(f"Moodle WS: eventos={len(m)} urls={sum(1 for v in m.values() if v.get('url'))} "
        f"done={sum(1 for v in m.values() if v.get('done'))}")
    return m


# ---------- Sync ----------

class Ctx:
    def __init__(self, st, by_id, project_id, labels, today):
        self.st, self.by_id, self.project_id, self.labels, self.today = st, by_id, project_id, labels, today
        self.changes = []


def ensure_project():
    pid = next((p["id"] for p in collection("/api/v1/projects", "projects")
                if norm(p.get("name", "")) == norm(PROJECT)), None)
    if not pid:
        pid = ot("POST", "/api/v1/projects", {"name": PROJECT}, idem="aules-project").get("id")
        log("Proyecto creado:", pid)
    return pid


def label_id(c, subject):
    """Asignatura -> id de label (LABEL_MAP opcional). Crea la label si no existe."""
    name = LABEL_MAP.get(norm(subject), subject)
    n = norm(name)
    for l in c.labels:
        if norm(l.get("name", "")) == n:
            return l["id"]
    for l in c.labels:
        ln = norm(l.get("name", ""))
        if ln and (ln in n or n in ln):
            return l["id"]
    return create_label(c, name) if name else None


def exact_label(c, name, create=True):
    """Label con ese nombre exacto (sin parecidos); la crea si falta y create=True."""
    lid = next((l["id"] for l in c.labels if norm(l.get("name", "")) == norm(name)), None)
    return lid or (create_label(c, name) if create else None)


def create_label(c, name):
    n = norm(name)
    lid = ot("POST", "/api/v1/labels", {"name": name},
             idem="aules-label-" + re.sub(r"[^A-Za-z0-9._:-]", "-", n)).get("id")
    if lid:
        c.labels.append({"id": lid, "name": name})
        log("Label creada:", name)
    return lid


def ensure_link(c, tid, uid, link):
    """Un adjunto-enlace "Aules" por tarea. Solo toca adjuntos con ese nombre."""
    if c.st["link"].get(uid) == link:
        return
    try:
        atts = collection(f"/api/v1/tasks/{tid}/attachments", "attachments")
        for a in atts:
            if a.get("name") == LINK_NAME and a.get("url") != link and a.get("id"):
                ot("DELETE", f"/api/v1/attachments/{a['id']}")
        if not any(a.get("url") == link for a in atts):
            ot("POST", f"/api/v1/tasks/{tid}/attachments", {"url": link, "name": LINK_NAME},
               idem=idem_key("link", uid, link))
        if not DRY_RUN:
            c.st["link"][uid] = link
    except Exception as e:
        log("Adjunto enlace no disponible:", e)


def sync_event(c, ev, due, m_ev):
    uid, st = ev["UID"], c.st
    if uid in st["dismissed"]:
        return
    title = clean_title(ev)
    deadline = due["date"] if due else None
    hhmm = (due or {}).get("time")
    when = fmt_when(deadline, hhmm)
    ts = int(datetime.fromisoformat(deadline).replace(tzinfo=TZ).timestamp()) if deadline else 0
    link = ev.get("URL") or m_ev.get("url") or f"{MOODLE_URL}/calendar/view.php?view=day&time={ts}"
    desc = unescape(ev.get("DESCRIPTION", ""))
    origin = {"kind": "url", "url": link, "title": f"Aules · entrega {hhmm}" if hhmm else "Aules"}
    subject = subject_of(ev)
    lid = label_id(c, subject) if subject else None

    tid = st["tasks"].get(uid)
    cur = c.by_id.get(tid) if tid else None
    if tid and cur is None:  # la borraste en OpenTodo: no se vuelve a crear
        st["dismissed"][uid] = tid
        del st["tasks"][uid]
        log("Borrada a mano en OpenTodo, no se recrea:", title)
        return
    if cur is None:  # estado perdido: emparejar por título + fecha
        tracked = set(st["tasks"].values())
        cur = next((t for t in c.by_id.values() if t.get("project_id") == c.project_id
                    and t.get("title") == title and t.get("deadline") == deadline
                    and t["id"] not in tracked), None)
        if cur:
            st["tasks"][uid] = cur["id"]
    if cur is None:
        done = bool(m_ev.get("done"))
        payload = {"title": title, "description": desc, "deadline": deadline, "origin": origin,
                   "project_id": c.project_id, "labels": [lid] if lid else []}
        if done:
            payload["completed_at"] = int(time.time() * 1000)
        new_id = ot("POST", "/api/v1/tasks", payload,
                    idem="aules-" + re.sub(r"[^A-Za-z0-9._:-]", "-", uid)[:100]).get("id")
        c.changes.append(f"➕ Nueva: {title} ({when})" + (" ✅ ya entregada" if done else ""))
        if new_id:
            st["tasks"][uid] = new_id
            st["desc"][uid], st["time"][uid] = digest(desc), hhmm
            if m_ev:
                st["done"][uid] = done
            if m_ev.get("grade"):
                st["grade"][uid] = m_ev["grade"]
            ensure_link(c, new_id, uid, link)
        return

    tid = cur["id"]
    completed = bool(cur.get("completed_at"))
    if m_ev:
        was_done = st["done"].get(uid)
        st["done"][uid] = bool(m_ev.get("done"))
        if completed and was_done and not m_ev.get("done"):
            ot("PATCH", f"/api/v1/tasks/{tid}", {"completed_at": None})
            completed = False
            c.changes.append(f"🔄 Reabierta en Aules: {title}")
        elif m_ev.get("done") and not completed:
            ot("PATCH", f"/api/v1/tasks/{tid}", {"completed_at": int(time.time() * 1000)})
            completed = True
            try:
                comment(tid, "✅ Completada por el bot: entregada en Aules.")
            except Exception as ex:
                log("comentario completada:", ex)
            c.changes.append(f"✅ Entregada en Aules: {title}")

    if st["gone"].pop(uid, None):
        rid = exact_label(c, GONE_LABEL, create=False)
        if rid in (cur.get("labels") or []):
            cur["labels"] = [l for l in cur["labels"] if l != rid]
            ot("PATCH", f"/api/v1/tasks/{tid}", {"labels": cur["labels"]})
        comment(tid, "↩️ Vuelve a aparecer en el calendario de Aules.")
        c.changes.append(f"↩️ Vuelve a Aules: {title}")

    # Campos del bot: título, deadline, origen, proyecto y label. Descripción y "due" son tuyos.
    if not completed:
        patch = {}
        if cur.get("title") != title:
            patch["title"] = title
        if cur.get("deadline") != deadline:
            patch["deadline"] = deadline
        cur_origin = cur.get("origin") if isinstance(cur.get("origin"), dict) else {}
        if cur_origin.get("url") != link or cur_origin.get("title") != origin["title"]:
            patch["origin"] = origin
        if c.project_id and cur.get("project_id") != c.project_id:
            patch["project_id"] = c.project_id
        if lid and lid not in (cur.get("labels") or []):
            patch["labels"] = list(cur.get("labels") or []) + [lid]
        if patch:
            log("PATCH", title, sorted(patch))
            ot("PATCH", f"/api/v1/tasks/{tid}", patch)
            if "deadline" in patch:
                old = fmt_when(cur.get("deadline"), st["time"].get(uid))
                c.changes.append(f"📅 Fecha cambiada: {title} {old} → {when}")
            elif "title" in patch:
                c.changes.append(f"✏️ Renombrada: {cur.get('title')} → {title}")
            elif uid in st["time"] and st["time"][uid] != hhmm:
                c.changes.append(f"⏰ Hora cambiada: {title} {st['time'][uid] or '—'} → {hhmm or '—'}")
    st["time"][uid] = hhmm

    # La descripción no se sobrescribe (puede llevar tus notas): los cambios de Aules van como comentario.
    h = digest(desc)
    if uid not in st["desc"]:
        st["desc"][uid] = h
    elif st["desc"][uid] != h:
        if desc:
            comment(tid, "📝 Aules ha cambiado la descripción:\n\n" + desc, idem=idem_key("desc", uid, h))
        st["desc"][uid] = h
        c.changes.append(f"📝 Descripción cambiada en Aules: {title}")

    grade = m_ev.get("grade")
    if grade and st["grade"].get(uid) != grade:
        comment(tid, f"🎓 Nota en Aules: {grade}", idem=idem_key("grade", uid, grade))
        st["grade"][uid] = grade
        c.changes.append(f"🎓 Nota: {title} → {grade.splitlines()[0]}")

    ensure_link(c, tid, uid, link)


def mark_gone(c, seen):
    """Tareas pendientes con fecha futura que ya no salen en Aules: se marcan, nunca se borran.
    Las ya vencidas que salen de la ventana del iCal se dejan tal cual."""
    st, today = c.st, c.today.isoformat()
    future, gone = 0, []
    for uid, tid in st["tasks"].items():
        t = c.by_id.get(tid)
        if not t or t.get("completed_at") or (t.get("deadline") or "9999") < today:
            continue
        future += 1
        if uid not in seen and uid not in st["gone"]:
            gone.append((uid, t))
    if len(gone) >= 3 and len(gone) > future / 2:
        log(f"{len(gone)} de {future} tareas futuras desaparecen a la vez: no se marcan")
        if read_file("mass_gone") is None:
            write_file("mass_gone", str(len(gone)))
            c.changes.append(f"⚠️ {len(gone)} tareas han desaparecido a la vez del iCal; "
                             "no las marco por si es un fallo de Aules.")
        return
    remove_file("mass_gone")
    rid = exact_label(c, GONE_LABEL) if gone else None
    for uid, t in gone:
        if rid and rid not in (t.get("labels") or []):
            ot("PATCH", f"/api/v1/tasks/{t['id']}", {"labels": list(t.get("labels") or []) + [rid]})
        comment(t["id"], f"⚠️ Esta entrega ya no aparece en el calendario de Aules "
                         f"(retirada o cambiada). Le pongo la etiqueta «{GONE_LABEL}»; no la borro.")
        st["gone"][uid] = int(time.time())
        c.changes.append(f"👻 Ya no está en Aules: {t.get('title')} ({fmt_when(t.get('deadline'))})")


def sync_once():
    events = fetch_ical()
    today = datetime.now(TZ).date()
    m_events = moodle_or_empty(events)
    project_id = ensure_project()
    labels = collection("/api/v1/labels", "labels")
    by_id = {t["id"]: t for t in collection("/api/v1/tasks", "tasks") if not t.get("deleted_at")}
    st = load_state()
    if len(st["tasks"]) >= 3 and not by_id:
        raise RuntimeError("OpenTodo ha devuelto 0 tareas; paro para no perder el seguimiento")
    c = Ctx(st, by_id, project_id, labels, today)
    seen, errors = set(), []
    try:
        for ev in dedupe_exams(events):
            due = due_of(ev)
            if due and date.fromisoformat(due["date"]) < today - timedelta(days=LOOKBACK_DAYS):
                continue
            seen.add(ev["UID"])
            try:
                sync_event(c, ev, due, m_events.get(ev["UID"].split("@")[0], {}))
            except Exception as e:
                log("ERROR en", ev["UID"], repr(e))
                errors.append(f"{clean_title(ev)}: {e}")
        if not errors:
            mark_gone(c, seen)
    finally:
        save_state(st)
    if c.changes:
        tg_send("📚 Aules → OpenTodo\n" + "\n".join(c.changes))
    log(f"{datetime.now(TZ).isoformat()} eventos={len(seen)} cambios={len(c.changes)} errores={len(errors)}")
    write_file("last_sync", datetime.now(TZ).strftime("%d/%m %H:%M"))
    if errors:
        raise RuntimeError(f"{len(errors)} evento(s) con error:\n" + "\n".join(errors)[:800])
    return c.changes


# ---------- Telegram ----------

def project_tasks():
    pid = next((p["id"] for p in collection("/api/v1/projects", "projects")
                if norm(p.get("name", "")) == norm(PROJECT)), None)
    return [t for t in collection("/api/v1/tasks", "tasks")
            if t.get("project_id") == pid and not t.get("deleted_at")]


def times_by_task():
    st = load_state()
    return {tid: st["time"].get(uid) for uid, tid in st["tasks"].items()}


def line(t, times):
    return f"• {fmt_when(t.get('deadline'), times.get(t['id']))} — {t['title']}"


def pendientes(dias=7):
    hoy = datetime.now(TZ).date()
    lim = (hoy + timedelta(days=dias)).isoformat()
    times = times_by_task()
    pend = sorted((t for t in project_tasks() if not t.get("completed_at") and t.get("deadline")
                   and hoy.isoformat() <= t["deadline"] <= lim),
                  key=lambda t: (t["deadline"], times.get(t["id"]) or "99:99"))
    if not pend:
        return f"🎉 Nada pendiente en {dias} días."
    return f"📋 Pendientes {dias} días:\n" + "\n".join(line(t, times) for t in pend)


def proxima():
    hoy = datetime.now(TZ).date().isoformat()
    times = times_by_task()
    pend = [t for t in project_tasks() if not t.get("completed_at")
            and t.get("deadline") and t["deadline"] >= hoy]
    if not pend:
        return "🎉 Sin entregas futuras."
    t = min(pend, key=lambda x: (x["deadline"], times.get(x["id"]) or "99:99"))
    return f"⏭️ {line(t, times)[2:]}\n{(t.get('origin') or {}).get('url', '')}"


def buscar(texto):
    times = times_by_task()
    hits = [t for t in project_tasks() if norm(texto) in norm(t.get("title", ""))]
    if not hits:
        return f"Sin resultados para «{texto}»."
    return "\n".join(line(t, times) + (" ✅" if t.get("completed_at") else "")
                     + f"\n{(t.get('origin') or {}).get('url', '')}" for t in hits[:10])


def estado():
    st = load_state()
    tasks = project_tasks()
    pend = sum(1 for t in tasks if not t.get("completed_at"))
    moodle_ok = "❌ fallo" if read_file("moodle_fail") is not None else "✅"
    return (f"🩺 Última sync: {read_file('last_sync') or 'desconocida'}\nMOODLE_TOKEN: {moodle_ok}\n"
            f"Tareas: {len(tasks)} ({pend} pendientes)\n"
            f"Retiradas de Aules: {len(st['gone'])} · Borradas por ti: {len(st['dismissed'])}")


def cmd_sync(_):
    tg_send("🔄 Sincronizando…")
    with SYNC_LOCK:
        ch = sync_once()
    return "✅ Sync hecha: " + (f"{len(ch)} cambios" if ch else "sin cambios")


HELP = ("/sync — sincronizar ahora\n/pendientes [días] — vencimientos (def. 7)\n"
        "/proxima — siguiente entrega\n/buscar <texto> — buscar tarea\n/estado — salud de la sync")
COMMANDS = {
    "/sync": cmd_sync,
    "/pendientes": lambda a: pendientes(int(a) if a.isdigit() else 7),
    "/proxima": lambda a: proxima(),
    "/próxima": lambda a: proxima(),
    "/buscar": lambda a: buscar(a) if a else "Uso: /buscar <texto>",
    "/estado": lambda a: estado(),
    "/ayuda": lambda a: HELP, "/help": lambda a: HELP, "/start": lambda a: HELP,
}


def handle_message(msg):
    if str((msg.get("chat") or {}).get("id")) != str(TG_CHAT):
        return
    raw = (msg.get("text") or "").strip()
    if not raw.startswith("/"):
        return
    cmd = raw.split()[0].lower().split("@")[0]
    fn = COMMANDS.get(cmd)
    if fn:
        try:
            tg_send(fn(raw[len(raw.split()[0]):].strip()))
        except Exception as e:
            tg_send(f"⚠️ {e!r}"[:500])


def tg_poll():
    offset = int(read_file("tg_offset") or 0)
    fails = 0
    while True:
        try:
            out = request_json("GET", f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates"
                                      f"?timeout=50&offset={offset}", tries=1)
            fails = 0
        except Exception as e:
            fails += 1
            if fails in (1, 10) or fails % 100 == 0:  # los cortes sueltos son normales: poco ruido
                log(f"tg_poll ({fails} fallos seguidos):", repr(e))
            time.sleep(min(300, 5 * 2 ** min(fails, 6)))
            continue
        for u in out.get("result", []):
            offset = u["update_id"] + 1
            write_file("tg_offset", str(offset))
            handle_message(u.get("message") or {})


# ---------- Bucle ----------

def next_sleep(now=None):
    """Cada hora L-V 8:00-21:00; fuera, INTERVAL sin saltarse las 8:00 de un día laborable."""
    now = now or datetime.now(TZ)
    if now.weekday() < 5 and 8 <= now.hour < 21:
        return 3600
    nxt = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return max(60, min(INTERVAL, (nxt - now).total_seconds()))


def sleep_or_reload(seconds):
    """Duerme, pero si GitOps trae un sync.py nuevo se reinicia con él (en ≤1 min)."""
    def mtime():
        try:
            return os.path.getmtime(__file__)
        except OSError:
            return None
    start, end = mtime(), time.time() + seconds
    while time.time() < end:
        time.sleep(max(0, min(60, end - time.time())))
        now = mtime()
        if now and now != start:
            log("sync.py ha cambiado: reinicio con la versión nueva")
            os.execv(sys.executable, [sys.executable] + sys.argv)


def notify_error(e):
    log("ERROR", repr(e))
    tg_send(f"⚠️ Sync Aules → OpenTodo ha fallado:\n{e}"[:1000])


def main():
    missing = [n for n, v in (("AULES_ICAL_URL", ICAL_URL), ("OPENTODO_URL", OT_URL),
                              ("OPENTODO_TOKEN", OT_TOKEN)) if not v]
    if missing:
        sys.exit("Faltan variables: " + ", ".join(missing))
    if DRY_RUN or "--once" in sys.argv:
        try:
            sync_once()
        except Exception as e:
            notify_error(e)
            raise
        return
    if TG_TOKEN and TG_CHAT:
        threading.Thread(target=tg_poll, daemon=True).start()
        log("Comandos Telegram activos")
    failing = False
    while True:
        write_file("heartbeat", str(int(time.time())))
        try:
            with SYNC_LOCK:
                sync_once()
            if failing:
                tg_send("✅ Sync Aules → OpenTodo recuperada")
            failing = False
        except Exception as e:
            if not failing:
                notify_error(e)
            else:
                log("ERROR (sigue fallando)", repr(e))
            failing = True
        sleep_or_reload(next_sleep())


if __name__ == "__main__":
    main()
