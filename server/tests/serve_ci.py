# Server de test pentru CI (http pe 127.0.0.1:18766): o firma cu abonament, administrator, tehnician si o institutie.
import datetime as dt, os, sys, tempfile
tmp = tempfile.mkdtemp()
conf = os.path.join(tmp, "config.ini")
open(conf, "w", encoding="utf-8").write("[server]\ndate=%s\nport=18766\nsecret=ci\nadresa=http://127.0.0.1:18766\n[smtp]\n[raport]\n" % tmp.replace("\\", "/"))
os.environ["SPC_CONFIG"] = conf
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import monitor
monitor.init_db()
with monitor.db() as c:
    fid = c.execute("INSERT INTO firms(name, plan_until, max_techs, max_pcs, created) VALUES('Firma CI', ?, 5, 50, 1)", ((dt.date.today() + dt.timedelta(days=365)).isoformat(),)).lastrowid
    monitor.create_user(c, "admin@test.ro", "Admin", "parola-admin-123", "admin", fid)
    monitor.create_user(c, "tehnician@test.ro", "Tehnician CI", "parola-test-123", "tehnician", fid)
    c.execute("INSERT INTO orgs(name, key, max_pcs, expires, firm_id, created) VALUES('Școala de test', 'CHEIECI', 0, ?, ?, 1)", ((dt.date.today() + dt.timedelta(days=200)).isoformat(), fid))
print("server de test pornit", flush=True)
srv = monitor.ThreadingHTTPServer(("127.0.0.1", 18766), monitor.H)
srv.serve_forever()
