# Test complet al serverului: python3 server/tests/test_server.py
import json, os, re, sqlite3, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
tmp = tempfile.mkdtemp()
conf = os.path.join(tmp, "config.ini")
sys.path.insert(0, APP)
os.environ["SPC_CONFIG"] = conf
# config ca pe serverul instalat cu versiunea 1 (parola_admin in config, baza de date veche)
import hashlib, base64, secrets
def hp(pw):
    salt = secrets.token_bytes(16); h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()
open(conf, "w").write("[server]\ndate=%s\nport=18765\nsecret=abc\nadresa=https://monitor.test\nparola_admin=%s\n[smtp]\n[raport]\ncatre=admin@test.ro\nora=00:00\n" % (tmp, hp("parola-veche-123")))
db = sqlite3.connect(os.path.join(tmp, "monitor.db"))
db.executescript("""CREATE TABLE orgs(id INTEGER PRIMARY KEY, name TEXT NOT NULL, key TEXT UNIQUE NOT NULL, contact TEXT DEFAULT '', max_pcs INTEGER DEFAULT 10, expires TEXT DEFAULT '', active INTEGER DEFAULT 1, report_contact INTEGER DEFAULT 0, notes TEXT DEFAULT '', created INTEGER);
CREATE TABLE alerts(id INTEGER PRIMARY KEY, machine_id INTEGER NOT NULL, reason TEXT, text TEXT, created INTEGER, emailed INTEGER DEFAULT 0);
INSERT INTO orgs(name, key, created) VALUES('Primăria Rediu', 'CHEIEVECHE', 1);""")
db.commit(); db.close()

import monitor
sent = []
monitor.send_email = lambda to, subj, h, t: sent.append((to, subj, h)) or None
monitor.init_db()
srv = monitor.ThreadingHTTPServer(("127.0.0.1", 18765), monitor.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:18765"

class NoRedir(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): return None
op = urllib.request.build_opener(NoRedir)
def req(path, data=None, cookie="", js=None, token=None, headers=None):
    h = dict(headers or {})
    if cookie: h["Cookie"] = "spc=" + cookie
    if token: h["Authorization"] = "Bearer " + token
    body = None
    if js is not None: body = json.dumps(js).encode(); h["Content-Type"] = "application/json"
    elif data is not None: body = urllib.parse.urlencode(data).encode()
    r = urllib.request.Request(B + path, data=body, headers=h, method="POST" if body is not None else "GET")
    try: resp = op.open(r)
    except urllib.error.HTTPError as ex: resp = ex
    txt = resp.read().decode("utf-8", "replace")
    ck = re.search(r"spc=([^;]*)", resp.headers.get("Set-Cookie") or "")
    return resp.status if hasattr(resp, "status") else resp.code, txt, (ck.group(1) if ck else None), resp.headers
import urllib.parse
ok = 0
def check(cond, what):
    global ok
    if not cond: print("ESUAT:", what); sys.exit(1)
    ok += 1
def csrf(ck): return monitor.csrf_for(ck)

# 1. prima intrare: e-mail + parola veche => administrator
s, t, _, _ = req("/login"); check("Prima intrare" in t, "mesaj prima intrare")
s, t, ck, _ = req("/login", {"email": "x@test.ro", "parola": "gresita"}); check(s == 401, "parola gresita")
s, t, ck, h = req("/login", {"email": "Catalin@Test.ro", "parola": "parola-veche-123"}); check(s == 303 and ck, "admin creat la prima intrare")
admin = ck
s, t, _, _ = req("/", cookie=admin); check("Primăria Rediu" in t and "Tehnicieni" in t, "home admin")

# 2. tehnician nou + alocare la institutie
s, t, _, _ = req("/utilizator/nou", {"csrf": csrf(admin), "email": "coleg@test.ro", "name": "Andrei", "pw": "parola-andrei-1", "lic_until": "2099-01-01"}, cookie=admin)
check("a fost creat" in t, "cont tehnician")
s, t, _, _ = req("/utilizator/nou", {"csrf": csrf(admin), "email": "expirat@test.ro", "name": "Vechi", "pw": "parola-veche-12", "lic_until": "2020-01-01"}, cookie=admin)
s, t, _, _ = req("/utilizator/nou", {"csrf": "gresit", "email": "hack@test.ro", "name": "H", "pw": "parola-hack-123"}, cookie=admin); check(s == 403, "csrf")
s, t, _, _ = req("/institutie/noua", {"csrf": csrf(admin), "name": "Școala Negrești", "max_pcs": "2", "freq": "saptamanal", "contact": "scoala@test.ro", "report_contact": "1", "expires": "2099-12-31"}, cookie=admin)
check(s == 303, "institutie noua")
con = sqlite3.connect(os.path.join(tmp, "monitor.db")); con.row_factory = sqlite3.Row
andrei = con.execute("SELECT id FROM users WHERE email='coleg@test.ro'").fetchone()[0]
s, t, _, _ = req("/institutie/2/tehnicieni", {"csrf": csrf(admin), "t%d" % andrei: "1"}, cookie=admin); check("salvați" in t, "alocare tehnician")

# 3. API: login din aplicatie
s, t, _, _ = req("/api/v2/login", js={"email": "coleg@test.ro", "parola": "nu"}); check(s == 401, "api parola gresita")
s, t, _, _ = req("/api/v2/login", js={"email": "coleg@test.ro", "parola": "parola-andrei-1", "dispozitiv": "LAPTOP-A"}); d = json.loads(t)
check(s == 200 and d["license"]["ok"] and [o["name"] for o in d["orgs"]] == ["Școala Negrești"], "api login tehnician: doar institutia lui")
tok = d["token"]
s, t, _, _ = req("/api/v2/cont", token=tok); check(s == 200 and json.loads(t)["user"]["name"] == "Andrei", "api cont")
s, t, _, _ = req("/api/v2/cont", token="gresit"); check(s == 401, "token gresit")
s, t, _, _ = req("/api/v2/login", js={"email": "expirat@test.ro", "parola": "parola-veche-12"}); dx = json.loads(t)
check(s == 200 and not dx["license"]["ok"], "licenta expirata raportata")
payload = {"machine_id": "UUID-1", "machine": "SEC-1", "model": "Dell OptiPlex", "os": "Windows 11", "score": 62, "level": 2, "verdict": "Discul are probleme",
           "parts": [{"id": "disk0", "name": "SSD Kingston", "l": 2, "st": "Problemă", "sum": "sectoare realocate", "notes": ["12 sectoare"]}, {"id": "cpu", "name": "Procesor", "l": 0, "st": "Bun", "sum": "ok"}],
           "recs": [{"p": 1, "a": "Înlocuiește SSD-ul", "d": "Fă backup", "part": "SSD 512 GB"}]}
s, t, _, _ = req("/api/v2/audit", js={"payload": payload}, token=dx["token"]); check(s == 402, "audit refuzat cu licenta expirata")
s, t, _, _ = req("/api/v2/audit", js={"payload": payload, "org_id": 1}, token=tok); check(s == 403, "audit la institutie nealocata refuzat")
s, t, _, _ = req("/api/v2/audit", js={"payload": payload, "org_id": 2, "label": "Secretariat"}, token=tok); check(s == 200 and json.loads(t)["id"] == 1, "audit salvat")
s, t, _, _ = req("/api/v2/audit", js={"payload": dict(payload, machine_id="UUID-9"), "client": "Ion Popescu"}, token=tok); check(s == 200, "audit fara institutie")
s, t, _, _ = req("/api/v2/institutie/1/monitorizare", js={}, token=tok); check(s == 403, "cheie institutie straina refuzata")
s, t, _, _ = req("/api/v2/institutie/2/monitorizare", js={}, token=tok); kd = json.loads(t); check(s == 200 and kd["cheie"] and kd["server"] == "https://monitor.test", "cheie monitorizare")

# 4. agentul trimite (v1 neschimbat) + alerta rosie
s, t, _, _ = req("/api/v1/raport", js=dict(payload, label="Secretariat", day={"bsod": 2}), headers={"X-Cheie-Institutie": kd["cheie"]}); check(s == 200, "agent v1")
s, t, _, _ = req("/api/v1/raport", js={"machine_id": "UUID-2", "score": 90, "level": 0, "parts": []}, headers={"X-Cheie-Institutie": kd["cheie"]})
s, t, _, _ = req("/api/v1/raport", js={"machine_id": "UUID-3", "score": 90, "level": 0, "parts": []}, headers={"X-Cheie-Institutie": kd["cheie"]}); check(s == 403, "limita de calculatoare")
time.sleep(0.3)
al = [x for x in sent if "Alertă" in x[1]]
check(al and "coleg@test.ro" in al[0][0] and "admin@test.ro" in al[0][0], "alerta pe e-mail la admin + tehnician")
s, t, _, _ = req("/", cookie=admin); check("class='badge'" in t and "card red" in t, "semn rosu pe institutie")
s, t, ckA, _ = req("/login", {"email": "coleg@test.ro", "parola": "parola-andrei-1"}); check(ckA, "tehnician logat in panou")
s, t, _, _ = req("/", cookie=ckA); check("Școala Negrești" in t and "Primăria Rediu" not in t and "/utilizatori" not in t, "tehnicianul vede doar institutia lui")
s, t, _, _ = req("/institutie/1", cookie=ckA); check(s == 404, "institutie straina ascunsa")
s, t, _, _ = req("/utilizatori", cookie=ckA); check(s == 404, "pagina tehnicieni ascunsa")
s, t, _, _ = req("/institutie/noua", {"csrf": csrf(ckA), "name": "X"}, cookie=ckA); check(s == 403, "tehnicianul nu creeaza institutii")
s, t, _, _ = req("/institutie/2", cookie=ckA); check("alerte nerezolvate" in t and "Secretariat" in t and "Andrei" in t, "pagina institutiei cu alerte si audit")
aid = con.execute("SELECT id FROM alerts WHERE ack_at IS NULL LIMIT 1").fetchone()[0]
n_open = con.execute("SELECT COUNT(*) FROM alerts WHERE ack_at IS NULL").fetchone()[0]
s, t, _, _ = req("/alerta/%d/vazut" % aid, {"csrf": csrf(ckA), "back": "/alerte"}, cookie=ckA); check(s == 303, "alerta rezolvata")
check(con.execute("SELECT COUNT(*) FROM alerts WHERE ack_at IS NULL").fetchone()[0] == n_open - 1, "alerta inchisa in baza")
s, t, _, _ = req("/institutie/2/raport", cookie=ckA); check("Raport final" in t and "Înlocuiește SSD-ul" in t and "Andrei" in t, "raport final")
s, t, _, _ = req("/audituri", cookie=ckA); check("Ion Popescu" in t and "Secretariat" in t, "lista audituri")
s, t, _, _ = req("/audit/2/asociaza", {"csrf": csrf(ckA), "org_id": "2"}, cookie=ckA); check("Salvat" in t, "asociere audit la institutie")
s, t, _, _ = req("/audit/2/asociaza", {"csrf": csrf(ckA), "org_id": "1"}, cookie=ckA); check(s == 403, "asociere la institutie straina refuzata")

# 5. offline + rapoarte periodice
con.execute("UPDATE machines SET last_seen=? WHERE machine_id='UUID-2'", (int(time.time()) - 40 * 3600,)); con.commit()
sent.clear(); monitor.check_offline(); monitor.check_offline()
check(len([x for x in sent if "Alertă" in x[1]]) == 1, "alerta offline o singura data")
import datetime as dt
check(monitor.due_freq("saptamanal", dt.date(2026, 11, 30)) == 7 and monitor.due_freq("saptamanal", dt.date(2026, 12, 1)) == 0, "saptamanal lunea")
check(monitor.due_freq("lunar", dt.date(2026, 12, 1)) == 30 and monitor.due_freq("lunar", dt.date(2026, 3, 1)) == 28, "lunar pe 1")
sent.clear(); monitor.daily_report(True)
check(sent and sent[0][0] == "admin@test.ro" and "alerte deschise" in sent[0][1], "raport zilnic admin")
err = monitor.send_org_report(2, 7)
check(any("săptămânal" in x[1] and x[0] == "scoala@test.ro" for x in sent), "raport saptamanal institutie")

# 6. parola schimbata => sesiunea veche cade; deconectare aplicatii
s, t, ck2, _ = req("/setari/parola", {"csrf": csrf(ckA), "vechi": "parola-andrei-1", "noua": "parola-andrei-2"}, cookie=ckA); check(s == 303 and ck2, "schimbare parola")
s, t, _, _ = req("/", cookie=ckA); check(s == 303, "sesiunea veche invalida")
s, t, _, _ = req("/setari/deconectare", {"csrf": csrf(ck2)}, cookie=ck2)
s, t, _, _ = req("/api/v2/cont", token=tok); check(s == 401, "token revocat")
s, t, _, _ = req("/utilizator/%d" % con.execute("SELECT id FROM users WHERE role='admin'").fetchone()[0], {"csrf": csrf(admin), "role": "tehnician", "active": "1", "name": "A"}, cookie=admin)
check("Nu îți poți" in t, "adminul nu se poate retrograda singur")
print("OK — %d verificări" % ok)
srv.shutdown()
