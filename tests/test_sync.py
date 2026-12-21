"""Tests con un OpenTodo falso en memoria: python3 -m unittest discover tests"""
import importlib.util, json, os, sys, tempfile, unittest
from datetime import datetime, timedelta

STATE = tempfile.mkdtemp()
os.environ.update(AULES_ICAL_URL="x", OPENTODO_URL="http://ot", OPENTODO_TOKEN="t", MOODLE_TOKEN="m",
                  TELEGRAM_BOT_TOKEN="", STATE_DIR=STATE, TZ="Europe/Madrid",
                  LABEL_MAP=json.dumps({"Seguretat i Alta Disponibilitat": "SAD"}))
spec = importlib.util.spec_from_file_location("sync", os.path.join(os.path.dirname(__file__), "..", "sync.py"))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)
REAL_FETCH = sync.fetch_ical


class FakeOT:
    def __init__(self):
        self.projects, self.labels, self.tasks, self.comments, self.atts = [], [], {}, [], {}
        self.n = 0

    def nid(self):
        self.n += 1
        return f"id{self.n}"

    def __call__(self, method, path, data=None, idem=None):
        p = path.split("/")[3:]  # /api/v1/...
        if p == ["projects"]:
            if method == "GET": return {"projects": self.projects}
            self.projects.append({"id": self.nid(), **data}); return self.projects[-1]
        if p == ["labels"]:
            if method == "GET": return {"labels": self.labels}
            self.labels.append({"id": self.nid(), **data}); return self.labels[-1]
        if p == ["tasks"]:
            if method == "GET": return {"tasks": [dict(t) for t in self.tasks.values()]}
            t = {"id": self.nid(), "completed_at": None, "due": None, **data}
            self.tasks[t["id"]] = t; return t
        if p[0] == "tasks" and len(p) == 2:
            if method == "PATCH": self.tasks[p[1]].update(data); return self.tasks[p[1]]
            if method == "DELETE": del self.tasks[p[1]]; return {}
        if p[0] == "tasks" and p[2] == "comments":
            self.comments.append((p[1], data["body"])); return {}
        if p[0] == "tasks" and p[2] == "attachments":
            lst = self.atts.setdefault(p[1], [])
            if method == "GET": return {"attachments": list(lst)}
            lst.append({"id": self.nid(), **data}); return {}
        if p[0] == "attachments" and method == "DELETE":
            for lst in self.atts.values():
                lst[:] = [a for a in lst if a["id"] != p[1]]
            return {}
        raise AssertionError(f"no esperado: {method} {path}")


def ev(uid, title, day, time="2159", subject="Seguretat i Alta Disponibilitat", desc="Enunciat"):
    return (f"BEGIN:VEVENT\nUID:{uid}@aules\nSUMMARY:{title}\nDESCRIPTION:{desc}\n"
            f"CATEGORIES:{subject}\nDTSTART:{day:%Y%m%d}T{time}00Z\nEND:VEVENT\n")


def cal(*evs):
    return "BEGIN:VCALENDAR\n" + "".join(evs) + "END:VCALENDAR\n"


class SyncTest(unittest.TestCase):
    def setUp(self):
        for f in os.listdir(STATE):
            os.remove(os.path.join(STATE, f))
        self.ot = FakeOT()
        self.ot.projects.append({"id": "p1", "name": "Aules"})
        self.ical = ""
        self.moodle = {}
        self.sent = []
        sync.ot = self.ot
        sync.fetch_ical = lambda: sync.parse_ical(self.ical)
        sync.moodle_status = lambda ids: self.moodle
        sync.tg_send = self.sent.append
        self.d = datetime.now() + timedelta(days=5)

    def run_sync(self):
        return sync.sync_once()

    def task(self, title):
        return next(t for t in self.ot.tasks.values() if t["title"] == title)

    def test_create_with_time_label_and_idempotent(self):
        self.ical = cal(ev(1, "Vencimiento de Pràctica 1", self.d))
        ch = self.run_sync()
        t = self.task("Pràctica 1")
        self.assertEqual(t["origin"]["title"], "Aules · entrega 22:59")  # 21:59Z en invierno
        self.assertEqual(self.ot.labels[0]["name"], "SAD")
        self.assertIn("22:59", ch[0])
        self.assertEqual(self.run_sync(), [])

    def test_user_description_and_due_kept_aules_change_commented(self):
        self.ical = cal(ev(1, "P1", self.d))
        self.run_sync()
        t = self.task("P1")
        t["description"] = "Enunciat\n\nMis notas"
        t["due"] = {"date": "2030-01-01"}
        self.assertEqual(self.run_sync(), [])
        self.ical = cal(ev(1, "P1", self.d, desc="Enunciat nou"))
        ch = self.run_sync()
        self.assertEqual(t["description"], "Enunciat\n\nMis notas")
        self.assertEqual(t["due"], {"date": "2030-01-01"})
        self.assertTrue(any("Enunciat nou" in c for _, c in self.ot.comments))
        self.assertTrue(any("Descripción" in c for c in ch))

    def test_gone_future_marked_not_deleted_past_ignored(self):
        past = datetime.now() - timedelta(days=3)
        self.ical = cal(ev(1, "A", self.d), ev(2, "B", self.d), ev(3, "C", self.d), ev(4, "Old", past))
        self.run_sync()
        self.ical = cal(ev(2, "B", self.d), ev(3, "C", self.d))
        ch = self.run_sync()
        self.assertEqual(len(self.ot.tasks), 4)
        self.assertEqual(sum("Ya no está" in c for c in ch), 1)  # A sí, Old (vencida) no
        rid = next(l["id"] for l in self.ot.labels if l["name"] == "Retirado")
        self.assertIn(rid, self.task("A")["labels"])
        self.assertNotIn(rid, self.task("Old")["labels"])
        self.assertEqual(self.run_sync(), [])  # no repite
        self.ical = cal(ev(1, "A", self.d), ev(2, "B", self.d), ev(3, "C", self.d))
        self.assertTrue(any("Vuelve" in c for c in self.run_sync()))
        self.assertNotIn(rid, self.task("A")["labels"])
        self.assertIn(self.ot.labels[0]["id"], self.task("A")["labels"])  # conserva la de asignatura

    def test_mass_disappearance_not_marked(self):
        self.ical = cal(*(ev(i, f"T{i}", self.d) for i in range(5)))
        self.run_sync()
        self.ical = cal()
        ch = self.run_sync()
        self.assertEqual(len(ch), 1)
        self.assertIn("a la vez", ch[0])
        self.assertEqual(self.run_sync(), [])  # avisa una sola vez
        self.assertEqual(self.ot.comments, [])

    def test_user_attachment_kept_link_replaced(self):
        self.ical = cal(ev(1, "P1", self.d))
        self.moodle = {"1": {"url": "https://a/1", "done": False, "grade": None}}
        self.run_sync()
        tid = self.task("P1")["id"]
        self.ot.atts[tid].append({"id": "mine", "name": "apuntes.pdf", "url": "https://x/pdf"})
        self.moodle = {"1": {"url": "https://a/2", "done": False, "grade": None}}
        self.run_sync()
        urls = sorted(a["url"] for a in self.ot.atts[tid])
        self.assertEqual(urls, ["https://a/2", "https://x/pdf"])

    def test_user_deleted_task_not_recreated(self):
        self.ical = cal(ev(1, "P1", self.d))
        self.run_sync()
        del self.ot.tasks[self.task("P1")["id"]]
        self.run_sync()
        self.run_sync()
        self.assertEqual(self.ot.tasks, {})

    def test_done_then_reopen_then_grade(self):
        self.ical = cal(ev(1, "P1", self.d))
        self.moodle = {"1": {"url": None, "done": False, "grade": None}}
        self.run_sync()
        self.moodle = {"1": {"url": None, "done": True, "grade": None}}
        self.assertIn("✅ Entregada en Aules: P1", self.run_sync())
        self.assertTrue(self.task("P1")["completed_at"])
        self.moodle = {"1": {"url": None, "done": False, "grade": None}}
        self.assertIn("🔄 Reabierta en Aules: P1", self.run_sync())
        self.moodle = {"1": {"url": None, "done": True, "grade": "8,50 / 10,00\nBé"}}
        ch = self.run_sync()
        self.assertTrue(any(c.startswith("🎓 Nota: P1 → 8,50") for c in ch))
        self.assertEqual(self.run_sync(), [])

    def test_migrates_v1_state(self):
        self.ical = cal(ev(1, "P1", self.d))
        self.ot.tasks["old"] = {"id": "old", "title": "P1", "deadline": None, "project_id": "p1",
                                "description": "Enunciat", "completed_at": None,
                                "origin": {"url": "https://a/1", "title": "Aules"}, "labels": []}
        with open(os.path.join(STATE, "state.json"), "w") as f:
            json.dump({"1@aules": "old", "done:1@aules": False, "link5:1@aules": "https://a/1",
                       "link2:1@aules": "https://a/1", "grade:1@aules": "10,00 / 10,00"}, f)
        self.moodle = {"1": {"url": "https://a/1", "done": False, "grade": None}}
        self.run_sync()
        self.assertEqual(list(self.ot.tasks), ["old"])
        with open(os.path.join(STATE, "state.json")) as f:
            st = json.load(f)
        self.assertEqual(st["version"], 2)
        self.assertEqual(st["tasks"], {"1@aules": "old"})
        self.assertEqual(st["grade"], {"1@aules": "10,00 / 10,00"})
        self.assertEqual(self.ot.comments, [])  # migrar no comenta nada

    def test_bad_ical_raises(self):
        orig = sync.request
        sync.request = lambda *a, **k: b"<html>login</html>"
        try:
            with self.assertRaises(RuntimeError):
                REAL_FETCH()
        finally:
            sync.request = orig

    def test_next_sleep(self):
        tz = sync.TZ
        self.assertEqual(sync.next_sleep(datetime(2026, 12, 21, 10, tzinfo=tz)), 3600)  # lunes
        self.assertEqual(sync.next_sleep(datetime(2026, 12, 21, 5, tzinfo=tz)), 3 * 3600)  # hasta 8:00
        self.assertEqual(sync.next_sleep(datetime(2026, 12, 19, 12, tzinfo=tz)), sync.INTERVAL)  # sábado


if __name__ == "__main__":
    unittest.main()
