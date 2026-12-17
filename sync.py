#!/usr/bin/env python3
"""Aules (iCal) -> OpenTodo. Telegram solo si hay cambios."""
import json, os, re, sys, threading, time, unicodedata, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ICAL_URL = os.environ["AULES_ICAL_URL"]
OT_URL = os.environ["OPENTODO_URL"].rstrip("/")
OT_TOKEN = os.environ["OPENTODO_TOKEN"]
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
MOODLE_TOKEN = os.environ.get("MOODLE_TOKEN", "")
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Madrid"))
MOODLE_URL = os.environ.get("MOODLE_URL", "https://aules.edu.gva.es/fp").rstrip("/")
PROJECT = os.environ.get("OPENTODO_PROJECT", "Aules")
INTERVAL = int(os.environ.get("SYNC_INTERVAL_SECONDS", "21600"))

def http(method, url, data=None, headers=None):
    req = urllib.request.Request(url, method=method,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json", "User-Agent": "aules-opentodo-sync/1.0",
                 **(headers or {})})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read()
        return json.loads(body) if body else {}

def ot(method, path, data=None, idem=None):
    h = {"Authorization": f"Bearer {OT_TOKEN}"}
    if idem: h["Idempotency-Key"] = idem
    return http(method, OT_URL + path, data, h)

def unescape(s):
    return s.replace("\\n", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\").strip()

def parse_ical(text):
    text = re.sub(r"\r?\n[ \t]", "", text)  # unfold
    events = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        ev = {}
        for line in block.strip().splitlines():
            if ":" not in line: continue
            key, val = line.split(":", 1)
            ev[key.split(";")[0].upper()] = val.strip()
            if key.upper().startswith("DTSTART"):
                ev["_dtstart_raw"] = (key, val.strip())
        if ev.get("UID") and ev.get("SUMMARY"):
            events.append(ev)
    return events

def due_of(ev):
    key, val = ev.get("_dtstart_raw", ("", ""))
    m = re.match(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})?(Z)?)?", val)
    if not m: return None
    y, mo, d, hh, mm, ss, z = m.groups()
    if hh is None:
        return {"date": f"{y}-{mo}-{d}"}
    dt = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0),
                  tzinfo=timezone.utc if z else TZ)
    local = dt.astimezone(TZ)
    return {"date": local.strftime("%Y-%m-%d"), "time": local.strftime("%H:%M"),
            "tz": str(TZ)}

def subject_of(ev):
    cat = unescape(ev.get("CATEGORIES", ""))
    return re.split(r"'-'|\s{2,}", cat)[0].strip()

def norm(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower())
                   if not unicodedata.combining(c)).strip()

def collection(path, key):
    d = ot("GET", path)
    if isinstance(d, dict):
        return d.get(key) or d.get("data") or []
    return d

def moodle(function, **params):
    import urllib.parse
    data = {"wstoken": MOODLE_TOKEN, "wsfunction": function,
            "moodlewsrestformat": "json", **params}
    req = urllib.request.Request(
        MOODLE_URL + "/webservice/rest/server.php",
        data=urllib.parse.urlencode(data).encode(), method="POST",
        headers={"User-Agent": "aules-opentodo-sync/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        out = json.loads(r.read())
    if isinstance(out, dict) and out.get("exception"):
        raise RuntimeError(f"Moodle {function}: {out.get('errorcode')} {out.get('message')}")
    return out

def moodle_events(event_ids):
    """event_id -> {url, done} usando el servicio web móvil."""
    if not MOODLE_TOKEN or not event_ids:
        return {}
    params = {f"events[eventids][{i}]": eid for i, eid in enumerate(event_ids)}
    out = moodle("core_calendar_get_calendar_events", **params)
    events = out.get("events", []) if isinstance(out, dict) else []
    userid = moodle("core_webservice_get_site_info").get("userid")
    # cmid por instancia (assign/quiz) y estado de finalización por curso
    cmid_of, done_cmids = {}, set()
    courses = sorted({e["courseid"] for e in events if e.get("courseid")})
    for i, cid in enumerate(courses):
        try:
            for a in moodle("mod_assign_get_assignments",
                            **{f"courseids[{i}]": cid})["courses"][0]["assignments"]:
                cmid_of[("assign", a["id"])] = a["cmid"]
        except Exception as e: print("assign map", cid, e, flush=True)
        try:
            for q in moodle("mod_quiz_get_quizzes_by_courses",
                            **{f"courseids[{i}]": cid}).get("quizzes", []):
                cmid_of[("quiz", q["id"])] = q["coursemodule"]
        except Exception as e: print("quiz map", cid, e, flush=True)
        try:
            st = moodle("core_completion_get_activities_completion_status",
                        courseid=cid, userid=userid)
            for a in st.get("statuses", []):
                if a.get("state", 0) >= 1:
                    done_cmids.add(a["cmid"])
        except Exception as e: print("completion", cid, e, flush=True)
    result = {}
    for e in events:
        cmid = cmid_of.get((e.get("modulename"), e.get("instance")))
        url = e.get("url") or (f"{MOODLE_URL}/mod/{e['modulename']}/view.php?id={cmid}"
                               if cmid and e.get("modulename") else None)
        done = bool(cmid and cmid in done_cmids)
        grade = None
        if e.get("modulename") == "assign" and e.get("instance"):
            try:
                sub = moodle("mod_assign_get_submission_status",
                             assignid=e["instance"])
                st = ((sub.get("lastattempt") or {}).get("submission") or {}).get("status")
                done = done or st == "submitted"
                fb = sub.get("feedback") or {}
                if fb.get("gradefordisplay") and "Sin calificar" not in fb["gradefordisplay"] \
                        and "Sense qualificar" not in fb["gradefordisplay"]:
                    import re as _re, html as _html
                    txt = _html.unescape(_re.sub("<[^>]+>", " ", fb["gradefordisplay"]))
                    grade = " ".join(txt.split())
                    for p in fb.get("plugins", []):
                        for f in p.get("editorfields", []):
                            if f.get("text"):
                                t = _html.unescape(_re.sub("<[^>]+>", " ", f["text"]))
                                grade += "\n" + " ".join(t.split())
            except Exception as ex: print("submission", e["id"], ex, flush=True)
        result[str(e["id"])] = {"url": url, "done": done, "grade": grade}
    return result

def comment(task_id, text):
    for field in ("content", "body", "text"):
        try:
            ot("POST", f"/api/v1/tasks/{task_id}/comments", {field: text})
            return
        except Exception:
            if field == "text": raise

def sync_once():
    req = urllib.request.Request(ICAL_URL, headers={"User-Agent": "aules-opentodo-sync/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        events = parse_ical(r.read().decode(errors="replace"))
    now = datetime.now(TZ)
    try:
        if not MOODLE_TOKEN: raise RuntimeError("MOODLE_TOKEN vacío")
        m_events = moodle_events([ev["UID"].split("@")[0] for ev in events
                                  if ev["UID"].split("@")[0].isdigit()])
        if os.path.exists("/state/moodle_fail"):
            os.remove("/state/moodle_fail")
            if TG_TOKEN and TG_CHAT:
                http("POST", f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                     {"chat_id": TG_CHAT, "text": "✅ MOODLE_TOKEN vuelve a funcionar"})
    except Exception as e:
        print("Moodle WS no disponible:", e, flush=True); m_events = {}
        os.makedirs("/state", exist_ok=True)
        if not os.path.exists("/state/moodle_fail"):
            open("/state/moodle_fail", "w").write(str(e))
            if TG_TOKEN and TG_CHAT:
                http("POST", f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                     {"chat_id": TG_CHAT,
                      "text": f"⚠️ MOODLE_TOKEN no válido o Moodle caído: {e}\n"
                              "La sync sigue sin enlaces directos, entregas ni notas. "
                              "Regenera el token y actualiza MOODLE_TOKEN en el .env."})
    print(f"Moodle WS: token={'sí' if MOODLE_TOKEN else 'no'} eventos={len(m_events)} "
          f"urls={sum(1 for v in m_events.values() if v.get('url'))} "
          f"done={sum(1 for v in m_events.values() if v.get('done'))}", flush=True)
    projects = collection("/api/v1/projects", "projects")
    project_id = next((p["id"] for p in projects
                       if norm(p.get("name", "")) == norm(PROJECT)), None)
    if not project_id:
        created = ot("POST", "/api/v1/projects", {"name": PROJECT},
                     idem="aules-project")
        project_id = created.get("id") or (created.get("data") or {}).get("id")
        print("Proyecto creado:", project_id, flush=True)
    labels = collection("/api/v1/labels", "labels")
    # Mapeo asignatura -> label corta, JSON en LABEL_MAP (opcional).
    # Sin mapeo se usa el nombre de la asignatura tal cual.
    LABEL_MAP = {norm(k): v for k, v in
                 json.loads(os.environ.get("LABEL_MAP", "{}")).items()}
    def label_id(subject):
        n = norm(LABEL_MAP.get(norm(subject), subject))
        for l in labels:
            if norm(l.get("name", "")) == n: return l["id"]
        for l in labels:
            ln = norm(l.get("name", ""))
            if ln and (ln in n or n in ln): return l["id"]
        name = LABEL_MAP.get(norm(subject), subject)
        if name:
            created = ot("POST", "/api/v1/labels", {"name": name},
                         idem="aules-label-" + re.sub(r"[^A-Za-z0-9._:-]", "-", norm(name)))
            lid = created.get("id") or (created.get("data") or {}).get("id")
            labels.append({"id": lid, "name": name})
            print("Label creada:", name, flush=True)
            return lid
        print("AVISO label sin match:", subject, flush=True)
        return None
    tasks = ot("GET", "/api/v1/tasks")
    if isinstance(tasks, dict):
        tasks = tasks.get("data") or tasks.get("tasks") or []
    by_id = {t["id"]: t for t in tasks}
    try: state = json.load(open("/state/state.json"))
    except Exception: state = {}
    by_uid = {uid: by_id[tid] for uid, tid in state.items() if tid in by_id}
    for t in tasks:  # transición: marcador antiguo
        m = re.search(r"\[aules:([^\]]+)\]", t.get("description") or "")
        if m: by_uid[m.group(1)] = t
    # Exámenes: Aules crea evento de apertura y de cierre; solo apertura.
    groups = {}
    for ev in events:
        t = re.sub(r"^(Vencimiento|Venciment|Fecha de vencimiento|Data de venciment) de\s+", "",
                   unescape(ev["SUMMARY"]), flags=re.I)
        t = re.sub(r"\s+(s'obri|es tanca|se abre|se cierra|opens|closes)( el)?\s*$", "", t, flags=re.I)
        groups.setdefault((norm(t), subject_of(ev)), []).append(ev)
    drop = set()
    for (t, _subj), evs in groups.items():
        if len(evs) > 1 and re.search(r"examen|qüestionari|cuestionario|quiz", t, re.I):
            evs_sorted = sorted(evs, key=lambda e: (due_of(e) or {}).get("date") or "9999")
            drop.update(e["UID"] for e in evs_sorted[1:])
    if drop:
        print("Eventos duplicados descartados:", len(drop), flush=True)
        events = [e for e in events if e["UID"] not in drop]
    changes = []
    seen = set()
    seen_links = {}
    for ev in events:
        uid, due = ev["UID"], due_of(ev)
        title = re.sub(r"^(Vencimiento|Venciment|Fecha de vencimiento|Data de venciment) de\s+", "",
                       unescape(ev["SUMMARY"]), flags=re.I)
        title = re.sub(r"\s+(s'obri|es tanca|se abre|se cierra|opens|closes)( el)?\s*$", "", title, flags=re.I)
        if due:
            d = datetime.fromisoformat(due["date"]).replace(tzinfo=TZ)
            if d < now - timedelta(days=30): continue
        seen.add(uid)
        subject = subject_of(ev)
        deadline = due["date"] if due else None
        ts = int(datetime.fromisoformat(deadline).replace(tzinfo=TZ).timestamp()) if deadline else 0
        m_ev = m_events.get(uid.split("@")[0], {})
        link = ev.get("URL") or m_ev.get("url") or \
            f"{MOODLE_URL}/calendar/view.php?view=day&time={ts}"
        desc = unescape(ev.get("DESCRIPTION", ""))
        if m_ev.get("grade"):
            desc = f"🎓 Nota: {m_ev['grade']}\n\n" + desc
        origin = {"kind": "url", "url": link, "title": "Aules"}
        lid = label_id(subject) if subject else None
        seen_links[uid] = link
        was_done = state.get("done:" + uid)
        if m_ev: state["done:" + uid] = bool(m_ev.get("done"))
        cur = by_uid.get(uid) or next(
            (t for t in tasks if t.get("project_id") == project_id
             and t.get("title") == title and t.get("deadline") == deadline
             and t["id"] not in state.values()), None)
        if cur: state[uid] = cur["id"]
        if cur is None:
            created = ot("POST", "/api/v1/tasks",
               {"title": title, "description": desc, "deadline": deadline, "origin": origin,
                "project_id": project_id, "labels": [lid] if lid else []},
               idem="aules-" + re.sub(r"[^A-Za-z0-9._:-]", "-", uid)[:100])
            state[uid] = created.get("id") or (created.get("data") or {}).get("id")
            changes.append(f"➕ Nueva: {title} ({due['date'] if due else 'sin fecha'})")
        elif cur.get("completed_at") and was_done and m_ev and not m_ev.get("done"):
            ot("PATCH", f"/api/v1/tasks/{cur['id']}", {"completed_at": None})
            changes.append(f"🔄 Reabierta en Aules: {title}")
        elif m_ev.get("done") and not cur.get("completed_at"):
            ot("PATCH", f"/api/v1/tasks/{cur['id']}",
               {"completed_at": int(time.time() * 1000)})
            try: comment(cur["id"], "✅ Completada por el bot: entregada en Aules.")
            except Exception as ex: print("comment completada", ex, flush=True)
            changes.append(f"✅ Entregada en Aules: {title}")
        elif not cur.get("completed_at") or m_ev.get("grade"):
            patch = {}
            if cur.get("title") != title: patch["title"] = title
            squash = lambda x: re.sub(r"[^0-9A-Za-zÀ-ÿ]+", "", x or "")
            if squash(cur.get("description")) != squash(desc): patch["description"] = desc
            if cur.get("due"): patch["due"] = None
            if cur.get("deadline") != deadline: patch["deadline"] = deadline
            if (cur.get("origin") or {}).get("url") != link: patch["origin"] = origin
            if project_id and cur.get("project_id") != project_id: patch["project_id"] = project_id
            if lid and lid not in (cur.get("labels") or []):
                patch["labels"] = list(cur.get("labels") or []) + [lid]
            if patch:
                print("PATCH", title, sorted(patch), flush=True)
                ot("PATCH", f"/api/v1/tasks/{cur['id']}", patch)
                if "deadline" in patch:
                    changes.append(f"📅 Fecha cambiada: {title} {cur.get('deadline')} → {deadline}")
                else:
                    changes.append(f"✏️ Actualizada: {title} ({due['date'] if due else 'sin fecha'})")
    for ev in events:
        uid = ev["UID"]
        grade = (m_events.get(uid.split("@")[0]) or {}).get("grade")
        tid = state.get(uid)
        if grade and tid and state.get("grade:" + uid) != grade:
            title = re.sub(r"^(Vencimiento|Venciment|Fecha de vencimiento|Data de venciment) de\s+", "",
                           unescape(ev["SUMMARY"]), flags=re.I)
            try:
                comment(tid, f"🎓 Nota en Aules: {grade}")
                state["grade:" + uid] = grade
                changes.append(f"🎓 Nota: {title} → {grade.splitlines()[0]}")
            except Exception as ex:
                print("comment", title, ex, flush=True)
    for uid, t in by_uid.items():
        if uid not in seen and not t.get("completed_at") and not t.get("deleted_at"):
            ot("DELETE", f"/api/v1/tasks/{t['id']}")
            changes.append(f"🗑️ Eliminada de Aules: {t.get('title')}")
    for uid, tid in list(state.items()):
        if uid in seen_links and tid:
            try:
                atts = collection(f"/api/v1/tasks/{tid}/attachments", "attachments")
                for a in atts:
                    if a.get("url") != seen_links[uid] and a.get("id"):
                        for path in (f"/api/v1/attachments/{a['id']}",
                                     f"/api/v1/tasks/{tid}/attachments/{a['id']}"):
                            try:
                                ot("DELETE", path); break
                            except Exception as e:
                                if path.startswith("/api/v1/tasks"):
                                    print("borrar adjunto", e, flush=True)
                if not any(a.get("url") == seen_links[uid] for a in atts):
                    ot("POST", f"/api/v1/tasks/{tid}/attachments",
                       {"url": seen_links[uid], "name": "Aules"},
                       idem="aules-link-" + __import__("uuid").uuid4().hex)
                state["link5:" + uid] = seen_links[uid]
            except Exception as e:
                print("Adjunto enlace no disponible:", e, flush=True)
    os.makedirs("/state", exist_ok=True)
    json.dump(state, open("/state/state.json", "w"))
    if changes and TG_TOKEN and TG_CHAT:
        http("POST", f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
             {"chat_id": TG_CHAT, "text": "📚 Aules → OpenTodo\n" + "\n".join(changes)})
    print(f"{datetime.now(TZ).isoformat()} eventos={len(seen)} cambios={len(changes)}", flush=True)
    open("/state/last_sync", "w").write(datetime.now(TZ).strftime("%d/%m %H:%M"))
    return changes

def notify_error(e):
    print("ERROR", repr(e), flush=True)
    if TG_TOKEN and TG_CHAT:
        try:
            http("POST", f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                 {"chat_id": TG_CHAT,
                  "text": f"⚠️ Sync Aules → OpenTodo ha fallado:\n{e!r}"[:1000]})
        except Exception as e2:
            print("ERROR avisando por Telegram", repr(e2), flush=True)

SYNC_LOCK = threading.Lock()
def tg_send(text):
    http("POST", f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
         {"chat_id": TG_CHAT, "text": text[:4000]})

def project_tasks():
    projects = collection("/api/v1/projects", "projects")
    pid = next((p["id"] for p in projects if norm(p.get("name", "")) == norm(PROJECT)), None)
    tasks = ot("GET", "/api/v1/tasks")
    if isinstance(tasks, dict): tasks = tasks.get("data") or tasks.get("tasks") or []
    return [t for t in tasks if t.get("project_id") == pid and not t.get("deleted_at")]

def pendientes(dias=7):
    hoy = datetime.now(TZ).date()
    lim = hoy + timedelta(days=dias)
    pend = [t for t in project_tasks() if not t.get("completed_at") and t.get("deadline")
            and hoy.isoformat() <= t["deadline"] <= lim.isoformat()]
    pend.sort(key=lambda t: t["deadline"])
    if not pend: return f"🎉 Nada pendiente en {dias} días."
    return f"📋 Pendientes {dias} días:\n" + "\n".join(
        f"• {t['deadline']} — {t['title']}" for t in pend)

def proxima():
    hoy = datetime.now(TZ).date().isoformat()
    pend = [t for t in project_tasks() if not t.get("completed_at")
            and t.get("deadline") and t["deadline"] >= hoy]
    if not pend: return "🎉 Sin entregas futuras."
    t = min(pend, key=lambda x: x["deadline"])
    url = (t.get("origin") or {}).get("url", "")
    return f"⏭️ {t['deadline']} — {t['title']}\n{url}"

def buscar(texto):
    hits = [t for t in project_tasks() if norm(texto) in norm(t.get("title", ""))]
    if not hits: return f"Sin resultados para «{texto}»."
    return "\n".join(f"• {t.get('deadline') or 'sin fecha'} — {t['title']}"
                      f"{' ✅' if t.get('completed_at') else ''}\n"
                      f"{(t.get('origin') or {}).get('url', '')}" for t in hits[:10])

def estado():
    try: last = open("/state/last_sync").read().strip()
    except Exception: last = "desconocida"
    moodle = "❌ fallo" if os.path.exists("/state/moodle_fail") else "✅"
    tasks = project_tasks()
    pend = sum(1 for t in tasks if not t.get("completed_at"))
    return (f"🩺 Última sync: {last}\nMOODLE_TOKEN: {moodle}\n"
            f"Tareas: {len(tasks)} ({pend} pendientes)")

def tg_poll():
    offset = 0
    try: offset = int(open("/state/tg_offset").read())
    except Exception: pass
    while True:
        try:
            out = http("GET", f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates"
                              f"?timeout=50&offset={offset}")
            for u in out.get("result", []):
                offset = u["update_id"] + 1
                os.makedirs("/state", exist_ok=True)
                open("/state/tg_offset", "w").write(str(offset))
                msg = u.get("message") or {}
                if str((msg.get("chat") or {}).get("id")) != str(TG_CHAT): continue
                raw = (msg.get("text") or "").strip()
                cmd = raw.lower().split("@")[0].split()[0] if raw else ""
                arg = raw[len(cmd):].strip()
                if cmd == "/sync":
                    tg_send("🔄 Sincronizando…")
                    with SYNC_LOCK:
                        try:
                            ch = sync_once()
                            tg_send("✅ Sync hecha: " + (f"{len(ch)} cambios" if ch else "sin cambios"))
                        except Exception as e:
                            tg_send(f"⚠️ Sync fallida: {e!r}"[:500])
                elif cmd == "/pendientes":
                    try: tg_send(pendientes(int(arg) if arg.isdigit() else 7))
                    except Exception as e: tg_send(f"⚠️ {e!r}"[:500])
                elif cmd in ("/proxima", "/próxima"):
                    try: tg_send(proxima())
                    except Exception as e: tg_send(f"⚠️ {e!r}"[:500])
                elif cmd == "/buscar":
                    try: tg_send(buscar(arg) if arg else "Uso: /buscar <texto>")
                    except Exception as e: tg_send(f"⚠️ {e!r}"[:500])
                elif cmd == "/estado":
                    try: tg_send(estado())
                    except Exception as e: tg_send(f"⚠️ {e!r}"[:500])
                elif cmd in ("/ayuda", "/start", "/help"):
                    tg_send("/sync — sincronizar ahora\n/pendientes [días] — vencimientos (def. 7)\n/proxima — siguiente entrega\n/buscar <texto> — buscar tarea\n/estado — salud de la sync")
        except Exception as e:
            print("tg_poll", repr(e), flush=True); time.sleep(15)

if __name__ == "__main__":
    if "--once" in sys.argv:
        try: sync_once()
        except Exception as e: notify_error(e); raise
    else:
        if TG_TOKEN and TG_CHAT:
            threading.Thread(target=tg_poll, daemon=True).start()
            print("Comandos Telegram activos: /sync /pendientes", flush=True)
        failing = False
        while True:
            try:
                with SYNC_LOCK: sync_once()
                failing = False
            except Exception as e:
                if not failing: notify_error(e)
                else: print("ERROR (sigue fallando)", repr(e), flush=True)
                failing = True
            _now = datetime.now(TZ)
            time.sleep(3600 if _now.weekday() < 5 and 8 <= _now.hour < 21 else INTERVAL)
