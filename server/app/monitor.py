#!/usr/bin/env python3
# Sanatate PC - server de monitorizare si conturi (Dsecure / DigitalSecureIt)
# Primeste rapoartele agentilor si auditurile tehnicienilor, le organizeaza pe institutii,
# afiseaza panoul, trimite alertele si rapoartele (zilnic / saptamanal / lunar).
# Doar biblioteca standard Python 3: nu are nevoie de pachete instalate cu pip.
#
#   python3 monitor.py serve                 porneste serverul web (in spatele lui Caddy)
#   python3 monitor.py raport [--fara-email] trimite acum raportul zilnic catre administrator
#   python3 monitor.py raport-programat      din timer-ul systemd (la 10 minute): rapoarte, alerte "nu a raportat"
#   python3 monitor.py parola [email]        schimba parola unui cont (implicit administratorul)
#   python3 monitor.py cont-nou EMAIL NUME [admin|tehnician]
#   python3 monitor.py test-email            trimite un e-mail de test
import base64, configparser, datetime as dt, hashlib, hmac, html, json, os, secrets, smtplib, sqlite3, sys, threading, time
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "2.0"
CONFIG_FILE = os.environ.get("SPC_CONFIG", "/etc/sanatate-monitor/config.ini")
MAX_BODY = 1024 * 1024
MAX_AUDIT = 4 * 1024 * 1024
LEVEL_TXT = {2: "Problemă", 1: "Atenție", 0: "Bun", -1: "Info"}
FREQ = {"zilnic": "Zilnic", "saptamanal": "Săptămânal (luni)", "lunar": "Lunar (pe 1)", "niciodata": "Nu trimite"}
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
def offline_hours(): return int(C("raport", "ore_offline", "26") or 26)
def to_int(v, d=0):
    try: return int(v)
    except Exception: return d
def valid_date(v):
    v = (v or "").strip()[:10]
    try: dt.date.fromisoformat(v); return v
    except Exception: return ""

# ------------------------------------------------------------------ baza de date
_db_lock = threading.RLock()
def db():
    c = sqlite3.connect(DB_FILE, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c

SCHEMA = """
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
    ("alerts", "ack_by", "INTEGER"),
    ("alerts", "ack_at", "INTEGER"),
    ("alerts", "level", "INTEGER DEFAULT 2"),
]
def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as c:
        c.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:
            cols = [r[1] for r in c.execute("PRAGMA table_info(%s)" % table)]
            if col not in cols: c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl))
        c.execute("CREATE INDEX IF NOT EXISTS alerts_open ON alerts(ack_at, created)")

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

def lic_ok(u): return bool(u and u["active"] and (u["role"] == "admin" or not u["lic_until"] or u["lic_until"] >= today()))
def lic_text(u):
    if u["role"] == "admin": return "administrator"
    if not u["lic_until"]: return "fără expirare"
    d = days_left(u["lic_until"])
    return ("expirată pe " if d is not None and d < 0 else "până la ") + fmt_date(u["lic_until"])

def is_admin(u): return bool(u) and u["role"] == "admin"
def can_org(c, u, oid):
    if is_admin(u): return True
    return c.execute("SELECT 1 FROM org_users WHERE org_id=? AND user_id=?", (oid, u["id"])).fetchone() is not None
def visible_orgs(c, u, active_only=False):
    q = "SELECT o.* FROM orgs o" + ("" if is_admin(u) else " JOIN org_users ou ON ou.org_id=o.id AND ou.user_id=%d" % u["id"])
    if active_only: q += " WHERE o.active=1"
    return c.execute(q + " ORDER BY o.name COLLATE NOCASE").fetchall()
def org_filter(u, col="o.id"):
    return "1=1" if is_admin(u) else "%s IN (SELECT org_id FROM org_users WHERE user_id=%d)" % (col, u["id"])

def create_user(c, email, name, pw, role="tehnician", lic_until=""):
    email = (email or "").strip().lower()[:200]
    if "@" not in email: raise ValueError("Adresa de e-mail nu e validă.")
    if len(pw or "") < 10: raise ValueError("Parola trebuie să aibă cel puțin 10 caractere.")
    if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone(): raise ValueError("Există deja un cont cu acest e-mail.")
    cur = c.execute("INSERT INTO users(email, name, pw, role, lic_until, created) VALUES(?,?,?,?,?,?)",
                    (email, (name or email.split("@")[0]).strip()[:120], hash_password(pw), "admin" if role == "admin" else "tehnician", valid_date(lic_until), now()))
    return cur.lastrowid

_fails = {}
def blocked(k):
    t, n = _fails.get(k, (0, 0))
    return n >= 5 and now() - t < 900
def failed(k):
    t, n = _fails.get(k, (0, 0))
    _fails[k] = (now(), (n + 1) if now() - t < 900 else 1)

def authenticate(c, email, pw, ip):
    """(user, eroare). La primul cont: e-mailul + parola veche a panoului creeaza administratorul."""
    email = (email or "").strip().lower()
    if blocked(ip) or blocked("e:" + email): return None, "Prea multe încercări. Așteaptă 15 minute."
    u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if u and check_password(pw or "", u["pw"]):
        if not u["active"]: return None, "Contul este dezactivat."
        _fails.pop(ip, None); _fails.pop("e:" + email, None)
        c.execute("UPDATE users SET last_login=? WHERE id=?", (now(), u["id"]))
        return u, None
    if not u and c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0 and "@" in email:
        load_config()
        if check_password(pw or "", C("server", "parola_admin")):
            c.execute("INSERT INTO users(email, name, pw, role, created, last_login) VALUES(?,?,?,?,?,?)",
                      (email, "Administrator", C("server", "parola_admin"), "admin", now(), now()))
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

def org_recipients(c, oid):
    """Administratorul (din setari) + tehnicienii institutiei care vor alerte."""
    to = [C("raport", "catre")]
    to += [r["email"] for r in c.execute("SELECT u.email FROM users u JOIN org_users ou ON ou.user_id=u.id WHERE ou.org_id=? AND u.active=1 AND u.notify=1", (oid,))]
    return [t for t in to if t]

# ------------------------------------------------------------------ primirea rapoartelor de la agenti
def org_by_key(c, key):
    o = c.execute("SELECT * FROM orgs WHERE key=?", (key,)).fetchone()
    if not o or not o["active"]: return None, "Codul instituției nu e valid sau instituția e dezactivată."
    if o["expires"] and o["expires"] < today(): return None, "Contractul de monitorizare al instituției a expirat."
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
            n = c.execute("SELECT COUNT(*) FROM machines WHERE org_id=?", (o["id"],)).fetchone()[0]
            if n >= o["max_pcs"]: return 403, "Instituția a atins numărul de calculatoare din contract (%d)." % o["max_pcs"]
            c.execute("INSERT INTO machines(org_id, machine_id, first_seen) VALUES(?,?,?)", (o["id"], mid, now()))
            m = c.execute("SELECT * FROM machines WHERE org_id=? AND machine_id=?", (o["id"], mid)).fetchone()
        prev = c.execute("SELECT payload FROM reports WHERE machine_id=? ORDER BY received DESC LIMIT 1", (m["id"],)).fetchone()
        score = to_int(data.get("score")); level = to_int(data.get("level"), -1) if data.get("level") is not None else -1
        payload = json.dumps(data, ensure_ascii=False)
        c.execute("INSERT INTO reports(machine_id, received, score, level, payload) VALUES(?,?,?,?,?)", (m["id"], now(), score, level, payload))
        c.execute("""UPDATE machines SET machine=?, label=?, model=?, os=?, laptop=?, app=?, last_seen=?, score=?, level=?, verdict=? WHERE id=?""",
                  (clean_str(data.get("machine"), 80), clean_str(data.get("label"), 80), clean_str(data.get("model"), 160), clean_str(data.get("os"), 200),
                   1 if data.get("laptop") else 0, clean_str(data.get("app"), 20), now(), score, level, clean_str(data.get("verdict"), 200), m["id"]))
        # cand calculatorul revine, alerta "nu a raportat" se inchide singura
        c.execute("UPDATE alerts SET ack_at=?, ack_by=NULL WHERE machine_id=? AND reason='offline' AND ack_at IS NULL", (now(), m["id"]))
        name = data.get("label") or data.get("machine") or mid
        fresh = add_alerts(c, m["id"], find_alerts(json.loads(prev["payload"]) if prev else None, data))
        to = org_recipients(c, o["id"])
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
        rows = c.execute("""SELECT m.*, o.name AS org FROM machines m JOIN orgs o ON o.id=m.org_id
                            WHERE o.active=1 AND (o.expires='' OR o.expires>=?) AND m.last_seen IS NOT NULL AND m.last_seen<?""", (today(), limit)).fetchall()
        for m in rows:
            fresh = add_alerts(c, m["id"], [("offline", "Nu a mai raportat din %s" % fmt_time(m["last_seen"]))])
            if fresh: sends.append((org_recipients(c, m["org_id"]), m["org"], m["label"] or m["machine"], fresh))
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
    if oid and not (c.execute("SELECT 1 FROM orgs WHERE id=?", (oid,)).fetchone() and can_org(c, u, oid)):
        return 403, {"eroare": "Nu ai acces la această instituție."}
    level = to_int(p.get("level"), -1) if p.get("level") is not None else -1
    cur = c.execute("""INSERT INTO audits(user_id, org_id, machine_id, machine, label, client, model, os, laptop, score, level, verdict, payload, created)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (u["id"], oid, clean_str(p.get("machine_id"), 120), clean_str(p.get("machine"), 80), clean_str(data.get("label") or p.get("label"), 80),
                     clean_str(data.get("client"), 160), clean_str(p.get("model"), 160), clean_str(p.get("os"), 200), 1 if p.get("laptop") else 0,
                     to_int(p.get("score")), level, clean_str(p.get("verdict"), 200), json.dumps(p, ensure_ascii=False), to_int(data.get("time")) or now()))
    return 200, {"id": cur.lastrowid, "url": C("server", "adresa") + "/audit/%d" % cur.lastrowid}

def account_json(c, u):
    return {"user": {"name": u["name"], "email": u["email"], "role": u["role"]},
            "license": {"ok": lic_ok(u), "until": "" if u["role"] == "admin" else u["lic_until"], "text": lic_text(u)},
            "orgs": [{"id": o["id"], "name": o["name"], "monitor": bool(o["active"] and (not o["expires"] or o["expires"] >= today()))}
                     for o in visible_orgs(c, u, active_only=True)],
            "server": C("server", "adresa"), "time": now()}

# ------------------------------------------------------------------ pagini
CSS = """
:root{color-scheme:dark;--bg:#08090a;--s1:#111313;--s2:#1b1e1d;--ln:#272b29;--ink:#eef0ea;--mut:#8e948d;--lime:#d6f27a;--ok:#7fd39b;--amb:#f0c93e;--red:#f0555c}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 "Segoe UI",system-ui,sans-serif}
a{color:var(--ink)}header{display:flex;gap:16px;align-items:center;flex-wrap:wrap;padding:14px max(4vw,16px);border-bottom:1px solid var(--ln)}
header b{font-weight:600}header nav{display:flex;gap:14px;margin-left:auto;flex-wrap:wrap;align-items:center}header nav a{color:var(--mut);text-decoration:none}header nav a:hover{color:var(--ink)}
main{padding:24px max(4vw,16px);max-width:1280px;margin:0 auto}h1{font-size:30px;font-weight:500;margin:0 0 6px;line-height:1.1}h2{font-size:20px;font-weight:500;margin:28px 0 10px}
.mut{color:var(--mut)}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:12px;margin-top:18px}
.card{background:var(--s1);border:1px solid var(--ln);border-radius:16px;padding:16px;text-decoration:none;display:block;position:relative}.card:hover{border-color:#3a3f3c}
.card.red{border-color:rgba(240,85,92,.7);box-shadow:0 0 0 1px rgba(240,85,92,.25) inset}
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
input[type=checkbox]{width:auto}
button,.btn{font:inherit;min-height:44px;padding:0 16px;border-radius:12px;border:1px solid var(--ln);background:var(--s2);color:var(--ink);cursor:pointer;text-decoration:none;display:inline-flex;align-items:center}
button.pri,.btn.pri{background:var(--lime);color:#111;border-color:var(--lime);font-weight:600}button.del{color:var(--red)}button.sm{min-height:34px;padding:0 12px;font-size:14px}
.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}.msg{padding:10px 14px;border-radius:10px;background:#1c2a12;margin-top:12px}.err{background:#2a0e0e}
.redbox{background:#1f0b0c;border:1px solid rgba(240,85,92,.5);border-radius:16px;padding:16px;margin-top:14px}
code,pre{font-family:ui-monospace,Consolas,monospace;font-size:13px;background:#0d0f0f;border:1px solid var(--ln);border-radius:8px;padding:2px 6px;overflow-wrap:anywhere}pre{padding:12px;white-space:pre-wrap}
.checks{display:flex;flex-wrap:wrap;gap:6px 18px}.checks label{display:flex;gap:8px;align-items:center;color:var(--ink);margin:4px 0}
ul{padding-left:20px}@media(max-width:600px){table{font-size:14px}h1{font-size:26px}}
@media print{header,form,.noprint{display:none!important}body{background:#fff;color:#000}.mut{color:#555}th,td{border-color:#ccc}.chip{border-color:#999}a{color:#000;text-decoration:none}}
"""

def page(title, body, u=None, open_alerts=0):
    nav = ""
    if u:
        links = [("/", "Instituții"), ("/alerte", "Alerte" + ("<span class='nbadge'>%d</span>" % open_alerts if open_alerts else "")), ("/audituri", "Audituri")]
        if is_admin(u): links.append(("/utilizatori", "Tehnicieni"))
        links += [("/setari", "Setări"), ("/iesire", "Ieșire")]
        nav = "<nav>%s<span class='mut' style='font-size:14px'>%s</span></nav>" % ("".join("<a href='%s'>%s</a>" % l for l in links), e(u["name"]))
    return ("<!DOCTYPE html><html lang='ro'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s · Dsecure Monitorizare</title><style>%s</style></head><body><header><b>Dsecure</b><span class='mut'>Sănătate PC · Monitorizare</span>%s</header><main>%s</main></body></html>"
            % (e(title), CSS, nav, body))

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
    st["audits"] = c.execute("SELECT COUNT(*) FROM audits WHERE org_id=?", (org_id,)).fetchone()[0]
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
    """Componentele, erorile si recomandarile dintr-un raport (agent sau audit)."""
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

def contract_chip(o):
    if not o["expires"]: return ""
    d = days_left(o["expires"])
    if d is None: return ""
    if d < 0: return "<span class='chip c2'>contract expirat pe %s</span>" % fmt_date(o["expires"])
    if d <= 14: return "<span class='chip c1'>contractul expiră în %d zile</span>" % d
    return "<span class='chip'>contract până la %s</span>" % fmt_date(o["expires"])

def view_home(c, u, msg=""):
    orgs = visible_orgs(c, u)
    items = []
    for o in orgs:
        s = org_stats(c, o["id"])
        items.append((-(s["alerts"] > 0), -s["l2"], o["name"].lower(), o, s))
    items.sort(key=lambda x: x[:3])
    cards = []
    for _, _, _, o, s in items:
        red = s["alerts"] > 0
        cards.append("<a class='card%s' href='/institutie/%d'>%s<h3>%s%s</h3><div class='stats'><span>%d calculatoare</span>"
                     "<span><i class='dot l0'></i>%d</span><span><i class='dot l1'></i>%d</span><span><i class='dot l2'></i>%d</span><span><i class='dot off'></i>%d nu au raportat</span></div>"
                     "<p class='mut' style='margin:8px 0 0;font-size:14px'>%d audituri%s</p><div style='margin-top:8px'>%s</div></a>"
                     % (" red" if red else "", o["id"], ("<span class='badge' title='Alerte nerezolvate'>%d</span>" % s["alerts"]) if red else "",
                        e(o["name"]), "" if o["active"] else " <span class='chip'>dezactivată</span>", s["total"], s["l0"], s["l1"], s["l2"], s["off"],
                        s["audits"], (" · rapoarte " + FREQ.get(o["freq"] or "zilnic", "").lower()) if o["contact"] and o["report_contact"] else "", contract_chip(o)))
    body = ("<h1>Instituții</h1><p class='mut'>Verde: în regulă · galben: de urmărit · roșu: problemă · gri: nu a raportat în ultimele %d ore. "
            "Cifra roșie din colț = alerte nerezolvate.</p>%s<div class='grid'>%s</div>") % (
        offline_hours(), msg, "".join(cards) or "<p class='mut'>%s</p>" % ("Nicio instituție încă. Adaug-o mai jos." if is_admin(u) else "Nu ești alocat încă la nicio instituție."))
    if is_admin(u): body += org_form(None)
    return page("Instituții", body, u, open_alert_count(c, u))

def org_form(o):
    v = (lambda k, d="": e(o[k]) if o and o[k] is not None else d)
    freq = (o["freq"] if o else "") or "zilnic"
    return ("<form class='box' method='post' action='%s'><h2 style='margin-top:0'>%s</h2><input type='hidden' name='csrf' value='{CSRF}'><div class='row'>"
            "<div><label>Numele instituției</label><input name='name' required value='%s'></div>"
            "<div><label>Număr maxim de calculatoare monitorizate</label><input name='max_pcs' type='number' min='1' value='%s'></div>"
            "<div><label>Contract de la</label><input name='contract_start' type='date' value='%s'></div>"
            "<div><label>Contract până la (gol = fără limită)</label><input name='expires' type='date' value='%s'></div>"
            "<div><label>E-mail instituție (pentru rapoarte)</label><input name='contact' type='email' value='%s'></div>"
            "<div><label>Rapoarte către instituție</label><select name='freq'>%s</select></div></div>"
            "<label><input type='checkbox' name='report_contact' value='1' %s> Trimite rapoartele și instituției</label>"
            "%s<label>Observații</label><textarea name='notes' rows='2'>%s</textarea><p><button class='pri'>%s</button></p></form>"
            % ("/institutie/%d/salveaza" % o["id"] if o else "/institutie/noua", "Setările instituției" if o else "Instituție nouă",
               v("name"), v("max_pcs", "10"), v("contract_start"), v("expires"), v("contact"),
               "".join("<option value='%s'%s>%s</option>" % (k, " selected" if k == freq else "", t) for k, t in FREQ.items()),
               "checked" if o and o["report_contact"] else "",
               ("<label><input type='checkbox' name='active' value='1' %s> Activă (dacă o dezactivezi, calculatoarele ei nu mai pot trimite)</label>" % ("checked" if o["active"] else "")) if o else "",
               v("notes"), "Salvează" if o else "Adaugă instituția"))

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
    s = org_stats(c, oid)
    base = C("server", "adresa")
    techs = c.execute("SELECT u.* FROM users u JOIN org_users ou ON ou.user_id=u.id WHERE ou.org_id=? ORDER BY u.name", (oid,)).fetchall()
    body = ("<p><a href='/' class='mut'>← Instituții</a></p><h1>%s</h1><p class='mut'>%d din %d calculatoare monitorizate · %d cu probleme · %d de urmărit · %d nu au raportat · %d audituri</p>"
            "<p>%s %s</p><p class='noprint'><a class='btn pri' href='/institutie/%d/raport'>Raport final</a></p>%s%s"
            % (e(o["name"]), s["total"], o["max_pcs"], s["l2"], s["l1"], s["off"], s["audits"], contract_chip(o),
               ("<span class='chip'>tehnicieni: %s</span>" % e(", ".join(t["name"] for t in techs))) if techs else "", oid, msg,
               alerts_box(c, "o.id=?", (oid,), u, "/institutie/%d" % oid)))
    body += ("<h2>Calculatoare monitorizate</h2><div class='scroll'><table><thead><tr><th>Calculator</th><th>Ultimul raport</th><th class='num'>Scor</th><th>Componente cu probleme</th><th>Erori în ultimele 24 h</th><th>Ultimul audit</th></tr></thead><tbody>%s</tbody></table></div>"
             % ("".join(rows) or "<tr><td colspan='6' class='mut'>Niciun calculator monitorizat încă. Din Sănătate PC: Cont → instituția → Monitorizare, sau cu codul de mai jos.</td></tr>"))
    monitored = set(m["machine_id"] for m in ms)
    extra = [a for mid, a in audit_by.items() if mid not in monitored]
    if extra:
        body += ("<h2>Calculatoare doar auditate (fără monitorizare)</h2><div class='scroll'><table><thead><tr><th>Calculator</th><th>Audit</th><th>Tehnician</th><th class='num'>Scor</th><th>Verdict</th></tr></thead><tbody>%s</tbody></table></div>"
                 % "".join("<tr><td><i class='dot l%d'></i><a href='/audit/%d'>%s</a><div class='mut' style='font-size:13px'>%s</div></td><td>%s</td><td>%s</td><td class='num'>%s</td><td>%s</td></tr>"
                           % (lv(a["level"]), a["id"], e(a["label"] or a["machine"]), e(a["model"]), e(fmt_time(a["created"])), e(a["tech"] or "—"), e(a["score"]), e(a["verdict"])) for a in extra))
    body += "<p class='noprint'><a href='/audituri?org=%d'>Toate auditurile instituției (%d) →</a></p>" % (oid, len(audits))
    body += ("<div class='box noprint'><h2 style='margin-top:0'>Instalare monitorizare pe calculatoare</h2><p>Cel mai simplu: în Sănătate PC → <b>Cont</b>, alegi instituția și apeși <b>Monitorizează</b>. Sau manual, în <b>Monitorizare</b>: serverul <code>%s</code> și codul:</p>"
             "<pre>%s</pre><p class='mut'>Pentru multe calculatoare deodată (ca administrator):</p><pre>SanatatePC.exe --monitor-install --server=%s --cheie=%s --eticheta=\"Nume PC\"</pre>"
             % (e(base), e(o["key"]), e(base), e(o["key"])))
    if is_admin(u):
        body += ("<form method='post' action='/institutie/%d/cheie-noua' style='display:inline'><input type='hidden' name='csrf' value='{CSRF}'><button>Generează alt cod</button></form>"
                 " <span class='mut' style='font-size:14px'>Codul vechi nu mai merge, iar calculatoarele deja instalate trebuie configurate din nou.</span>" % oid)
    body += "</div>"
    if is_admin(u):
        all_t = c.execute("SELECT * FROM users WHERE active=1 AND role='tehnician' ORDER BY name").fetchall()
        tid = set(t["id"] for t in techs)
        body += ("<form class='box' method='post' action='/institutie/%d/tehnicieni'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Tehnicieni la această instituție</h2>"
                 "<p class='mut'>Tehnicienii bifați văd instituția, îi adaugă calculatoare din aplicație și primesc alertele ei. Administratorii le văd pe toate.</p><div class='checks'>%s</div><p><button>Salvează tehnicienii</button></p></form>"
                 % (oid, "".join("<label><input type='checkbox' name='t%d' value='1' %s> %s <span class='mut'>%s</span></label>" % (t["id"], "checked" if t["id"] in tid else "", e(t["name"]), e(t["email"])) for t in all_t)
                    or "<span class='mut'>Niciun tehnician încă. Adaugă din pagina Tehnicieni.</span>"))
        body += org_form(o)
        body += ("<form class='box' method='post' action='/institutie/%d/sterge'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Ștergere</h2>"
                 "<p class='mut'>Șterge instituția, calculatoarele monitorizate și istoricul lor (auditurile rămân în conturi, fără instituție). Scrie numele instituției ca să confirmi.</p><input name='confirm' placeholder='%s'><p><button class='del'>Șterge definitiv</button></p></form>" % (oid, e(o["name"])))
    return page(o["name"], body, u, open_alert_count(c, u))

def final_report(c, oid, for_mail=False):
    """Raportul final al institutiei: fiecare calculator, cine l-a verificat, starea si ce trebuie facut."""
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
            if r: src = (json.loads(r["payload"]), r["received"], "monitorizare")
        if a and (not src or a["created"] > src[1]): src = (json.loads(a["payload"]), a["created"], "audit")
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
    body += "<div class='scroll'>%s<thead><tr><th>Calculator</th><th>Audit (data, tehnician)</th><th>Monitorizat</th><th class='num'>Scor</th><th>Stare</th></tr></thead><tbody>%s</tbody></table></div>" % (
        st, "".join(rows) or "<tr><td colspan='5' class='mut'>Niciun calculator încă.</td></tr>")
    if todo:
        body += "<h2>Ce trebuie făcut</h2><ul>%s</ul>" % "".join("<li><b>%s</b> — %s <span class='chip c%d'>%s</span>%s</li>" % (
            e(n), e(r.get("a")), 2 if p == 1 else 1, "Urgent" if p == 1 else "Recomandat", ("<div class='mut'>%s</div>" % e(r.get("d"))) if r.get("d") else "") for p, n, r in todo[:80])
    return o, body

# ------------------------------------------------------------------ rapoarte periodice catre institutii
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
    d0 = dt.date.today()
    with db() as c:
        c.execute("DELETE FROM reports WHERE received < ?", (now() - 400 * 86400,))
        c.execute("DELETE FROM alerts WHERE created < ? AND ack_at IS NOT NULL", (now() - 400 * 86400,))
        c.execute("DELETE FROM tokens WHERE expires < ?", (now(),))
        orgs = c.execute("SELECT * FROM orgs WHERE active=1 ORDER BY name COLLATE NOCASE").fetchall()
        total_bad = total_off = 0
        sections_html = []; sections_txt = []; per_org = []
        for o in orgs:
            s, block, t = org_period_block(c, o, 1)
            if s["total"]:
                total_bad += s["l2"]; total_off += s["off"]
                sections_html.append(block); sections_txt.append(t)
            days = due_freq(o["freq"] or "zilnic", d0)
            if days and o["report_contact"] and o["contact"] and s["total"] and o["last_sent"] != d0.isoformat():
                per_org.append((o, days))
        open_n = c.execute("SELECT COUNT(*) FROM alerts WHERE ack_at IS NULL").fetchone()[0]
        exp = [o for o in orgs if o["expires"] and days_left(o["expires"]) is not None and days_left(o["expires"]) <= 14]
        lic = [u for u in c.execute("SELECT * FROM users WHERE active=1 AND role='tehnician' AND lic_until<>''") if days_left(u["lic_until"]) is not None and days_left(u["lic_until"]) <= 14]
    notes = []
    if open_n: notes.append("<p style='color:#f0555c;font-weight:600'>🔴 %d alerte nerezolvate</p>" % open_n)
    for o in exp:
        dl = days_left(o["expires"])
        notes.append("<p style='color:#f0c93e'>Contractul cu %s %s (%s).</p>" % (e(o["name"]), "a expirat" if dl < 0 else "expiră în %d zile" % dl, fmt_date(o["expires"])))
    for u in lic:
        dl = days_left(u["lic_until"])
        notes.append("<p style='color:#f0c93e'>Licența tehnicianului %s %s (%s).</p>" % (e(u["name"]), "a expirat" if dl < 0 else "expiră în %d zile" % dl, fmt_date(u["lic_until"])))
    today_s = d0.strftime("%d.%m.%Y")
    summary = ("%d cu probleme" % total_bad if total_bad else "fără probleme grave") + (", %d nu au raportat" % total_off if total_off else "") + (", %d alerte deschise" % open_n if open_n else "")
    subject = "Raport zilnic monitorizare %s — %s" % (today_s, summary)
    base = C("server", "adresa")
    body = page_mail("Raport zilnic — %s" % today_s, "".join(notes) + ("".join(sections_html) or "<p>Nicio instituție cu calculatoare încă.</p>")
                     + "<p style='margin-top:24px'><a href='%s' style='color:#d6f27a'>Deschide panoul</a></p>" % e(base))
    text = subject + "\n\n" + "\n\n".join(sections_txt) + "\n\n" + base
    if not send: return subject, text
    err = send_email(C("raport", "catre"), subject, body, text)
    log("raport zilnic: " + ("trimis" if not err else "eroare: " + err))
    for o, days in per_org:
        send_org_report(o["id"], days)
    return subject, text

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

# ------------------------------------------------------------------ pagini: audituri, alerte, tehnicieni, setari
def view_audits(c, u, org=None):
    q = """SELECT a.*, u.name AS tech, o.name AS org FROM audits a LEFT JOIN users u ON u.id=a.user_id LEFT JOIN orgs o ON o.id=a.org_id WHERE """
    params = []
    if is_admin(u): q += "1=1"
    else: q += "(a.user_id=? OR %s)" % org_filter(u, "a.org_id"); params.append(u["id"])
    if org == "fara": q += " AND a.org_id IS NULL"
    elif org: q += " AND a.org_id=?"; params.append(to_int(org))
    rows = c.execute(q + " ORDER BY a.created DESC LIMIT 500", params).fetchall()
    opts = "<option value=''>Toate</option><option value='fara'%s>Fără instituție</option>" % (" selected" if org == "fara" else "") + "".join(
        "<option value='%d'%s>%s</option>" % (o["id"], " selected" if str(o["id"]) == str(org) else "", e(o["name"])) for o in visible_orgs(c, u))
    tr = "".join("<tr><td><i class='dot l%d'></i><a href='/audit/%d'>%s</a><div class='mut' style='font-size:13px'>%s</div></td><td>%s</td><td>%s</td><td>%s</td><td class='num'>%s</td><td>%s</td></tr>"
                 % (lv(r["level"]), r["id"], e(r["label"] or r["machine"]), e(r["model"]), e(r["org"] or ("client: " + r["client"] if r["client"] else "—")),
                    e(r["tech"] or "—"), e(fmt_time(r["created"])), e(r["score"]), e(r["verdict"])) for r in rows)
    body = ("<h1>Audituri</h1><p class='mut'>Calculatoarele verificate din Sănătate PC și salvate în cont. %s</p>"
            "<form method='get' action='/audituri' class='noprint' style='max-width:360px'><label>Instituție</label><select name='org' onchange='this.form.submit()'>%s</select></form>"
            "<div class='scroll' style='margin-top:14px'><table><thead><tr><th>Calculator</th><th>Instituție / client</th><th>Tehnician</th><th>Data</th><th class='num'>Scor</th><th>Verdict</th></tr></thead><tbody>%s</tbody></table></div>"
            % ("Vezi toate auditurile." if is_admin(u) else "Vezi auditurile tale și pe cele de la instituțiile tale.", opts, tr or "<tr><td colspan='6' class='mut'>Niciun audit.</td></tr>"))
    return page("Audituri", body, u, open_alert_count(c, u))

def can_audit(c, u, a):
    return is_admin(u) or a["user_id"] == u["id"] or (a["org_id"] and can_org(c, u, a["org_id"]))

def view_audit(c, u, aid, msg=""):
    a = c.execute("SELECT a.*, u.name AS tech, o.name AS org FROM audits a LEFT JOIN users u ON u.id=a.user_id LEFT JOIN orgs o ON o.id=a.org_id WHERE a.id=?", (aid,)).fetchone()
    if not a or not can_audit(c, u, a): return None
    d = json.loads(a["payload"])
    back = ("/institutie/%d" % a["org_id"], a["org"]) if a["org_id"] else ("/audituri", "Audituri")
    body = ("<p class='noprint'><a href='%s' class='mut'>← %s</a></p><h1>%s</h1><p class='mut'>%s · %s · %s · audit %s de %s · scor %s%s</p>%s<h2>%s</h2>"
            % (back[0], e(back[1]), e(a["label"] or a["machine"]), e(a["machine"]), e(a["model"]), e(a["os"]), e(fmt_time(a["created"])), e(a["tech"] or "—"), e(a["score"]),
               (" · client: " + e(a["client"])) if a["client"] else "", msg, e(a["verdict"])))
    body += render_payload(d, with_day=bool(d.get("day")))
    others = c.execute("SELECT id, created, score FROM audits WHERE machine_id=? AND id<>? ORDER BY created DESC LIMIT 10", (a["machine_id"], aid)).fetchall()
    if others:
        body += "<h2>Alte audituri ale acestui calculator</h2><ul>%s</ul>" % "".join("<li><a href='/audit/%d'>%s</a> · scor %s</li>" % (r["id"], e(fmt_time(r["created"])), e(r["score"])) for r in others)
    orgs = visible_orgs(c, u)
    body += ("<form class='box noprint' method='post' action='/audit/%d/asociaza'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Asociază instituției</h2>"
             "<p class='mut'>Auditul intră în raportul final al instituției alese.</p><select name='org_id'><option value=''>Fără instituție</option>%s</select><p><button>Salvează</button></p></form>"
             % (aid, "".join("<option value='%d'%s>%s</option>" % (o["id"], " selected" if o["id"] == a["org_id"] else "", e(o["name"])) for o in orgs)))
    if is_admin(u) or a["user_id"] == u["id"]:
        body += ("<form class='box noprint' method='post' action='/audit/%d/sterge'><input type='hidden' name='csrf' value='{CSRF}'><p class='mut' style='margin-top:0'>Șterge acest audit din cont.</p>"
                 "<label><input type='checkbox' name='confirm' value='1' required> Da, șterge-l</label><p><button class='del'>Șterge auditul</button></p></form>" % aid)
    return page(a["label"] or a["machine"] or "Audit", body, u, open_alert_count(c, u))

def view_pc(c, u, mid, msg=""):
    m = c.execute("SELECT m.*, o.name AS org FROM machines m JOIN orgs o ON o.id=m.org_id WHERE m.id=?", (mid,)).fetchone()
    if not m or not can_org(c, u, m["org_id"]): return None
    last = c.execute("SELECT * FROM reports WHERE machine_id=? ORDER BY received DESC LIMIT 1", (mid,)).fetchone()
    d = json.loads(last["payload"]) if last else {}
    hist = c.execute("SELECT date(received,'unixepoch','localtime') AS d, MIN(score) AS s, MAX(level) AS l FROM reports WHERE machine_id=? GROUP BY d ORDER BY d DESC LIMIT 30", (mid,)).fetchall()
    hrows = "".join("<tr><td>%s</td><td class='num'>%s</td><td><span class='chip c%d'>%s</span></td></tr>" % (e(h["d"]), e(h["s"]), lv(h["l"]), LEVEL_TXT.get(h["l"], "")) for h in hist)
    audits = c.execute("SELECT a.id, a.created, a.score, u.name AS tech FROM audits a LEFT JOIN users u ON u.id=a.user_id WHERE a.machine_id=? ORDER BY a.created DESC LIMIT 10", (m["machine_id"],)).fetchall()
    body = ("<p><a href='/institutie/%d' class='mut'>← %s</a></p><h1>%s</h1><p class='mut'>%s · %s · %s · ultimul raport: %s · scor %s</p>%s%s"
            % (m["org_id"], e(m["org"]), e(m["label"] or m["machine"]), e(m["machine"]), e(m["model"]), e(m["os"]), e(fmt_time(m["last_seen"])), e(m["score"]), msg,
               alerts_box(c, "m.id=?", (mid,), u, "/pc/%d" % mid)))
    body += "<h2>%s</h2>" % e(d.get("verdict", ""))
    body += render_payload(d)
    if audits:
        body += "<h2>Audituri</h2><ul>%s</ul>" % "".join("<li><a href='/audit/%d'>%s</a> · %s · scor %s</li>" % (a["id"], e(fmt_time(a["created"])), e(a["tech"] or "—"), e(a["score"])) for a in audits)
    body += "<h2>Istoric (ultimele 30 de zile)</h2><div class='scroll'><table><thead><tr><th>Zi</th><th class='num'>Scor minim</th><th>Cea mai gravă stare</th></tr></thead><tbody>%s</tbody></table></div>" % hrows
    if is_admin(u):
        body += ("<form class='box' method='post' action='/pc/%d/sterge'><input type='hidden' name='csrf' value='{CSRF}'><p class='mut' style='margin-top:0'>Scoate calculatorul din monitorizare (eliberează un loc din contract). "
                 "Dacă agentul e încă instalat pe el, va apărea din nou la următorul raport.</p><button class='del'>Scoate calculatorul</button></form>" % mid)
    return page(m["label"] or m["machine"] or "Calculator", body, u, open_alert_count(c, u))

def view_alerts(c, u, all_=False):
    body = "<h1>Alerte</h1><p class='mut'>Problemele grave: componente care au devenit roșii, ecrane albastre, sectoare defecte, erori hardware, calculatoare care nu mai raportează. Apasă „Rezolvat” după ce te-ai ocupat de ele.</p>"
    body += alerts_box(c, "1=1", (), u, "/alerte") or "<div class='msg'>Nicio alertă nerezolvată.</div>"
    if open_alert_count(c, u):
        body += "<form method='post' action='/alerte/toate-vazute' class='noprint' style='margin-top:10px'><input type='hidden' name='csrf' value='{CSRF}'><button>Marchează toate ca rezolvate</button></form>"
    rows = c.execute("""SELECT a.*, m.label, m.machine, m.id AS mid, o.name AS org, us.name AS who FROM alerts a JOIN machines m ON m.id=a.machine_id JOIN orgs o ON o.id=m.org_id
                        LEFT JOIN users us ON us.id=a.ack_by WHERE a.ack_at IS NOT NULL AND %s ORDER BY a.created DESC LIMIT 200""" % org_filter(u)).fetchall()
    tr = "".join("<tr><td>%s</td><td>%s</td><td><a href='/pc/%d'>%s</a></td><td>%s</td><td class='mut'>%s</td></tr>" % (
        e(fmt_time(r["created"])), e(r["org"]), r["mid"], e(r["label"] or r["machine"]), e(r["text"]),
        e(("rezolvat de %s, %s" % (r["who"], fmt_time(r["ack_at"]))) if r["who"] else "închisă automat, " + fmt_time(r["ack_at"]))) for r in rows)
    body += "<h2>Istoric</h2><div class='scroll'><table><thead><tr><th>Când</th><th>Instituție</th><th>Calculator</th><th>Problemă</th><th>Rezolvare</th></tr></thead><tbody>%s</tbody></table></div>" % (tr or "<tr><td colspan='5' class='mut'>—</td></tr>")
    return page("Alerte", body, u, open_alert_count(c, u))

def view_users(c, u, msg=""):
    us = c.execute("SELECT * FROM users ORDER BY role, name COLLATE NOCASE").fetchall()
    cards = []
    for x in us:
        orgs = ", ".join(r["name"] for r in c.execute("SELECT o.name FROM orgs o JOIN org_users ou ON ou.org_id=o.id WHERE ou.user_id=? ORDER BY o.name", (x["id"],)))
        n_aud = c.execute("SELECT COUNT(*) FROM audits WHERE user_id=?", (x["id"],)).fetchone()[0]
        ok = lic_ok(x)
        cards.append("<form class='box' method='post' action='/utilizator/%d'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>%s <span class='chip %s'>%s</span>%s</h2>"
                     "<p class='mut' style='margin:0'>%s · %s · %d audituri · ultima intrare %s%s</p><div class='row'>"
                     "<div><label>Nume</label><input name='name' value='%s'></div>"
                     "<div><label>Licență până la (gol = fără limită)</label><input name='lic_until' type='date' value='%s'></div>"
                     "<div><label>Rol</label><select name='role'><option value='tehnician'%s>Tehnician</option><option value='admin'%s>Administrator</option></select></div>"
                     "<div><label>Parolă nouă (opțional, min. 10)</label><input name='pw' type='password' minlength='10' autocomplete='new-password'></div></div>"
                     "<div class='checks'><label><input type='checkbox' name='active' value='1' %s> Cont activ</label><label><input type='checkbox' name='notify' value='1' %s> Primește alertele instituțiilor lui pe e-mail</label></div>"
                     "<p><button>Salvează</button></p></form>"
                     % (x["id"], e(x["name"]), "c0" if ok else "c2", "licență activă" if ok else "licență inactivă", "" if x["active"] else " <span class='chip c2'>dezactivat</span>",
                        e(x["email"]), e(lic_text(x)), n_aud, e(fmt_time(x["last_login"])), (" · instituții: " + e(orgs)) if orgs else "",
                        e(x["name"]), e(x["lic_until"]), "" if x["role"] == "admin" else " selected", " selected" if x["role"] == "admin" else "",
                        "checked" if x["active"] else "", "checked" if x["notify"] else ""))
    body = ("<h1>Tehnicieni și licențe</h1><p class='mut'>Fiecare tehnician se loghează în Sănătate PC cu contul lui. Licența Pro e valabilă cât e data de mai jos; "
            "fără internet, aplicația o păstrează încă 7 zile de la ultima verificare.</p>%s"
            "<form class='box' method='post' action='/utilizator/nou'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Cont nou</h2><div class='row'>"
            "<div><label>E-mail</label><input name='email' type='email' required></div><div><label>Nume</label><input name='name' required></div>"
            "<div><label>Parolă inițială (min. 10 caractere)</label><input name='pw' type='text' minlength='10' required autocomplete='off' value='%s'></div>"
            "<div><label>Licență până la (gol = fără limită)</label><input name='lic_until' type='date'></div>"
            "<div><label>Rol</label><select name='role'><option value='tehnician'>Tehnician</option><option value='admin'>Administrator</option></select></div></div>"
            "<p class='mut' style='font-size:14px'>Trimite-i tehnicianului e-mailul și parola; o poate schimba din panou → Setări.</p><p><button class='pri'>Creează contul</button></p></form>%s"
            % (msg, e(secrets.token_urlsafe(9)), "".join(cards)))
    return page("Tehnicieni", body, u, open_alert_count(c, u))

def view_settings(c, u, msg=""):
    body = "<h1>Setări</h1>%s" % msg
    if is_admin(u):
        body += ("<form class='box' method='post' action='/setari'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Raportul zilnic și alertele</h2><div class='row'>"
                 "<div><label>Trimite raportul zilnic și alertele la (e-mail)</label><input name='catre' type='email' value='%s'></div>"
                 "<div><label>Ora rapoartelor</label><input name='ora' type='time' value='%s'></div>"
                 "<div><label>Alertă „nu a raportat” după (ore)</label><input name='ore_offline' type='number' min='3' value='%s'></div>"
                 "<div><label>Alerte imediate pe e-mail</label><select name='alerte'><option value='da' %s>Da</option><option value='nu' %s>Nu</option></select></div></div>"
                 "<p class='mut' style='font-size:14px'>Rapoartele către instituții pleacă la aceeași oră, după frecvența aleasă la fiecare instituție.</p>"
                 "<p><button class='pri'>Salvează</button></p></form>"
                 "<form class='box' method='post' action='/setari/test'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>E-mail</h2><p class='mut'>Server SMTP: %s · de la: %s. Datele SMTP se schimbă pe server cu <code>sudo sanatate-monitor smtp</code>.</p><button>Trimite un e-mail de test</button></form>"
                 % (e(C("raport", "catre")), e(C("raport", "ora", "18:00")), e(offline_hours()), "selected" if C("raport", "alerte", "da") == "da" else "", "selected" if C("raport", "alerte", "da") != "da" else "",
                    e(C("smtp", "server") or "neconfigurat"), e(C("smtp", "de_la") or C("smtp", "utilizator") or "—")))
    body += ("<form class='box' method='post' action='/setari/parola'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Parola ta</h2><p class='mut'>%s · %s</p><div class='row'><div><label>Parola actuală</label><input name='vechi' type='password' required autocomplete='current-password'></div>"
             "<div><label>Parola nouă (minim 10 caractere)</label><input name='noua' type='password' required minlength='10' autocomplete='new-password'></div></div><p><button>Schimbă parola</button></p></form>"
             "<form class='box' method='post' action='/setari/deconectare'><input type='hidden' name='csrf' value='{CSRF}'><h2 style='margin-top:0'>Aplicații conectate</h2><p class='mut'>%d calculatoare sunt logate în Sănătate PC cu contul tău.</p><button>Deconectează-le pe toate</button></form>"
             "<p class='mut'>Server de monitorizare %s</p>"
             % (e(u["email"]), e(lic_text(u)), c.execute("SELECT COUNT(*) FROM tokens WHERE user_id=? AND expires>?", (u["id"], now())).fetchone()[0], VERSION))
    return page("Setări", body, u, open_alert_count(c, u))

def view_login(c, err=""):
    first = c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    return page("Autentificare", "<form class='box' method='post' action='/login' style='max-width:420px;margin:40px auto'><h1>Autentificare</h1>%s%s"
                "<label>E-mail</label><input name='email' type='email' required autofocus autocomplete='username'>"
                "<label>Parola</label><input name='parola' type='password' required autocomplete='current-password'><p><button class='pri'>Intră</button></p></form>"
                % (("<div class='msg err'>%s</div>" % e(err)) if err else "",
                   "<p class='mut'>Prima intrare: scrie e-mailul tău și parola actuală a panoului. Contul tău de administrator se creează automat.</p>" if first else ""))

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
            body = body.replace("{CSRF}", csrf_for(self.cookie()) if self.cookie() else "").encode("utf-8")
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
                return self.json(200, account_json(c, u)) if u else self.json(401, {"eroare": "Sesiunea a expirat. Loghează-te din nou."})
            if p == "/login": return self.send(200, view_login(c))
            if p == "/iesire": return self.redirect("/login", "spc=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax")
            u = session_user(c, self.cookie())
            if not u: return self.redirect("/login")
            r = None
            if p == "/": r = view_home(c, u)
            elif p == "/alerte": r = view_alerts(c, u)
            elif p == "/audituri": r = view_audits(c, u, q.get("org"))
            elif p == "/setari": r = view_settings(c, u)
            elif p == "/utilizatori" and is_admin(u): r = view_users(c, u)
            else:
                parts = p.strip("/").split("/")
                if len(parts) >= 2 and parts[1].isdigit():
                    i = int(parts[1])
                    if parts[0] == "institutie" and len(parts) == 2: r = view_org(c, u, i)
                    elif parts[0] == "institutie" and len(parts) == 3 and parts[2] == "raport" and can_org(c, u, i):
                        o, inner = final_report(c, i)
                        r = page("Raport final " + o["name"], "<p class='noprint'><a href='/institutie/%d' class='mut'>← %s</a> · <a href='#' onclick='print();return false'>Tipărește / PDF</a></p>%s"
                                 "<form class='box noprint' method='post' action='/institutie/%d/raport-email'><input type='hidden' name='csrf' value='{CSRF}'><label>Trimite raportul pe e-mail la</label>"
                                 "<input name='to' type='email' value='%s' required><p><button>Trimite</button></p></form>" % (i, e(o["name"]), inner, i, e(o["contact"])), u, open_alert_count(c, u))
                    elif parts[0] == "pc" and len(parts) == 2: r = view_pc(c, u, i)
                    elif parts[0] == "audit" and len(parts) == 2: r = view_audit(c, u, i)
            if r: return self.send(200, r)
            self.send(404, page("Negăsit", "<h1>Pagina nu există</h1><p><a href='/'>Înapoi</a></p>", u))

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
                    if not u: return self.send(429 if "15 minute" in err else 401, view_login(c, err))
                    return self.redirect("/", "spc=%s; Max-Age=43200; Path=/; HttpOnly; Secure; SameSite=Lax" % make_session(u))
            f = self.form()
            with _db_lock, db() as c:
                u = session_user(c, self.cookie())
                if not u: return self.redirect("/login")
                if not hmac.compare_digest(f.get("csrf", ""), csrf_for(self.cookie())):
                    return self.send(403, page("Eroare", "<h1>Sesiune expirată</h1><p><a href='/'>Înapoi</a></p>", u))
                return self.post_panel(c, u, p, f)
        except ValueError:
            return self.send(413, "Prea mare", "text/plain")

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
            if not u: return self.json(401, {"eroare": "Sesiunea a expirat. Loghează-te din nou."})
            if p == "/api/v2/iesire":
                c.execute("DELETE FROM tokens WHERE hash=?", (hashlib.sha256(self.bearer().encode()).hexdigest(),))
                return self.json(200, {"ok": True})
            if not lic_ok(u): return self.json(402, {"eroare": "Licența contului a expirat (%s). Contactează administratorul." % lic_text(u)})
            if p == "/api/v2/audit":
                code, out = store_audit(c, u, data)
                return self.json(code, out)
            parts = p.strip("/").split("/")
            if len(parts) == 5 and parts[2] == "institutie" and parts[3].isdigit() and parts[4] == "monitorizare":
                oid = int(parts[3])
                o = c.execute("SELECT * FROM orgs WHERE id=?", (oid,)).fetchone()
                if not o or not can_org(c, u, oid): return self.json(403, {"eroare": "Nu ai acces la această instituție."})
                _, err = org_by_key(c, o["key"])
                if err: return self.json(403, {"eroare": err})
                return self.json(200, {"server": C("server", "adresa"), "cheie": o["key"], "institutie": o["name"]})
        return self.json(404, {"eroare": "Adresă necunoscută"})

    # ---------------------------------------------------------- formularele din panou
    def post_panel(self, c, u, p, f):
        parts = p.strip("/").split("/")
        oa = lambda: open_alert_count(c, u)
        if p == "/setari/parola":
            if not check_password(f.get("vechi", ""), u["pw"]): return self.send(200, view_settings(c, u, err_msg("Parola actuală e greșită.")))
            if len(f.get("noua", "")) < 10: return self.send(200, view_settings(c, u, err_msg("Parola nouă trebuie să aibă cel puțin 10 caractere.")))
            c.execute("UPDATE users SET pw=? WHERE id=?", (hash_password(f["noua"]), u["id"]))
            u2 = c.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone()
            return self.redirect("/setari", "spc=%s; Max-Age=43200; Path=/; HttpOnly; Secure; SameSite=Lax" % make_session(u2))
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
            if not a or not can_audit(c, u, a): return self.send(404, page("Negăsit", "<h1>Auditul nu există</h1>", u))
            if parts[2] == "asociaza":
                oid = to_int(f.get("org_id")) or None
                if oid and not can_org(c, u, oid): return self.send(403, view_audit(c, u, aid, err_msg("Nu ai acces la instituția aleasă.")))
                c.execute("UPDATE audits SET org_id=? WHERE id=?", (oid, aid))
                return self.send(200, view_audit(c, u, aid, ok_msg("Salvat.")))
            if parts[2] == "sterge" and f.get("confirm") and (is_admin(u) or a["user_id"] == u["id"]):
                c.execute("DELETE FROM audits WHERE id=?", (aid,))
                return self.redirect("/audituri")
        if len(parts) == 3 and parts[0] == "institutie" and parts[1].isdigit() and parts[2] == "raport-email" and can_org(c, u, int(parts[1])):
            o, inner = final_report(c, int(parts[1]), for_mail=True)
            to = f.get("to", "").strip()[:200]
            err = send_email(to, "Raport final calculatoare — %s" % o["name"], page_mail("Raport final — " + o["name"], inner), "Raportul final este în varianta HTML a acestui e-mail.") if "@" in to else "adresă invalidă"
            return self.send(200, view_org(c, u, o["id"], ok_msg("Raportul a fost trimis la %s." % to) if not err else err_msg("Nu am putut trimite: " + err)))
        if not is_admin(u): return self.send(403, page("Interzis", "<h1>Doar administratorul poate face asta.</h1><p><a href='/'>Înapoi</a></p>", u, oa()))
        # ---- doar administrator
        if p == "/institutie/noua":
            name = f.get("name", "").strip()[:120]
            if not name: return self.send(400, view_home(c, u, err_msg("Scrie numele instituției.")))
            key = secrets.token_urlsafe(9).replace("-", "x").replace("_", "y").upper()
            cur = c.execute("INSERT INTO orgs(name, key, contact, max_pcs, expires, contract_start, freq, report_contact, notes, created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (name, key, f.get("contact", "")[:200], max(1, to_int(f.get("max_pcs"), 10)), valid_date(f.get("expires")), valid_date(f.get("contract_start")),
                             f.get("freq") if f.get("freq") in FREQ else "zilnic", 1 if f.get("report_contact") else 0, f.get("notes", "")[:1000], now()))
            return self.redirect("/institutie/%d" % cur.lastrowid)
        if len(parts) == 3 and parts[0] == "institutie" and parts[1].isdigit():
            oid = int(parts[1])
            if parts[2] == "salveaza":
                c.execute("UPDATE orgs SET name=?, contact=?, max_pcs=?, expires=?, contract_start=?, freq=?, report_contact=?, active=?, notes=? WHERE id=?",
                          (f.get("name", "").strip()[:120] or "Fără nume", f.get("contact", "")[:200], max(1, to_int(f.get("max_pcs"), 10)), valid_date(f.get("expires")),
                           valid_date(f.get("contract_start")), f.get("freq") if f.get("freq") in FREQ else "zilnic",
                           1 if f.get("report_contact") else 0, 1 if f.get("active") else 0, f.get("notes", "")[:1000], oid))
                return self.send(200, view_org(c, u, oid, ok_msg("Salvat.")) or "")
            if parts[2] == "tehnicieni":
                c.execute("DELETE FROM org_users WHERE org_id=? AND user_id IN (SELECT id FROM users WHERE role='tehnician')", (oid,))
                for k in f:
                    if k.startswith("t") and k[1:].isdigit(): c.execute("INSERT OR IGNORE INTO org_users(org_id, user_id) VALUES(?,?)", (oid, int(k[1:])))
                return self.send(200, view_org(c, u, oid, ok_msg("Tehnicienii au fost salvați.")) or "")
            if parts[2] == "cheie-noua":
                c.execute("UPDATE orgs SET key=? WHERE id=?", (secrets.token_urlsafe(9).replace("-", "x").replace("_", "y").upper(), oid))
                return self.send(200, view_org(c, u, oid, ok_msg("Codul a fost schimbat.")) or "")
            if parts[2] == "sterge":
                o = c.execute("SELECT name FROM orgs WHERE id=?", (oid,)).fetchone()
                if o and f.get("confirm", "").strip() == o["name"]:
                    c.execute("DELETE FROM orgs WHERE id=?", (oid,))
                    return self.redirect("/")
                return self.send(200, view_org(c, u, oid, err_msg("Numele scris nu se potrivește; nu am șters nimic.")) or "")
        if len(parts) == 3 and parts[0] == "pc" and parts[1].isdigit() and parts[2] == "sterge":
            m = c.execute("SELECT org_id FROM machines WHERE id=?", (int(parts[1]),)).fetchone()
            c.execute("DELETE FROM machines WHERE id=?", (int(parts[1]),))
            return self.redirect("/institutie/%d" % m["org_id"] if m else "/")
        if p == "/utilizator/nou":
            try:
                create_user(c, f.get("email"), f.get("name"), f.get("pw"), f.get("role"), f.get("lic_until"))
                return self.send(200, view_users(c, u, ok_msg("Contul %s a fost creat." % f.get("email", "").strip().lower())))
            except ValueError as ex:
                return self.send(200, view_users(c, u, err_msg(str(ex))))
        if len(parts) == 2 and parts[0] == "utilizator" and parts[1].isdigit():
            uid = int(parts[1])
            x = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not x: return self.redirect("/utilizatori")
            role = "admin" if f.get("role") == "admin" else "tehnician"
            active = 1 if f.get("active") else 0
            if uid == u["id"] and (role != "admin" or not active):
                return self.send(200, view_users(c, u, err_msg("Nu îți poți scoate singur rolul de administrator sau dezactiva contul.")))
            pw = f.get("pw", "")
            if pw and len(pw) < 10: return self.send(200, view_users(c, u, err_msg("Parola trebuie să aibă cel puțin 10 caractere.")))
            c.execute("UPDATE users SET name=?, lic_until=?, role=?, active=?, notify=?, pw=? WHERE id=?",
                      (f.get("name", "").strip()[:120] or x["name"], valid_date(f.get("lic_until")), role, active, 1 if f.get("notify") else 0,
                       hash_password(pw) if pw else x["pw"], uid))
            if pw or not active: c.execute("DELETE FROM tokens WHERE user_id=?", (uid,))
            return self.send(200, view_users(c, u, ok_msg("Contul %s a fost salvat." % x["email"])))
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
            err = send_email(C("raport", "catre"), "Test — Dsecure Monitorizare", page_mail("E-mailul funcționează", "<p>Rapoartele și alertele vor ajunge la această adresă.</p>"), "E-mailul functioneaza.")
            return self.send(200, view_settings(c, u, ok_msg("E-mail trimis la %s." % C("raport", "catre")) if not err else err_msg("Nu am putut trimite: " + err)))
        self.send(404, page("Negăsit", "<h1>Pagina nu există</h1>", u, oa()))

def scheduled_report():
    # din timer-ul systemd, la 10 minute: alerte "nu a raportat" + rapoartele o data pe zi, dupa ora din setari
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
        subject, text = daily_report(send="--fara-email" not in sys.argv)
        if "--fara-email" in sys.argv: print(text)
    elif cmd == "parola":
        import getpass
        args = [a for a in sys.argv[2:]]
        email = next((a for a in args if "@" in a), None)
        rest = [a for a in args if "@" not in a]
        with db() as c:
            if email: u = c.execute("SELECT * FROM users WHERE email=?", (email.lower(),)).fetchone()
            else: u = c.execute("SELECT * FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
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
    elif cmd == "cont-nou":
        if len(sys.argv) < 4: sys.exit("Folosire: monitor.py cont-nou EMAIL NUME [admin|tehnician]")
        import getpass
        pw = getpass.getpass("Parola pentru %s: " % sys.argv[2])
        with db() as c:
            try: create_user(c, sys.argv[2], sys.argv[3], pw, sys.argv[4] if len(sys.argv) > 4 else "tehnician")
            except ValueError as ex: sys.exit(str(ex))
        print("Cont creat.")
    elif cmd == "test-email":
        print(send_email(C("raport", "catre"), "Test — Dsecure Monitorizare", page_mail("E-mailul funcționează", "<p>OK</p>"), "OK") or "trimis")
    else:
        sys.exit(__doc__ or "comandă necunoscută")

if __name__ == "__main__":
    main()
