#!/usr/bin/env python3
# Wi-Fi Stabil - site, conturi si abonament Premium (Dsecure / DigitalSecureIt)
# Site de prezentare cu descarcare, conturi de client, comenzi Premium platite prin transfer bancar
# (25 lei / luna sau 5 lei / zi, confirmate de administrator), panou de administrare si API pentru aplicatie.
# Doar biblioteca standard Python 3: nu are nevoie de pachete instalate cu pip.
#
#   python3 wifi.py serve                          porneste serverul web (in spatele lui Caddy)
#   python3 wifi.py admin-nou EMAIL "NUME"         creeaza (sau face administrator) un cont si afiseaza parola
#   python3 wifi.py parola EMAIL [PAROLA]          schimba parola unui cont
#   python3 wifi.py premium EMAIL ZILE             adauga zile de Premium unui cont (ZILE poate fi 0.5 etc.)
#   python3 wifi.py test-email [ADRESA]            trimite un e-mail de test
import configparser, datetime as dt, hashlib, hmac, html, io, json, os, re, secrets, smtplib, sqlite3, sys, threading, time, zipfile
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, quote

VERSION = "1.0"
CONFIG_FILE = os.environ.get("WFS_CONFIG", "/etc/wifi-stabil/config.ini")
MAX_BODY = 64 * 1024
TOKEN_DAYS = 180
SESSION_HOURS = 24 * 14
PLANS = {"luna": {"nume": "1 lună", "zile": 30}, "zi": {"nume": "1 zi", "zile": 1}}

# ------------------------------------------------------------------ configurare
cfg = configparser.ConfigParser(interpolation=None)
def load_config():
    cfg.read(CONFIG_FILE, encoding="utf-8")
    for s in ("server", "firma", "plata", "smtp", "admin"):
        if not cfg.has_section(s): cfg.add_section(s)
load_config()
def C(sec, key, default=""): return cfg.get(sec, key, fallback=default)
DATA = C("server", "date", "/var/lib/wifi-stabil")
SECRET = (C("server", "secret") or secrets.token_hex(32)).encode()
SITE = C("server", "adresa", "https://wifi.dsecure.ro").rstrip("/")

def price(plan):
    try: return float(C("plata", "pret_" + plan, "25" if plan == "luna" else "5").replace(",", "."))
    except ValueError: return 25.0 if plan == "luna" else 5.0
def lei(v): return ("%.2f" % v).replace(".", ",") + " lei"
def lei_short(v): return (("%d" % v) if float(v).is_integer() else ("%.2f" % v).replace(".", ",")) + " lei"

def now(): return int(time.time())
def fmt(ts, with_time=True):
    if not ts: return "—"
    d = dt.datetime.fromtimestamp(ts)
    return d.strftime("%d.%m.%Y %H:%M") if with_time else d.strftime("%d.%m.%Y")
def log(msg): print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)
def e(v): return html.escape(str(v if v is not None else ""), quote=True)

# ------------------------------------------------------------------ baza de date
_db_lock = threading.RLock()
def db():
    os.makedirs(DATA, exist_ok=True)
    c = sqlite3.connect(os.path.join(DATA, "wifi.db"), timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c

def init_db():
    with _db_lock, db() as c:
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL DEFAULT '',
            pw TEXT NOT NULL, created INTEGER NOT NULL, premium_until INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
            is_admin INTEGER NOT NULL DEFAULT 0, firm TEXT NOT NULL DEFAULT '', cui TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '',
            last_login INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind TEXT NOT NULL, device TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL, last_seen INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            plan TEXT NOT NULL, amount REAL NOT NULL, status TEXT NOT NULL DEFAULT 'asteptare', created INTEGER NOT NULL,
            paid_at INTEGER NOT NULL DEFAULT 0, paid_by TEXT NOT NULL DEFAULT '', until_after INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS resets(hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS downloads(day TEXT PRIMARY KEY, n INTEGER NOT NULL DEFAULT 0);
        """)

def order_code(oid): return "WFS-%05d" % oid

# ------------------------------------------------------------------ parole, sesiuni
def hash_password(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    return "pbkdf2$%s$%s" % (salt, hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200000).hex())
def check_password(pw, stored):
    try:
        _, salt, h = stored.split("$")
        return hmac.compare_digest(hash_password(pw, salt).split("$")[2], h)
    except Exception: return False

def sha(t): return hashlib.sha256(t.encode()).hexdigest()
def new_session(c, uid, kind, device=""):
    tok = secrets.token_urlsafe(32)
    c.execute("INSERT INTO sessions(hash,user_id,kind,device,created,last_seen) VALUES(?,?,?,?,?,?)", (sha(tok), uid, kind, str(device or "")[:80], now(), now()))
    return tok
def session_user(c, tok, kind):
    if not tok: return None
    r = c.execute("SELECT u.*, s.created AS s_created, s.last_seen AS s_seen FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.hash=? AND s.kind=?", (sha(tok), kind)).fetchone()
    if not r or not r["active"]: return None
    limit = SESSION_HOURS * 3600 if kind == "web" else TOKEN_DAYS * 86400
    if now() - r["s_seen"] > limit:
        c.execute("DELETE FROM sessions WHERE hash=?", (sha(tok),)); return None
    if now() - r["s_seen"] > 300: c.execute("UPDATE sessions SET last_seen=? WHERE hash=?", (now(), sha(tok)))
    return r
def csrf_for(tok): return hmac.new(SECRET, ("csrf:" + tok).encode(), hashlib.sha256).hexdigest()[:32]

_fails = {}
_fails_lock = threading.Lock()
def blocked(k):
    with _fails_lock:
        t = [x for x in _fails.get(k, []) if x > time.time() - 900]
        _fails[k] = t
        return len(t) >= 8
def failed(k):
    with _fails_lock: _fails.setdefault(k, []).append(time.time())

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")
def norm_email(v): return str(v or "").strip().lower()[:254]

def authenticate(c, email, pw, ip):
    email = norm_email(email)
    if blocked("ip:" + ip) or blocked("em:" + email):
        return None, "Prea multe încercări greșite. Încearcă din nou peste 15 minute."
    u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not u or not check_password(str(pw or ""), u["pw"]):
        failed("ip:" + ip); failed("em:" + email)
        return None, "E-mailul sau parola nu sunt corecte."
    if not u["active"]: return None, "Contul este dezactivat. Scrie-ne dacă e o greșeală."
    c.execute("UPDATE users SET last_login=? WHERE id=?", (now(), u["id"]))
    return u, ""

def create_user(c, email, name, pw, admin=False):
    c.execute("INSERT INTO users(email,name,pw,created,is_admin) VALUES(?,?,?,?,?)", (norm_email(email), str(name or "").strip()[:120], hash_password(pw), now(), 1 if admin else 0))
    return c.execute("SELECT * FROM users WHERE email=?", (norm_email(email),)).fetchone()

def is_premium(u): return bool(u and u["active"] and u["premium_until"] > now())
def add_premium(c, uid, seconds):
    u = c.execute("SELECT premium_until FROM users WHERE id=?", (uid,)).fetchone()
    base = max(now(), u["premium_until"] if u else 0)
    until = int(base + seconds)
    c.execute("UPDATE users SET premium_until=? WHERE id=?", (until, uid))
    return until

def account_json(u):
    return {"email": u["email"], "nume": u["name"], "premium": is_premium(u), "premium_pana": int(u["premium_until"] or 0),
            "premium_pana_text": fmt(u["premium_until"]) if u["premium_until"] else "", "acum": now()}

# ------------------------------------------------------------------ e-mail
def smtp_ok(): return bool(C("smtp", "server") and C("smtp", "utilizator"))
def send_email(to, subject, html_body, text_body):
    if not smtp_ok() or not to: return False
    try:
        m = EmailMessage()
        m["Subject"] = subject
        m["From"] = "%s <%s>" % ("Wi-Fi Stabil · Dsecure", C("smtp", "de_la") or C("smtp", "utilizator"))
        m["To"] = to
        m.set_content(text_body)
        m.add_alternative(html_body, subtype="html")
        port = int(C("smtp", "port", "587") or 587)
        if port == 465:
            s = smtplib.SMTP_SSL(C("smtp", "server"), port, timeout=30)
        else:
            s = smtplib.SMTP(C("smtp", "server"), port, timeout=30); s.starttls()
        s.login(C("smtp", "utilizator"), C("smtp", "parola"))
        s.send_message(m); s.quit()
        return True
    except Exception as ex:
        log("e-mail esuat catre %s: %s" % (to, ex)); return False
def mail_async(*a): threading.Thread(target=send_email, args=a, daemon=True).start()
def mail_html(title, inner):
    return ("<div style='font-family:Segoe UI,Arial,sans-serif;max-width:560px;margin:auto;color:#1c2230'>"
            "<div style='background:linear-gradient(90deg,#2563EB,#0891B2);color:#fff;padding:16px 20px;border-radius:12px 12px 0 0;font-weight:700'>Wi-Fi Stabil · Dsecure</div>"
            "<div style='border:1px solid #e3e6eb;border-top:0;padding:20px;border-radius:0 0 12px 12px'><h2 style='margin:0 0 12px;font-size:19px'>%s</h2>%s</div>"
            "<p style='color:#8a96b0;font-size:12px;text-align:center'>%s · %s</p></div>") % (e(title), inner, e(C("firma", "nume", "DigitalSecureIt")), e(SITE))

def payment_lines(o):
    return [("Beneficiar", C("plata", "beneficiar") or C("firma", "nume", "DigitalSecureIt")), ("IBAN", C("plata", "iban") or "(se completează)"),
            ("Banca", C("plata", "banca")), ("Sumă", lei(o["amount"])), ("Detalii plată", order_code(o["id"]))]

# ------------------------------------------------------------------ descarcare
_zip_cache = {"mtime": 0, "data": b""}
def exe_path(): return os.path.join(DATA, "WiFiStabil.exe")
def exe_info():
    p = exe_path()
    if not os.path.isfile(p): return None
    st = os.stat(p)
    ver = ""
    try:
        with open(os.path.join(DATA, "versiune.txt"), encoding="utf-8") as f: ver = f.read().strip()[:40]
    except OSError: pass
    return {"size": st.st_size, "mtime": int(st.st_mtime), "ver": ver}
README_TXT = ("WI-FI STABIL - Dsecure (wifi.dsecure.ro)\r\n\r\n"
              "1. Dezarhiveaza (clic dreapta > Extrage tot).\r\n"
              "2. Porneste WiFiStabil.exe. Nu are nevoie de instalare.\r\n"
              "   Daca Windows spune \"Windows a protejat PC-ul\": Mai multe informatii > Ruleaza oricum.\r\n"
              "3. Alege durata si apasa \"Porneste testul\". La laptop tine capacul deschis si incarcatorul conectat.\r\n\r\n"
              "Premium (teste nelimitate, raport si export Excel): intra in cont din aplicatie, butonul Premium.\r\n"
              "Windows 11: daca nu apare semnalul, porneste Setari > Confidentialitate si securitate > Locatie.\r\n")
def zip_bytes():
    info = exe_info()
    if not info: return None
    if _zip_cache["mtime"] != info["mtime"]:
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(exe_path(), "Wi-Fi Stabil/WiFiStabil.exe")
            z.writestr("Wi-Fi Stabil/CITESTE.txt", README_TXT)
        _zip_cache.update(mtime=info["mtime"], data=b.getvalue())
    return _zip_cache["data"]

# ------------------------------------------------------------------ pagini
WIFI_SVG = ("<svg viewBox='0 0 24 24' width='%d' height='%d' fill='none' stroke='currentColor' stroke-width='2.2' stroke-linecap='round'>"
            "<path d='M2.5 9a14 14 0 0 1 19 0'/><path d='M5.8 12.5a9.2 9.2 0 0 1 12.4 0'/><path d='M9.1 15.9a4.5 4.5 0 0 1 5.8 0'/>"
            "<circle cx='12' cy='19.2' r='1.3' fill='currentColor' stroke='none'/></svg>")
CSS = """
:root{--bg:#0B0F1A;--bg2:#0E131F;--card:#141B2B;--line:#24304A;--ink:#E6EAF2;--mut:#8A96B0;--blue:#2563EB;--cyan:#0891B2;--ok:#22C55E;--warn:#EAB308;--bad:#EF4444}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;font:15px/1.55 "Segoe UI",system-ui,-apple-system,Roboto,sans-serif;background:var(--bg);color:var(--ink)}
a{color:#7DB4FF;text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1140px;margin:0 auto;padding:0 22px}
header.top{position:sticky;top:0;z-index:10;background:rgba(11,15,26,.82);backdrop-filter:blur(12px);border-bottom:1px solid #1a2236}
header.top .wrap{display:flex;align-items:center;gap:18px;height:64px}
.brand{display:flex;align-items:center;gap:10px;color:var(--ink);font-weight:700;font-size:17px}
.brand:hover{text-decoration:none}
.logo{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;color:#fff;background:linear-gradient(135deg,var(--blue),var(--cyan))}
.brand small{display:block;font-weight:500;font-size:11px;color:var(--mut);letter-spacing:.06em;text-transform:uppercase;margin-top:-2px}
nav.links{margin-left:auto;display:flex;gap:18px;align-items:center;font-size:14px}
nav.links a{color:#C7CFDF}
.btn{display:inline-flex;align-items:center;gap:8px;border:0;border-radius:11px;padding:11px 18px;font:600 14.5px inherit;font-family:inherit;color:#fff;cursor:pointer;
     background:linear-gradient(90deg,var(--blue),var(--cyan));text-decoration:none!important;box-shadow:0 6px 22px -8px rgba(37,99,235,.7)}
.btn:hover{filter:brightness(1.08)}
.btn.ghost{background:#1B2436;border:1px solid #2C3A57;box-shadow:none}
.btn.green{background:#16A34A;box-shadow:0 6px 22px -8px rgba(22,163,74,.7)}
.btn.small{padding:8px 13px;font-size:13px;border-radius:9px}
.btn.red{background:#B91C1C;box-shadow:none}
.hero{position:relative;overflow:hidden;padding:70px 0 40px}
.hero:before{content:"";position:absolute;inset:-200px -100px auto;height:620px;background:radial-gradient(closest-side,rgba(37,99,235,.28),transparent),radial-gradient(closest-side at 80% 30%,rgba(8,145,178,.22),transparent);pointer-events:none}
.hero .wrap{position:relative;display:grid;grid-template-columns:1.05fr 1fr;gap:42px;align-items:center}
.eyebrow{display:inline-flex;gap:8px;align-items:center;font-size:12.5px;color:#9CC3FF;background:#13203d;border:1px solid #23396a;padding:5px 11px;border-radius:999px}
h1{font-size:46px;line-height:1.08;margin:16px 0 14px;letter-spacing:-.02em}
h1 span{background:linear-gradient(90deg,#60A5FA,#22D3EE);-webkit-background-clip:text;background-clip:text;color:transparent}
.lead{font-size:17.5px;color:#B9C2D6;max-width:540px}
.cta{display:flex;gap:12px;flex-wrap:wrap;margin:26px 0 10px}
.fine{font-size:12.5px;color:var(--mut)}
.shot{border-radius:16px;border:1px solid #2a3654;box-shadow:0 30px 80px -30px rgba(0,0,0,.8),0 0 0 6px rgba(37,99,235,.06);width:100%;display:block;background:#0E131F}
.mock{border-radius:16px;border:1px solid #2a3654;background:#0E131F;padding:18px;box-shadow:0 30px 80px -30px rgba(0,0,0,.8)}
section{padding:54px 0}
h2{font-size:30px;margin:0 0 8px;letter-spacing:-.01em}
.sub{color:var(--mut);margin:0 0 26px}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:20px}
.card h3{margin:10px 0 6px;font-size:16.5px}.card p{margin:0;color:#AAB4C8;font-size:14.2px}
.ic{width:40px;height:40px;border-radius:11px;display:grid;place-items:center;background:#16223d;color:#7DB4FF;font-size:19px}
.steps{counter-reset:s;display:grid;grid-template-columns:repeat(3,1fr);gap:16px}
.step{position:relative;padding-left:56px}
.step:before{counter-increment:s;content:counter(s);position:absolute;left:0;top:0;width:40px;height:40px;border-radius:50%;display:grid;place-items:center;font-weight:700;background:linear-gradient(135deg,var(--blue),var(--cyan))}
.step h3{margin:6px 0 4px;font-size:16px}.step p{margin:0;color:#AAB4C8;font-size:14.2px}
.prices{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;align-items:stretch}
.price{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:24px;display:flex;flex-direction:column}
.price.best{border-color:#3B82F6;background:linear-gradient(180deg,#152447,#141B2B 55%);box-shadow:0 20px 60px -30px rgba(37,99,235,.8)}
.price .tag{align-self:flex-start;font-size:11.5px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:#9CC3FF;background:#16223d;padding:4px 9px;border-radius:999px}
.price .amt{font-size:40px;font-weight:800;margin:12px 0 0;letter-spacing:-.02em}.price .amt small{font-size:15px;font-weight:500;color:var(--mut)}
.price ul{list-style:none;padding:0;margin:16px 0 22px;flex:1}.price li{padding:5px 0 5px 24px;position:relative;color:#C7CFDF;font-size:14.3px}
.price li:before{content:"✓";position:absolute;left:0;color:#4ADE80;font-weight:700}.price li.no{color:#6b7790}.price li.no:before{content:"–";color:#6b7790}
.faq details{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 18px;margin-bottom:10px}
.faq summary{cursor:pointer;font-weight:600}.faq p{color:#AAB4C8;margin:10px 0 2px}
footer{border-top:1px solid #1a2236;margin-top:30px;padding:30px 0 40px;color:var(--mut);font-size:13.5px}
footer .wrap{display:flex;gap:24px;flex-wrap:wrap;justify-content:space-between}
.page{padding:40px 0 20px}
.box{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:24px;margin-bottom:16px}
.narrow{max-width:460px;margin:0 auto}
label{display:block;font-size:13px;color:var(--mut);margin:14px 0 5px}
input[type=text],input[type=email],input[type=password],input[type=number],input[type=search],textarea,select{width:100%;padding:11px 12px;border-radius:10px;border:1px solid #2C3A57;background:#0B1120;color:var(--ink);font:inherit}
input:focus,textarea:focus{outline:2px solid #3B82F6;outline-offset:0;border-color:transparent}
.chk{display:flex;gap:9px;align-items:flex-start;color:#C7CFDF;font-size:13.5px;margin-top:14px}.chk input{margin-top:4px}
.msg{padding:11px 14px;border-radius:11px;background:#0B2A1F;border:1px solid #14532d;color:#86EFAC;margin-bottom:14px}
.msg.err{background:#2A0E0E;border-color:#7f1d1d;color:#FCA5A5}
.pill{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12.5px;font-weight:600}
.pill.ok{background:#0B2A1F;color:#4ADE80}.pill.no{background:#1E293B;color:#94A3B8}.pill.wait{background:#2A2210;color:#FACC15}.pill.bad{background:#2A0E0E;color:#F87171}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:10px 8px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.04em;font-weight:600}
.pay{display:grid;grid-template-columns:120px minmax(0,1fr);gap:8px 14px;font-size:15px;margin:14px 0}
.pay div:nth-child(odd){color:var(--mut)}.pay b{font-family:Consolas,monospace;font-size:15px;overflow-wrap:anywhere}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.status{display:flex;gap:16px;align-items:center}
.big{font-size:22px;font-weight:700}
.mut{color:var(--mut)}
.legal h2{font-size:20px;margin-top:26px}.legal p,.legal li{color:#C7CFDF}
@media(max-width:900px){.hero .wrap,.grid,.steps,.prices{grid-template-columns:1fr}h1{font-size:36px}nav.links a.hide{display:none}.pay{grid-template-columns:1fr}}
"""

def firm_line():
    parts = [C("firma", "nume", "DigitalSecureIt")]
    if C("firma", "cui"): parts.append("CUI " + C("firma", "cui"))
    if C("firma", "adresa"): parts.append(C("firma", "adresa"))
    return " · ".join(e(p) for p in parts)

def page(title, body, u=None, desc=""):
    acct = ("<a href='/cont'>%s</a>" % e(u["name"] or u["email"])) if u else "<a href='/cont/intrare'>Intră în cont</a>"
    admin = "<a href='/admin' class='hide'>Administrare</a>" if u and u["is_admin"] else ""
    contact = C("firma", "email")
    return ("<!DOCTYPE html><html lang='ro'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s</title><meta name='description' content='%s'><link rel='icon' href='/favicon.svg' type='image/svg+xml'>"
            "<meta property='og:title' content='%s'><meta property='og:description' content='%s'><meta property='og:image' content='%s/captura.png'>"
            "<style>%s</style></head><body>"
            "<header class='top'><div class='wrap'><a class='brand' href='/'><span class='logo'>%s</span><span>Wi-Fi Stabil<small>by Dsecure</small></span></a>"
            "<nav class='links'><a href='/#functii' class='hide'>Ce face</a><a href='/#preturi' class='hide'>Prețuri</a><a href='/#intrebari' class='hide'>Întrebări</a>%s%s"
            "<a class='btn small' href='/descarca'>Descarcă</a></nav></div></header>%s"
            "<footer><div class='wrap'><div><b style='color:#C7CFDF'>Wi-Fi Stabil</b> · un produs <a href='https://dsecure.ro'>Dsecure</a><br>%s%s</div>"
            "<div><a href='/termeni'>Termeni și condiții</a> · <a href='/confidentialitate'>Confidențialitate</a> · <a href='/cont'>Contul meu</a></div></div></footer>"
            "</body></html>") % (e(title), e(desc or "Testează dacă rețeaua Wi-Fi e stabilă: lași calculatorul pornit și vezi fiecare întrerupere."),
                                 e(title), e(desc or "Află dacă Wi-Fi-ul tău cade, cât timp și de ce."), e(SITE), CSS, WIFI_SVG % (20, 20),
                                 admin, acct, body, firm_line(), ("<br>Contact: <a href='mailto:%s'>%s</a>" % (e(contact), e(contact))) if contact else "")

def csrf_field(): return "<input type='hidden' name='csrf' value='{CSRF}'>"

def view_home(u):
    info = exe_info()
    dl = "Gratuit · Windows 10 și 11 · fără instalare" + ((" · versiunea %s" % e(info["ver"])) if info and info["ver"] else "")
    shot = ("<img class='shot' src='/captura.png' alt='Wi-Fi Stabil după un test de 6 ore: disponibilitate, întreruperi, semnal și latență'>"
            if os.path.isfile(os.path.join(DATA, "captura.png")) else
            "<div class='mock'><div style='display:flex;gap:10px;margin-bottom:14px'>%s</div><div style='height:26px;border-radius:6px;background:linear-gradient(90deg,#22C55E 0 30%%,#EF4444 30%% 31%%,#22C55E 31%% 62%%,#EAB308 62%% 64%%,#22C55E 64%%)'></div>"
            "<svg viewBox='0 0 400 90' style='width:100%%;margin-top:14px'><polyline fill='none' stroke='#60A5FA' stroke-width='2' points='0,30 40,28 80,32 120,27 160,35 200,60 240,62 260,33 300,30 340,26 400,29'/></svg></div>"
            % "".join("<div class='card' style='flex:1;padding:12px'><div class='mut' style='font-size:11px'>%s</div><div class='big'>%s</div></div>" % x
                      for x in (("DISPONIBILITATE", "99,36 %"), ("ÎNTRERUPERI", "4"), ("SEMNAL", "74 %"))))
    feats = [("📡", "Fiecare cădere, cu ora și durata", "Măsoară la fiecare secundă. Vezi exact când a căzut rețeaua, cât a durat și câte pierderi scurte au fost."),
             ("🔎", "Afli unde e problema", "Wi-Fi deconectat, routerul nu răspunde sau internetul de la furnizor căzut. Fiecare întrerupere primește o cauză."),
             ("📶", "Semnal și latență în timp", "Semnal în % și dBm, punct de acces, canal, bandă, standard Wi-Fi, ping la router și la internet, pe grafic."),
             ("🌙", "Îl lași toată noaptea", "Calculatorul nu intră în repaus cât rulează testul. Dimineața ai concluzia: stabil sau nu."),
             ("📄", "Raport pentru client", "Raport cu grafice și concluzie, de trimis clientului sau furnizorului de internet. Export Excel cu toate măsurătorile."),
             ("🔁", "Vezi schimbările de rețea", "Roaming între puncte de acces, schimbarea routerului și jurnalul Windows de deconectări, cu motivul lor.")]
    pl, pz = price("luna"), price("zi")
    body = ("<div class='hero'><div class='wrap'><div><span class='eyebrow'>%s Pentru Windows 10 și 11</span>"
            "<h1>Wi-Fi-ul tău cade? <span>Află sigur.</span></h1>"
            "<p class='lead'>Wi-Fi Stabil lasă calculatorul să măsoare rețeaua ore în șir și îți arată fiecare întrerupere: când, cât a durat și dacă de vină e Wi-Fi-ul, routerul sau furnizorul de internet.</p>"
            "<div class='cta'><a class='btn' href='/descarca'>⬇ Descarcă gratuit</a><a class='btn ghost' href='#preturi'>Premium de la %s</a></div>"
            "<div class='fine'>%s</div></div><div>%s</div></div></div>"
            "<section id='functii'><div class='wrap'><h2>Ce face</h2><p class='sub'>Tot ce îți trebuie ca să dovedești că rețeaua are probleme, sau că e în regulă.</p>"
            "<div class='grid'>%s</div></div></section>"
            "<section><div class='wrap'><h2>Cum funcționează</h2><p class='sub'>Trei pași, fără setări complicate.</p><div class='steps'>"
            "<div class='step'><h3>Descarci și pornești</h3><p>Un singur fișier, fără instalare. Merge și de pe stick.</p></div>"
            "<div class='step'><h3>Alegi durata</h3><p>15 minute, o oră sau, cu Premium, 4 ore, 8 ore ori până îl oprești.</p></div>"
            "<div class='step'><h3>Citești concluzia</h3><p>Disponibilitate, întreruperi, cauza probabilă și ce e de făcut.</p></div></div></div></section>"
            "<section id='preturi'><div class='wrap'><h2>Prețuri</h2><p class='sub'>Gratuit pentru teste scurte. Premium când ai nevoie de teste lungi și rapoarte.</p><div class='prices'>"
            "<div class='price'><span class='tag'>Free</span><div class='amt'>0 lei</div><ul><li>Teste de 15 minute sau 1 oră</li><li>Stare, semnal și latență live</li><li>Lista întreruperilor cu cauza</li>"
            "<li class='no'>Teste de 4 ore, 8 ore sau nelimitate</li><li class='no'>Raport pentru client și export Excel</li></ul><a class='btn ghost' href='/descarca'>Descarcă</a></div>"
            "<div class='price best'><span class='tag'>Premium · 1 lună</span><div class='amt'>%s <small>/ lună</small></div><ul><li>Tot ce e în Free</li><li>Teste nelimitate, toată noaptea</li>"
            "<li>Raport cu grafice pentru client</li><li>Export Excel (CSV) cu toate măsurătorile</li><li>Testele salvate automat</li></ul><a class='btn' href='/cont/cumpara/luna'>Cumpără 1 lună</a></div>"
            "<div class='price'><span class='tag'>Premium · 1 zi</span><div class='amt'>%s <small>/ zi</small></div><ul><li>Tot ce e în Premium</li><li>24 de ore de la confirmarea plății</li>"
            "<li>Ideal pentru o intervenție la client</li><li>Se poate cumpăra de mai multe ori</li></ul><a class='btn ghost' href='/cont/cumpara/zi'>Cumpără 1 zi</a></div>"
            "</div><p class='fine' style='margin-top:14px'>Plata se face prin transfer bancar (ordin de plată sau aplicația băncii). Premium se activează după ce confirmăm plata, de obicei în aceeași zi lucrătoare. Prețurile includ toate taxele.</p></div></section>"
            "<section id='intrebari' class='faq'><div class='wrap'><h2>Întrebări</h2>"
            "<details><summary>Pe ce calculatoare merge?</summary><p>Windows 10 și Windows 11, pe laptop sau desktop. Fără placă Wi-Fi, testează conexiunea pe cablu.</p></details>"
            "<details><summary>Windows spune „Windows a protejat PC-ul”. E sigur?</summary><p>Da. Mesajul apare la programele noi, încă necunoscute de Windows. Apasă „Mai multe informații” și apoi „Rulează oricum”.</p></details>"
            "<details><summary>De ce nu văd numele rețelei și semnalul?</summary><p>Pe Windows 11, aceste date apar doar cu Locația pornită: Setări › Confidențialitate și securitate › Locație. Testul de întreruperi merge oricum.</p></details>"
            "<details><summary>Cum activez Premium după plată?</summary><p>În aplicație apeși „Premium”, intri cu contul de pe acest site și Premium apare singur după ce plata e confirmată. Primești și un e-mail.</p></details>"
            "<details><summary>Trebuie să las laptopul deschis?</summary><p>Da, cu capacul deschis și încărcătorul conectat. Aplicația oprește intrarea în repaus cât rulează testul.</p></details>"
            "</div></section>") % (WIFI_SVG % (14, 14), lei_short(pz), dl, shot,
                                   "".join("<div class='card'><div class='ic'>%s</div><h3>%s</h3><p>%s</p></div>" % f for f in feats), lei_short(pl), lei_short(pz))
    return page("Wi-Fi Stabil — testează dacă rețeaua Wi-Fi cade", body, u)

def view_login(err="", email="", nxt=""):
    reset = "<p class='fine' style='margin-top:12px'><a href='/cont/parola-uitata'>Ai uitat parola?</a></p>"
    return page("Intră în cont · Wi-Fi Stabil", "<div class='page'><div class='wrap narrow'><div class='box'><h2>Intră în cont</h2>%s"
                "<form method='post' action='/cont/intrare'><input type='hidden' name='next' value='%s'><label>E-mail</label><input type='email' name='email' value='%s' required autofocus>"
                "<label>Parolă</label><input type='password' name='parola' required><p style='margin-top:18px'><button class='btn'>Intră</button></p></form>%s"
                "<p class='mut' style='margin-top:18px'>Nu ai cont? <a href='/cont/nou%s'>Creează unul gratuit</a></p></div></div></div>"
                % ("<div class='msg err'>%s</div>" % e(err) if err else "", e(nxt), e(email), reset, ("?next=" + quote(nxt)) if nxt else ""))

def view_signup(err="", f=None, nxt=""):
    f = f or {}
    return page("Cont nou · Wi-Fi Stabil", "<div class='page'><div class='wrap narrow'><div class='box'><h2>Creează cont</h2><p class='mut'>Cu contul intri în aplicație și cumperi Premium.</p>%s"
                "<form method='post' action='/cont/nou'><input type='hidden' name='next' value='%s'><label>Nume sau firmă</label><input type='text' name='nume' value='%s' required maxlength='120'>"
                "<label>E-mail</label><input type='email' name='email' value='%s' required><label>Parolă (cel puțin 8 caractere)</label><input type='password' name='parola' required minlength='8'>"
                "<label class='chk'><input type='checkbox' name='termeni' value='1' required><span>Sunt de acord cu <a href='/termeni' target='_blank'>termenii</a> și am citit <a href='/confidentialitate' target='_blank'>politica de confidențialitate</a>.</span></label>"
                "<p style='margin-top:18px'><button class='btn'>Creează contul</button></p></form>"
                "<p class='mut' style='margin-top:18px'>Ai deja cont? <a href='/cont/intrare'>Intră</a></p></div></div></div>"
                % ("<div class='msg err'>%s</div>" % e(err) if err else "", e(nxt), e(f.get("nume", "")), e(f.get("email", ""))))

def status_pill(o):
    s = o["status"]
    return {"asteptare": "<span class='pill wait'>Așteaptă plata</span>", "platita": "<span class='pill ok'>Plătită</span>", "anulata": "<span class='pill bad'>Anulată</span>"}.get(s, e(s))

def view_account(c, u, msg="", err=""):
    prem = is_premium(u)
    st = ("<span class='pill ok'>Premium activ</span><div class='big' style='margin-top:6px'>până la %s</div>" % e(fmt(u["premium_until"])) if prem else
          "<span class='pill no'>Free</span><div class='big' style='margin-top:6px'>%s</div>" % ("Premium a expirat pe " + e(fmt(u["premium_until"])) if u["premium_until"] else "Fără Premium"))
    orders = c.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 30", (u["id"],)).fetchall()
    rows = "".join("<tr><td><a href='/cont/comanda/%d'>%s</a></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
        o["id"], order_code(o["id"]), e(PLANS.get(o["plan"], {}).get("nume", o["plan"])), lei(o["amount"]), fmt(o["created"]), status_pill(o)) for o in orders)
    pl, pz = price("luna"), price("zi")
    body = ("<div class='page'><div class='wrap'>%s%s<div class='box'><div class='row' style='justify-content:space-between'><div><div class='mut'>Contul %s</div>%s</div>"
            "<div class='row'><a class='btn' href='/cont/cumpara/luna'>%s Premium 1 lună — %s</a><a class='btn ghost' href='/cont/cumpara/zi'>1 zi — %s</a></div></div>"
            "<p class='fine' style='margin-top:14px'>În aplicație: apasă <b>Premium</b> și intră cu acest e-mail și parolă. Premium se verifică singur la pornirea aplicației.</p></div>"
            "<div class='box'><h2 style='font-size:19px'>Comenzi</h2>%s</div>"
            "<div class='box'><h2 style='font-size:19px'>Datele contului</h2><form method='post' action='/cont/date'>%s<div class='grid' style='grid-template-columns:1fr 1fr;gap:0 16px'>"
            "<div><label>Nume</label><input type='text' name='nume' value='%s' maxlength='120'></div><div><label>Telefon</label><input type='text' name='telefon' value='%s' maxlength='40'></div>"
            "<div><label>Firmă (pentru factură, opțional)</label><input type='text' name='firma' value='%s' maxlength='160'></div><div><label>CUI (opțional)</label><input type='text' name='cui' value='%s' maxlength='30'></div></div>"
            "<p><button class='btn small'>Salvează</button></p></form>"
            "<form method='post' action='/cont/parola' style='margin-top:18px'>%s<div class='grid' style='grid-template-columns:1fr 1fr;gap:0 16px'><div><label>Parola actuală</label><input type='password' name='veche' required></div>"
            "<div><label>Parola nouă (cel puțin 8 caractere)</label><input type='password' name='noua' required minlength='8'></div></div><p><button class='btn small ghost'>Schimbă parola</button></p></form>"
            "<p style='margin-top:18px'><a href='/cont/iesire'>Ieși din cont</a></p></div></div></div>") % (
        "<div class='msg'>%s</div>" % e(msg) if msg else "", "<div class='msg err'>%s</div>" % e(err) if err else "", e(u["email"]), st,
        "Prelungește" if prem else "Cumpără", lei_short(pl), lei_short(pz),
        ("<table><tr><th>Cod</th><th>Plan</th><th>Sumă</th><th>Data</th><th>Stare</th></tr>%s</table>" % rows) if rows else "<p class='mut'>Nicio comandă încă.</p>",
        csrf_field(), e(u["name"]), e(u["phone"]), e(u["firm"]), e(u["cui"]), csrf_field())
    return page("Contul meu · Wi-Fi Stabil", body, u)

def view_buy(u, plan):
    p = PLANS[plan]
    return page("Cumpără Premium · Wi-Fi Stabil", "<div class='page'><div class='wrap narrow'><div class='box'><h2>Premium %s</h2><div class='big'>%s</div>"
                "<p class='mut'>Premium se adaugă la contul <b>%s</b>%s. Plata se face prin transfer bancar; după ce primim banii, activăm Premium și îți trimitem un e-mail.</p>"
                "<form method='post' action='/cont/comanda'>%s<input type='hidden' name='plan' value='%s'><p style='margin-top:18px'><button class='btn'>Trimite comanda</button> <a class='btn ghost' href='/cont'>Înapoi</a></p></form>"
                "</div></div></div>" % (e(p["nume"]), lei(price(plan)), e(u["email"]),
                                        (", în continuarea celui activ până la " + e(fmt(u["premium_until"]))) if is_premium(u) else "", csrf_field(), e(plan)), u)

def view_order(c, u, o, fresh=False):
    lines = "".join("<div>%s</div><div><b>%s</b></div>" % (e(k), e(v)) for k, v in payment_lines(o) if v)
    if o["status"] == "asteptare":
        inner = ("%s<p>Fă un transfer bancar cu datele de mai jos. <b>Scrie codul comenzii la detaliile plății</b>, ca să o găsim repede.</p><div class='pay'>%s</div>"
                 "<p class='mut'>Premium se activează după ce vedem plata în cont, de obicei în aceeași zi lucrătoare. Primești un e-mail când e gata. "
                 "Ți-am trimis datele și pe e-mail.</p>" % ("<div class='msg'>Comanda a fost înregistrată.</div>" if fresh else "", lines))
    elif o["status"] == "platita":
        inner = "<div class='msg'>Plata a fost confirmată pe %s. Premium e activ până la %s.</div>" % (e(fmt(o["paid_at"])), e(fmt(o["until_after"])))
    else:
        inner = "<div class='msg err'>Comanda a fost anulată.</div>"
    return page("Comanda %s · Wi-Fi Stabil" % order_code(o["id"]), "<div class='page'><div class='wrap narrow'><div class='box'><div class='row' style='justify-content:space-between'>"
                "<h2>Comanda %s</h2>%s</div><p class='mut'>Premium %s · %s · %s</p>%s<p><a href='/cont'>← Contul meu</a></p></div></div></div>"
                % (order_code(o["id"]), status_pill(o), e(PLANS.get(o["plan"], {}).get("nume", "")), lei(o["amount"]), fmt(o["created"]), inner), u)

def view_forgot(msg="", err=""):
    note = "" if smtp_ok() else "<p class='mut'>Trimiterea e-mailurilor nu e încă pornită. Scrie-ne de pe adresa contului și resetăm parola manual.</p>"
    return page("Parolă uitată · Wi-Fi Stabil", "<div class='page'><div class='wrap narrow'><div class='box'><h2>Parolă uitată</h2>%s%s%s"
                "<form method='post' action='/cont/parola-uitata'><label>E-mailul contului</label><input type='email' name='email' required><p style='margin-top:18px'><button class='btn'>Trimite link de resetare</button></p></form></div></div></div>"
                % ("<div class='msg'>%s</div>" % e(msg) if msg else "", "<div class='msg err'>%s</div>" % e(err) if err else "", note))

def view_reset(tok, err=""):
    return page("Parolă nouă · Wi-Fi Stabil", "<div class='page'><div class='wrap narrow'><div class='box'><h2>Parolă nouă</h2>%s"
                "<form method='post' action='/cont/resetare'><input type='hidden' name='t' value='%s'><label>Parola nouă (cel puțin 8 caractere)</label><input type='password' name='noua' required minlength='8'>"
                "<p style='margin-top:18px'><button class='btn'>Salvează parola</button></p></form></div></div></div>" % ("<div class='msg err'>%s</div>" % e(err) if err else "", e(tok)))

# ------------------------------------------------------------------ administrare
def view_admin(c, u, q="", msg=""):
    pend = c.execute("SELECT o.*, us.email, us.name, us.firm, us.cui FROM orders o JOIN users us ON us.id=o.user_id WHERE o.status='asteptare' ORDER BY o.id").fetchall()
    prow = "".join(("<tr><td><b>%s</b></td><td>%s<br><span class='mut'>%s%s</span></td><td>%s</td><td><b>%s</b></td><td>%s</td><td><form method='post' action='/admin/comanda/%d' class='row'>%s"
                    "<button class='btn small green' name='act' value='plata'>Plata a sosit — activează</button><button class='btn small red' name='act' value='anuleaza'>Anulează</button></form></td></tr>")
                   % (order_code(o["id"]), e(o["name"]), e(o["email"]), (" · " + e(o["firm"]) + (" " + e(o["cui"]) if o["cui"] else "")) if o["firm"] else "",
                      e(PLANS.get(o["plan"], {}).get("nume", "")), lei(o["amount"]), fmt(o["created"]), o["id"], csrf_field()) for o in pend)
    where, params = "", ()
    if q:
        where, params = "WHERE email LIKE ? OR name LIKE ? OR firm LIKE ?", ("%" + q + "%",) * 3
    users = c.execute("SELECT * FROM users %s ORDER BY id DESC LIMIT 200" % where, params).fetchall()
    urow = "".join(("<tr><td>%s<br><span class='mut'>%s</span></td><td>%s</td><td>%s</td><td>%s</td><td><form method='post' action='/admin/cont/%d' class='row'>%s"
                    "<button class='btn small ghost' name='act' value='luna'>+1 lună</button><button class='btn small ghost' name='act' value='zi'>+1 zi</button>"
                    "<button class='btn small ghost' name='act' value='stop'>Oprește Premium</button><button class='btn small ghost' name='act' value='%s'>%s</button></form></td></tr>")
                   % (e(x["name"] or "—"), e(x["email"]) + (" · admin" if x["is_admin"] else ""), "<span class='pill ok'>până la %s</span>" % e(fmt(x["premium_until"])) if is_premium(x) else "<span class='pill no'>Free</span>",
                      fmt(x["created"], False), fmt(x["last_login"]), x["id"], csrf_field(), "dezactiveaza" if x["active"] else "activeaza", "Dezactivează" if x["active"] else "Activează") for x in users)
    st = c.execute("SELECT COUNT(*) n, SUM(premium_until>?) p FROM users", (now(),)).fetchone()
    inc = c.execute("SELECT COALESCE(SUM(amount),0) s FROM orders WHERE status='platita' AND paid_at>?", (now() - 30 * 86400,)).fetchone()["s"]
    dls = c.execute("SELECT COALESCE(SUM(n),0) s FROM downloads WHERE day>=?", ((dt.date.today() - dt.timedelta(days=30)).isoformat(),)).fetchone()["s"]
    body = ("<div class='page'><div class='wrap'>%s<div class='grid' style='grid-template-columns:repeat(4,1fr);margin-bottom:16px'>%s</div>"
            "<div class='box'><h2 style='font-size:19px'>Comenzi care așteaptă plata (%d)</h2>%s</div>"
            "<div class='box'><div class='row' style='justify-content:space-between'><h2 style='font-size:19px'>Conturi</h2><form method='get' action='/admin' class='row'><input type='search' name='q' value='%s' placeholder='caută e-mail, nume, firmă' style='width:260px'><button class='btn small ghost'>Caută</button></form></div>"
            "<table><tr><th>Client</th><th>Premium</th><th>Creat</th><th>Ultima intrare</th><th></th></tr>%s</table></div>"
            "<div class='box'><h2 style='font-size:19px'>Ultimele comenzi plătite</h2>%s</div></div></div>") % (
        "<div class='msg'>%s</div>" % e(msg) if msg else "",
        "".join("<div class='card'><div class='mut' style='font-size:12px'>%s</div><div class='big'>%s</div></div>" % x for x in
                (("CONTURI", st["n"] or 0), ("PREMIUM ACTIV", st["p"] or 0), ("ÎNCASAT 30 ZILE", lei(inc)), ("DESCĂRCĂRI 30 ZILE", dls))),
        len(pend), ("<table><tr><th>Cod</th><th>Client</th><th>Plan</th><th>Sumă</th><th>Data</th><th></th></tr>%s</table>" % prow) if prow else "<p class='mut'>Nicio comandă în așteptare.</p>",
        e(q), urow, paid_table(c))
    return page("Administrare · Wi-Fi Stabil", body, u)

def paid_table(c):
    rows = c.execute("SELECT o.*, us.email FROM orders o JOIN users us ON us.id=o.user_id WHERE o.status='platita' ORDER BY o.paid_at DESC LIMIT 20").fetchall()
    if not rows: return "<p class='mut'>Încă nimic.</p>"
    return "<table><tr><th>Cod</th><th>Client</th><th>Plan</th><th>Sumă</th><th>Confirmată</th></tr>%s</table>" % "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (order_code(o["id"]), e(o["email"]), e(PLANS.get(o["plan"], {}).get("nume", "")), lei(o["amount"]), fmt(o["paid_at"])) for o in rows)

def confirm_order(c, oid, by):
    o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not o or o["status"] != "asteptare": return None
    until = add_premium(c, o["user_id"], PLANS[o["plan"]]["zile"] * 86400)
    c.execute("UPDATE orders SET status='platita', paid_at=?, paid_by=?, until_after=? WHERE id=?", (now(), by, until, oid))
    us = c.execute("SELECT * FROM users WHERE id=?", (o["user_id"],)).fetchone()
    mail_async(us["email"], "Premium Wi-Fi Stabil e activ până la " + fmt(until),
               mail_html("Premium e activ", "<p>Am primit plata pentru comanda <b>%s</b>. Mulțumim!</p><p>Premium e activ până la <b>%s</b>.</p>"
                         "<p>În aplicație apasă <b>Premium</b> → <b>Verifică din nou</b> (sau repornește aplicația).</p>" % (order_code(oid), fmt(until))),
               "Am primit plata pentru comanda %s. Premium e activ pana la %s.\nIn aplicatie apasa Premium > Verifica din nou.\n%s" % (order_code(oid), fmt(until), SITE))
    log("comanda %s platita, %s pana la %s" % (order_code(oid), us["email"], fmt(until)))
    return until

# ------------------------------------------------------------------ pagini legale
def view_legal(kind, u):
    firm, cui, adr, mail = C("firma", "nume", "DigitalSecureIt"), C("firma", "cui"), C("firma", "adresa"), C("firma", "email")
    who = "<b>%s</b>%s%s%s" % (e(firm), (", CUI " + e(cui)) if cui else "", (", " + e(adr)) if adr else "", (", e-mail " + e(mail)) if mail else "")
    if kind == "termeni":
        t = "Termeni și condiții"
        b = ("<p>Site-ul %s și aplicația Wi-Fi Stabil sunt oferite de %s.</p>"
             "<h2>Aplicația</h2><p>Versiunea gratuită poate fi folosită fără cont. Premium deblochează teste mai lungi de o oră, raportul pentru client, exportul măsurătorilor și salvarea testelor.</p>"
             "<h2>Premium și plata</h2><ul><li>Premium costă %s pe lună (30 de zile) sau %s pe zi (24 de ore). Prețurile includ toate taxele.</li>"
             "<li>Plata se face prin transfer bancar, cu codul comenzii la detaliile plății. Perioada Premium începe la confirmarea plății; dacă ai deja Premium activ, se adaugă la final.</li>"
             "<li>Premium nu se reînnoiește automat. Nu se fac plăți recurente.</li>"
             "<li>Fiind un serviciu digital furnizat imediat după confirmare, cu acordul tău, dreptul de retragere de 14 zile se pierde după activarea Premium (OUG 34/2014). Pentru o comandă neactivată poți cere anularea și returnarea banilor.</li></ul>"
             "<h2>Răspundere</h2><p>Aplicația măsoară conexiunea calculatorului pe care rulează. Rezultatele sunt informative și depind de calculator, de placa de rețea și de setările Windows.</p>"
             "<h2>Contul</h2><p>Ești responsabil de parola contului. Putem dezactiva conturile folosite abuziv. Poți cere oricând ștergerea contului.</p>") % (e(SITE), who, lei(price("luna")), lei(price("zi")))
    else:
        t = "Politica de confidențialitate"
        b = ("<p>Operatorul datelor este %s.</p><h2>Ce date colectăm</h2><ul><li><b>Contul:</b> e-mail, nume, parola (stocată doar ca hash), opțional telefon, firmă și CUI pentru factură.</li>"
             "<li><b>Comenzile:</b> planul ales, suma, data și starea plății.</li><li><b>La intrarea din aplicație:</b> numele calculatorului, ca să vezi pe ce dispozitive ești conectat.</li>"
             "<li><b>Jurnale tehnice:</b> adresa IP, pentru securitate (blocarea încercărilor repetate de parolă).</li></ul>"
             "<h2>Ce NU colectăm</h2><p>Aplicația nu trimite pe server măsurătorile, numele rețelelor Wi-Fi sau locația. Ele rămân pe calculatorul tău. "
             "Permisiunea Locație din Windows e folosită doar pentru a citi numele rețelei și semnalul, nu poziția ta.</p>"
             "<h2>De ce și cât timp</h2><p>Folosim datele pentru cont, activarea Premium, facturare și securitate (temeiul: executarea contractului și obligații legale). "
             "Datele de facturare se păstrează cât cere legea contabilă; celelalte, cât timp ai cont.</p>"
             "<h2>Drepturile tale</h2><p>Ai dreptul de acces, rectificare, ștergere, restricționare, portabilitate și opoziție, și poți depune plângere la ANSPDCP (dataprotection.ro). Scrie-ne%s.</p>"
             "<h2>Cookie-uri</h2><p>Folosim un singur cookie, strict necesar, pentru a ține minte că ești conectat. Nu folosim cookie-uri de reclamă sau statistici.</p>") % (who, (" la " + e(mail)) if mail else "")
    return page(t + " · Wi-Fi Stabil", "<div class='page'><div class='wrap legal' style='max-width:820px'><h1 style='font-size:34px'>%s</h1>%s</div></div>" % (t, b), u)

# ------------------------------------------------------------------ server HTTP
COOKIE = "wfs"
def cookie_set(tok, max_age): return "%s=%s; Max-Age=%d; Path=/; HttpOnly; Secure; SameSite=Lax" % (COOKIE, tok, max_age)

class H(BaseHTTPRequestHandler):
    server_version = "DsecureWifi/" + VERSION
    def log_message(self, fmt_, *a): pass
    def ip(self):
        if self.client_address[0] in ("127.0.0.1", "::1"):
            return (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
        return self.client_address[0]
    def cookie(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE: return v
        return ""
    def send(self, code, body, ctype="text/html; charset=utf-8", headers=None, cache=False):
        if isinstance(body, str):
            body = body.replace("{CSRF}", csrf_for(self.cookie()) if self.cookie() else "").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "public, max-age=3600" if cache else "no-store")
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)
    def json(self, code, obj): self.send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
    def redirect(self, to, cookie=None):
        h = {"Location": to}
        if cookie is not None: h["Set-Cookie"] = cookie
        self.send(303, b"", headers=h)
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY: raise ValueError("prea mare")
        return self.rfile.read(n) if n else b""
    def form(self):
        return {k: v[0] for k, v in parse_qs(self.body().decode("utf-8", "replace"), keep_blank_values=True).items()}
    def bearer(self):
        a = self.headers.get("Authorization") or ""
        return a[7:].strip() if a.lower().startswith("bearer ") else ""
    @staticmethod
    def safe_next(n): return n if n.startswith("/") and not n.startswith("//") else "/cont"

    def do_HEAD(self): self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        p = url.path.rstrip("/") or "/"
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if p == "/sanatate": return self.send(200, "ok", "text/plain")
        if p == "/favicon.svg":
            return self.send(200, ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'><stop offset='0' stop-color='#2563EB'/><stop offset='1' stop-color='#0891B2'/></linearGradient></defs>"
                                   "<rect width='32' height='32' rx='8' fill='url(#g)'/><g transform='translate(4 4)' fill='none' stroke='#fff' stroke-width='2.2' stroke-linecap='round'><path d='M2.5 9a14 14 0 0 1 19 0'/><path d='M5.8 12.5a9.2 9.2 0 0 1 12.4 0'/><path d='M9.1 15.9a4.5 4.5 0 0 1 5.8 0'/><circle cx='12' cy='19.2' r='1.3' fill='#fff' stroke='none'/></g></svg>"), "image/svg+xml", cache=True)
        if p == "/captura.png":
            f = os.path.join(DATA, "captura.png")
            if os.path.isfile(f):
                with open(f, "rb") as fh: return self.send(200, fh.read(), "image/png", cache=True)
            return self.send(404, "", "text/plain")
        if p in ("/descarca", "/descarca/WiFiStabil.zip"):
            data = zip_bytes()
            if not data:
                with _db_lock, db() as c: u = session_user(c, self.cookie(), "web")
                return self.send(503, page("Descărcare", "<div class='page'><div class='wrap narrow'><div class='box'><h2>Revino în câteva minute</h2><p>Pregătim ultima versiune a aplicației.</p></div></div></div>", u))
            with _db_lock, db() as c:
                c.execute("INSERT INTO downloads(day,n) VALUES(?,1) ON CONFLICT(day) DO UPDATE SET n=n+1", (dt.date.today().isoformat(),))
            return self.send(200, data, "application/zip", {"Content-Disposition": "attachment; filename=\"WiFiStabil.zip\""})
        with _db_lock, db() as c:
            if p == "/api/cont":
                u = session_user(c, self.bearer(), "app")
                return self.json(200, account_json(u)) if u else self.json(401, {"eroare": "Sesiunea a expirat. Intră din nou în cont."})
            if p == "/api/versiune":
                info = exe_info() or {}
                return self.json(200, {"versiune": info.get("ver", ""), "descarcare": SITE + "/descarca"})
            u = session_user(c, self.cookie(), "web")
            if p == "/": return self.send(200, view_home(u))
            if p == "/premium": return self.redirect("/#preturi")
            if p in ("/termeni", "/confidentialitate"): return self.send(200, view_legal(p[1:], u))
            if p == "/cont/intrare": return self.redirect("/cont") if u else self.send(200, view_login(nxt=q.get("next", "")))
            if p == "/cont/nou": return self.redirect("/cont") if u else self.send(200, view_signup(nxt=q.get("next", "")))
            if p == "/cont/parola-uitata": return self.send(200, view_forgot())
            if p == "/cont/resetare": return self.send(200, view_reset(q.get("t", "")))
            if p == "/cont/iesire":
                if self.cookie(): c.execute("DELETE FROM sessions WHERE hash=?", (sha(self.cookie()),))
                return self.redirect("/", "%s=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax" % COOKIE)
            if p.startswith("/cont/cumpara/"):
                plan = p.rsplit("/", 1)[1]
                if plan not in PLANS: return self.redirect("/#preturi")
                if not u: return self.redirect("/cont/nou?next=" + quote(p))
                return self.send(200, view_buy(u, plan))
            if p.startswith("/cont") or p.startswith("/admin"):
                if not u: return self.redirect("/cont/intrare?next=" + quote(p))
                if p == "/cont": return self.send(200, view_account(c, u))
                m = re.fullmatch(r"/cont/comanda/(\d+)", p)
                if m:
                    o = c.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (int(m.group(1)), u["id"])).fetchone()
                    if o: return self.send(200, view_order(c, u, o, fresh=q.get("nou") == "1"))
                if p == "/admin" and u["is_admin"]: return self.send(200, view_admin(c, u, q.get("q", "").strip()[:80], q.get("m", "")[:200]))
            self.send(404, page("Negăsit · Wi-Fi Stabil", "<div class='page'><div class='wrap narrow'><div class='box'><h2>Pagina nu există</h2><p><a href='/'>Înapoi la prima pagină</a></p></div></div></div>", u))

    def do_POST(self):
        p = urlparse(self.path).path.rstrip("/")
        try:
            if p.startswith("/api/"): return self.api(p)
            f = self.form()
            with _db_lock, db() as c:
                if p == "/cont/intrare":
                    u, err = authenticate(c, f.get("email"), f.get("parola"), self.ip())
                    if not u: return self.send(429 if "15 minute" in err else 401, view_login(err, f.get("email", ""), f.get("next", "")))
                    tok = new_session(c, u["id"], "web")
                    return self.redirect(self.safe_next(f.get("next", "")), cookie_set(tok, SESSION_HOURS * 3600))
                if p == "/cont/nou":
                    email, name, pw = norm_email(f.get("email")), f.get("nume", "").strip(), f.get("parola", "")
                    err = ""
                    if blocked("su:" + self.ip()): err = "Prea multe conturi create de pe această adresă. Încearcă mai târziu."
                    elif not EMAIL_RE.match(email): err = "Adresa de e-mail nu pare corectă."
                    elif len(name) < 2: err = "Scrie numele tău sau al firmei."
                    elif len(pw) < 8: err = "Parola trebuie să aibă cel puțin 8 caractere."
                    elif f.get("termeni") != "1": err = "Trebuie să accepți termenii."
                    elif c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone(): err = "Există deja un cont cu acest e-mail. Intră în cont sau resetează parola."
                    if err: return self.send(400, view_signup(err, f, f.get("next", "")))
                    failed("su:" + self.ip())
                    u = create_user(c, email, name, pw)
                    log("cont nou: %s" % email)
                    tok = new_session(c, u["id"], "web")
                    return self.redirect(self.safe_next(f.get("next", "")), cookie_set(tok, SESSION_HOURS * 3600))
                if p == "/cont/parola-uitata":
                    email = norm_email(f.get("email"))
                    if blocked("rs:" + self.ip()): return self.send(429, view_forgot(err="Prea multe cereri. Încearcă peste 15 minute."))
                    failed("rs:" + self.ip())
                    u = c.execute("SELECT * FROM users WHERE email=? AND active=1", (email,)).fetchone()
                    if u and smtp_ok():
                        tok = secrets.token_urlsafe(32)
                        c.execute("INSERT INTO resets(hash,user_id,expires) VALUES(?,?,?)", (sha(tok), u["id"], now() + 3600))
                        link = SITE + "/cont/resetare?t=" + tok
                        mail_async(u["email"], "Resetarea parolei Wi-Fi Stabil", mail_html("Parolă nouă", "<p>Ai cerut o parolă nouă. Linkul e valabil o oră:</p><p><a href='%s'>%s</a></p><p>Dacă nu tu ai cerut, ignoră acest e-mail.</p>" % (e(link), e(link))),
                                   "Ai cerut o parola noua. Linkul e valabil o ora:\n%s" % link)
                    return self.send(200, view_forgot("Dacă există un cont cu acest e-mail, am trimis un link de resetare."))
                if p == "/cont/resetare":
                    r = c.execute("SELECT * FROM resets WHERE hash=?", (sha(f.get("t", "")),)).fetchone()
                    if not r or r["expires"] < now(): return self.send(400, view_reset("", "Linkul a expirat. Cere altul."))
                    if len(f.get("noua", "")) < 8: return self.send(400, view_reset(f.get("t", ""), "Parola trebuie să aibă cel puțin 8 caractere."))
                    c.execute("UPDATE users SET pw=? WHERE id=?", (hash_password(f["noua"]), r["user_id"]))
                    c.execute("DELETE FROM resets WHERE user_id=?", (r["user_id"],))
                    c.execute("DELETE FROM sessions WHERE user_id=?", (r["user_id"],))
                    return self.send(200, view_login("", "", "") .replace("<h2>Intră în cont</h2>", "<h2>Intră în cont</h2><div class='msg'>Parola a fost schimbată. Intră cu parola nouă.</div>"))
                u = session_user(c, self.cookie(), "web")
                if not u: return self.redirect("/cont/intrare")
                if not hmac.compare_digest(f.get("csrf", ""), csrf_for(self.cookie())):
                    return self.send(403, page("Sesiune expirată", "<div class='page'><div class='wrap narrow'><div class='box'><h2>Sesiunea a expirat</h2><p><a href='/cont'>Încearcă din nou</a></p></div></div></div>", u))
                return self.post_account(c, u, p, f)
        except ValueError:
            return self.send(413, "Prea mare", "text/plain")

    def post_account(self, c, u, p, f):
        if p == "/cont/comanda":
            plan = f.get("plan")
            if plan not in PLANS: return self.redirect("/cont")
            open_n = c.execute("SELECT COUNT(*) n FROM orders WHERE user_id=? AND status='asteptare'", (u["id"],)).fetchone()["n"]
            if open_n >= 5: return self.send(400, view_account(c, u, err="Ai deja 5 comenzi care așteaptă plata. Plătește sau scrie-ne ca să le anulăm."))
            c.execute("INSERT INTO orders(user_id,plan,amount,created) VALUES(?,?,?,?)", (u["id"], plan, price(plan), now()))
            o = c.execute("SELECT * FROM orders WHERE id=last_insert_rowid()").fetchone()
            pay = "".join("<tr><td style='color:#8a96b0;padding:4px 14px 4px 0'>%s</td><td><b>%s</b></td></tr>" % (e(k), e(v)) for k, v in payment_lines(o) if v)
            mail_async(u["email"], "Comanda %s — Premium Wi-Fi Stabil" % order_code(o["id"]),
                       mail_html("Comanda %s" % order_code(o["id"]), "<p>Mulțumim! Pentru Premium %s fă un transfer bancar cu datele:</p><table>%s</table>"
                                 "<p>Scrie <b>%s</b> la detaliile plății. Premium se activează după ce vedem plata și primești un e-mail.</p>" % (e(PLANS[plan]["nume"]), pay, order_code(o["id"]))),
                       "Comanda %s, Premium %s.\n%s\nScrie %s la detaliile platii." % (order_code(o["id"]), PLANS[plan]["nume"], "\n".join("%s: %s" % kv for kv in payment_lines(o) if kv[1]), order_code(o["id"])))
            admin_to = C("admin", "email")
            if admin_to:
                mail_async(admin_to, "Comandă nouă %s — %s, %s" % (order_code(o["id"]), u["email"], lei(o["amount"])),
                           mail_html("Comandă nouă %s" % order_code(o["id"]), "<p><b>%s</b> (%s)%s a comandat Premium %s, <b>%s</b>.</p><p>Când vezi plata în cont, confirm-o în <a href='%s/admin'>panoul de administrare</a>.</p>"
                                     % (e(u["name"]), e(u["email"]), (" · " + e(u["firm"]) + " " + e(u["cui"])) if u["firm"] else "", e(PLANS[plan]["nume"]), lei(o["amount"]), e(SITE))),
                           "Comanda noua %s: %s, Premium %s, %s.\n%s/admin" % (order_code(o["id"]), u["email"], PLANS[plan]["nume"], lei(o["amount"]), SITE))
            log("comanda %s: %s, %s" % (order_code(o["id"]), u["email"], plan))
            return self.redirect("/cont/comanda/%d?nou=1" % o["id"])
        if p == "/cont/date":
            c.execute("UPDATE users SET name=?, phone=?, firm=?, cui=? WHERE id=?", (f.get("nume", "").strip()[:120] or u["name"], f.get("telefon", "").strip()[:40],
                                                                               f.get("firma", "").strip()[:160], f.get("cui", "").strip()[:30], u["id"]))
            return self.send(200, view_account(c, c.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone(), "Datele au fost salvate."))
        if p == "/cont/parola":
            if not check_password(f.get("veche", ""), u["pw"]): return self.send(400, view_account(c, u, err="Parola actuală nu e corectă."))
            if len(f.get("noua", "")) < 8: return self.send(400, view_account(c, u, err="Parola nouă trebuie să aibă cel puțin 8 caractere."))
            c.execute("UPDATE users SET pw=? WHERE id=?", (hash_password(f["noua"]), u["id"]))
            c.execute("DELETE FROM sessions WHERE user_id=? AND hash<>?", (u["id"], sha(self.cookie())))
            return self.send(200, view_account(c, u, "Parola a fost schimbată. Te-am scos din cont pe celelalte dispozitive."))
        if not u["is_admin"]: return self.send(403, page("Interzis", "<div class='page'><div class='wrap narrow'><div class='box'><h2>Nu ai acces</h2></div></div></div>", u))
        m = re.fullmatch(r"/admin/comanda/(\d+)", p)
        if m:
            oid = int(m.group(1))
            if f.get("act") == "plata":
                until = confirm_order(c, oid, u["email"])
                return self.redirect("/admin?m=" + quote(("Comanda %s confirmată, Premium până la %s." % (order_code(oid), fmt(until))) if until else "Comanda nu mai așteaptă plata."))
            if f.get("act") == "anuleaza":
                c.execute("UPDATE orders SET status='anulata', paid_by=? WHERE id=? AND status='asteptare'", (u["email"], oid))
                return self.redirect("/admin?m=" + quote("Comanda %s anulată." % order_code(oid)))
        m = re.fullmatch(r"/admin/cont/(\d+)", p)
        if m:
            uid, act = int(m.group(1)), f.get("act")
            x = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not x: return self.redirect("/admin")
            if act in PLANS:
                until = add_premium(c, uid, PLANS[act]["zile"] * 86400)
                return self.redirect("/admin?m=" + quote("%s: Premium până la %s." % (x["email"], fmt(until))))
            if act == "stop": c.execute("UPDATE users SET premium_until=0 WHERE id=?", (uid,)); return self.redirect("/admin?m=" + quote("%s: Premium oprit." % x["email"]))
            if act in ("dezactiveaza", "activeaza") and uid != u["id"]:
                c.execute("UPDATE users SET active=? WHERE id=?", (1 if act == "activeaza" else 0, uid))
                if act == "dezactiveaza": c.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                return self.redirect("/admin?m=" + quote("%s: %s." % (x["email"], "activat" if act == "activeaza" else "dezactivat")))
        return self.redirect("/admin")

    # ---------------------------------------------------------- API pentru aplicatie
    def api(self, p):
        try: data = json.loads(self.body().decode("utf-8") or "{}")
        except ValueError as ex:
            if "prea mare" in str(ex): raise
            return self.json(400, {"eroare": "JSON invalid"})
        if not isinstance(data, dict): return self.json(400, {"eroare": "JSON invalid"})
        with _db_lock, db() as c:
            if p == "/api/login":
                u, err = authenticate(c, data.get("email"), data.get("parola"), self.ip())
                if not u: return self.json(429 if "15 minute" in err else 401, {"eroare": err})
                out = account_json(u); out["token"] = new_session(c, u["id"], "app", data.get("dispozitiv"))
                log("intrare din aplicatie: %s (%s)" % (u["email"], str(data.get("dispozitiv") or "")[:40]))
                return self.json(200, out)
            if p == "/api/iesire":
                c.execute("DELETE FROM sessions WHERE hash=? AND kind='app'", (sha(self.bearer()),))
                return self.json(200, {"ok": True})
        return self.json(404, {"eroare": "Necunoscut"})

def serve():
    init_db()
    port = int(C("server", "port", "8090") or 8090)
    srv = ThreadingHTTPServer((C("server", "ascultare", "127.0.0.1"), port), H)
    srv.daemon_threads = True
    log("Wi-Fi Stabil %s pe portul %d (%s)" % (VERSION, port, SITE))
    srv.serve_forever()

# ------------------------------------------------------------------ comenzi
def main(argv):
    cmd = argv[1] if len(argv) > 1 else "serve"
    if cmd == "serve": return serve()
    init_db()
    with _db_lock, db() as c:
        if cmd == "admin-nou" and len(argv) >= 3:
            pw = secrets.token_urlsafe(10)
            u = c.execute("SELECT * FROM users WHERE email=?", (norm_email(argv[2]),)).fetchone()
            if u:
                c.execute("UPDATE users SET is_admin=1, active=1, pw=? WHERE id=?", (hash_password(pw), u["id"]))
            else:
                create_user(c, argv[2], argv[3] if len(argv) > 3 else "Administrator", pw, admin=True)
            print("Cont administrator: %s\nParola: %s" % (norm_email(argv[2]), pw)); return 0
        if cmd == "parola" and len(argv) >= 3:
            pw = argv[3] if len(argv) > 3 else secrets.token_urlsafe(10)
            r = c.execute("UPDATE users SET pw=? WHERE email=?", (hash_password(pw), norm_email(argv[2])))
            if not r.rowcount: print("Nu există contul", argv[2]); return 1
            c.execute("DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE email=?)", (norm_email(argv[2]),))
            print("Parola nouă pentru %s: %s" % (norm_email(argv[2]), pw)); return 0
        if cmd == "premium" and len(argv) >= 4:
            u = c.execute("SELECT * FROM users WHERE email=?", (norm_email(argv[2]),)).fetchone()
            if not u: print("Nu există contul", argv[2]); return 1
            until = add_premium(c, u["id"], float(argv[3].replace(",", ".")) * 86400)
            print("%s: Premium până la %s" % (u["email"], fmt(until))); return 0
        if cmd == "cont-nou" and len(argv) >= 4:
            create_user(c, argv[2], argv[3], argv[4] if len(argv) > 4 else secrets.token_urlsafe(10)); print("Creat"); return 0
    if cmd == "test-email":
        to = argv[2] if len(argv) > 2 else C("admin", "email")
        ok = send_email(to, "Test Wi-Fi Stabil", mail_html("E-mailul funcționează", "<p>Serverul Wi-Fi Stabil poate trimite e-mailuri.</p>"), "Serverul Wi-Fi Stabil poate trimite e-mailuri.")
        print("Trimis către %s" % to if ok else "Nu am putut trimite (vezi setările SMTP)"); return 0 if ok else 1
    print(__doc__ or "", "Folosire: wifi.py serve | admin-nou EMAIL NUME | parola EMAIL [PAROLA] | premium EMAIL ZILE | test-email [ADRESA]")
    return 1

if __name__ == "__main__":
    sys.exit(main(sys.argv) or 0)
