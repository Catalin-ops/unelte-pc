# Test complet al serverului (v3: firme, coduri, roluri): python3 server/tests/test_server.py
# Porneste de la o baza de date creata cu versiunea 2 (cea instalata inainte), ca sa verifice si migrarea.
import datetime as dt, json, os, re, sqlite3, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
HERE = os.path.dirname(os.path.abspath(__file__))
tmp = tempfile.mkdtemp()
conf = os.path.join(tmp, "config.ini")
open(conf, "w", encoding="utf-8").write("[server]\ndate=%s\nport=18765\nsecret=abc\nadresa=https://monitor.test\nparola_admin=\n[smtp]\n[raport]\ncatre=copie@dsecure.test\nora=00:00\n" % tmp.replace("\\", "/"))
env = dict(os.environ, SPC_CONFIG=conf, PYTHONUTF8="1")

# 1. baza de date de la versiunea 2: proprietarul (admin), un tehnician, o institutie, un audit
v2 = """
import sys, json; sys.path.insert(0, %r)
import monitor_v2 as m
m.init_db()
with m.db() as c:
    m.create_user(c, "catalin@dsecure.test", "Catalin", "parola-catalin-1", "admin")
    t = m.create_user(c, "vechi@dsecure.test", "Tehnician vechi", "parola-vechi-12", "tehnician")
    c.execute("INSERT INTO orgs(name, key, created) VALUES('Primăria Rediu', 'CHEIEVECHE', 1)")
    c.execute("INSERT INTO org_users(org_id, user_id) VALUES(1, ?)", (t,))
    u = c.execute("SELECT * FROM users WHERE id=?", (t,)).fetchone()
    m.store_audit(c, u, {"payload": {"machine_id": "UUID-V2", "machine": "PRIM-1", "score": 80, "level": 0, "parts": []}, "org_id": 1})
""" % HERE
subprocess.run([sys.executable, "-c", v2], env=env, check=True)

os.environ["SPC_CONFIG"] = conf
sys.path.insert(0, os.path.join(HERE, "..", "app"))
import monitor
sent = []
monitor.send_email = lambda to, subj, h, t: sent.append((to if isinstance(to, str) else ", ".join(to), subj, h)) or None
monitor.init_db(); monitor.init_db()   # de doua ori: migrarea nu trebuie sa strice nimic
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
ok = 0
def check(cond, what):
    global ok
    if not cond: print("ESUAT:", what); sys.exit(1)
    ok += 1
cs = monitor.csrf_for
con = sqlite3.connect(os.path.join(tmp, "monitor.db")); con.row_factory = sqlite3.Row
def q1(sql, *a): return con.execute(sql, a).fetchone()

# 2. migrarea: totul intra in firma Dsecure, administratorul devine proprietar
check(q1("SELECT COUNT(*) FROM firms")[0] == 1 and q1("SELECT name FROM firms")[0] == "Dsecure", "firma Dsecure creata")
check(q1("SELECT owner FROM users WHERE email='catalin@dsecure.test'")[0] == 1, "adminul v2 devine proprietar")
check(q1("SELECT COUNT(*) FROM orgs WHERE firm_id=1")[0] == 1 and q1("SELECT firm_id FROM audits")[0] == 1, "institutia si auditul vechi in firma Dsecure")
s, t, owner, _ = req("/login", {"email": "catalin@dsecure.test", "parola": "parola-catalin-1"}); check(s == 303 and owner, "proprietarul intra")
s, t, _, _ = req("/", cookie=owner); check("Primăria Rediu" in t and "Firme și coduri" in t and "+ Adaugă instituție" in t, "pagina proprietarului")

# 3. cod de acces dupa plata -> firma noua se inregistreaza singura
s, t, _, _ = req("/proprietar/cod", {"csrf": cs(owner), "luni": "12", "max_techs": "2", "max_pcs": "3", "note": "Service X, factura 1"}, cookie=owner)
code = re.search(r"DSEC-[A-Z0-9]{4}-[A-Z0-9]{4}", t).group(0); check(code and "/inregistrare?cod=" in t, "cod generat cu link")
s, t, _, _ = req("/inregistrare?cod=" + code); check(code in t, "linkul completeaza codul")
s, t, ck, _ = req("/inregistrare", {"cod": "DSEC-AAAA-BBBB", "firma": "X", "name": "Ion", "email": "ion@x.test", "pw": "parola-ion-1234"}); check(s == 400 and "nu e valid" in t, "cod gresit refuzat")
s, t, ck, _ = req("/inregistrare", {"cod": code.lower().replace("-", "")[4:], "firma": "Service X", "name": "Ion", "email": "Ion@X.test", "pw": "parola-ion-1234"})
check(s == 303 and ck, "inregistrare cu cod (scris mic, fara cratime)")
fx = ck
s, t, _, _ = req("/inregistrare", {"cod": code, "firma": "Alta", "name": "A", "email": "a@a.test", "pw": "parola-alta-123"}); check(s == 400 and "folosit" in t, "codul nu merge de doua ori")
time.sleep(0.2); check(any("Firmă nouă" in m[1] and m[0] == "copie@dsecure.test" for m in sent), "proprietarul anuntat de firma noua")
fid = q1("SELECT id FROM firms WHERE name='Service X'")[0]
fr = q1("SELECT * FROM firms WHERE id=?", fid)
check(fr["plan_until"] == monitor.add_months(dt.date.today(), 12).isoformat() and fr["max_techs"] == 2 and fr["max_pcs"] == 3, "abonamentul din cod aplicat")
s, t, _, _ = req("/?bun-venit=1", cookie=fx); check("Bun venit" in t and "Primăria Rediu" not in t and "Cum începi" in t and "Echipa" in t and "Firme și coduri" not in t, "firma noua: pagina goala cu pasi, izolata")

# 4. administratorul firmei: institutie cu licenta din buton, tehnicieni cu limita
s, t, _, _ = req("/institutie/noua", {"csrf": cs(fx), "name": "Școala A", "luni": "6"}, cookie=fx)
check(s == 200 and "a fost adăugată" in t and "Salvează în cont" in t, "institutie adaugata, cu pasii pentru calculatoare")
oa = q1("SELECT * FROM orgs WHERE name='Școala A'")
check(oa["firm_id"] == fid and oa["expires"] == monitor.add_months(dt.date.today(), 6).isoformat(), "licenta 6 luni")
s, t, _, _ = req("/institutie/%d/licenta" % oa["id"], {"csrf": cs(fx), "luni": "12"}, cookie=fx)
check("limitat la abonamentul firmei" in t and q1("SELECT expires FROM orgs WHERE id=?", oa["id"])[0] == fr["plan_until"], "prelungirea nu trece de abonament")
s, t, _, _ = req("/institutie/noua", {"csrf": cs(fx), "name": "școala a", "luni": "1"}, cookie=fx); check(s == 400 and "Există deja" in t, "nume duplicat refuzat")
for i, em in enumerate(["t1@x.test", "t2@x.test", "t3@x.test"]):
    s, t, _, _ = req("/echipa/nou", {"csrf": cs(fx), "name": "Tehnician %d" % i, "email": em, "pw": "parola-tehn-%d1" % i, "role": "tehnician"}, cookie=fx)
check("Ai atins numărul" in t and q1("SELECT COUNT(*) FROM users WHERE firm_id=? AND role='tehnician'", fid)[0] == 2, "limita de 2 tehnicieni")

# 5. tehnicianul: adauga institutii si calculatoare, nu sterge
s, t, _, _ = req("/api/v2/login", js={"email": "t1@x.test", "parola": "parola-tehn-01"}); d = json.loads(t); tok = d["token"]
check(s == 200 and d["license"]["ok"] and [o["name"] for o in d["orgs"]] == ["Școala A"] and d["firm"]["name"] == "Service X" and d["months"] == [1, 3, 6, 12], "tehnician logat in aplicatie")
s, t, _, _ = req("/api/v2/institutie", js={"nume": "Liceul B", "luni": 3}, token=tok); d = json.loads(t)
check(s == 200 and "Liceul B" in [o["name"] for o in d["orgs"]] and d["id"], "tehnicianul adauga institutie din aplicatie")
ob = d["id"]
payload = {"machine_id": "UUID-1", "machine": "SEC-1", "model": "Dell", "score": 62, "level": 2, "verdict": "Disc",
           "parts": [{"id": "disk0", "name": "SSD", "l": 2, "st": "Problemă", "sum": "sectoare", "notes": ["12"]}], "recs": [{"p": 1, "a": "Înlocuiește SSD-ul"}]}
s, t, _, _ = req("/api/v2/audit", js={"payload": payload, "org_id": 1}, token=tok); check(s == 403, "nu poate salva la institutia altei firme")
s, t, _, _ = req("/api/v2/audit", js={"payload": payload, "org_id": oa["id"], "label": "Secretariat"}, token=tok); check(s == 200, "salvare in cont la institutie")
s, t, _, _ = req("/api/v2/institutie/%d/monitorizare" % oa["id"], js={}, token=tok); key = json.loads(t)["cheie"]; check(s == 200 and key, "cod de monitorizare")
s, t, tc, _ = req("/login", {"email": "t1@x.test", "parola": "parola-tehn-01"})
s, t, _, _ = req("/", cookie=tc); check("Școala A" in t and "Echipa" not in t, "tehnicianul vede institutiile firmei, fara Echipa")
s, t, _, _ = req("/institutie/%d" % oa["id"], cookie=tc); check("Ștergere" not in t and "Acordă licența" in t, "tehnicianul nu vede stergerea")
s, t, _, _ = req("/institutie/%d/sterge" % oa["id"], {"csrf": cs(tc), "confirm": "Școala A"}, cookie=tc); check(s == 403 and q1("SELECT 1 FROM orgs WHERE id=?", oa["id"]), "tehnicianul nu poate sterge")
s, t, _, _ = req("/institutie/noua", {"csrf": cs(tc), "name": "Grădinița C", "luni": "1"}, cookie=tc); check(s == 200 and "adăugată" in t, "tehnicianul adauga institutie din panou")
s, t, _, _ = req("/echipa", cookie=tc); check(s == 404, "tehnicianul nu are Echipa")
s, t, _, _ = req("/institutie/1", cookie=fx); check(s == 404, "firma nu vede institutia proprietarului")
s, t, _, _ = req("/audit/1", cookie=fx); check(s == 404, "firma nu vede auditul proprietarului")

# 6. agentul: limita de PC-uri pe firma si alerte catre echipa firmei
for i in range(3):
    s, t, _, _ = req("/api/v1/raport", js=dict(payload, machine_id="PC-%d" % i, day={"bsod": 1}), headers={"X-Cheie-Institutie": key})
check(s == 200, "3 calculatoare monitorizate")
s, t, _, _ = req("/api/v1/raport", js=dict(payload, machine_id="PC-9"), headers={"X-Cheie-Institutie": key}); check(s == 403 and "abonament" in t, "al 4-lea refuzat (limita firmei)")
time.sleep(0.3)
al = [m for m in sent if "Alertă" in m[1]]
check(al and "ion@x.test" in al[0][0] and "t1@x.test" in al[0][0] and "catalin@dsecure.test" not in al[0][0] and "copie@dsecure.test" not in al[0][0], "alertele ajung doar la firma")
s, t, _, _ = req("/", cookie=fx); check("card red" in t, "semn rosu")
s, t, _, _ = req("/institutie/%d/raport" % oa["id"], cookie=tc); check("Tehnician 0" in t and "Înlocuiește SSD-ul" in t, "raport final cu tehnicianul")

# 7. abonament expirat, reinnoire cu cod, butoanele proprietarului
con.execute("UPDATE firms SET plan_until=? WHERE id=?", ((dt.date.today() - dt.timedelta(days=1)).isoformat(), fid)); con.commit()
s, t, _, _ = req("/api/v2/audit", js={"payload": payload}, token=tok); check(s == 402, "aplicatia oprita la abonament expirat")
s, t, _, _ = req("/api/v1/raport", js=dict(payload, machine_id="PC-0"), headers={"X-Cheie-Institutie": key}); check(s == 403, "monitorizarea oprita")
s, t, _, _ = req("/", cookie=fx); check("Abonamentul firmei a expirat" in t, "banner expirat")
s, t, _, _ = req("/institutie/noua", {"csrf": cs(fx), "name": "Nouă", "luni": "1"}, cookie=fx); check(s == 402, "nu se adauga cu abonament expirat")
s, t, _, _ = req("/proprietar/cod", {"csrf": cs(owner), "luni": "3", "max_techs": "5", "max_pcs": "10"}, cookie=owner)
code2 = re.search(r"DSEC-[A-Z0-9]{4}-[A-Z0-9]{4}", t).group(0)
s, t, _, _ = req("/setari/cod", {"csrf": cs(fx), "cod": code2}, cookie=fx)
fr = q1("SELECT * FROM firms WHERE id=?", fid)
check("Gata" in t and fr["plan_until"] == monitor.add_months(dt.date.today(), 3).isoformat() and fr["max_techs"] == 5 and fr["max_pcs"] == 10, "reinnoire cu cod nou")
s, t, _, _ = req("/api/v2/audit", js={"payload": payload}, token=tok); check(s == 200, "aplicatia merge din nou")
s, t, _, _ = req("/proprietar/firma/%d" % fid, {"csrf": cs(owner), "act": "1"}, cookie=owner)
check(q1("SELECT plan_until FROM firms WHERE id=?", fid)[0] == monitor.add_months(dt.date.fromisoformat(fr["plan_until"]), 1).isoformat(), "proprietarul +1 luna")
s, t, _, _ = req("/proprietar/firma/%d" % fid, {"csrf": cs(owner), "act": "dezactiveaza"}, cookie=owner)
s, t, _, _ = req("/api/v2/cont", token=tok); check(not json.loads(t)["license"]["ok"], "firma dezactivata")
req("/proprietar/firma/%d" % fid, {"csrf": cs(owner), "act": "activeaza"}, cookie=owner)
s, t, _, _ = req("/proprietar", cookie=fx); check(s == 404, "firma nu vede pagina proprietarului")
s, t, _, _ = req("/proprietar/cod", {"csrf": cs(fx), "luni": "12"}, cookie=fx); check(s == 404, "firma nu genereaza coduri")

# 8. rapoarte zilnice pe firme, offline, stergere de catre administrator
sent.clear(); monitor.daily_report(True)
rx = [m for m in sent if "Service X" in m[1]]
check(rx and "ion@x.test" in rx[0][0] and "t1@x.test" not in rx[0][0], "raportul zilnic la administratorul firmei")
con.execute("UPDATE machines SET last_seen=? WHERE machine_id='PC-1'", (int(time.time()) - 40 * 3600,)); con.commit()
sent.clear(); monitor.check_offline(); monitor.check_offline()
check(len([m for m in sent if "Alertă" in m[1]]) == 1, "alerta offline o singura data")
t1 = q1("SELECT id FROM users WHERE email='t1@x.test'")[0]
s, t, _, _ = req("/echipa/%d" % t1, {"csrf": cs(fx), "act": "sterge"}, cookie=fx); check("a fost șters" in t, "administratorul sterge tehnician")
s, t, _, _ = req("/api/v2/cont", token=tok); check(s == 401, "tokenul tehnicianului sters nu mai merge")
s, t, _, _ = req("/institutie/%d/sterge" % ob, {"csrf": cs(fx), "confirm": "liceul b"}, cookie=fx); check("a fost ștearsă" in t, "administratorul sterge institutia")
s, t, _, _ = req("/echipa/%d" % q1("SELECT id FROM users WHERE email='catalin@dsecure.test'")[0], {"csrf": cs(fx), "act": "sterge"}, cookie=fx)
check(q1("SELECT 1 FROM users WHERE email='catalin@dsecure.test'"), "nu poate sterge conturi din alta firma")
print("OK — %d verificări" % ok)
srv.shutdown()
