# Test complet al serverului Wi-Fi Stabil: python3 wifiserver/tests/test_wifi.py
# Optional: --serve PORT lasa serverul pornit (pentru testul aplicatiei sau capturi), cu un cont demo cu Premium.
import json, os, re, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, zipfile, io
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
tmp = tempfile.mkdtemp()
conf = os.path.join(tmp, "config.ini")
PORT = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[1] == "--serve" else 18790
open(conf, "w", encoding="utf-8").write(
    "[server]\ndate=%s\nport=%d\nsecret=test\nadresa=https://wifi.test\n[firma]\nnume=DigitalSecureIt SRL\ncui=RO123\nadresa=Piatra Neamț\nemail=contact@dsecure.ro\n"
    "[plata]\niban=RO49AAAA1B31007593840000\nbanca=Banca Transilvania\nbeneficiar=DigitalSecureIt SRL\npret_luna=25\npret_zi=5\n[smtp]\nserver=smtp.test\nutilizator=x@test\n[admin]\nemail=admin@dsecure.ro\n" % (tmp, PORT))
os.environ["WFS_CONFIG"] = conf
import wifi
sent = []
wifi.send_email = lambda to, subj, h, t: sent.append((to, subj, t)) or True
wifi.init_db()
# aplicatia "descarcabila"
open(os.path.join(tmp, "WiFiStabil.exe"), "wb").write(b"MZ" + b"\0" * 1000)
open(os.path.join(tmp, "versiune.txt"), "w").write("1.0.0")
srv = wifi.ThreadingHTTPServer(("127.0.0.1", PORT), wifi.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:%d" % PORT

class NoRedir(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): return None
op = urllib.request.build_opener(NoRedir)
def req(path, data=None, cookie="", js=None, token=None):
    h = {}
    if cookie: h["Cookie"] = "wfs=" + cookie
    if token: h["Authorization"] = "Bearer " + token
    body = None
    if js is not None: body = json.dumps(js).encode(); h["Content-Type"] = "application/json"
    elif data is not None: body = urllib.parse.urlencode(data).encode()
    r = urllib.request.Request(B + path, data=body, headers=h, method="POST" if body is not None else "GET")
    try: resp = op.open(r)
    except urllib.error.HTTPError as ex: resp = ex
    raw = resp.read()
    ck = re.search(r"wfs=([^;]*)", resp.headers.get("Set-Cookie") or "")
    return resp.status if hasattr(resp, "status") else resp.code, raw, (ck.group(1) if ck else None), resp.headers
def txt(r): return r[1].decode("utf-8", "replace")
ok = 0
def check(cond, what):
    global ok
    if not cond: print("ESUAT:", what); sys.exit(1)
    ok += 1

if len(sys.argv) > 1 and sys.argv[1] == "--serve":
    with wifi._db_lock, wifi.db() as c:
        wifi.create_user(c, "demo@dsecure.ro", "Client Demo", "parola-demo-1")
        u = c.execute("SELECT id FROM users WHERE email='demo@dsecure.ro'").fetchone()
        wifi.add_premium(c, u["id"], 30 * 86400)
        wifi.create_user(c, "free@dsecure.ro", "Client Free", "parola-demo-1")
        wifi.create_user(c, "admin@dsecure.ro", "Mihai", "parola-admin-1", admin=True)
    print("serverul ruleaza pe", B, flush=True)
    while True: time.sleep(3600)

# 1. pagini publice
r = req("/"); check(r[0] == 200 and "Wi-Fi Stabil" in txt(r) and "25 lei" in txt(r) and "5 lei" in txt(r), "prima pagina cu preturi")
check("Info PC" not in txt(r) and "infopc" not in txt(r).lower(), "fara Info PC pe site")
check("Dsecure" in txt(r) and "DigitalSecureIt SRL" in txt(r), "brand Dsecure si firma in subsol")
for p in ("/termeni", "/confidentialitate"): r = req(p); check(r[0] == 200 and "DigitalSecureIt SRL" in txt(r), "pagina " + p)
r = req("/favicon.svg"); check(r[0] == 200 and b"<svg" in r[1], "favicon")
r = req("/descarca"); check(r[0] == 200 and r[3]["Content-Type"] == "application/zip", "descarcare zip")
z = zipfile.ZipFile(io.BytesIO(r[1])); check(sorted(z.namelist()) == ["Wi-Fi Stabil/CITESTE.txt", "Wi-Fi Stabil/WiFiStabil.exe"], "continut zip")
r = req("/api/versiune"); check(json.loads(r[1])["versiune"] == "1.0.0", "versiune")
r = req("/cont"); check(r[0] == 303 and "/cont/intrare" in r[3]["Location"], "contul cere intrare")
r = req("/admin"); check(r[0] == 303, "admin cere intrare")
r = req("/nu-exista"); check(r[0] == 404, "404")

# 2. cont nou
r = req("/cont/nou", {"nume": "Ion Popescu", "email": "ion@test.ro", "parola": "scurt", "termeni": "1"}); check(r[0] == 400 and "8 caractere" in txt(r), "parola scurta")
r = req("/cont/nou", {"nume": "Ion Popescu", "email": "ion@test.ro", "parola": "parola-buna-1"}); check(r[0] == 400 and "termenii" in txt(r), "termeni obligatorii")
r = req("/cont/nou", {"nume": "Ion <b>Popescu</b>", "email": "Ion@Test.ro", "parola": "parola-buna-1", "termeni": "1", "next": "/cont/cumpara/luna"})
check(r[0] == 303 and r[2] and r[3]["Location"] == "/cont/cumpara/luna", "cont creat, mergem la cumparare")
ion = r[2]
r = req("/cont/nou", {"nume": "Altul", "email": "ion@test.ro", "parola": "parola-buna-2", "termeni": "1"}); check(r[0] == 400 and "Există deja" in txt(r), "e-mail duplicat")
r = req("/cont", cookie=ion); check(r[0] == 200 and "Fără Premium" in txt(r) and "Ion &lt;b&gt;Popescu&lt;/b&gt;" in txt(r), "pagina contului, escape HTML")
r = req("/cont/nou", {"nume": "Xenia", "email": "x@x.ro", "parola": "parola-buna-1", "termeni": "1", "next": "//rau.com"})
check(r[3]["Location"] == "/cont", "redirect extern blocat")

# 3. comanda Premium prin transfer
r = req("/cont/cumpara/luna", cookie=ion); check(r[0] == 200 and "25,00 lei" in txt(r), "pagina cumparare")
r = req("/cont/comanda", {"plan": "luna", "csrf": "gresit"}, cookie=ion); check(r[0] == 403, "CSRF")
r = req("/cont/comanda", {"plan": "luna", "csrf": wifi.csrf_for(ion)}, cookie=ion); check(r[0] == 303 and "/cont/comanda/" in r[3]["Location"], "comanda creata")
loc = r[3]["Location"]
r = req(loc, cookie=ion); t = txt(r)
check("WFS-00001" in t and "RO49AAAA1B31007593840000" in t and "25,00 lei" in t and "Banca Transilvania" in t, "instructiuni de plata")
check(any(s[0] == "ion@test.ro" and "WFS-00001" in s[1] for s in sent), "e-mail catre client cu plata")
check(any(s[0] == "admin@dsecure.ro" and "WFS-00001" in s[1] for s in sent), "e-mail catre administrator")
r = req("/cont/comanda/1", cookie=req("/cont/intrare", {"email": "x@x.ro", "parola": "parola-buna-1"})[2]); check(r[0] == 404, "comanda altcuiva ascunsa")

# 4. aplicatia: login API, fara Premium inca
r = req("/api/login", js={"email": "ion@test.ro", "parola": "gresita"}); check(r[0] == 401 and "corecte" in json.loads(r[1])["eroare"], "API parola gresita")
r = req("/api/login", js={"email": "ION@test.ro", "parola": "parola-buna-1", "dispozitiv": "LAPTOP-ION"}); d = json.loads(r[1])
check(r[0] == 200 and d["token"] and d["premium"] is False and d["premium_pana"] == 0, "API login fara Premium")
tok = d["token"]
r = req("/api/cont", token=tok); check(json.loads(r[1])["email"] == "ion@test.ro", "API cont")
r = req("/api/cont", token="gresit"); check(r[0] == 401, "API token gresit")
r = req("/api/cont", cookie=ion); check(r[0] == 401, "cookie-ul web nu merge ca token de aplicatie")

# 5. administratorul confirma plata
with wifi._db_lock, wifi.db() as c: wifi.create_user(c, "admin@dsecure.ro", "Mihai", "parola-admin-1", admin=True)
adm = req("/cont/intrare", {"email": "admin@dsecure.ro", "parola": "parola-admin-1", "next": "/admin"})[2]
r = req("/admin", cookie=ion); check(r[0] == 404, "client fara acces la admin")
r = req("/admin", cookie=adm); t = txt(r); check(r[0] == 200 and "WFS-00001" in t and "Plata a sosit" in t, "comanda in panou")
r = req("/admin/comanda/1", {"act": "plata", "csrf": wifi.csrf_for(ion)}, cookie=ion); check(r[0] == 403, "clientul nu poate confirma")
t0 = time.time()
r = req("/admin/comanda/1", {"act": "plata", "csrf": wifi.csrf_for(adm)}, cookie=adm); check(r[0] == 303 and "confirmat" in urllib.parse.unquote(r[3]["Location"]), "plata confirmata")
r = req("/api/cont", token=tok); d = json.loads(r[1])
check(d["premium"] is True and abs(d["premium_pana"] - (t0 + 30 * 86400)) < 60, "Premium 30 de zile")
check(any(s[0] == "ion@test.ro" and "activ" in s[1] for s in sent), "e-mail Premium activ")
r = req("/admin/comanda/1", {"act": "plata", "csrf": wifi.csrf_for(adm)}, cookie=adm); check("nu mai" in urllib.parse.unquote(r[3]["Location"]), "nu se confirma de doua ori")
# a doua comanda (1 zi) se adauga la final
req("/cont/comanda", {"plan": "zi", "csrf": wifi.csrf_for(ion)}, cookie=ion)
req("/admin/comanda/2", {"act": "plata", "csrf": wifi.csrf_for(adm)}, cookie=adm)
d2 = json.loads(req("/api/cont", token=tok)[1]); check(d2["premium_pana"] - d["premium_pana"] == 86400, "1 zi adaugata la final")
r = req("/cont", cookie=ion); check("Premium activ" in txt(r) and "Plătită" in txt(r), "contul arata Premium")
# actiuni manuale din panou
with wifi._db_lock, wifi.db() as c: uid = c.execute("SELECT id FROM users WHERE email='ion@test.ro'").fetchone()["id"]
req("/admin/cont/%d" % uid, {"act": "stop", "csrf": wifi.csrf_for(adm)}, cookie=adm)
check(json.loads(req("/api/cont", token=tok)[1])["premium"] is False, "Premium oprit din panou")
req("/admin/cont/%d" % uid, {"act": "zi", "csrf": wifi.csrf_for(adm)}, cookie=adm)
check(json.loads(req("/api/cont", token=tok)[1])["premium"] is True, "+1 zi din panou")
req("/admin/cont/%d" % uid, {"act": "dezactiveaza", "csrf": wifi.csrf_for(adm)}, cookie=adm)
check(req("/api/cont", token=tok)[0] == 401, "cont dezactivat scos din aplicatie")
check(json.loads(req("/api/login", js={"email": "ion@test.ro", "parola": "parola-buna-1"})[1])["eroare"].startswith("Contul este dezactivat"), "login cont dezactivat")
req("/admin/cont/%d" % uid, {"act": "activeaza", "csrf": wifi.csrf_for(adm)}, cookie=adm)

# 6. parola: schimbare, uitata, blocare dupa incercari gresite
ion = req("/cont/intrare", {"email": "ion@test.ro", "parola": "parola-buna-1"})[2]
r = req("/cont/parola", {"veche": "gresita", "noua": "parola-noua-12", "csrf": wifi.csrf_for(ion)}, cookie=ion); check(r[0] == 400, "parola veche gresita")
r = req("/cont/parola", {"veche": "parola-buna-1", "noua": "parola-noua-12", "csrf": wifi.csrf_for(ion)}, cookie=ion); check(r[0] == 200 and "schimbată" in txt(r), "parola schimbata")
check(req("/cont/intrare", {"email": "ion@test.ro", "parola": "parola-noua-12"})[0] == 303, "intrare cu parola noua")
sent.clear()
req("/cont/parola-uitata", {"email": "ion@test.ro"})
time.sleep(0.3)
link = next((re.search(r"(/cont/resetare\?t=\S+)", s[2]).group(1) for s in sent if "Resetarea" in s[1]), None); check(link, "link de resetare trimis")
t = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)["t"][0]
r = req("/cont/resetare", {"t": t, "noua": "parola-resetata-1"}); check(r[0] == 200 and "schimbată" in txt(r), "parola resetata")
check(req("/cont/resetare", {"t": t, "noua": "alta-parola-12"})[0] == 400, "linkul de resetare merge o singura data")
for i in range(8): req("/cont/intrare", {"email": "victima@test.ro", "parola": "x%d" % i})
r = req("/cont/intrare", {"email": "victima@test.ro", "parola": "y"}); check(r[0] == 429, "blocare dupa 8 incercari")

# 7. comenzi CLI
check(wifi.main(["wifi.py", "premium", "ion@test.ro", "2"]) == 0, "CLI premium")
check(wifi.main(["wifi.py", "admin-nou", "sef@dsecure.ro", "Sef"]) == 0, "CLI admin-nou")
print("Server Wi-Fi Stabil: toate cele %d verificari au trecut." % ok)
