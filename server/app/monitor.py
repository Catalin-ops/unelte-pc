#!/usr/bin/env python3
# Sanatate PC - server de monitorizare si conturi (Dsecure / DigitalSecureIt)
# Mai multe firme pe acelasi server: proprietarul (Dsecure) genereaza coduri de acces dupa plata,
# firma se inregistreaza singura cu codul, administratorul firmei adauga tehnicieni si institutii,
# tehnicienii adauga institutii si calculatoare (fara sa poata sterge).
# Doar biblioteca standard Python 3: nu are nevoie de pachete instalate cu pip.
#
#   python3 monitor.py serve                 porneste serverul web (in spatele lui Caddy)
#   python3 monitor.py raport [--fara-email] trimite acum rapoartele zilnice
#   python3 monitor.py raport-programat      din timer-ul systemd (la 10 minute)
#   python3 monitor.py parola [email]        schimba parola unui cont (implicit proprietarul)
#   python3 monitor.py cod [luni] [tehnicieni] [pc-uri]   genereaza un cod de acces
#   python3 monitor.py test-email            trimite un e-mail de test
import base64, calendar, configparser, datetime as dt, hashlib, hmac, html, json, os, secrets, smtplib, sqlite3, sys, threading, time
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, quote

VERSION = "3.0"
CONFIG_FILE = os.environ.get("SPC_CONFIG", "/etc/sanatate-monitor/config.ini")
MAX_BODY = 1024 * 1024
MAX_AUDIT = 4 * 1024 * 1024
LEVEL_TXT = {2: "Problemă", 1: "Atenție", 0: "Bun", -1: "Info"}
FREQ = {"zilnic": "Zilnic", "saptamanal": "Săptămânal (luni)", "lunar": "Lunar (pe 1)", "niciodata": "Nu trimite"}
MONTHS = (1, 3, 6, 12)
TOKEN_DAYS = 90

# ------------------------------------------------------------------ configurare
cfg = configparser.ConfigParser(interpolation=None)
def load_config():
    cfg.read(CONFIG_FILE, encoding="utf-8")
    for s in ("server", "smtp", "raport"):
        if not cfg.has_section(s): cfg.add_section(s)
load_config()
def C(sec, key, default=""): return cfg.get(sec, key, fallback=default)
def save_config():
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: cfg.write(f)
    os.chmod(tmp, 0o600); os.replace(tmp, CONFIG_FILE)

DATA_DIR = C("server", "date", "/var/lib/sanatate-monitor")
DB_FILE = os.path.join(DATA_DIR, "monitor.db")
SECRET = C("server", "secret", "").encode() or secrets.token_bytes(32)

def now(): return int(time.time())
def today(): return dt.date.today().isoformat()
def local(ts): return dt.datetime.fromtimestamp(ts) if ts else None
def fmt_time(ts):
    if not ts: return "niciodată"
    d = local(ts); t = dt.date.today()
    if d.date() == t: return "azi, " + d.strftime("%H:%M")
    if d.date() == t - dt.timedelta(days=1): return "ieri, " + d.strftime("%H:%M")
    return d.strftime("%d.%m.%Y %H:%M")
def fmt_date(iso):
    try: return dt.date.fromisoformat(iso).strftime("%d.%m.%Y")
    except Exception: return iso or ""
def days_left(iso):
    try: return (dt.date.fromisoformat(iso) - dt.date.today()).days
    except Exception: return None
def add_months(d, n):
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))
def offline_hours(): return int(C("raport", "ore_offline", "26") or 26)
def to_int(v, d=0):
    try: return int(v)
    except Exception: return d
def valid_date(v):
    v = (v or "").strip()[:10]
    try: dt.date.fromisoformat(v); return v
    except Exception: return ""
def months_txt(n): return "1 lună" if n == 1 else "%d luni" % n

# ------------------------------------------------------------------ baza de date
_db_lock = threading.RLock()
def db():
    c = sqlite3.connect(DB_FILE, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c

SCHEMA = """
CREATE TABLE IF NOT EXISTS firms(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, plan_until TEXT DEFAULT '', max_techs INTEGER DEFAULT 0, max_pcs INTEGER DEFAULT 0,
  active INTEGER DEFAULT 1, notes TEXT DEFAULT '', created INTEGER);
CREATE TABLE IF NOT EXISTS codes(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, months INTEGER NOT NULL, max_techs INTEGER DEFAULT 0, max_pcs INTEGER DEFAULT 0,
  note TEXT DEFAULT '', created INTEGER, used_at INTEGER, firm_id INTEGER REFERENCES firms(id) ON DELETE SET NULL);
CREATE TABLE IF NOT EXISTS orgs(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, key TEXT UNIQUE NOT NULL, contact TEXT DEFAULT '',
  max_pcs INTEGER DEFAULT 10, expires TEXT DEFAULT '', active INTEGER DEFAULT 1, report_contact INTEGER DEFAULT 0,
  notes TEXT DEFAULT '', created INTEGER);
CREATE TABLE IF NOT EXISTS machines(
  id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, machine_id TEXT NOT NULL,
  machine TEXT, label TEXT, model TEXT, os TEXT, laptop INTEGER, app TEXT,
  first_seen INTEGER, last_seen INTEGER, score INTEGER, level INTEGER, verdict TEXT, last_report INTEGER,
  UNIQUE(org_id, machine_id));
CREATE TABLE IF NOT EXISTS reports(
  id INTEGER PRIMARY KEY, machine_id INTEGER NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
  received INTEGER, score INTEGER, level INTEGER, payload TEXT);
CREATE INDEX IF NOT EXISTS reports_m ON reports(machine_id, received);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY, machine_id INTEGER NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
  reason TEXT, text TEXT, created INTEGER, emailed INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS alerts_m ON alerts(machine_id, reason, created);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL COLLATE NOCASE, name TEXT NOT NULL, pw TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'tehnician', active INTEGER DEFAULT 1, lic_until TEXT DEFAULT '', notify INTEGER DEFAULT 1,
  created INTEGER, last_login INTEGER);
CREATE TABLE IF NOT EXISTS tokens(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, hash TEXT UNIQUE NOT NULL,
  device TEXT, created INTEGER, last_used INTEGER, expires INTEGER);
CREATE TABLE IF NOT EXISTS org_users(
  org_id INTEGER NOT NULL REFERENCES orgs(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  PRIMARY KEY(org_id, user_id));
CREATE TABLE IF NOT EXISTS audits(
  id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, org_id INTEGER REFERENCES orgs(id) ON DELETE SET NULL,
  machine_id TEXT, machine TEXT, label TEXT, client TEXT, model TEXT, os TEXT, laptop INTEGER,
  score INTEGER, level INTEGER, verdict TEXT, payload TEXT, created INTEGER);
CREATE INDEX IF NOT EXISTS audits_o ON audits(org_id, created);
CREATE INDEX IF NOT EXISTS audits_u ON audits(user_id, created);
CREATE INDEX IF NOT EXISTS audits_m ON audits(machine_id, created);
"""
MIGRATIONS = [
    ("orgs", "freq", "TEXT DEFAULT 'zilnic'"),
    ("orgs", "contract_start", "TEXT DEFAULT ''"),
    ("orgs", "last_sent", "TEXT DEFAULT ''"),
    ("orgs", "expiry_warned", "TEXT DEFAULT ''"),
    ("orgs", "firm_id", "INTEGER REFERENCES firms(id) ON DELETE CASCADE"),
    ("orgs", "created_by", "INTEGER"),
    ("alerts", "ack_by", "INTEGER"),
    ("alerts", "ack_at", "INTEGER"),
    ("alerts", "level", "INTEGER DEFAULT 2"),
    ("users", "firm_id", "INTEGER REFERENCES firms(id) ON DELETE CASCADE"),
    ("users", "owner", "INTEGER DEFAULT 0"),
    ("audits", "firm_id", "INTEGER"),
]
def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as c:
        c.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:
            cols = [r[1] for r in c.execute("PRAGMA table_info(%s)" % table)]
            if col not in cols: c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl))
        c.execute("CREATE INDEX IF NOT EXISTS alerts_open ON alerts(ack_at, created)")
        c.execute("CREATE INDEX IF NOT EXISTS orgs_f ON orgs(firm_id)")
        # din versiunea 2: tot ce exista devine firma proprietarului (Dsecure), fara limite
        if c.execute("SELECT COUNT(*) FROM users WHERE firm_id IS NULL").fetchone()[0] or c.execute("SELECT COUNT(*) FROM orgs WHERE firm_id IS NULL").fetchone()[0]:
            f = c.execute("SELECT id FROM firms ORDER BY id LIMIT 1").fetchone()
            fid = f["id"] if f else c.execute("INSERT INTO firms(name, created) VALUES('Dsecure', ?)", (now(),)).lastrowid
            c.execute("UPDATE users SET owner=1 WHERE firm_id IS NULL AND role='admin'")
            c.execute("UPDATE users SET firm_id=? WHERE firm_id IS NULL", (fid,))
            c.execute("UPDATE orgs SET firm_id=? WHERE firm_id IS NULL", (fid,))
        c.execute("UPDATE audits SET firm_id=(SELECT firm_id FROM users WHERE users.id=audits.user_id) WHERE firm_id IS NULL AND user_id IS NOT NULL")

# ------------------------------------------------------------------ parole, sesiuni, conturi
def hash_password(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()
def check_password(pw, stored):
    try:
        _, s, h = stored.split("$")
        return hmac.compare_digest(hash_password(pw, base64.b64decode(s)).split("$")[2], h)
    except Exception: return False
def sign(v): return hmac.new(SECRET, v.encode(), hashlib.sha256).hexdigest()
def pw_tag(u): return sign("pw:" + u["pw"])[:10]   # sesiunile vechi cad cand se schimba parola
def make_session(u):
    v = "%d.%d.%s.%s" % (u["id"], now() + 12 * 3600, secrets.token_hex(6), pw_tag(u))
    return v + "." + sign(v)
def session_user(c, tok):
    try:
        uid, exp, nonce, tag, s = tok.split(".")
        if not hmac.compare_digest(sign("%s.%s.%s.%s" % (uid, exp, nonce, tag)), s) or int(exp) <= now(): return None
        u = c.execute("SELECT * FROM users WHERE id=? AND active=1", (int(uid),)).fetchone()
        return u if u and hmac.compare_digest(pw_tag(u), tag) else None
    except Exception: return None
def csrf_for(tok): return sign("csrf:" + tok)[:32]
def cookie_for(u): return "spc=%s; Max-Age=43200; Path=/; HttpOnly; Secure; SameSite=Lax" % make_session(u)

def firm_of(c, u): return c.execute("SELECT * FROM firms WHERE id=?", (u["firm_id"],)).fetchone()
def firm_ok(f): return bool(f and f["active"] and (not f["plan_until"] or f["plan_until"] >= today()))
def firm_plan_text(f):
    if not f: return ""
    if not f["active"]: return "firmă dezactivată"
    if not f["plan_until"]: return "abonament fără limită"
    d = days_left(f["plan_until"])
    return ("abonament expirat pe " if d is not None and d < 0 else "abonament până la ") + fmt_date(f["plan_until"])
def lic_ok(c, u): return bool(u and u["active"] and (u["owner"] or firm_ok(firm_of(c, u))))
def is_admin(u): return bool(u) and (u["role"] == "admin" or u["owner"])
def is_owner(u): return bool(u) and bool(u["owner"])
def can_org(c, u, oid):
    o = c.execute("SELECT firm_id FROM orgs WHERE id=?", (oid,)).fetchone()
    return bool(o) and o["firm_id"] == u["firm_id"]
def firm_orgs(c, u, active_only=False):
    return c.execute("SELECT * FROM orgs WHERE firm_id=?%s ORDER BY name COLLATE NOCASE" % (" AND active=1" if active_only else ""), (u["firm_id"],)).fetchall()
def org_filter(u, col="o.firm_id"): return "%s=%d" % (col, int(u["firm_id"]))
def firm_counts(c, fid):
    return (c.execute("SELECT COUNT(*) FROM users WHERE firm_id=? AND role='tehnician' AND active=1", (fid,)).fetchone()[0],
            c.execute("SELECT COUNT(*) FROM machines m JOIN orgs o ON o.id=m.org_id WHERE o.firm_id=?", (fid,)).fetchone()[0])

def create_user(c, email, name, pw, role="tehnician", firm_id=None, owner=0):
    email = (email or "").strip().lower()[:200]
    if "@" not in email or "." not in email.split("@")[-1]: raise ValueError("Adresa de e-mail nu e validă.")
    if len(pw or "") < 10: raise ValueError("Parola trebuie să aibă cel puțin 10 caractere.")
    if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone(): raise ValueError("Există deja un cont cu acest e-mail.")
    cur = c.execute("INSERT INTO users(email, name, pw, role, firm_id, owner, created) VALUES(?,?,?,?,?,?,?)",
                    (email, (name or email.split("@")[0]).strip()[:120], hash_password(pw), "admin" if role == "admin" else "tehnician", firm_id, 1 if owner else 0, now()))
    return cur.lastrowid

def new_code():
    a = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "DSEC-" + "".join(secrets.choice(a) for _ in range(4)) + "-" + "".join(secrets.choice(a) for _ in range(4))
def create_code(c, months, max_techs, max_pcs, note=""):
    code = new_code()
    c.execute("INSERT INTO codes(code, months, max_techs, max_pcs, note, created) VALUES(?,?,?,?,?,?)",
              (code, max(1, months), max(0, max_techs), max(0, max_pcs), (note or "")[:200], now()))
    return code
def find_code(c, code):
    code = (code or "").strip().upper().replace(" ", "")
    if code and not code.startswith("DSEC-") and len(code) == 8: code = "DSEC-%s-%s" % (code[:4], code[4:])
    return c.execute("SELECT * FROM codes WHERE code=?", (code,)).fetchone()
def apply_code(c, code_row, firm_row):
    """Prelungeste abonamentul firmei cu lunile din cod; limitele (tehnicieni, PC-uri) devin cele mai mari dintre ele (0 = nelimitat)."""
    base = dt.date.today()
    if firm_row["plan_until"] and firm_row["plan_until"] > today(): base = dt.date.fromisoformat(firm_row["plan_until"])
    until = add_months(base, code_row["months"]).isoformat()
    fresh = not firm_row["plan_until"]
    def lim(old, new):
        if new == 0: return 0
        if fresh: return new
        return 0 if old == 0 else max(old, new)
    c.execute("UPDATE firms SET plan_until=?, max_techs=?, max_pcs=?, active=1 WHERE id=?",
              (until, lim(firm_row["max_techs"], code_row["max_techs"]), lim(firm_row["max_pcs"], code_row["max_pcs"]), firm_row["id"]))
    c.execute("UPDATE codes SET used_at=?, firm_id=? WHERE id=?", (now(), firm_row["id"], code_row["id"]))
    return until

_fails = {}
def blocked(k):
    t, n = _fails.get(k, (0, 0))
    return n >= 5 and now() - t < 900
def failed(k):
    t, n = _fails.get(k, (0, 0))
    _fails[k] = (now(), (n + 1) if now() - t < 900 else 1)

def authenticate(c, email, pw, ip):
    """(user, eroare). La primul cont: e-mailul + parola veche a panoului creeaza proprietarul."""
    email = (email or "").strip().lower()
    if blocked(ip) or blocked("e:" + email): return None, "Prea multe încercări. Așteaptă 15 minute."
    u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if u and check_password(pw or "", u["pw"]):
        if not u["active"]: return None, "Contul este dezactivat. Vorbește cu administratorul firmei."
        _fails.pop(ip, None); _fails.pop("e:" + email, None)
        c.execute("UPDATE users SET last_login=? WHERE id=?", (now(), u["id"]))
        return u, None
    if not u and c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0 and "@" in email:
        load_config()
        if check_password(pw or "", C("server", "parola_admin")):
            f = c.execute("SELECT id FROM firms ORDER BY id LIMIT 1").fetchone()
            fid = f["id"] if f else c.execute("INSERT INTO firms(name, created) VALUES('Dsecure', ?)", (now(),)).lastrowid
            c.execute("UPDATE orgs SET firm_id=? WHERE firm_id IS NULL", (fid,))
            c.execute("INSERT INTO users(email, name, pw, role, firm_id, owner, created, last_login) VALUES(?,?,?,?,?,?,?,?)",
                      (email, "Administrator", C("server", "parola_admin"), "admin", fid, 1, now(), now()))
            return c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone(), None
    failed(ip); failed("e:" + email)
    return None, "E-mail sau parolă greșită."

def new_token(c, u, device):
    tok = secrets.token_urlsafe(32)
    c.execute("INSERT INTO tokens(user_id, hash, device, created, last_used, expires) VALUES(?,?,?,?,?,?)",
              (u["id"], hashlib.sha256(tok.encode()).hexdigest(), (device or "")[:120], now(), now(), now() + TOKEN_DAYS * 86400))
    return tok
def token_user(c, tok):
    if not tok: return None
    r = c.execute("SELECT u.*, t.id AS tid FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.hash=? AND t.expires>? AND u.active=1",
                  (hashlib.sha256(tok.encode()).hexdigest(), now())).fetchone()
    if r: c.execute("UPDATE tokens SET last_used=?, expires=? WHERE id=?", (now(), now() + TOKEN_DAYS * 86400, r["tid"]))
    return r

# ------------------------------------------------------------------ institutii si licente
def create_org(c, u, name, months, contact="", freq="zilnic", report=False):
    name = (name or "").strip()[:120]
    if not name: raise ValueError("Scrie numele instituției.")
    if any(r["name"].strip().casefold() == name.casefold() for r in c.execute("SELECT name FROM orgs WHERE firm_id=?", (u["firm_id"],))):
        raise ValueError("Există deja o instituție cu numele „%s”." % name)
    key = secrets.token_urlsafe(9).replace("-", "x").replace("_", "y").upper()
    oid = c.execute("INSERT INTO orgs(name, key, contact, max_pcs, expires, contract_start, freq, report_contact, firm_id, created_by, created) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (name, key, (contact or "").strip()[:200], 0, "", today(), freq if freq in FREQ else "zilnic", 1 if report and contact else 0, u["firm_id"], u["id"], now())).lastrowid
    note = grant_license(c, u, oid, months)
    return oid, note

def grant_license(c, u, oid, months):
    """Acorda / prelungeste licenta institutiei cu N luni (cel mult pana la sfarsitul abonamentului firmei)."""
    months = months if months in MONTHS else 12
    o = c.execute("SELECT * FROM orgs WHERE id=?", (oid,)).fetchone()
    base = dt.date.today()
    if o["expires"] and o["expires"] > today(): base = dt.date.fromisoformat(o["expires"])
    until = add_months(base, months)
    f = firm_of(c, u); note = ""
    if f and f["plan_until"] and until.isoformat() > f["plan_until"]:
        until = dt.date.fromisoformat(f["plan_until"])
        note = " (limitat la abonamentul firmei, %s)" % fmt_date(f["plan_until"])
    c.execute("UPDATE orgs SET expires=?, active=1 WHERE id=?", (until.isoformat(), oid))
    return "Licență până la %s%s." % (fmt_date(until.isoformat()), note)

# ------------------------------------------------------------------ e-mail
def send_email(to, subject, html_body, text_body):
    load_config()  # datele SMTP pot fi schimbate din consola (sanatate-monitor smtp)
    host = C("smtp", "server")
    if isinstance(to, (list, tuple)): to = ", ".join(sorted(set(t for t in to if t)))
    if not host or not to: return "SMTP neconfigurat sau fără destinatar"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = C("smtp", "de_la") or C("smtp", "utilizator")
    msg["To"] = to
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    port = int(C("smtp", "port", "587") or 587)
    try:
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            s = smtplib.SMTP(host, port, timeout=30); s.starttls()
        if C("smtp", "utilizator"): s.login(C("smtp", "utilizator"), C("smtp", "parola"))
        s.send_message(msg); s.quit()
        return None
    except Exception as ex:
        return str(ex)

def firm_recipients(c, fid, admins_only=False):
    q = "SELECT email FROM users WHERE firm_id=? AND active=1 AND notify=1" + (" AND (role='admin' OR owner=1)" if admins_only else "")
    to = [r["email"] for r in c.execute(q, (fid,))]
    if c.execute("SELECT 1 FROM users WHERE firm_id=? AND owner=1", (fid,)).fetchone() and C("raport", "catre"): to.append(C("raport", "catre"))
    return sorted(set(t for t in to if t))

# ------------------------------------------------------------------ primirea rapoartelor de la agenti
def org_by_key(c, key):
    o = c.execute("SELECT o.*, f.active AS f_active, f.plan_until AS f_until FROM orgs o LEFT JOIN firms f ON f.id=o.firm_id WHERE o.key=?", (key,)).fetchone()
    if not o or not o["active"]: return None, "Codul instituției nu e valid sau instituția e dezactivată."
    if o["f_active"] == 0 or (o["f_until"] and o["f_until"] < today()): return None, "Abonamentul firmei care administrează această instituție a expirat."
    if o["expires"] and o["expires"] < today(): return None, "Licența de monitorizare a instituției a expirat."
    return o, None

def clean_str(v, n=300): return str(v if v is not None else "")[:n]

def ingest(key, data):
    if not isinstance(data, dict) or not data.get("machine_id"): return 400, "Date incomplete."
    with _db_lock, db() as c:
        o, err = org_by_key(c, key)
        if not o: return 403, err
        mid = clean_str(data["machine_id"], 120)
        m = c.execute("SELECT * FROM machines WHERE org_id=? AND machine_id=?", (o["id"], mid)).fetchone()
        if not m:
            f = c.execute("SELECT * FROM firms WHERE id=?", (o["firm_id"],)).fetchone()
            if f and f["max_pcs"]:
                used = firm_counts(c, f["id"])[1]
                if used >= f["max_pcs"]: return 403, "Firma a atins numărul de calculatoare monitorizate din abonament (%d)." % f["max_pcs"]
            if o["max_pcs"] and c.execute("SELECT COUNT(*) FROM machines WHERE org_id=?", (o["id"],)).fetchone()[0] >= o["max_pcs"]:
                return 403, "Instituția a atins numărul de calculatoare permis (%d)." % o["max_pcs"]
            c.execute("INSERT INTO machines(org_id, machine_id, first_seen) VALUES(?,?,?)", (o["id"], mid, now()))
            m = c.execute("SELECT * FROM machines WHERE org_id=? AND machine_id=?", (o["id"], mid)).fetchone()
        prev = c.execute("SELECT payload FROM reports WHERE machine_id=? ORDER BY received DESC LIMIT 1", (m["id"],)).fetchone()
        score = to_int(data.get("score")); level = to_int(data.get("level"), -1) if data.get("level") is not None else -1
        payload = json.dumps(data, ensure_ascii=False)
        c.execute("INSERT INTO reports(machine_id, received, score, level, payload) VALUES(?,?,?,?,?)", (m["id"], now(), score, level, payload))
        c.execute("""UPDATE machines SET machine=?, label=?, model=?, os=?, laptop=?, app=?, last_seen=?, score=?, level=?, verdict=? WHERE id=?""",
                  (clean_str(data.get("machine"), 80), clean_str(data.get("label"), 80), clean_str(data.get("model"), 160), clean_str(data.get("os"), 200),
                   1 if data.get("laptop") else 0, clean_str(data.get("app"), 20), now(), score, level, clean_str(data.get("verdict"), 200), m["id"]))
        c.execute("UPDATE alerts SET ack_at=?, ack_by=NULL WHERE machine_id=? AND reason='offline' AND ack_at IS NULL", (now(), m["id"]))
        name = data.get("label") or data.get("machine") or mid
        fresh = add_alerts(c, m["id"], find_alerts(json.loads(prev["payload"]) if prev else None, data))
        to = firm_recipients(c, o["firm_id"])
    if fresh and C("raport", "alerte", "da") == "da":
        threading.Thread(target=email_alert, args=(to, o["name"], name, fresh), daemon=True).start()
    return 200, "ok"

def add_alerts(c, machine_row_id, alerts):
    fresh = []
    for reason, text in alerts:
        if c.execute("SELECT 1 FROM alerts WHERE machine_id=? AND reason=? AND (ack_at IS NULL OR created>?)",
                     (machine_row_id, reason, now() - 86400)).fetchone(): continue
        c.execute("INSERT INTO alerts(machine_id, reason, text, created) VALUES(?,?,?,?)", (machine_row_id, reason, text, now()))
        fresh.append(text)
    return fresh

def find_alerts(prev, cur):
    out = []
    prev_l = {p.get("id"): p.get("l") for p in (prev or {}).get("parts", []) if isinstance(p, dict)}
    for p in cur.get("parts", []):
        if not isinstance(p, dict): continue
        if p.get("l") == 2 and prev_l.get(p.get("id")) != 2:
            note = (p.get("notes") or [""])[0] if isinstance(p.get("notes"), list) and p.get("notes") else p.get("sum", "")
            out.append(("part:" + clean_str(p.get("id"), 60), "%s: %s%s" % (clean_str(p.get("name"), 80), clean_str(p.get("st"), 60), (" — " + clean_str(note, 200)) if note else "")))
    day = cur.get("day") or {}
    if day.get("bsod"): out.append(("bsod", "%d ecran(e) albastru(e) în ultimele 24 de ore" % to_int(day["bsod"])))
    if day.get("disk_bad"): out.append(("disk_bad", "Sectoare defecte raportate de disc în ultimele 24 de ore (%d)" % to_int(day["disk_bad"])))
    if day.get("whea"): out.append(("whea", "Erori hardware grave (WHEA) în ultimele 24 de ore (%d)" % to_int(day["whea"])))
    if day.get("ntfs"): out.append(("ntfs", "Sistem de fișiere corupt (NTFS) în ultimele 24 de ore"))
    return out

def check_offline():
    """Alerta rosie pentru calculatoarele care nu au mai raportat (rulata din timer)."""
    limit = now() - offline_hours() * 3600
    sends = []
    with _db_lock, db() as c:
        rows = c.execute("""SELECT m.*, o.name AS org, o.firm_id FROM machines m JOIN orgs o ON o.id=m.org_id LEFT JOIN firms f ON f.id=o.firm_id
                            WHERE o.active=1 AND (o.expires='' OR o.expires>=?) AND (f.id IS NULL OR f.active=1) AND m.last_seen IS NOT NULL AND m.last_seen<?""", (today(), limit)).fetchall()
        for m in rows:
            fresh = add_alerts(c, m["id"], [("offline", "Nu a mai raportat din %s" % fmt_time(m["last_seen"]))])
            if fresh: sends.append((firm_recipients(c, m["firm_id"]), m["org"], m["label"] or m["machine"], fresh))
    if C("raport", "alerte", "da") == "da":
        for s in sends: email_alert(*s)

def email_alert(to, org, pc, lines):
    base = C("server", "adresa")
    text = "ALERTĂ — %s, %s\n\n%s\n\n%s" % (org, pc, "\n".join("- " + l for l in lines), base)
    body = page_mail("🔴 Alertă: %s" % pc, "<p style='color:#8e948d;margin:0 0 12px'>%s</p><ul>%s</ul><p><a href='%s/alerte' style='color:#d6f27a'>Deschide alertele</a></p>" % (
        e(org), "".join("<li>%s</li>" % e(l) for l in lines), e(base)))
    err = send_email(to, "🔴 Alertă: %s — %s" % (pc, org), body, text)
    if err: log("alerta nu a fost trimisa: " + err)

def log(msg): print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)
def e(v): return html.escape(str(v if v is not None else ""), quote=True)

# ------------------------------------------------------------------ auditurile tehnicienilor (API)
def store_audit(c, u, data):
    p = data.get("payload")
    if not isinstance(p, dict) or not p.get("machine_id"): return 400, {"eroare": "Date incomplete."}
    oid = to_int(data.get("org_id")) or None
    if oid and not can_org(c, u, oid): return 403, {"eroare": "Instituția nu există în firma ta."}
    level = to_int(p.get("level"), -1) if p.get("level") is not None else -1
    cur = c.execute("""INSERT INTO audits(user_id, org_id, firm_id, machine_id, machine, label, client, model, os, laptop, score, level, verdict, payload, created)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (u["id"], oid, u["firm_id"], clean_str(p.get("machine_id"), 120), clean_str(p.get("machine"), 80), clean_str(data.get("label") or p.get("label"), 80),
                     clean_str(data.get("client"), 160), clean_str(p.get("model"), 160), clean_str(p.get("os"), 200), 1 if p.get("laptop") else 0,
                     to_int(p.get("score")), level, clean_str(p.get("verdict"), 200), json.dumps(p, ensure_ascii=False), to_int(data.get("time")) or now()))
    return 200, {"id": cur.lastrowid, "url": C("server", "adresa") + "/audit/%d" % cur.lastrowid}

def account_json(c, u):
    f = firm_of(c, u)
    return {"user": {"name": u["name"], "email": u["email"], "role": "admin" if is_admin(u) else "tehnician"},
            "firm": {"name": f["name"] if f else "", "until": f["plan_until"] if f else ""},
            "license": {"ok": lic_ok(c, u), "until": f["plan_until"] if f else "", "text": firm_plan_text(f) if not u["owner"] else "proprietar"},
            "orgs": [{"id": o["id"], "name": o["name"], "monitor": bool(o["active"] and (not o["expires"] or o["expires"] >= today())), "until": o["expires"]}
                     for o in firm_orgs(c, u, active_only=True)],
            "months": list(MONTHS), "server": C("server", "adresa"), "time": now()}

# ------------------------------------------------------------------ pagini
CSS = """
:root{color-scheme:dark;--bg:#08090a;--s1:#111313;--s2:#1b1e1d;--ln:#272b29;--ink:#eef0ea;--mut:#8e948d;--lime:#d6f27a;--ok:#7fd39b;--amb:#f0c93e;--red:#f0555c}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 "Segoe UI",system-ui,sans-serif}
a{color:var(--ink)}header{display:flex;gap:10px 16px;align-items:center;flex-wrap:wrap;padding:14px max(4vw,16px);border-bottom:1px solid var(--ln)}
header b{font-weight:600}header nav{display:flex;gap:6px 16px;margin-left:auto;flex-wrap:wrap;align-items:center}header nav a{color:var(--mut);text-decoration:none}header nav a:hover,header nav a.on{color:var(--ink)}
main{padding:24px max(4vw,16px);max-width:1280px;margin:0 auto}h1{font-size:30px;font-weight:500;margin:0 0 6px;line-height:1.1}h2{font-size:20px;font-weight:500;margin:28px 0 10px}
.mut{color:var(--mut)}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:12px;margin-top:18px}
.top{display:flex;gap:12px;align-items:center;flex-wrap:wrap;justify-content:space-between}
.card{background:var(--s1);border:1px solid var(--ln);border-radius:16px;padding:16px;text-decoration:none;display:block;position:relative}.card:hover{border-color:#3a3f3c}
.card.red{border-color:rgba(240,85,92,.7);box-shadow:0 0 0 1px rgba(240,85,92,.25) inset}
.card.add{border-style:dashed;display:flex;align-items:center;justify-content:center;min-height:120px;color:var(--lime);font-size:18px}
.card h3{margin:0 0 8px;font-size:18px;font-weight:500;padding-right:52px}.stats{display:flex;gap:14px;flex-wrap:wrap;font-size:14px}
.badge{position:absolute;top:12px;right:12px;min-width:30px;height:30px;padding:0 9px;border-radius:15px;background:var(--red);color:#fff;font-weight:700;display:flex;align-items:center;justify-content:center;font-size:14px}
.nbadge{display:inline-block;min-width:20px;padding:0 6px;border-radius:10px;background:var(--red);color:#fff;font-size:12px;font-weight:700;text-align:center;margin-left:4px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;background:#5f6862}.l0{background:var(--ok)}.l1{background:var(--amb)}.l2{background:var(--red)}.off{background:#5f6862;outline:2px solid var(--red)}
.chip{display:inline-block;font-size:13px;padding:2px 10px;border-radius:20px;border:1px solid var(--ln);color:var(--mut);white-space:nowrap}
.c0{color:var(--ok)}.c1{color:var(--amb);border-color:rgba(240,201,62,.4)}.c2{color:var(--red);border-color:rgba(240,85,92,.45)}
table{width:100%;border-collapse:collapse;font-size:15px}th,td{text-align:left;padding:10px 8px;border-bottom:1px solid var(--ln);vertical-align:top}th{color:var(--mut);font-weight:400;font-size:14px}
td.num{text-align:right;white-space:nowrap}.scroll{overflow-x:auto}
form.box,.box{background:var(--s1);border:1px solid var(--ln);border-radius:16px;padding:18px;margin-top:14px}
label{display:block;font-size:14px;color:var(--mut);margin:10px 0 4px}input,select,textarea{width:100%;font:inherit;font-size:16px;color:var(--ink);background:#0d0f0f;border:1px solid var(--ln);border-radius:10px;padding:10px}
input[type=checkbox],input[type=radio]{width:auto}
button,.btn{font:inherit;min-height:44px;padding:0 16px;border-radius:12px;border:1px solid var(--ln);background:var(--s2);color:var(--ink);cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:6px}
button.pri,.btn.pri{background:var(--lime);color:#111;border-color:var(--lime);font-weight:600}button.del{color:var(--red)}button.sm{min-height:34px;padding:0 12px;font-size:14px}
.btn.big,button.big{min-height:52px;font-size:17px;padding:0 22px}
.seg{display:flex;flex-wrap:wrap;gap:8px}.seg label{margin:0;cursor:pointer}.seg input{position:absolute;opacity:0;pointer-events:none}
.seg span{display:inline-flex;align-items:center;min-height:44px;padding:0 18px;border:1px solid var(--ln);border-radius:12px;background:#0d0f0f;color:var(--ink)}
.seg input:checked+span{background:var(--lime);color:#111;border-color:var(--lime);font-weight:600}
.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}.msg{padding:10px 14px;border-radius:10px;background:#1c2a12;margin-top:12px}.err{background:#2a0e0e}.warn{background:#2a230b}
.redbox{background:#1f0b0c;border:1px solid rgba(240,85,92,.5);border-radius:16px;padding:16px;margin-top:14px}
.steps{counter-reset:s;list-style:none;padding:0;margin:8px 0 0}.steps li{counter-increment:s;padding:8px 0 8px 42px;position:relative}
.steps li:before{content:counter(s);position:absolute;left:0;top:6px;width:30px;height:30px;border-radius:50%;background:var(--lime);color:#111;font-weight:700;display:flex;align-items:center;justify-content:center}
code,pre{font-family:ui-monospace,Consolas,monospace;font-size:13px;background:#0d0f0f;border:1px solid var(--ln);border-radius:8px;padding:2px 6px;overflow-wrap:anywhere}pre{padding:12px;white-space:pre-wrap}
.code{font-family:ui-monospace,Consolas,monospace;font-size:22px;letter-spacing:2px;color:var(--lime)}
details summary{cursor:pointer;color:var(--mut)}
ul{padding-left:20px}@media(max-width:600px){table{font-size:14px}h1{font-size:26px}}
@media print{header,form,.noprint{display:none!important}body{background:#fff;color:#000}.mut{color:#555}th,td{border-color:#ccc}.chip{border-color:#999}a{color:#000;text-decoration:none}}
"""

def page(title, body, u=None, c=None, here=""):
    nav = ""
    banner = ""
    if u and c is not None:
        oa = open_alert_count(c, u)
        links = [("/", "Instituții"), ("/alerte", "Alerte" + ("<span class='nbadge'>%d</span>" % oa if oa else "")), ("/audituri", "Calculatoare verificate")]
        if is_admin(u): links.append(("/echipa", "Echipa"))
        if is_owner(u): links.append(("/proprietar", "Firme și coduri"))
        links += [("/setari", "Setări"), ("/iesire", "Ieșire")]
        f = firm_of(c, u)
        nav = "<span class='mut' style='font-size:14px'>%s · %s</span><nav>%s</nav>" % (
            e(f["name"] if f else ""), e(u["name"]), "".join("<a href='%s'%s>%s</a>" % (l[0], " class='on'" if l[0] == here else "", l[1]) for l in links))
        if not u["owner"]:
            if not firm_ok(f):
                banner = "<div class='msg err' style='margin:0 0 16px'>Abonamentul firmei a expirat (%s). Aplicația și monitorizarea sunt oprite până la reînnoire. %s</div>" % (
                    e(firm_plan_text(f)), "Ai un cod nou? <a href='/setari'>Introdu-l aici</a>." if is_admin(u) else "Vorbește cu administratorul firmei.")
            elif f["plan_until"] and days_left(f["plan_until"]) <= 14:
                banner = "<div class='msg warn' style='margin:0 0 16px'>Abonamentul expiră în %d zile (%s).%s</div>" % (days_left(f["plan_until"]), fmt_date(f["plan_until"]), " <a href='/setari'>Reînnoiește cu un cod</a>." if is_admin(u) else "")
    return ("<!DOCTYPE html><html lang='ro'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s · Dsecure Monitorizare</title><style>%s</style></head><body><header><a href='/' style='text-decoration:none'><b>Dsecure</b> <span class='mut'>Monitorizare</span></a>%s</header><main>%s%s</main></body></html>"
            % (e(title), CSS, nav, banner, body))

def page_mail(title, inner):
    return ("<!DOCTYPE html><html><body style='margin:0;background:#08090a;color:#eef0ea;font:15px/1.5 Segoe UI,Arial,sans-serif'>"
            "<div style='max-width:720px;margin:0 auto;padding:24px'><div style='color:#8e948d;font-size:13px'>Dsecure · Sănătate PC Monitorizare</div>"
            "<h1 style='font-size:24px;font-weight:500;margin:6px 0 16px'>%s</h1>%s</div></body></html>" % (e(title), inner))

def status_of(m):
    if not m["last_seen"] or now() - m["last_seen"] > offline_hours() * 3600: return "off"
    return "l%d" % max(0, m["level"] if m["level"] is not None else 0)

def org_stats(c, org_id):
    ms = c.execute("SELECT * FROM machines WHERE org_id=?", (org_id,)).fetchall()
    st = {"total": len(ms), "l0": 0, "l1": 0, "l2": 0, "off": 0}
    for m in ms: st[status_of(m)] += 1
    st["alerts"] = c.execute("SELECT COUNT(*) FROM alerts a JOIN machines m ON m.id=a.machine_id WHERE m.org_id=? AND a.ack_at IS NULL", (org_id,)).fetchone()[0]
    st["audits"] = c.execute("SELECT COUNT(DISTINCT machine_id) FROM audits WHERE org_id=?", (org_id,)).fetchone()[0]
    return st

def open_alert_count(c, u):
    return c.execute("SELECT COUNT(*) FROM alerts a JOIN machines m ON m.id=a.machine_id JOIN orgs o ON o.id=m.org_id WHERE a.ack_at IS NULL AND " + org_filter(u)).fetchone()[0]

def problems(payload):
    try: d = json.loads(payload) if isinstance(payload, str) else payload
    except Exception: return [], {}
    return [p for p in d.get("parts", []) if isinstance(p, dict) and (p.get("l") or 0) >= 1], d.get("day") or {}

def day_text(day):
    bits = []
    if day.get("bsod"): bits.append("%d ecran albastru" % to_int(day["bsod"]))
    if day.get("power_loss"): bits.append("%d opriri neașteptate" % to_int(day["power_loss"]))
    if day.get("disk_bad"): bits.append("%d sectoare defecte" % to_int(day["disk_bad"]))
    if day.get("disk_retry"): bits.append("%d erori de citire disc" % to_int(day["disk_retry"]))
    if day.get("whea"): bits.append("%d erori hardware" % to_int(day["whea"]))
    if day.get("ntfs"): bits.append("NTFS corupt")
    if day.get("sys_errors"): bits.append("%d erori în jurnalul System" % to_int(day["sys_errors"]))
    return ", ".join(bits)

def lv(x): return max(0, min(2, to_int(x)))

def render_payload(d, with_day=True):
    parts = "".join("<tr><td><i class='dot l%d'></i>%s</td><td><span class='chip c%d'>%s</span></td><td>%s%s</td></tr>"
                    % (lv(p.get("l")), e(p.get("name")), lv(p.get("l")), e(p.get("st") or LEVEL_TXT.get(p.get("l"), "")), e(p.get("sum")),
                       "".join("<div class='mut' style='font-size:14px'>• %s</div>" % e(n) for n in (p.get("notes") or [])[:4]))
                    for p in d.get("parts", []) if isinstance(p, dict))
    out = "<div class='scroll'><table><thead><tr><th>Componentă</th><th>Stare</th><th>Detalii</th></tr></thead><tbody>%s</tbody></table></div>" % (parts or "<tr><td colspan='3' class='mut'>Fără date.</td></tr>")
    if with_day:
        day = d.get("day") or {}
        top = ", ".join("%s (%s)" % (e(t[0]), e(t[1])) for t in (day.get("top") or []) if isinstance(t, list) and len(t) == 2)
        out += "<h2>Erori în ultimele 24 de ore</h2><p>%s</p>%s" % (e(day_text(day)) or "<span class='mut'>Nicio eroare importantă.</span>", ("<p class='mut'>Surse: %s</p>" % top) if top else "")
    recs = recs_html(d)
    if recs: out += "<h2>Ce trebuie făcut</h2><ul>%s</ul>" % recs
    return out

def recs_html(d):
    return "".join("<li><b>%s</b> <span class='chip c%d'>%s</span>%s%s</li>" % (e(r.get("a")), 2 if r.get("p") == 1 else 1 if r.get("p") == 2 else 0,
                   "Urgent" if r.get("p") == 1 else "Recomandat" if r.get("p") == 2 else "Opțional", ("<div class='mut'>%s</div>" % e(r.get("d"))) if r.get("d") else "",
                   ("<div class='mut'>Piesă: %s</div>" % e(r.get("part"))) if r.get("part") else "") for r in d.get("recs", []) if isinstance(r, dict))

def lic_chip(o):
    if not o["expires"]: return "<span class='chip'>fără licență</span>"
    d = days_left(o["expires"])
    if d is None: return ""
    if d < 0: return "<span class='chip c2'>licență expirată pe %s</span>" % fmt_date(o["expires"])
    if d <= 14: return "<span class='chip c1'>licența expiră în %d zile</span>" % d
    return "<span class='chip c0'>licență până la %s</span>" % fmt_date(o["expires"])

def months_seg(name="luni", default=12, prefix=""):
    return "<div class='seg'>%s</div>" % "".join("<label><input type='radio' name='%s' value='%d'%s><span>%s%s</span></label>" % (name, m, " checked" if m == default else "", prefix, months_txt(m)) for m in MONTHS)

def how_to_add(o=None, wrap=True):
    base = C("server", "adresa")
    pick = "alege <b>%s</b>" % e(o["name"]) if o else "alege instituția"
    s = ("<li>Pe calculatorul instituției deschide <b>Sănătate PC</b> și apasă <b>Cont</b> (sus). Conectează-te cu e-mailul și parola ta.</li>"
         "<li>În listă %s (sau apasă <b>+ Instituție nouă</b> direct din aplicație).</li>"
         "<li>Apasă <b>Salvează în cont</b>: calculatorul apare aici, cu starea lui și numele tău.</li>"
         "<li>Opțional, apasă <b>Monitorizează zilnic</b> (aplicația pornită ca administrator): calculatorul raportează singur și primești alerte.</li>") % pick
    if not wrap: return s
    s = "<ol class='steps'>%s</ol>" % s
    if o:
        s += ("<details style='margin-top:8px'><summary>Instalare manuală / pe multe calculatoare deodată</summary><p>Adresa serverului <code>%s</code>, codul instituției:</p><pre>%s</pre>"
              "<pre>SanatatePC.exe --monitor-install --server=%s --cheie=%s --eticheta=\"Nume PC\"</pre></details>") % (e(base), e(o["key"]), e(base), e(o["key"]))
    return s

def view_home(c, u, msg=""):
    items = []
    for o in firm_orgs(c, u):
        s = org_stats(c, o["id"])
        items.append((-(s["alerts"] > 0), -s["l2"], o["name"].lower(), o, s))
    items.sort(key=lambda x: x[:3])
    cards = []
    for _, _, _, o, s in items:
        red = s["alerts"] > 0
        cards.append("<a class='card%s' href='/institutie/%d'>%s<h3>%s%s</h3><div class='stats'><span>%d monitorizate</span><span>%d verificate</span>"
                     "<span><i class='dot l0'></i>%d</span><span><i class='dot l1'></i>%d</span><span><i class='dot l2'></i>%d</span><span><i class='dot off'></i>%d</span></div>"
                     "<div style='margin-top:10px'>%s</div></a>"
                     % (" red" if red else "", o["id"], ("<span class='badge' title='Alerte nerezolvate'>%d</span>" % s["alerts"]) if red else "",
                        e(o["name"]), "" if o["active"] else " <span class='chip'>dezactivată</span>", s["total"], s["audits"], s["l0"], s["l1"], s["l2"], s["off"], lic_chip(o)))
    cards.append("<a class='card add' href='/institutie/noua'>+ Adaugă instituție</a>")
    body = ("<div class='top'><div><h1>Instituții</h1><p class='mut' style='margin:0'>Verde: în regulă · galben: de urmărit · roșu: problemă · gri: nu a raportat. Cifra roșie = alerte nerezolvate.</p></div>"
            "<a class='btn pri big' href='/institutie/noua'>+ Adaugă instituție</a></div>%s<div class='grid'>%s</div>") % (msg, "".join(cards))
    if not items:
        body += "<div class='box'><h2 style='margin-top:0'>Cum începi</h2><ol class='steps'><li>Apasă <b>+ Adaugă instituție</b> și alege pentru cât timp are licență.</li>%s</ol></div>" % how_to_add(wrap=False)
    return page("Instituții", body, u, c, "/")

def view_new_org(c, u, msg="", f=None):
    f = f or {}
    firm = firm_of(c, u)
    cap = ""
    if firm and firm["plan_until"]: cap = "<p class='mut' style='font-size:14px'>Licența nu poate depăși abonamentul firmei (%s).</p>" % fmt_date(firm["plan_until"])
    body = ("<p><a href='/' class='mut'>← Instituții</a></p><h1>Adaugă instituție</h1>%s"
            "<form class='box' method='post' action='/institutie/noua' style='max-width:720px'><input type='hidden' name='csrf' value='{CSRF}'>"
            "<label>Numele instituției</label><input name='name' required autofocus value='%s' placeholder='ex. Școala Gimnazială Negrești'>"
            "<label>Licență de monitorizare</label>%s%s"
            "<label>E-mail instituție (opțional, pentru rapoarte)</label><input name='contact' type='email' value='%s'>"
            "<label>Rapoarte către instituție</label><select name='freq'>%s</select>"
            "<p style='margin-top:18px'><button class='pri big'>Adaugă instituția</button></p></form>"
            % (msg, e(f.get("name", "")), months_seg(), cap, e(f.get("contact", "")),
               "".join("<option value='%s'%s>%s</option>" % (k, " selected" if k == (f.get("freq") or "zilnic") else "", t) for k, t in FREQ.items())))
    return page("Adaugă instituție", body, u, c, "/")

def latest_audits_by_machine(c, oid):
    rows = c.execute("""SELECT a.*, u.name AS tech FROM audits a LEFT JOIN users u ON u.id=a.user_id
                        WHERE a.org_id=? ORDER BY a.created DESC""", (oid,)).fetchall()
    by = {}
    for a in rows: by.setdefault(a["machine_id"], a)
    return by, rows

def alerts_box(c, where, params, u, back):
    rows = c.execute("""SELECT a.*, m.label, m.machine, m.id AS mid, o.name AS org, o.id AS oid FROM alerts a JOIN machines m ON m.id=a.machine_id JOIN orgs o ON o.id=m.org_id
                        WHERE a.ack_at IS NULL AND %s AND %s ORDER BY a.created DESC LIMIT 100""" % (where, org_filter(u)), params).fetchall()
    if not rows: return ""
    tr = "".join("<tr><td>%s</td><td>%s</td><td><a href='/pc/%d'>%s</a></td><td style='color:#ffb3b6'>%s</td><td class='noprint'><form method='post' action='/alerta/%d/vazut' style='margin:0'>"
                 "<input type='hidden' name='csrf' value='{CSRF}'><input type='hidden' name='back' value='%s'><button class='sm'>Rezolvat</button></form></td></tr>"
                 % (e(fmt_time(r["created"])), e(r["org"]), r["mid"], e(r["label"] or r["machine"]), e(r["text"]), r["id"], e(back)) for r in rows)
    return "<div class='redbox'><h2 style='margin-top:0;color:#ff8a8f'>🔴 %d alerte nerezolvate</h2><div class='scroll'><table><tbody>%s</tbody></table></div></div>" % (len(rows), tr)

def view_org(c, u, oid, msg=""):
    o = c.execute("SELECT * FROM orgs WHERE id=?", (oid,)).fetchone()
    if not o or not can_org(c, u, oid): return None
    ms = c.execute("SELECT * FROM machines WHERE org_id=? ORDER BY COALESCE(NULLIF(label,''), machine) COLLATE NOCASE", (oid,)).fetchall()
    audit_by, audits = latest_audits_by_machine(c, oid)
    s = org_stats(c, oid)
    body = ("<p><a href='/' class='mut'>← Instituții</a></p><div class='top'><div><h1>%s</h1><p class='mut' style='margin:0'>%d calculatoare monitorizate · %d verificate · %d cu probleme · %d nu au raportat</p>"
            "<p style='margin:8px 0 0'>%s</p></div><a class='btn pri big noprint' href='/institutie/%d/raport'>Raport final</a></div>%s%s"
            % (e(o["name"]), s["total"], s["audits"], s["l2"], s["off"], lic_chip(o), oid, msg, alerts_box(c, "o.id=?", (oid,), u, "/institutie/%d" % oid)))
    body += ("<form class='box noprint' method='post' action='/institutie/%d/licenta'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Licență</h2>"
             "<p class='mut' style='margin-top:0'>%s Alege cu cât o prelungești:</p>%s<p style='margin-bottom:0'><button class='pri'>Acordă licența</button></p></form>"
             % (oid, ("Acum: %s." % lic_chip(o)) if o["expires"] else "Instituția nu are licență.", months_seg(prefix="+ ")))
    rows = []
    for m in ms:
        last = c.execute("SELECT payload FROM reports WHERE machine_id=? ORDER BY received DESC LIMIT 1", (m["id"],)).fetchone()
        probs, day = problems(last["payload"]) if last else ([], {})
        a = audit_by.get(m["machine_id"])
        rows.append("<tr><td><i class='dot %s'></i><a href='/pc/%d'>%s</a><div class='mut' style='font-size:13px'>%s</div></td><td>%s</td><td class='num'>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
                    % (status_of(m), m["id"], e(m["label"] or m["machine"] or "?"), e(m["machine"] if m["label"] else m["model"]), e(fmt_time(m["last_seen"])),
                       e(m["score"]) if m["score"] is not None else "—",
                       ", ".join("<span class='c%d'>%s</span>" % (lv(p.get("l")), e(p.get("name"))) for p in probs) or "<span class='mut'>—</span>",
                       e(day_text(day)) or "<span class='mut'>—</span>",
                       ("<a href='/audit/%d'>%s</a><div class='mut' style='font-size:13px'>%s</div>" % (a["id"], e(fmt_time(a["created"])), e(a["tech"] or ""))) if a else "<span class='mut'>—</span>"))
    monitored = set(m["machine_id"] for m in ms)
    extra = [a for mid, a in audit_by.items() if mid not in monitored]
    if extra:
        body += ("<h2>Calculatoare verificate</h2><div class='scroll'><table><thead><tr><th>Calculator</th><th>Verificat</th><th>Tehnician</th><th class='num'>Scor</th><th>Verdict</th></tr></thead><tbody>%s</tbody></table></div>"
                 % "".join("<tr><td><i class='dot l%d'></i><a href='/audit/%d'>%s</a><div class='mut' style='font-size:13px'>%s</div></td><td>%s</td><td>%s</td><td class='num'>%s</td><td>%s</td></tr>"
                           % (lv(a["level"]), a["id"], e(a["label"] or a["machine"]), e(a["model"]), e(fmt_time(a["created"])), e(a["tech"] or "—"), e(a["score"]), e(a["verdict"])) for a in extra))
    if rows:
        body += ("<h2>Calculatoare monitorizate zilnic</h2><div class='scroll'><table><thead><tr><th>Calculator</th><th>Ultimul raport</th><th class='num'>Scor</th><th>Componente cu probleme</th><th>Erori în 24 h</th><th>Verificat</th></tr></thead><tbody>%s</tbody></table></div>"
                 % "".join(rows))
    body += "<div class='box noprint'><h2 style='margin-top:0'>%s</h2>%s</div>" % ("Adaugă calculatoare" if not (rows or extra) else "Adaugă alte calculatoare", how_to_add(o))
    if audits: body += "<p class='noprint'><a href='/audituri?org=%d'>Toate verificările instituției (%d) →</a></p>" % (oid, len(audits))
    body += ("<form class='box noprint' method='post' action='/institutie/%d/salveaza'><h2 style='margin-top:0'>Date instituție</h2><input type='hidden' name='csrf' value='{CSRF}'><div class='row'>"
             "<div><label>Nume</label><input name='name' required value='%s'></div><div><label>E-mail instituție</label><input name='contact' type='email' value='%s'></div>"
             "<div><label>Rapoarte către instituție</label><select name='freq'>%s</select></div></div>"
             "<label><input type='checkbox' name='report_contact' value='1' %s> Trimite rapoartele pe e-mailul instituției</label><label>Observații</label><textarea name='notes' rows='2'>%s</textarea><p><button>Salvează</button></p></form>"
             % (oid, e(o["name"]), e(o["contact"]), "".join("<option value='%s'%s>%s</option>" % (k, " selected" if k == (o["freq"] or "zilnic") else "", t) for k, t in FREQ.items()),
                "checked" if o["report_contact"] else "", e(o["notes"])))
    if is_admin(u):
        body += ("<form class='box noprint' method='post' action='/institutie/%d/sterge'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Ștergere (doar administratorul)</h2>"
                 "<p class='mut'>Șterge instituția, calculatoarele monitorizate și istoricul lor. Verificările rămân în cont, fără instituție. Scrie numele instituției ca să confirmi.</p>"
                 "<input name='confirm' placeholder='%s'><p><button class='del'>Șterge definitiv</button> <button class='sm' formaction='/institutie/%d/cheie-noua' formnovalidate>Generează alt cod de instalare</button></p></form>" % (oid, e(o["name"]), oid))
    return page(o["name"], body, u, c, "/")

def final_report(c, oid, for_mail=False):
    o = c.execute("SELECT * FROM orgs WHERE id=?", (oid,)).fetchone()
    audit_by, _ = latest_audits_by_machine(c, oid)
    ms = {m["machine_id"]: m for m in c.execute("SELECT * FROM machines WHERE org_id=?", (oid,)).fetchall()}
    ids = sorted(set(audit_by) | set(ms), key=lambda k: ((ms.get(k) or audit_by.get(k))["label"] or (ms.get(k) or audit_by.get(k))["machine"] or "").lower())
    rows = []; todo = []; counts = [0, 0, 0]
    for k in ids:
        m, a = ms.get(k), audit_by.get(k)
        src = None
        if m:
            r = c.execute("SELECT payload, received FROM reports WHERE machine_id=? ORDER BY received DESC LIMIT 1", (m["id"],)).fetchone()
            if r: src = (json.loads(r["payload"]), r["received"])
        if a and (not src or a["created"] > src[1]): src = (json.loads(a["payload"]), a["created"])
        d = src[0] if src else {}
        level = lv(d.get("level", 0)); counts[level] += 1
        name = (m["label"] if m and m["label"] else None) or (a["label"] if a else "") or (m["machine"] if m else a["machine"])
        probs = [p for p in d.get("parts", []) if isinstance(p, dict) and (p.get("l") or 0) >= 1]
        rows.append("<tr><td><b>%s</b><div class='mut' style='font-size:13px'>%s</div></td><td>%s</td><td>%s</td><td class='num'>%s</td><td><span class='chip c%d'>%s</span><div style='font-size:14px;margin-top:4px'>%s</div></td></tr>"
                    % (e(name), e(d.get("model") or (a["model"] if a else "")), e(("%s, %s" % (fmt_time(a["created"]), a["tech"] or "")) if a else "—"),
                       "da" + (" · " + fmt_time(m["last_seen"]) if m["last_seen"] else "") if m else "nu",
                       e(d.get("score", "—")), level, LEVEL_TXT.get(level, ""), "; ".join("%s: %s" % (e(p.get("name")), e(p.get("st"))) for p in probs)))
        for r in d.get("recs", []):
            if isinstance(r, dict) and r.get("p") in (1, 2): todo.append((r.get("p"), name, r))
    todo.sort(key=lambda x: x[0])
    techs = ", ".join(t["name"] for t in c.execute("SELECT DISTINCT u.name FROM audits a JOIN users u ON u.id=a.user_id WHERE a.org_id=? ORDER BY u.name", (oid,)))
    st = "<table>" if not for_mail else "<table style='width:100%;border-collapse:collapse;font-size:14px'>"
    body = ("<h1>Raport final — %s</h1><p class='mut'>Întocmit pe %s · %d calculatoare: %d în regulă, %d de urmărit, %d cu probleme%s</p>"
            % (e(o["name"]), dt.date.today().strftime("%d.%m.%Y"), len(ids), counts[0], counts[1], counts[2], (" · verificat de " + e(techs)) if techs else ""))
    body += "<div class='scroll'>%s<thead><tr><th>Calculator</th><th>Verificat (data, tehnician)</th><th>Monitorizat</th><th class='num'>Scor</th><th>Stare</th></tr></thead><tbody>%s</tbody></table></div>" % (
        st, "".join(rows) or "<tr><td colspan='5' class='mut'>Niciun calculator încă.</td></tr>")
    if todo:
        body += "<h2>Ce trebuie făcut</h2><ul>%s</ul>" % "".join("<li><b>%s</b> — %s <span class='chip c%d'>%s</span>%s</li>" % (
            e(n), e(r.get("a")), 2 if p == 1 else 1, "Urgent" if p == 1 else "Recomandat", ("<div class='mut'>%s</div>" % e(r.get("d"))) if r.get("d") else "") for p, n, r in todo[:80])
    return o, body

# ------------------------------------------------------------------ rapoarte periodice
def org_period_block(c, o, days):
    s = org_stats(c, o["id"])
    ms = c.execute("SELECT * FROM machines WHERE org_id=? ORDER BY COALESCE(NULLIF(label,''), machine) COLLATE NOCASE", (o["id"],)).fetchall()
    since = now() - days * 86400
    rows = []; txt = []
    for m in ms:
        st = status_of(m)
        last = c.execute("SELECT payload FROM reports WHERE machine_id=? ORDER BY received DESC LIMIT 1", (m["id"],)).fetchone()
        probs, day = problems(last["payload"]) if last else ([], {})
        n_alerts = c.execute("SELECT COUNT(*) FROM alerts WHERE machine_id=? AND created>=?", (m["id"], since)).fetchone()[0]
        worst = c.execute("SELECT MIN(score) FROM reports WHERE machine_id=? AND received>=?", (m["id"], since)).fetchone()[0]
        if st == "l0" and not n_alerts and not (day.get("bsod") or day.get("disk_bad") or day.get("whea") or day.get("power_loss")): continue
        name = m["label"] or m["machine"]
        if st == "off": what = "nu a mai raportat din %s" % fmt_time(m["last_seen"])
        else:
            what = "; ".join("%s: %s" % (p.get("name"), p.get("st")) for p in probs)
            dtxt = day_text(day) if days == 1 else ""
            if dtxt: what = (what + "; " if what else "") + dtxt
        if days > 1:
            extra = []
            if n_alerts: extra.append("%d alerte în perioadă" % n_alerts)
            if worst is not None: extra.append("scor minim %d" % worst)
            if extra: what = (what + " · " if what else "") + ", ".join(extra)
        color = {"off": "#8e948d", "l2": "#f0555c", "l1": "#f0c93e"}.get(st, "#7fd39b")
        rows.append("<tr><td style='padding:8px;border-bottom:1px solid #272b29'><span style='color:%s'>●</span> %s</td><td style='padding:8px;border-bottom:1px solid #272b29;color:#c9cdc5'>%s</td></tr>" % (color, e(name), e(what)))
        txt.append("  - %s: %s" % (name, what))
    head = "%d calculatoare: %d în regulă, %d de urmărit, %d cu probleme, %d nu au raportat" % (s["total"], s["l0"], s["l1"], s["l2"], s["off"])
    block = "<h2 style='font-size:18px;font-weight:500;margin:22px 0 4px'>%s</h2><p style='color:#8e948d;margin:0 0 8px'>%s</p>%s" % (
        e(o["name"]), e(head), ("<table style='width:100%%;border-collapse:collapse;font-size:14px'>%s</table>" % "".join(rows)) if rows else "<p style='color:#7fd39b;margin:0'>Totul în regulă.</p>")
    return s, block, o["name"] + " — " + head + ("\n" + "\n".join(txt) if txt else "\n  Totul în regulă.")

def due_freq(freq, d):
    if freq == "zilnic": return 1
    if freq == "saptamanal" and d.weekday() == 0: return 7
    if freq == "lunar" and d.day == 1: return (d - (d - dt.timedelta(days=1)).replace(day=1)).days
    return 0

def daily_report(send=True):
    d0 = dt.date.today(); out = []; jobs = []
    with db() as c:
        c.execute("DELETE FROM reports WHERE received < ?", (now() - 400 * 86400,))
        c.execute("DELETE FROM alerts WHERE created < ? AND ack_at IS NOT NULL", (now() - 400 * 86400,))
        c.execute("DELETE FROM tokens WHERE expires < ?", (now(),))
        for f in c.execute("SELECT * FROM firms WHERE active=1 ORDER BY id").fetchall():
            orgs = c.execute("SELECT * FROM orgs WHERE firm_id=? AND active=1 ORDER BY name COLLATE NOCASE", (f["id"],)).fetchall()
            total_bad = total_off = 0; sec_h = []; sec_t = []; per_org = []
            for o in orgs:
                s, block, t = org_period_block(c, o, 1)
                if s["total"]:
                    total_bad += s["l2"]; total_off += s["off"]; sec_h.append(block); sec_t.append(t)
                days = due_freq(o["freq"] or "zilnic", d0)
                if days and o["report_contact"] and o["contact"] and s["total"] and o["last_sent"] != d0.isoformat(): per_org.append((o["id"], days))
            open_n = c.execute("SELECT COUNT(*) FROM alerts a JOIN machines m ON m.id=a.machine_id JOIN orgs o ON o.id=m.org_id WHERE a.ack_at IS NULL AND o.firm_id=?", (f["id"],)).fetchone()[0]
            notes = []
            if open_n: notes.append("<p style='color:#f0555c;font-weight:600'>🔴 %d alerte nerezolvate</p>" % open_n)
            for o in orgs:
                dl = days_left(o["expires"]) if o["expires"] else None
                if dl is not None and dl <= 14: notes.append("<p style='color:#f0c93e'>Licența instituției %s %s (%s).</p>" % (e(o["name"]), "a expirat" if dl < 0 else "expiră în %d zile" % dl, fmt_date(o["expires"])))
            if f["plan_until"] and days_left(f["plan_until"]) <= 14:
                dl = days_left(f["plan_until"])
                notes.append("<p style='color:#f0c93e'>Abonamentul firmei %s (%s).</p>" % ("a expirat" if dl < 0 else "expiră în %d zile" % dl, fmt_date(f["plan_until"])))
            if c.execute("SELECT 1 FROM users WHERE firm_id=? AND owner=1", (f["id"],)).fetchone():
                for x in c.execute("SELECT * FROM firms WHERE plan_until<>'' AND id<>?", (f["id"],)):
                    dl = days_left(x["plan_until"])
                    if dl is not None and -7 <= dl <= 14: notes.append("<p style='color:#f0c93e'>Firma client %s: abonamentul %s (%s).</p>" % (e(x["name"]), "a expirat" if dl < 0 else "expiră în %d zile" % dl, fmt_date(x["plan_until"])))
            if not sec_h and not notes and not per_org: continue
            to = firm_recipients(c, f["id"], admins_only=True)
            today_s = d0.strftime("%d.%m.%Y")
            summary = ("%d cu probleme" % total_bad if total_bad else "fără probleme grave") + (", %d nu au raportat" % total_off if total_off else "") + (", %d alerte deschise" % open_n if open_n else "")
            subject = "Raport zilnic %s %s — %s" % (f["name"], today_s, summary)
            base = C("server", "adresa")
            body = page_mail("Raport zilnic — %s" % today_s, "".join(notes) + "".join(sec_h) + "<p style='margin-top:24px'><a href='%s' style='color:#d6f27a'>Deschide panoul</a></p>" % e(base))
            text = subject + "\n\n" + "\n\n".join(sec_t) + "\n\n" + base
            jobs.append((to, subject, body, text, per_org, bool(sec_h or notes))); out.append((subject, text))
    if not send: return out
    for to, subject, body, text, per_org, has in jobs:
        if has:
            err = send_email(to, subject, body, text)
            log("%s: %s" % (subject.split(" — ")[0], "trimis" if not err else "eroare: " + err))
        for oid, days in per_org: send_org_report(oid, days)
    return out

def send_org_report(oid, days):
    with db() as c:
        o = c.execute("SELECT * FROM orgs WHERE id=?", (oid,)).fetchone()
        _, block, t = org_period_block(c, o, days)
    kind = {1: "zilnic", 7: "săptămânal"}.get(days, "lunar")
    period = dt.date.today().strftime("%d.%m.%Y") if days == 1 else "%s – %s" % ((dt.date.today() - dt.timedelta(days=days)).strftime("%d.%m.%Y"), (dt.date.today() - dt.timedelta(days=1)).strftime("%d.%m.%Y"))
    err = send_email(o["contact"], "Raport %s calculatoare %s — %s" % (kind, o["name"], period), page_mail("Raport %s — %s" % (kind, o["name"]), "<p style='color:#8e948d'>%s</p>%s" % (e(period), block)), t)
    log("raport %s %s: %s" % (kind, o["name"], "trimis" if not err else "eroare: " + err))
    if not err:
        with _db_lock, db() as c: c.execute("UPDATE orgs SET last_sent=? WHERE id=?", (today(), oid))
    return err

# ------------------------------------------------------------------ pagini: verificari, alerte, echipa, setari, proprietar
def view_audits(c, u, org=None):
    q = """SELECT a.*, u.name AS tech, o.name AS org FROM audits a LEFT JOIN users u ON u.id=a.user_id LEFT JOIN orgs o ON o.id=a.org_id WHERE a.firm_id=?"""
    params = [u["firm_id"]]
    if org == "fara": q += " AND a.org_id IS NULL"
    elif org: q += " AND a.org_id=?"; params.append(to_int(org))
    rows = c.execute(q + " ORDER BY a.created DESC LIMIT 500", params).fetchall()
    opts = "<option value=''>Toate</option><option value='fara'%s>Fără instituție (clienți)</option>" % (" selected" if org == "fara" else "") + "".join(
        "<option value='%d'%s>%s</option>" % (o["id"], " selected" if str(o["id"]) == str(org) else "", e(o["name"])) for o in firm_orgs(c, u))
    tr = "".join("<tr><td><i class='dot l%d'></i><a href='/audit/%d'>%s</a><div class='mut' style='font-size:13px'>%s</div></td><td>%s</td><td>%s</td><td>%s</td><td class='num'>%s</td><td>%s</td></tr>"
                 % (lv(r["level"]), r["id"], e(r["label"] or r["machine"]), e(r["model"]), e(r["org"] or ("client: " + r["client"] if r["client"] else "—")),
                    e(r["tech"] or "—"), e(fmt_time(r["created"])), e(r["score"]), e(r["verdict"])) for r in rows)
    body = ("<h1>Calculatoare verificate</h1><p class='mut'>Tot ce s-a salvat din Sănătate PC cu „Salvează în cont”, de toată echipa.</p>"
            "<form method='get' action='/audituri' class='noprint' style='max-width:360px'><label>Instituție</label><select name='org' onchange='this.form.submit()'>%s</select></form>"
            "<div class='scroll' style='margin-top:14px'><table><thead><tr><th>Calculator</th><th>Instituție / client</th><th>Tehnician</th><th>Data</th><th class='num'>Scor</th><th>Verdict</th></tr></thead><tbody>%s</tbody></table></div>"
            % (opts, tr or "<tr><td colspan='6' class='mut'>Nimic încă. În Sănătate PC: Cont → alege instituția → Salvează în cont.</td></tr>"))
    return page("Calculatoare verificate", body, u, c, "/audituri")

def view_audit(c, u, aid, msg=""):
    a = c.execute("SELECT a.*, u.name AS tech, o.name AS org FROM audits a LEFT JOIN users u ON u.id=a.user_id LEFT JOIN orgs o ON o.id=a.org_id WHERE a.id=?", (aid,)).fetchone()
    if not a or a["firm_id"] != u["firm_id"]: return None
    d = json.loads(a["payload"])
    back = ("/institutie/%d" % a["org_id"], a["org"]) if a["org_id"] else ("/audituri", "Calculatoare verificate")
    body = ("<p class='noprint'><a href='%s' class='mut'>← %s</a></p><h1>%s</h1><p class='mut'>%s · %s · %s · verificat %s de %s · scor %s%s</p>%s<h2>%s</h2>"
            % (back[0], e(back[1]), e(a["label"] or a["machine"]), e(a["machine"]), e(a["model"]), e(a["os"]), e(fmt_time(a["created"])), e(a["tech"] or "—"), e(a["score"]),
               (" · client: " + e(a["client"])) if a["client"] else "", msg, e(a["verdict"])))
    body += render_payload(d, with_day=bool(d.get("day")))
    others = c.execute("SELECT id, created, score FROM audits WHERE machine_id=? AND firm_id=? AND id<>? ORDER BY created DESC LIMIT 10", (a["machine_id"], u["firm_id"], aid)).fetchall()
    if others:
        body += "<h2>Alte verificări ale acestui calculator</h2><ul>%s</ul>" % "".join("<li><a href='/audit/%d'>%s</a> · scor %s</li>" % (r["id"], e(fmt_time(r["created"])), e(r["score"])) for r in others)
    body += ("<form class='box noprint' method='post' action='/audit/%d/asociaza'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Mută la instituție</h2>"
             "<select name='org_id'><option value=''>Fără instituție</option>%s</select><p><button>Salvează</button></p></form>"
             % (aid, "".join("<option value='%d'%s>%s</option>" % (o["id"], " selected" if o["id"] == a["org_id"] else "", e(o["name"])) for o in firm_orgs(c, u))))
    if is_admin(u):
        body += ("<form class='box noprint' method='post' action='/audit/%d/sterge'><input type='hidden' name='csrf' value='{CSRF}'><p class='mut' style='margin-top:0'>Șterge această verificare (doar administratorul).</p>"
                 "<label><input type='checkbox' name='confirm' value='1' required> Da, șterge-o</label><p><button class='del'>Șterge</button></p></form>" % aid)
    return page(a["label"] or a["machine"] or "Verificare", body, u, c, "/audituri")

def view_pc(c, u, mid, msg=""):
    m = c.execute("SELECT m.*, o.name AS org FROM machines m JOIN orgs o ON o.id=m.org_id WHERE m.id=?", (mid,)).fetchone()
    if not m or not can_org(c, u, m["org_id"]): return None
    last = c.execute("SELECT * FROM reports WHERE machine_id=? ORDER BY received DESC LIMIT 1", (mid,)).fetchone()
    d = json.loads(last["payload"]) if last else {}
    hist = c.execute("SELECT date(received,'unixepoch','localtime') AS d, MIN(score) AS s, MAX(level) AS l FROM reports WHERE machine_id=? GROUP BY d ORDER BY d DESC LIMIT 30", (mid,)).fetchall()
    hrows = "".join("<tr><td>%s</td><td class='num'>%s</td><td><span class='chip c%d'>%s</span></td></tr>" % (e(h["d"]), e(h["s"]), lv(h["l"]), LEVEL_TXT.get(h["l"], "")) for h in hist)
    audits = c.execute("SELECT a.id, a.created, a.score, u.name AS tech FROM audits a LEFT JOIN users u ON u.id=a.user_id WHERE a.machine_id=? AND a.firm_id=? ORDER BY a.created DESC LIMIT 10", (m["machine_id"], u["firm_id"])).fetchall()
    body = ("<p><a href='/institutie/%d' class='mut'>← %s</a></p><h1>%s</h1><p class='mut'>%s · %s · %s · ultimul raport: %s · scor %s</p>%s%s"
            % (m["org_id"], e(m["org"]), e(m["label"] or m["machine"]), e(m["machine"]), e(m["model"]), e(m["os"]), e(fmt_time(m["last_seen"])), e(m["score"]), msg,
               alerts_box(c, "m.id=?", (mid,), u, "/pc/%d" % mid)))
    body += "<h2>%s</h2>" % e(d.get("verdict", ""))
    body += render_payload(d)
    if audits:
        body += "<h2>Verificări</h2><ul>%s</ul>" % "".join("<li><a href='/audit/%d'>%s</a> · %s · scor %s</li>" % (a["id"], e(fmt_time(a["created"])), e(a["tech"] or "—"), e(a["score"])) for a in audits)
    body += "<h2>Istoric (ultimele 30 de zile)</h2><div class='scroll'><table><thead><tr><th>Zi</th><th class='num'>Scor minim</th><th>Cea mai gravă stare</th></tr></thead><tbody>%s</tbody></table></div>" % hrows
    if is_admin(u):
        body += ("<form class='box' method='post' action='/pc/%d/sterge'><input type='hidden' name='csrf' value='{CSRF}'><p class='mut' style='margin-top:0'>Scoate calculatorul din monitorizare (doar administratorul). "
                 "Dacă agentul e încă instalat pe el, va apărea din nou la următorul raport.</p><button class='del'>Scoate calculatorul</button></form>" % mid)
    return page(m["label"] or m["machine"] or "Calculator", body, u, c, "/")

def view_alerts(c, u):
    body = "<h1>Alerte</h1><p class='mut'>Probleme grave: componente care au devenit roșii, ecrane albastre, sectoare defecte, erori hardware, calculatoare care nu mai raportează. Apasă „Rezolvat” după ce te-ai ocupat de ele.</p>"
    body += alerts_box(c, "1=1", (), u, "/alerte") or "<div class='msg'>Nicio alertă nerezolvată.</div>"
    if open_alert_count(c, u):
        body += "<form method='post' action='/alerte/toate-vazute' class='noprint' style='margin-top:10px'><input type='hidden' name='csrf' value='{CSRF}'><button>Marchează toate ca rezolvate</button></form>"
    rows = c.execute("""SELECT a.*, m.label, m.machine, m.id AS mid, o.name AS org, us.name AS who FROM alerts a JOIN machines m ON m.id=a.machine_id JOIN orgs o ON o.id=m.org_id
                        LEFT JOIN users us ON us.id=a.ack_by WHERE a.ack_at IS NOT NULL AND %s ORDER BY a.created DESC LIMIT 200""" % org_filter(u)).fetchall()
    tr = "".join("<tr><td>%s</td><td>%s</td><td><a href='/pc/%d'>%s</a></td><td>%s</td><td class='mut'>%s</td></tr>" % (
        e(fmt_time(r["created"])), e(r["org"]), r["mid"], e(r["label"] or r["machine"]), e(r["text"]),
        e(("rezolvat de %s, %s" % (r["who"], fmt_time(r["ack_at"]))) if r["who"] else "închisă automat, " + fmt_time(r["ack_at"]))) for r in rows)
    body += "<h2>Istoric</h2><div class='scroll'><table><thead><tr><th>Când</th><th>Instituție</th><th>Calculator</th><th>Problemă</th><th>Rezolvare</th></tr></thead><tbody>%s</tbody></table></div>" % (tr or "<tr><td colspan='5' class='mut'>—</td></tr>")
    return page("Alerte", body, u, c, "/alerte")

def view_team(c, u, msg=""):
    f = firm_of(c, u)
    us = c.execute("SELECT * FROM users WHERE firm_id=? ORDER BY role, name COLLATE NOCASE", (u["firm_id"],)).fetchall()
    n_t, n_pc = firm_counts(c, u["firm_id"])
    lim_t = ("%d din %d tehnicieni" % (n_t, f["max_techs"])) if f["max_techs"] else "%d tehnicieni" % n_t
    full = bool(f["max_techs"]) and n_t >= f["max_techs"]
    rows = []
    for x in us:
        n_aud = c.execute("SELECT COUNT(*) FROM audits WHERE user_id=?", (x["id"],)).fetchone()[0]
        me = x["id"] == u["id"]
        acts = "" if me or (x["owner"] and not is_owner(u)) else (
            "<form method='post' action='/echipa/%d' style='display:flex;gap:6px;flex-wrap:wrap;margin:0'><input type='hidden' name='csrf' value='{CSRF}'>"
            "<button class='sm' name='act' value='%s'>%s</button><button class='sm' name='act' value='parola'>Parolă nouă</button>"
            "<button class='sm del' name='act' value='sterge' onclick=\"return confirm('Ștergi contul?')\">Șterge</button></form>"
            % (x["id"], "dezactiveaza" if x["active"] else "activeaza", "Dezactivează" if x["active"] else "Activează"))
        rows.append("<tr><td><b>%s</b>%s<div class='mut' style='font-size:13px'>%s</div></td><td>%s</td><td class='num'>%d</td><td>%s</td><td>%s</td></tr>"
                    % (e(x["name"]), " <span class='chip c2'>dezactivat</span>" if not x["active"] else "", e(x["email"]),
                       "Administrator" if x["role"] == "admin" else "Tehnician", n_aud, e(fmt_time(x["last_login"])), acts))
    body = ("<h1>Echipa</h1><p class='mut'>%s · %s · %s</p>%s"
            "<div class='scroll'><table><thead><tr><th>Nume</th><th>Rol</th><th class='num'>Verificări</th><th>Ultima intrare</th><th></th></tr></thead><tbody>%s</tbody></table></div>"
            % (e(f["name"]), e(firm_plan_text(f)), lim_t + (" · %d din %d calculatoare monitorizate" % (n_pc, f["max_pcs"]) if f["max_pcs"] else ""), msg, "".join(rows)))
    if full:
        body += "<div class='msg warn'>Ai atins numărul de tehnicieni din abonament. Pentru mai mulți, cere un cod nou și introdu-l în Setări.</div>"
    else:
        body += ("<form class='box' method='post' action='/echipa/nou' style='max-width:720px'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Adaugă tehnician</h2><div class='row'>"
                 "<div><label>Nume</label><input name='name' required></div><div><label>E-mail</label><input name='email' type='email' required></div>"
                 "<div><label>Parolă (min. 10 caractere)</label><input name='pw' type='text' minlength='10' required autocomplete='off' value='%s'></div>"
                 "<div><label>Rol</label><select name='role'><option value='tehnician'>Tehnician (adaugă, nu șterge)</option><option value='admin'>Administrator (poate șterge)</option></select></div></div>"
                 "<p class='mut' style='font-size:14px'>Trimite-i e-mailul și parola. Se conectează în Sănătate PC → Cont și în acest panou.</p><p><button class='pri'>Adaugă</button></p></form>" % e(secrets.token_urlsafe(9)))
    return page("Echipa", body, u, c, "/echipa")

def view_settings(c, u, msg=""):
    f = firm_of(c, u)
    body = "<h1>Setări</h1>%s" % msg
    if is_admin(u):
        n_t, n_pc = firm_counts(c, u["firm_id"])
        body += ("<form class='box' method='post' action='/setari/firma'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Firma</h2>"
                 "<p class='mut' style='margin-top:0'>%s · %s · %s</p><label>Numele firmei</label><input name='name' required value='%s'><p><button>Salvează</button></p></form>"
                 "<form class='box' method='post' action='/setari/cod'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Reînnoire abonament</h2>"
                 "<p class='mut' style='margin-top:0'>Ai primit un cod nou după plată? Introdu-l aici: abonamentul se prelungește imediat.</p><input name='cod' required placeholder='DSEC-XXXX-XXXX' style='max-width:320px'><p><button class='pri'>Aplică codul</button></p></form>"
                 % (e(firm_plan_text(f)), ("%d/%d tehnicieni" % (n_t, f["max_techs"])) if f["max_techs"] else "tehnicieni nelimitați",
                    ("%d/%d calculatoare monitorizate" % (n_pc, f["max_pcs"])) if f["max_pcs"] else "calculatoare nelimitate", e(f["name"])))
    if is_owner(u):
        body += ("<form class='box' method='post' action='/setari'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Server (proprietar)</h2><div class='row'>"
                 "<div><label>Copie a rapoartelor și alertelor tale la</label><input name='catre' type='email' value='%s'></div>"
                 "<div><label>Ora rapoartelor</label><input name='ora' type='time' value='%s'></div>"
                 "<div><label>Alertă „nu a raportat” după (ore)</label><input name='ore_offline' type='number' min='3' value='%s'></div>"
                 "<div><label>Alerte imediate pe e-mail</label><select name='alerte'><option value='da' %s>Da</option><option value='nu' %s>Nu</option></select></div></div>"
                 "<p><button class='pri'>Salvează</button></p></form>"
                 "<form class='box' method='post' action='/setari/test'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>E-mail</h2><p class='mut'>Server SMTP: %s · de la: %s. Se schimbă pe server cu <code>sudo sanatate-monitor smtp</code>.</p><button>Trimite un e-mail de test</button></form>"
                 % (e(C("raport", "catre")), e(C("raport", "ora", "18:00")), e(offline_hours()), "selected" if C("raport", "alerte", "da") == "da" else "", "selected" if C("raport", "alerte", "da") != "da" else "",
                    e(C("smtp", "server") or "neconfigurat"), e(C("smtp", "de_la") or C("smtp", "utilizator") or "—")))
    body += ("<form class='box' method='post' action='/setari/eu'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Contul meu</h2><p class='mut' style='margin-top:0'>%s</p>"
             "<label><input type='checkbox' name='notify' value='1' %s> Primesc alertele pe e-mail</label><div class='row'><div><label>Parola actuală (doar pentru schimbarea parolei)</label><input name='vechi' type='password' autocomplete='current-password'></div>"
             "<div><label>Parola nouă (minim 10 caractere)</label><input name='noua' type='password' minlength='10' autocomplete='new-password'></div></div><p><button>Salvează</button></p></form>"
             "<form class='box' method='post' action='/setari/deconectare'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Aplicații conectate</h2><p class='mut'>%d calculatoare sunt conectate în Sănătate PC cu contul tău.</p><button>Deconectează-le pe toate</button></form>"
             "<p class='mut'>Server Dsecure Monitorizare %s</p>"
             % (e(u["email"]), "checked" if u["notify"] else "", c.execute("SELECT COUNT(*) FROM tokens WHERE user_id=? AND expires>?", (u["id"], now())).fetchone()[0], VERSION))
    return page("Setări", body, u, c, "/setari")

def view_owner(c, u, msg=""):
    codes = c.execute("SELECT k.*, f.name AS firm FROM codes k LEFT JOIN firms f ON f.id=k.firm_id ORDER BY k.created DESC LIMIT 100").fetchall()
    ctr = "".join("<tr><td class='code' style='font-size:16px'>%s</td><td>%s · %s · %s</td><td>%s</td><td>%s</td></tr>"
                  % (e(k["code"]), months_txt(k["months"]), ("%d tehnicieni" % k["max_techs"]) if k["max_techs"] else "tehnicieni nelimitați",
                     ("%d PC-uri" % k["max_pcs"]) if k["max_pcs"] else "PC-uri nelimitate", e(k["note"]),
                     ("<span class='chip c0'>folosit de %s, %s</span>" % (e(k["firm"] or "?"), e(fmt_time(k["used_at"])))) if k["used_at"] else "<span class='chip c1'>nefolosit</span>") for k in codes)
    ftr = []
    for f in c.execute("SELECT * FROM firms ORDER BY id").fetchall():
        n_t, n_pc = firm_counts(c, f["id"])
        n_o = c.execute("SELECT COUNT(*) FROM orgs WHERE firm_id=?", (f["id"],)).fetchone()[0]
        adm = ", ".join(r["email"] for r in c.execute("SELECT email FROM users WHERE firm_id=? AND role='admin'", (f["id"],)))
        own = f["id"] == u["firm_id"]
        ftr.append("<tr><td><b>%s</b>%s<div class='mut' style='font-size:13px'>%s</div></td><td>%s</td><td>%d inst. · %d tehn.%s · %d PC%s</td><td>%s</td></tr>"
                   % (e(f["name"]), " <span class='chip'>firma ta</span>" if own else "", e(adm), e(firm_plan_text(f)), n_o, n_t, ("/%d" % f["max_techs"]) if f["max_techs"] else "", n_pc, ("/%d" % f["max_pcs"]) if f["max_pcs"] else "",
                      "" if own else ("<form method='post' action='/proprietar/firma/%d' style='display:flex;gap:6px;flex-wrap:wrap;margin:0'><input type='hidden' name='csrf' value='{CSRF}'>"
                                      "<button class='sm' name='act' value='1'>+1 lună</button><button class='sm' name='act' value='12'>+12 luni</button>"
                                      "<button class='sm' name='act' value='%s'>%s</button></form>" % (f["id"], "dezactiveaza" if f["active"] else "activeaza", "Dezactivează" if f["active"] else "Activează"))))
    base = C("server", "adresa")
    body = ("<h1>Firme și coduri de acces</h1><p class='mut'>După plată, generezi un cod și i-l trimiți clientului. El își face singur contul pe <b>%s/inregistrare</b>. "
            "Un cod se folosește o singură dată: pentru o firmă nouă sau pentru prelungirea uneia existente (din Setări).</p>%s"
            "<form class='box' method='post' action='/proprietar/cod' style='max-width:820px'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Cod nou</h2>"
            "<label>Abonament</label>%s<div class='row'><div><label>Număr tehnicieni (0 = nelimitat)</label><input name='max_techs' type='number' min='0' value='3'></div>"
            "<div><label>Calculatoare monitorizate (0 = nelimitat)</label><input name='max_pcs' type='number' min='0' value='50'></div>"
            "<div><label>Notă (client, factură)</label><input name='note' placeholder='ex. Firma X, factura 12'></div></div><p><button class='pri big'>Generează codul</button></p></form>"
            "<h2>Coduri</h2><div class='scroll'><table><thead><tr><th>Cod</th><th>Ce include</th><th>Notă</th><th>Stare</th></tr></thead><tbody>%s</tbody></table></div>"
            "<h2>Firme</h2><div class='scroll'><table><thead><tr><th>Firmă</th><th>Abonament</th><th>Folosire</th><th></th></tr></thead><tbody>%s</tbody></table></div>"
            % (e(base), msg, months_seg(), ctr or "<tr><td colspan='4' class='mut'>Niciun cod încă.</td></tr>", "".join(ftr)))
    return page("Firme și coduri", body, u, c, "/proprietar")

def view_login(c, err="", email=""):
    first = c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    return page("Autentificare", "<form class='box' method='post' action='/login' style='max-width:440px;margin:40px auto'><h1>Autentificare</h1>%s%s"
                "<label>E-mail</label><input name='email' type='email' required autofocus autocomplete='username' value='%s'>"
                "<label>Parola</label><input name='parola' type='password' required autocomplete='current-password'><p><button class='pri big' style='width:100%%;justify-content:center'>Intră</button></p>"
                "<p class='mut' style='font-size:14px;margin-bottom:0'>Firmă nouă? <a href='/inregistrare'>Înregistrează-te cu codul de acces</a></p></form>"
                % (("<div class='msg err'>%s</div>" % e(err)) if err else "",
                   "<p class='mut'>Prima intrare: scrie e-mailul tău și parola actuală a panoului. Contul de proprietar se creează automat.</p>" if first else "", e(email)))

def view_register(c, err="", f=None):
    f = f or {}
    return page("Înregistrare firmă", "<form class='box' method='post' action='/inregistrare' style='max-width:520px;margin:30px auto'><h1>Înregistrare firmă</h1>"
                "<p class='mut'>Codul de acces îl primești de la Dsecure după plata abonamentului. Tu vei fi administratorul firmei: adaugi tehnicieni și instituții.</p>%s"
                "<label>Cod de acces</label><input name='cod' required autofocus placeholder='DSEC-XXXX-XXXX' value='%s' style='text-transform:uppercase'>"
                "<label>Numele firmei</label><input name='firma' required value='%s'>"
                "<label>Numele tău</label><input name='name' required value='%s'>"
                "<label>E-mail</label><input name='email' type='email' required autocomplete='username' value='%s'>"
                "<label>Parolă (minim 10 caractere)</label><input name='pw' type='password' minlength='10' required autocomplete='new-password'>"
                "<p><button class='pri big' style='width:100%%;justify-content:center'>Creează contul firmei</button></p><p class='mut' style='font-size:14px;margin-bottom:0'>Ai deja cont? <a href='/login'>Intră</a></p></form>"
                % (("<div class='msg err'>%s</div>" % e(err)) if err else "", e(f.get("cod", "")), e(f.get("firma", "")), e(f.get("name", "")), e(f.get("email", ""))))

def ok_msg(t): return "<div class='msg'>%s</div>" % e(t)
def err_msg(t): return "<div class='msg err'>%s</div>" % e(t)

# ------------------------------------------------------------------ server HTTP
class H(BaseHTTPRequestHandler):
    server_version = "DsecureMonitor/" + VERSION
    def log_message(self, fmt, *a): pass

    def ip(self): return self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()
    def cookie(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "spc": return v
        return ""

    def send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        if isinstance(body, str):
            t = self.cookie()
            body = body.replace("{CSRF}", csrf_for(t) if t else "").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
    def json(self, code, obj): self.send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
    def redirect(self, to, cookie=None):
        h = {"Location": to}
        if cookie is not None: h["Set-Cookie"] = cookie
        self.send(303, b"", headers=h)

    def body(self, limit=MAX_BODY):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit: raise ValueError("prea mare")
        return self.rfile.read(n) if n else b""
    def form(self):
        f = parse_qs(self.body().decode("utf-8", "replace"), keep_blank_values=True)
        return {k: v[0] for k, v in f.items()}
    def bearer(self):
        a = self.headers.get("Authorization") or ""
        return a[7:].strip() if a.lower().startswith("bearer ") else ""

    def do_GET(self):
        url = urlparse(self.path)
        p = url.path.rstrip("/") or "/"
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if p == "/sanatate": return self.send(200, "ok", "text/plain")
        with _db_lock, db() as c:
            if p == "/api/v2/cont":
                u = token_user(c, self.bearer())
                return self.json(200, account_json(c, u)) if u else self.json(401, {"eroare": "Sesiunea a expirat. Conectează-te din nou."})
            if p == "/login": return self.send(200, view_login(c))
            if p == "/inregistrare": return self.send(200, view_register(c, f={"cod": q.get("cod", "")}))
            if p == "/iesire": return self.redirect("/login", "spc=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax")
            u = session_user(c, self.cookie())
            if not u: return self.redirect("/login")
            r = None
            if p == "/": r = view_home(c, u, ok_msg("Bun venit! Contul firmei e gata. Începe prin a adăuga o instituție.") if "bun-venit" in q else "")
            elif p == "/institutie/noua": r = view_new_org(c, u)
            elif p == "/alerte": r = view_alerts(c, u)
            elif p == "/audituri": r = view_audits(c, u, q.get("org"))
            elif p == "/setari": r = view_settings(c, u)
            elif p == "/echipa" and is_admin(u): r = view_team(c, u)
            elif p == "/proprietar" and is_owner(u): r = view_owner(c, u)
            else:
                parts = p.strip("/").split("/")
                if len(parts) >= 2 and parts[1].isdigit():
                    i = int(parts[1])
                    if parts[0] == "institutie" and len(parts) == 2: r = view_org(c, u, i)
                    elif parts[0] == "institutie" and len(parts) == 3 and parts[2] == "raport" and can_org(c, u, i):
                        o, inner = final_report(c, i)
                        r = page("Raport final " + o["name"], "<p class='noprint'><a href='/institutie/%d' class='mut'>← %s</a> · <a href='#' onclick='print();return false'>Tipărește / PDF</a></p>%s"
                                 "<form class='box noprint' method='post' action='/institutie/%d/raport-email'><input type='hidden' name='csrf' value='{CSRF}'><label>Trimite raportul pe e-mail la</label>"
                                 "<input name='to' type='email' value='%s' required><p><button>Trimite</button></p></form>" % (i, e(o["name"]), inner, i, e(o["contact"])), u, c, "/")
                    elif parts[0] == "pc" and len(parts) == 2: r = view_pc(c, u, i)
                    elif parts[0] == "audit" and len(parts) == 2: r = view_audit(c, u, i)
            if r: return self.send(200, r)
            self.send(404, page("Negăsit", "<h1>Pagina nu există</h1><p><a href='/'>Înapoi</a></p>", u, c))

    def do_POST(self):
        p = urlparse(self.path).path.rstrip("/")
        try:
            if p == "/api/v1/raport":
                key = (self.headers.get("X-Cheie-Institutie") or "").strip()
                raw = self.body()
                try: data = json.loads(raw.decode("utf-8"))
                except Exception: return self.send(400, "JSON invalid", "text/plain; charset=utf-8")
                code, msg = ingest(key, data)
                return self.send(code, msg, "text/plain; charset=utf-8")
            if p.startswith("/api/v2/"): return self.api(p)
            if p == "/login":
                f = self.form()
                with _db_lock, db() as c:
                    u, err = authenticate(c, f.get("email"), f.get("parola"), self.ip())
                    if not u: return self.send(429 if "15 minute" in err else 401, view_login(c, err, f.get("email", "")))
                    return self.redirect("/", cookie_for(u))
            if p == "/inregistrare": return self.register(self.form())
            f = self.form()
            with _db_lock, db() as c:
                u = session_user(c, self.cookie())
                if not u: return self.redirect("/login")
                if not hmac.compare_digest(f.get("csrf", ""), csrf_for(self.cookie())):
                    return self.send(403, page("Eroare", "<h1>Sesiune expirată</h1><p><a href='/'>Înapoi</a></p>", u, c))
                return self.post_panel(c, u, p, f)
        except ValueError:
            return self.send(413, "Prea mare", "text/plain")

    def register(self, f):
        ip = self.ip()
        with _db_lock, db() as c:
            if blocked("reg:" + ip): return self.send(429, view_register(c, "Prea multe încercări. Așteaptă 15 minute.", f))
            k = find_code(c, f.get("cod"))
            if not k or k["used_at"]:
                failed("reg:" + ip)
                return self.send(400, view_register(c, "Codul nu e valid sau a fost deja folosit.", f))
            firm = (f.get("firma") or "").strip()[:120]
            if not firm: return self.send(400, view_register(c, "Scrie numele firmei.", f))
            email = (f.get("email") or "").strip().lower()
            if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone(): return self.send(400, view_register(c, "Există deja un cont cu acest e-mail.", f))
            if len(f.get("pw") or "") < 10: return self.send(400, view_register(c, "Parola trebuie să aibă cel puțin 10 caractere.", f))
            fid = c.execute("INSERT INTO firms(name, created) VALUES(?,?)", (firm, now())).lastrowid
            try: uid = create_user(c, email, f.get("name"), f.get("pw"), "admin", fid)
            except ValueError as ex:
                c.execute("DELETE FROM firms WHERE id=?", (fid,))
                return self.send(400, view_register(c, str(ex), f))
            apply_code(c, k, c.execute("SELECT * FROM firms WHERE id=?", (fid,)).fetchone())
            c.execute("UPDATE users SET last_login=? WHERE id=?", (now(), uid))
            u = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            owner_mail = C("raport", "catre")
        if owner_mail:
            threading.Thread(target=send_email, args=(owner_mail, "Firmă nouă înregistrată: %s" % firm, page_mail("Firmă nouă: " + firm, "<p>Cod folosit: %s</p><p>Administrator: %s</p>" % (e(k["code"]), e(u["email"]))), "Firma %s s-a inregistrat cu codul %s." % (firm, k["code"])), daemon=True).start()
        return self.redirect("/?bun-venit=1", cookie_for(u))

    # ---------------------------------------------------------- API pentru aplicatie
    def api(self, p):
        try: data = json.loads(self.body(MAX_AUDIT).decode("utf-8") or "{}")
        except ValueError as ex:
            if "prea mare" in str(ex): raise
            return self.json(400, {"eroare": "JSON invalid"})
        if not isinstance(data, dict): return self.json(400, {"eroare": "JSON invalid"})
        with _db_lock, db() as c:
            if p == "/api/v2/login":
                u, err = authenticate(c, data.get("email"), data.get("parola"), self.ip())
                if not u: return self.json(429 if "15 minute" in err else 401, {"eroare": err})
                out = account_json(c, u); out["token"] = new_token(c, u, data.get("dispozitiv"))
                return self.json(200, out)
            u = token_user(c, self.bearer())
            if not u: return self.json(401, {"eroare": "Sesiunea a expirat. Conectează-te din nou."})
            if p == "/api/v2/iesire":
                c.execute("DELETE FROM tokens WHERE hash=?", (hashlib.sha256(self.bearer().encode()).hexdigest(),))
                return self.json(200, {"ok": True})
            if not lic_ok(c, u): return self.json(402, {"eroare": "Abonamentul firmei a expirat (%s). Contactează administratorul firmei." % firm_plan_text(firm_of(c, u))})
            if p == "/api/v2/audit":
                code, out = store_audit(c, u, data)
                return self.json(code, out)
            if p == "/api/v2/institutie":
                try: oid, note = create_org(c, u, data.get("nume"), to_int(data.get("luni"), 12), data.get("email", ""))
                except ValueError as ex: return self.json(400, {"eroare": str(ex)})
                out = account_json(c, u); out["id"] = oid; out["mesaj"] = note
                return self.json(200, out)
            parts = p.strip("/").split("/")
            if len(parts) == 5 and parts[2] == "institutie" and parts[3].isdigit() and parts[4] == "monitorizare":
                oid = int(parts[3])
                if not can_org(c, u, oid): return self.json(403, {"eroare": "Instituția nu există în firma ta."})
                o = c.execute("SELECT * FROM orgs WHERE id=?", (oid,)).fetchone()
                _, err = org_by_key(c, o["key"])
                if err: return self.json(403, {"eroare": err})
                return self.json(200, {"server": C("server", "adresa"), "cheie": o["key"], "institutie": o["name"]})
        return self.json(404, {"eroare": "Adresă necunoscută"})

    # ---------------------------------------------------------- formularele din panou
    def post_panel(self, c, u, p, f):
        parts = p.strip("/").split("/")
        P = lambda title, body: page(title, body, u, c)
        # ---- oricine din firma (merg si cu abonamentul expirat)
        if p == "/setari/eu":
            c.execute("UPDATE users SET notify=? WHERE id=?", (1 if f.get("notify") else 0, u["id"]))
            if f.get("noua"):
                if not check_password(f.get("vechi", ""), u["pw"]): return self.send(200, view_settings(c, u, err_msg("Parola actuală e greșită.")))
                if len(f["noua"]) < 10: return self.send(200, view_settings(c, u, err_msg("Parola nouă trebuie să aibă cel puțin 10 caractere.")))
                c.execute("UPDATE users SET pw=? WHERE id=?", (hash_password(f["noua"]), u["id"]))
                u2 = c.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone()
                return self.redirect("/setari", cookie_for(u2))
            return self.send(200, view_settings(c, c.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone(), ok_msg("Salvat.")))
        if p == "/setari/deconectare":
            c.execute("DELETE FROM tokens WHERE user_id=?", (u["id"],))
            return self.send(200, view_settings(c, u, ok_msg("Toate aplicațiile au fost deconectate.")))
        if p == "/alerte/toate-vazute":
            c.execute("UPDATE alerts SET ack_at=?, ack_by=? WHERE ack_at IS NULL AND machine_id IN (SELECT m.id FROM machines m JOIN orgs o ON o.id=m.org_id WHERE %s)" % org_filter(u), (now(), u["id"]))
            return self.redirect("/alerte")
        if len(parts) == 3 and parts[0] == "alerta" and parts[1].isdigit() and parts[2] == "vazut":
            a = c.execute("SELECT a.id, m.org_id FROM alerts a JOIN machines m ON m.id=a.machine_id WHERE a.id=?", (int(parts[1]),)).fetchone()
            if a and can_org(c, u, a["org_id"]): c.execute("UPDATE alerts SET ack_at=?, ack_by=? WHERE id=?", (now(), u["id"], a["id"]))
            back = f.get("back", "/alerte")
            return self.redirect(back if back.startswith("/") and not back.startswith("//") else "/alerte")
        if len(parts) == 3 and parts[0] == "audit" and parts[1].isdigit():
            aid = int(parts[1])
            a = c.execute("SELECT * FROM audits WHERE id=?", (aid,)).fetchone()
            if not a or a["firm_id"] != u["firm_id"]: return self.send(404, P("Negăsit", "<h1>Verificarea nu există</h1>"))
            if parts[2] == "asociaza":
                oid = to_int(f.get("org_id")) or None
                if oid and not can_org(c, u, oid): return self.send(403, view_audit(c, u, aid, err_msg("Instituția nu e în firma ta.")))
                c.execute("UPDATE audits SET org_id=? WHERE id=?", (oid, aid))
                return self.send(200, view_audit(c, u, aid, ok_msg("Salvat.")))
            if parts[2] == "sterge":
                if not is_admin(u): return self.send(403, view_audit(c, u, aid, err_msg("Doar administratorul firmei poate șterge.")))
                if f.get("confirm"):
                    c.execute("DELETE FROM audits WHERE id=?", (aid,))
                    return self.redirect("/audituri")
        if p == "/setari/cod" and is_admin(u):
            if blocked("cod:%d" % u["id"]): return self.send(429, view_settings(c, u, err_msg("Prea multe încercări. Așteaptă 15 minute.")))
            k = find_code(c, f.get("cod"))
            if not k or k["used_at"]:
                failed("cod:%d" % u["id"])
                return self.send(200, view_settings(c, u, err_msg("Codul nu e valid sau a fost deja folosit.")))
            until = apply_code(c, k, firm_of(c, u))
            return self.send(200, view_settings(c, u, ok_msg("Gata! Abonamentul e valabil până la %s." % fmt_date(until))))
        if not lic_ok(c, u):
            return self.send(402, P("Abonament expirat", "<h1>Abonamentul firmei a expirat</h1><p>%s</p>" % ("<a href='/setari'>Introdu un cod nou</a>" if is_admin(u) else "Vorbește cu administratorul firmei.")))
        # ---- administrator si tehnician: adauga si actualizeaza
        if p == "/institutie/noua":
            try: oid, note = create_org(c, u, f.get("name"), to_int(f.get("luni"), 12), f.get("contact", ""), f.get("freq", "zilnic"), bool(f.get("contact")))
            except ValueError as ex: return self.send(400, view_new_org(c, u, err_msg(str(ex)), f))
            return self.send(200, view_org(c, u, oid, ok_msg("Instituția a fost adăugată. " + note + " Urmează pașii de mai jos ca să adaugi calculatoarele.")))
        if len(parts) == 3 and parts[0] == "institutie" and parts[1].isdigit():
            oid = int(parts[1])
            if not can_org(c, u, oid): return self.send(404, P("Negăsit", "<h1>Instituția nu există</h1>"))
            if parts[2] == "licenta":
                return self.send(200, view_org(c, u, oid, ok_msg(grant_license(c, u, oid, to_int(f.get("luni"), 12)))))
            if parts[2] == "salveaza":
                c.execute("UPDATE orgs SET name=?, contact=?, freq=?, report_contact=?, notes=? WHERE id=?",
                          (f.get("name", "").strip()[:120] or "Fără nume", f.get("contact", "")[:200], f.get("freq") if f.get("freq") in FREQ else "zilnic",
                           1 if f.get("report_contact") else 0, f.get("notes", "")[:1000], oid))
                return self.send(200, view_org(c, u, oid, ok_msg("Salvat.")))
            if parts[2] == "raport-email":
                o, inner = final_report(c, oid, for_mail=True)
                to = f.get("to", "").strip()[:200]
                err = send_email(to, "Raport final calculatoare — %s" % o["name"], page_mail("Raport final — " + o["name"], inner), "Raportul final este în varianta HTML a acestui e-mail.") if "@" in to else "adresă invalidă"
                return self.send(200, view_org(c, u, oid, ok_msg("Raportul a fost trimis la %s." % to) if not err else err_msg("Nu am putut trimite: " + err)))
            if parts[2] in ("sterge", "cheie-noua") and not is_admin(u):
                return self.send(403, view_org(c, u, oid, err_msg("Doar administratorul firmei poate șterge.")))
            if parts[2] == "cheie-noua":
                c.execute("UPDATE orgs SET key=? WHERE id=?", (secrets.token_urlsafe(9).replace("-", "x").replace("_", "y").upper(), oid))
                return self.send(200, view_org(c, u, oid, ok_msg("Codul de instalare a fost schimbat. Calculatoarele instalate cu codul vechi trebuie configurate din nou.")))
            if parts[2] == "sterge":
                o = c.execute("SELECT name FROM orgs WHERE id=?", (oid,)).fetchone()
                if f.get("confirm", "").strip().casefold() == o["name"].strip().casefold():
                    c.execute("DELETE FROM orgs WHERE id=?", (oid,))
                    return self.send(200, view_home(c, u, ok_msg("Instituția %s a fost ștearsă." % o["name"])))
                return self.send(200, view_org(c, u, oid, err_msg("Numele scris nu se potrivește; nu am șters nimic.")))
        if not is_admin(u): return self.send(403, P("Interzis", "<h1>Doar administratorul firmei poate face asta.</h1><p><a href='/'>Înapoi</a></p>"))
        # ---- administratorul firmei
        if len(parts) == 3 and parts[0] == "pc" and parts[1].isdigit() and parts[2] == "sterge":
            m = c.execute("SELECT org_id FROM machines WHERE id=?", (int(parts[1]),)).fetchone()
            if m and can_org(c, u, m["org_id"]): c.execute("DELETE FROM machines WHERE id=?", (int(parts[1]),))
            return self.redirect("/institutie/%d" % m["org_id"] if m else "/")
        if p == "/echipa/nou":
            fr = firm_of(c, u)
            if fr["max_techs"] and f.get("role") != "admin" and firm_counts(c, u["firm_id"])[0] >= fr["max_techs"]:
                return self.send(200, view_team(c, u, err_msg("Ai atins numărul de tehnicieni din abonament (%d)." % fr["max_techs"])))
            try:
                create_user(c, f.get("email"), f.get("name"), f.get("pw"), f.get("role"), u["firm_id"])
                return self.send(200, view_team(c, u, ok_msg("Contul pentru %s a fost creat. Trimite-i e-mailul (%s) și parola: %s" % (f.get("name", ""), f.get("email", "").strip().lower(), f.get("pw", "")))))
            except ValueError as ex:
                return self.send(200, view_team(c, u, err_msg(str(ex))))
        if len(parts) == 2 and parts[0] == "echipa" and parts[1].isdigit():
            x = c.execute("SELECT * FROM users WHERE id=? AND firm_id=?", (int(parts[1]), u["firm_id"])).fetchone()
            if not x or x["id"] == u["id"] or (x["owner"] and not is_owner(u)): return self.redirect("/echipa")
            act = f.get("act")
            if act == "sterge":
                c.execute("DELETE FROM users WHERE id=?", (x["id"],))
                return self.send(200, view_team(c, u, ok_msg("Contul %s a fost șters. Verificările lui rămân." % x["email"])))
            if act in ("dezactiveaza", "activeaza"):
                c.execute("UPDATE users SET active=? WHERE id=?", (1 if act == "activeaza" else 0, x["id"]))
                if act == "dezactiveaza": c.execute("DELETE FROM tokens WHERE user_id=?", (x["id"],))
                return self.send(200, view_team(c, u, ok_msg("Salvat.")))
            if act == "parola":
                pw = secrets.token_urlsafe(9)
                c.execute("UPDATE users SET pw=? WHERE id=?", (hash_password(pw), x["id"]))
                c.execute("DELETE FROM tokens WHERE user_id=?", (x["id"],))
                return self.send(200, view_team(c, u, ok_msg("Parola nouă pentru %s: %s (trimite-i-o)" % (x["email"], pw))))
        if p == "/setari/firma":
            c.execute("UPDATE firms SET name=? WHERE id=?", ((f.get("name") or "").strip()[:120] or "Firma mea", u["firm_id"]))
            return self.send(200, view_settings(c, u, ok_msg("Salvat.")))
        if not is_owner(u): return self.send(404, P("Negăsit", "<h1>Pagina nu există</h1>"))
        # ---- proprietarul serverului (Dsecure)
        if p == "/proprietar/cod":
            m = to_int(f.get("luni"), 12)
            code = create_code(c, m if m in MONTHS else 12, to_int(f.get("max_techs"), 0), to_int(f.get("max_pcs"), 0), f.get("note", ""))
            link = C("server", "adresa") + "/inregistrare?cod=" + quote(code)
            return self.send(200, view_owner(c, u, "<div class='msg'><div class='code'>%s</div><p style='margin:6px 0 0'>Trimite-i clientului codul sau linkul direct: <code>%s</code></p></div>" % (e(code), e(link))))
        if len(parts) == 3 and parts[0] == "proprietar" and parts[1] == "firma" and parts[2].isdigit():
            fr = c.execute("SELECT * FROM firms WHERE id=?", (int(parts[2]),)).fetchone()
            if fr and fr["id"] != u["firm_id"]:
                act = f.get("act")
                if act in ("1", "12"):
                    base = dt.date.fromisoformat(fr["plan_until"]) if fr["plan_until"] and fr["plan_until"] > today() else dt.date.today()
                    c.execute("UPDATE firms SET plan_until=?, active=1 WHERE id=?", (add_months(base, int(act)).isoformat(), fr["id"]))
                elif act in ("dezactiveaza", "activeaza"):
                    c.execute("UPDATE firms SET active=? WHERE id=?", (1 if act == "activeaza" else 0, fr["id"]))
            return self.redirect("/proprietar")
        if p == "/setari":
            ora = f.get("ora", "18:00")
            if len(ora) != 5 or ora[2] != ":": ora = "18:00"
            cfg.set("raport", "catre", f.get("catre", "").strip()[:200])
            cfg.set("raport", "ora", ora)
            cfg.set("raport", "ore_offline", str(max(3, to_int(f.get("ore_offline"), 26))))
            cfg.set("raport", "alerte", "da" if f.get("alerte") == "da" else "nu")
            save_config()
            return self.send(200, view_settings(c, u, ok_msg("Salvat. Rapoartele pleacă zilnic după ora %s." % ora)))
        if p == "/setari/test":
            err = send_email(C("raport", "catre") or u["email"], "Test — Dsecure Monitorizare", page_mail("E-mailul funcționează", "<p>Rapoartele și alertele vor ajunge la această adresă.</p>"), "E-mailul functioneaza.")
            return self.send(200, view_settings(c, u, ok_msg("E-mail trimis.") if not err else err_msg("Nu am putut trimite: " + err)))
        self.send(404, P("Negăsit", "<h1>Pagina nu există</h1>"))

def scheduled_report():
    load_config()
    try: check_offline()
    except Exception as ex: log("verificare offline: %s" % ex)
    ora = C("raport", "ora", "18:00")
    stamp = os.path.join(DATA_DIR, "ultimul_raport")
    try: last = open(stamp).read().strip()
    except Exception: last = ""
    if last == today() or dt.datetime.now().strftime("%H:%M") < ora: return
    daily_report(True)
    with open(stamp, "w") as f: f.write(today())

def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    init_db()
    if cmd == "serve":
        port = int(C("server", "port", "8080") or 8080)
        srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        log("server %s pornit pe 127.0.0.1:%d" % (VERSION, port))
        srv.serve_forever()
    elif cmd == "raport-programat":
        scheduled_report()
    elif cmd == "raport":
        out = daily_report(send="--fara-email" not in sys.argv)
        if "--fara-email" in sys.argv:
            for s, t in out: print(t + "\n")
    elif cmd == "parola":
        import getpass
        args = sys.argv[2:]
        email = next((a for a in args if "@" in a), None)
        rest = [a for a in args if "@" not in a]
        with db() as c:
            if email: u = c.execute("SELECT * FROM users WHERE email=?", (email.lower(),)).fetchone()
            else: u = c.execute("SELECT * FROM users WHERE owner=1 ORDER BY id LIMIT 1").fetchone()
            if email and not u: sys.exit("Nu există contul %s." % email)
            pw = rest[0] if rest else getpass.getpass("Parola nouă pentru %s: " % (u["email"] if u else "panou"))
            if len(pw) < 10: sys.exit("Parola trebuie să aibă cel puțin 10 caractere.")
            h = hash_password(pw)
            if u:
                c.execute("UPDATE users SET pw=?, active=1 WHERE id=?", (h, u["id"]))
                c.execute("DELETE FROM tokens WHERE user_id=?", (u["id"],))
            else:
                cfg.set("server", "parola_admin", h); save_config()
        print("Parola a fost schimbată%s." % (" pentru " + u["email"] if u else ""))
    elif cmd == "cod":
        a = sys.argv[2:] + ["", "", ""]
        with db() as c: print(create_code(c, to_int(a[0], 12), to_int(a[1], 3), to_int(a[2], 50), "din consolă"))
    elif cmd == "test-email":
        print(send_email(C("raport", "catre"), "Test — Dsecure Monitorizare", page_mail("E-mailul funcționează", "<p>OK</p>"), "OK") or "trimis")
    else:
        sys.exit(__doc__ or "comandă necunoscută")

if __name__ == "__main__":
    main()
