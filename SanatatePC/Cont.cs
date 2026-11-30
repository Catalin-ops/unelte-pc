// Sanatate PC - Dsecure / DigitalSecureIt
// Contul de tehnician: autentificare la serverul Dsecure, licenta Pro pe cont, salvarea auditurilor in cont
// (cu coada locala cand nu e internet) si codul de monitorizare al institutiilor alocate.
// Datele contului stau criptate cu DPAPI (doar utilizatorul Windows curent le poate citi).
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;

namespace InfoPcDisk
{
    public class AccountOrg
    {
        public int Id;
        public string Name = "";
        public bool Monitor;
        public override string ToString() { return Name; }
    }

    public class Account
    {
        public const int GraceDays = 7;   // fara internet, licenta din cont tine inca 7 zile de la ultima verificare
        public string Server = "", Email = "", Name = "", Role = "", Token = "", LicUntil = "", LicText = "", Firm = "";
        public bool LicOk;
        public DateTime CheckedAt = DateTime.MinValue;
        public List<AccountOrg> Orgs = new List<AccountOrg>();

        public bool LoggedIn { get { return Token.Length > 0 && Server.Length > 0; } }

        public DateTime? LicUntilDate
        {
            get
            {
                DateTime d;
                if (LicUntil.Length > 0 && DateTime.TryParseExact(LicUntil, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out d)) return d;
                return null;
            }
        }

        public bool OfflineTooLong { get { return (DateTime.Now - CheckedAt).TotalDays > GraceDays; } }

        public bool IsPro
        {
            get
            {
                if (!LoggedIn || !LicOk || OfflineTooLong) return false;
                DateTime? u = LicUntilDate;
                return !u.HasValue || u.Value >= DateTime.Today;
            }
        }

        // licenta Pro "virtuala" din cont, ca restul aplicatiei sa o foloseasca la fel ca pe cea din fisier
        public License AsLicense()
        {
            License l = new License();
            l.Name = Name.Length > 0 ? Name : Email;
            l.Email = Email;
            l.Valid = true;
            l.Tier = 1;
            l.Issued = CheckedAt;
            DateTime? u = LicUntilDate;
            l.Lifetime = !u.HasValue;
            l.Expires = u.HasValue ? u.Value : DateTime.MaxValue.Date;
            l.Expired = !IsPro;
            l.Raw = "cont";
            l.SourcePath = "";
            return l;
        }
    }

    public static class Cont
    {
        public const string DefaultServer = "https://monitor.dsecure.ro";
        static readonly byte[] Entropy = Encoding.UTF8.GetBytes("Dsecure.SanatatePC.Cont.v1");
        public static Account Current = new Account();

        static string FilePath { get { return Path.Combine(Licensing.AppDataDir, "cont.dat"); } }
        public static string QueueDir { get { return Path.Combine(Licensing.AppDataDir, "de_trimis"); } }

        // ------------------------------------------------------------ salvare locala (DPAPI)
        public static Account Load()
        {
            Account a = new Account();
            try
            {
                if (!File.Exists(FilePath)) return a;
                byte[] plain = ProtectedData.Unprotect(File.ReadAllBytes(FilePath), Entropy, DataProtectionScope.CurrentUser);
                foreach (string line in Encoding.UTF8.GetString(plain).Split('\n'))
                {
                    int eq = line.IndexOf('=');
                    if (eq <= 0) continue;
                    string k = line.Substring(0, eq), v = line.Substring(eq + 1).TrimEnd('\r');
                    switch (k)
                    {
                        case "Server": a.Server = v; break;
                        case "Email": a.Email = v; break;
                        case "Nume": a.Name = v; break;
                        case "Rol": a.Role = v; break;
                        case "Firma": a.Firm = v; break;
                        case "Token": a.Token = v; break;
                        case "LicentaPana": a.LicUntil = v; break;
                        case "LicentaText": a.LicText = v; break;
                        case "LicentaOk": a.LicOk = v == "1"; break;
                        case "Verificat":
                            long t;
                            if (long.TryParse(v, out t)) a.CheckedAt = new DateTime(t, DateTimeKind.Utc).ToLocalTime();
                            break;
                        case "Institutie":
                            string[] p = v.Split(new char[] { '|' }, 3);
                            if (p.Length == 3) { AccountOrg o = new AccountOrg(); int.TryParse(p[0], out o.Id); o.Monitor = p[1] == "1"; o.Name = p[2]; a.Orgs.Add(o); }
                            break;
                    }
                }
            }
            catch (Exception) { return new Account(); }
            return a;
        }

        public static void Save(Account a)
        {
            StringBuilder sb = new StringBuilder();
            Action<string, string> kv = delegate(string k, string v) { sb.Append(k).Append('=').Append((v ?? "").Replace("\r", " ").Replace("\n", " ")).Append('\n'); };
            kv("Server", a.Server); kv("Email", a.Email); kv("Nume", a.Name); kv("Rol", a.Role); kv("Firma", a.Firm); kv("Token", a.Token);
            kv("LicentaPana", a.LicUntil); kv("LicentaText", a.LicText); kv("LicentaOk", a.LicOk ? "1" : "0");
            kv("Verificat", a.CheckedAt.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture));
            foreach (AccountOrg o in a.Orgs) kv("Institutie", o.Id.ToString(CultureInfo.InvariantCulture) + "|" + (o.Monitor ? "1" : "0") + "|" + o.Name.Replace("|", "/"));
            Directory.CreateDirectory(Path.GetDirectoryName(FilePath));
            byte[] enc = ProtectedData.Protect(Encoding.UTF8.GetBytes(sb.ToString()), Entropy, DataProtectionScope.CurrentUser);
            File.WriteAllBytes(FilePath, enc);
        }

        public static void Logout(Account a)
        {
            if (a != null && a.LoggedIn) { string r, e; Http("POST", a.Server + "/api/v2/iesire", a.Token, "{}", out r, out e); }
            try { if (File.Exists(FilePath)) File.Delete(FilePath); } catch (Exception) { }
            Current = new Account();
        }

        // ------------------------------------------------------------ apeluri la server
        // null = reusit, altfel mesajul de eroare (in romana)
        public static string Login(string server, string email, string password, out Account a)
        {
            a = null;
            server = Monitorizare.NormalizeServer(string.IsNullOrEmpty(server) ? DefaultServer : server);
            string body = "{\"email\":" + Js(email) + ",\"parola\":" + Js(password) + ",\"dispozitiv\":" + Js(Environment.MachineName) + "}";
            string resp, err;
            int code = Http("POST", server + "/api/v2/login", null, body, out resp, out err);
            if (code != 200) return ErrorText(code, resp, err);
            Dictionary<string, object> d = MiniJson.Parse(resp) as Dictionary<string, object>;
            if (d == null || MiniJson.Str(d, "token").Length == 0) return "Serverul a răspuns ciudat. Verifică adresa serverului.";
            a = new Account();
            a.Server = server;
            a.Token = MiniJson.Str(d, "token");
            Fill(a, d);
            Save(a);
            Current = a;
            return null;
        }

        // reciteste licenta si institutiile; null = reusit
        public static string Refresh(Account a)
        {
            if (!a.LoggedIn) return "Nu ești conectat.";
            string resp, err;
            int code = Http("GET", a.Server + "/api/v2/cont", a.Token, null, out resp, out err);
            if (code == 401) { Logout(a); return "Sesiunea a expirat. Conectează-te din nou."; }
            if (code != 200) return ErrorText(code, resp, err);
            Dictionary<string, object> d = MiniJson.Parse(resp) as Dictionary<string, object>;
            if (d == null) return "Răspuns invalid de la server.";
            Fill(a, d);
            Save(a);
            return null;
        }

        static void Fill(Account a, Dictionary<string, object> d)
        {
            Dictionary<string, object> u = MiniJson.Obj(d, "user"), l = MiniJson.Obj(d, "license");
            a.Name = MiniJson.Str(u, "name"); a.Email = MiniJson.Str(u, "email"); a.Role = MiniJson.Str(u, "role");
            a.Firm = MiniJson.Str(MiniJson.Obj(d, "firm"), "name");
            a.LicOk = MiniJson.Bool(l, "ok"); a.LicUntil = MiniJson.Str(l, "until"); a.LicText = MiniJson.Str(l, "text");
            a.Orgs.Clear();
            List<object> orgs = d.ContainsKey("orgs") ? d["orgs"] as List<object> : null;
            if (orgs != null)
                foreach (object x in orgs)
                {
                    Dictionary<string, object> o = x as Dictionary<string, object>;
                    if (o == null) continue;
                    AccountOrg ao = new AccountOrg();
                    ao.Id = (int)MiniJson.Num(o, "id"); ao.Name = MiniJson.Str(o, "name"); ao.Monitor = MiniJson.Bool(o, "monitor");
                    a.Orgs.Add(ao);
                }
            a.CheckedAt = DateTime.Now;
        }

        // corpul cererii pentru un audit; payload = JSON-ul complet al calculatorului (acelasi ca la monitorizare)
        public static string AuditBody(int orgId, string label, string client, string payload)
        {
            long unix = (long)(DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds;
            return "{\"org_id\":" + (orgId > 0 ? orgId.ToString(CultureInfo.InvariantCulture) : "null") + ",\"label\":" + Js(label) + ",\"client\":" + Js(client) +
                   ",\"time\":" + unix.ToString(CultureInfo.InvariantCulture) + ",\"payload\":" + payload + "}";
        }

        // trimite auditul; daca nu e internet, il pune in coada si il trimite mai tarziu
        // intoarce null = trimis (url = pagina auditului), "coada" = salvat local, altfel eroarea
        public static string UploadAudit(Account a, string body, out string url)
        {
            url = "";
            string resp, err;
            int code = Http("POST", a.Server + "/api/v2/audit", a.Token, body, out resp, out err);
            if (code == 200)
            {
                Dictionary<string, object> d = MiniJson.Parse(resp) as Dictionary<string, object>;
                url = MiniJson.Str(d, "url");
                return null;
            }
            if (code == 0 || code >= 500)
            {
                try
                {
                    Directory.CreateDirectory(QueueDir);
                    File.WriteAllText(Path.Combine(QueueDir, DateTime.Now.ToString("yyyyMMdd_HHmmss_fff", CultureInfo.InvariantCulture) + ".json"), body, new UTF8Encoding(false));
                    return "coada";
                }
                catch (Exception ex) { return "Nu am putut salva auditul nici local: " + ex.Message; }
            }
            if (code == 401) Logout(a);
            return ErrorText(code, resp, err);
        }

        public static int QueueCount
        {
            get { try { return Directory.Exists(QueueDir) ? Directory.GetFiles(QueueDir, "*.json").Length : 0; } catch (Exception) { return 0; } }
        }

        // trimite auditurile ramase in coada; intoarce cate au plecat
        public static int FlushQueue(Account a)
        {
            if (!a.LoggedIn || !Directory.Exists(QueueDir)) return 0;
            int sent = 0;
            string[] files = Directory.GetFiles(QueueDir, "*.json");
            Array.Sort(files, StringComparer.Ordinal);
            foreach (string f in files)
            {
                string resp, err;
                int code = Http("POST", a.Server + "/api/v2/audit", a.Token, File.ReadAllText(f, Encoding.UTF8), out resp, out err);
                if (code == 200) { try { File.Delete(f); } catch (Exception) { } sent++; }
                else if (code == 0 || code >= 500 || code == 401 || code == 402) break;     // incercam mai tarziu
                else { try { File.Move(f, f + ".refuzat"); } catch (Exception) { } }        // date respinse definitiv
            }
            return sent;
        }

        // institutie noua, cu licenta pe N luni (tehnicianul si administratorul pot adauga); null = reusit
        public static string CreateOrg(Account a, string name, int months, out int newId, out string note)
        {
            newId = 0; note = "";
            string resp, err;
            string body = "{\"nume\":" + Js(name) + ",\"luni\":" + months.ToString(CultureInfo.InvariantCulture) + "}";
            int code = Http("POST", a.Server + "/api/v2/institutie", a.Token, body, out resp, out err);
            if (code != 200) { if (code == 401) Logout(a); return ErrorText(code, resp, err); }
            Dictionary<string, object> d = MiniJson.Parse(resp) as Dictionary<string, object>;
            if (d == null) return "Răspuns invalid de la server.";
            newId = (int)MiniJson.Num(d, "id");
            note = MiniJson.Str(d, "mesaj");
            Fill(a, d);
            Save(a);
            return null;
        }

        public static string RegisterUrl(string server)
        {
            return Monitorizare.NormalizeServer(string.IsNullOrEmpty(server) ? DefaultServer : server) + "/inregistrare";
        }

        // codul de monitorizare al unei institutii; null = reusit
        public static string MonitorKey(Account a, int orgId, out string server, out string key)
        {
            server = ""; key = "";
            string resp, err;
            int code = Http("POST", a.Server + "/api/v2/institutie/" + orgId.ToString(CultureInfo.InvariantCulture) + "/monitorizare", a.Token, "{}", out resp, out err);
            if (code != 200) { if (code == 401) Logout(a); return ErrorText(code, resp, err); }
            Dictionary<string, object> d = MiniJson.Parse(resp) as Dictionary<string, object>;
            server = MiniJson.Str(d, "server"); key = MiniJson.Str(d, "cheie");
            if (server.Length == 0) server = a.Server;
            return key.Length > 0 ? null : "Serverul nu a trimis codul instituției.";
        }

        static string ErrorText(int code, string resp, string err)
        {
            if (code == 0) return "Nu mă pot conecta la server: " + err;
            Dictionary<string, object> d = MiniJson.Parse(resp) as Dictionary<string, object>;
            string m = MiniJson.Str(d, "eroare");
            if (m.Length > 0) return m;
            if (code == 404) return "Serverul nu are încă funcția de conturi (actualizează serverul) sau adresa e greșită.";
            return "Serverul a răspuns cu eroarea " + code + ".";
        }

        // 0 = fara conexiune (err = motivul)
        static int Http(string method, string url, string token, string body, out string resp, out string err)
        {
            resp = ""; err = "";
            try
            {
                ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072; // TLS 1.2
                HttpWebRequest rq = (HttpWebRequest)WebRequest.Create(url);
                rq.Method = method;
                rq.Timeout = 25000; rq.ReadWriteTimeout = 60000;
                rq.UserAgent = "SanatatePC/" + System.Reflection.Assembly.GetExecutingAssembly().GetName().Version.ToString(3);
                rq.Accept = "application/json";
                if (!string.IsNullOrEmpty(token)) rq.Headers["Authorization"] = "Bearer " + token;
                if (body != null)
                {
                    byte[] b = Encoding.UTF8.GetBytes(body);
                    rq.ContentType = "application/json; charset=utf-8";
                    rq.ContentLength = b.Length;
                    using (Stream s = rq.GetRequestStream()) s.Write(b, 0, b.Length);
                }
                using (HttpWebResponse rs = (HttpWebResponse)rq.GetResponse())
                using (StreamReader sr = new StreamReader(rs.GetResponseStream(), Encoding.UTF8))
                {
                    resp = sr.ReadToEnd();
                    return (int)rs.StatusCode;
                }
            }
            catch (WebException ex)
            {
                HttpWebResponse r = ex.Response as HttpWebResponse;
                if (r != null)
                {
                    try { using (StreamReader sr = new StreamReader(r.GetResponseStream(), Encoding.UTF8)) resp = sr.ReadToEnd(); } catch (Exception) { }
                    return (int)r.StatusCode;
                }
                err = ex.Message;
                return 0;
            }
            catch (Exception ex) { err = ex.Message; return 0; }
        }

        public static string Js(string s)
        {
            StringBuilder sb = new StringBuilder("\"");
            foreach (char ch in s ?? "")
            {
                switch (ch)
                {
                    case '"': sb.Append("\\\""); break;
                    case '\\': sb.Append("\\\\"); break;
                    case '\n': sb.Append("\\n"); break;
                    case '\r': sb.Append("\\r"); break;
                    case '\t': sb.Append("\\t"); break;
                    default:
                        if (ch < 0x20 || ch == (char)0x2028 || ch == (char)0x2029 || ch == '<' || ch == '>') sb.Append("\\u").Append(((int)ch).ToString("x4"));
                        else sb.Append(ch);
                        break;
                }
            }
            return sb.Append('"').ToString();
        }
    }

    // cititor JSON minimal: obiecte -> Dictionary, liste -> List<object>, numere -> double
    public static class MiniJson
    {
        public static object Parse(string s)
        {
            if (string.IsNullOrEmpty(s)) return null;
            int i = 0;
            try { object v = Value(s, ref i); return v; }
            catch (Exception) { return null; }
        }

        public static string Str(Dictionary<string, object> d, string k)
        {
            object v;
            if (d == null || !d.TryGetValue(k, out v) || v == null) return "";
            if (v is double) return ((double)v).ToString(CultureInfo.InvariantCulture);
            return v as string ?? "";
        }
        public static bool Bool(Dictionary<string, object> d, string k) { object v; return d != null && d.TryGetValue(k, out v) && v is bool && (bool)v; }
        public static double Num(Dictionary<string, object> d, string k) { object v; return d != null && d.TryGetValue(k, out v) && v is double ? (double)v : 0; }
        public static Dictionary<string, object> Obj(Dictionary<string, object> d, string k) { object v; return d != null && d.TryGetValue(k, out v) ? v as Dictionary<string, object> : null; }

        static void Ws(string s, ref int i) { while (i < s.Length && char.IsWhiteSpace(s[i])) i++; }

        static object Value(string s, ref int i)
        {
            Ws(s, ref i);
            char c = s[i];
            if (c == '{')
            {
                Dictionary<string, object> d = new Dictionary<string, object>();
                i++; Ws(s, ref i);
                if (s[i] == '}') { i++; return d; }
                while (true)
                {
                    Ws(s, ref i);
                    string k = Text(s, ref i);
                    Ws(s, ref i);
                    if (s[i] != ':') throw new FormatException();
                    i++;
                    d[k] = Value(s, ref i);
                    Ws(s, ref i);
                    if (s[i] == ',') { i++; continue; }
                    if (s[i] == '}') { i++; return d; }
                    throw new FormatException();
                }
            }
            if (c == '[')
            {
                List<object> l = new List<object>();
                i++; Ws(s, ref i);
                if (s[i] == ']') { i++; return l; }
                while (true)
                {
                    l.Add(Value(s, ref i));
                    Ws(s, ref i);
                    if (s[i] == ',') { i++; continue; }
                    if (s[i] == ']') { i++; return l; }
                    throw new FormatException();
                }
            }
            if (c == '"') return Text(s, ref i);
            if (s.Length - i >= 4 && string.CompareOrdinal(s, i, "true", 0, 4) == 0) { i += 4; return true; }
            if (s.Length - i >= 5 && string.CompareOrdinal(s, i, "false", 0, 5) == 0) { i += 5; return false; }
            if (s.Length - i >= 4 && string.CompareOrdinal(s, i, "null", 0, 4) == 0) { i += 4; return null; }
            int st = i;
            while (i < s.Length && "+-0123456789.eE".IndexOf(s[i]) >= 0) i++;
            if (i == st) throw new FormatException();
            return double.Parse(s.Substring(st, i - st), NumberStyles.Float, CultureInfo.InvariantCulture);
        }

        static string Text(string s, ref int i)
        {
            if (s[i] != '"') throw new FormatException();
            i++;
            StringBuilder sb = new StringBuilder();
            while (s[i] != '"')
            {
                char c = s[i++];
                if (c != '\\') { sb.Append(c); continue; }
                char e = s[i++];
                switch (e)
                {
                    case 'n': sb.Append('\n'); break;
                    case 'r': sb.Append('\r'); break;
                    case 't': sb.Append('\t'); break;
                    case 'b': sb.Append('\b'); break;
                    case 'f': sb.Append('\f'); break;
                    case 'u': sb.Append((char)int.Parse(s.Substring(i, 4), NumberStyles.HexNumber, CultureInfo.InvariantCulture)); i += 4; break;
                    default: sb.Append(e); break;
                }
            }
            i++;
            return sb.ToString();
        }
    }
}
