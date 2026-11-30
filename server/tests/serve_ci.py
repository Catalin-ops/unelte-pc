# Server de test pentru CI (http pe 127.0.0.1:18766): un administrator, un tehnician si o institutie.
import os, sys, tempfile
tmp = tempfile.mkdtemp()
conf = os.path.join(tmp, "config.ini")
open(conf, "w").write("[server]\ndate=%s\nport=18766\nsecret=ci\nadresa=http://127.0.0.1:18766\n[smtp]\n[raport]\n" % tmp.replace("\\", "/"))
os.environ["SPC_CONFIG"] = conf
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import monitor
monitor.init_db()
with monitor.db() as c:
    monitor.create_user(c, "admin@test.ro", "Admin", "parola-admin-123", "admin")
    t = monitor.create_user(c, "tehnician@test.ro", "Tehnician CI", "parola-test-123", "tehnician", "2099-12-31")
    o = c.execute("INSERT INTO orgs(name, key, max_pcs, created) VALUES('Școala de test', 'CHEIECI', 5, 1)").lastrowid
    c.execute("INSERT INTO org_users(org_id, user_id) VALUES(?,?)", (o, t))
print("server de test pornit", flush=True)
srv = monitor.ThreadingHTTPServer(("127.0.0.1", 18766), monitor.H)
srv.serve_forever()
