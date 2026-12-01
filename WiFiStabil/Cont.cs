// Wi-Fi Stabil - Dsecure
// Contul Premium de pe wifi.dsecure.ro: autentificare, starea abonamentului (25 lei/luna sau 5 lei/zi) si iesire.
// Datele contului stau criptate cu DPAPI (doar utilizatorul Windows curent le poate citi); fara internet, Premium
// ramane activ pana la data platita, dar cel mult 7 zile de la ultima verificare.
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using InfoPcDisk;

namespace DsecureWifi
{
    public class Account
    {
        public const int GraceDays = 7;
        public string Email = "", Name = "", Token = "";
        public long PremiumUntil;          // secunde Unix (UTC), 0 = fara Premium
        public DateTime CheckedAt = DateTime.MinValue;

        public bool LoggedIn { get { return Token.Length > 0; } }
        static readonly DateTime Unix = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc);
        public DateTime PremiumUntilLocal { get { return Unix.AddSeconds(PremiumUntil).ToLocalTime(); } }
        public bool HasPaid { get { return PremiumUntil > 0 && Unix.AddSeconds(PremiumUntil) > DateTime.UtcNow; } }
        public bool OfflineTooLong { get { return (DateTime.Now - CheckedAt).TotalDays > GraceDays; } }
        public bool IsPremium { get { return LoggedIn && HasPaid && !OfflineTooLong; } }

        public string UntilText
        {
            get
            {
                if (PremiumUntil <= 0) return "";
                DateTime u = PremiumUntilLocal;
                return u.ToString("dd.MM.yyyy") + " ora " + u.ToString("HH:mm");
            }
        }

        public string DisplayName { get { return Name.Length > 0 ? Name : Email; } }
    }

    public static class Cont
    {
        public static string Server
        {
            get
            {
                string s = Environment.GetEnvironmentVariable("WIFISTABIL_SERVER");
                return string.IsNullOrEmpty(s) ? "https://wifi.dsecure.ro" : s.TrimEnd('/');
            }
        }
        static readonly byte[] Entropy = Encoding.UTF8.GetBytes("Dsecure.WiFiStabil.Cont.v1");
        static string FilePath { get { return Path.Combine(Licensing.AppDataDir, "cont.dat"); } }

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
                    long n;
                    switch (k)
                    {
                        case "Email": a.Email = v; break;
                        case "Nume": a.Name = v; break;
                        case "Token": a.Token = v; break;
                        case "PremiumPana": long.TryParse(v, out a.PremiumUntil); break;
                        case "Verificat": if (long.TryParse(v, out n)) a.CheckedAt = new DateTime(n, DateTimeKind.Utc).ToLocalTime(); break;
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
            kv("Email", a.Email); kv("Nume", a.Name); kv("Token", a.Token);
            kv("PremiumPana", a.PremiumUntil.ToString(CultureInfo.InvariantCulture));
            kv("Verificat", a.CheckedAt.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture));
            Directory.CreateDirectory(Path.GetDirectoryName(FilePath));
            File.WriteAllBytes(FilePath, ProtectedData.Protect(Encoding.UTF8.GetBytes(sb.ToString()), Entropy, DataProtectionScope.CurrentUser));
        }

        public static void Logout(Account a)
        {
            if (a != null && a.LoggedIn) { string r, e; Http("POST", Server + "/api/iesire", a.Token, "{}", out r, out e); }
            try { if (File.Exists(FilePath)) File.Delete(FilePath); } catch (Exception) { }
        }

        // null = reusit, altfel mesajul de eroare
        public static string Login(string email, string password, out Account a)
        {
            a = null;
            string body = "{\"email\":" + Js(email) + ",\"parola\":" + Js(password) + ",\"dispozitiv\":" + Js(Environment.MachineName) + "}";
            string resp, err;
            int code = Http("POST", Server + "/api/login", null, body, out resp, out err);
            if (code != 200) return ErrorText(code, resp, err);
            Dictionary<string, object> d = MiniJson.Parse(resp) as Dictionary<string, object>;
            if (d == null || MiniJson.Str(d, "token").Length == 0) return "Răspuns neașteptat de la server.";
            a = new Account();
            a.Token = MiniJson.Str(d, "token");
            Fill(a, d);
            Save(a);
            return null;
        }

        // reimprospateaza starea Premium; null = reusit
        public static string Refresh(Account a)
        {
            if (a == null || !a.LoggedIn) return "Nu ești conectat.";
            string resp, err;
            int code = Http("GET", Server + "/api/cont", a.Token, null, out resp, out err);
            if (code == 401) { a.Token = ""; try { File.Delete(FilePath); } catch (Exception) { } return "Sesiunea a expirat. Intră din nou în cont."; }
            if (code != 200) return ErrorText(code, resp, err);
            Dictionary<string, object> d = MiniJson.Parse(resp) as Dictionary<string, object>;
            if (d == null) return "Răspuns neașteptat de la server.";
            Fill(a, d);
            Save(a);
            return null;
        }

        static void Fill(Account a, Dictionary<string, object> d)
        {
            a.Email = MiniJson.Str(d, "email");
            a.Name = MiniJson.Str(d, "nume");
            a.PremiumUntil = (long)MiniJson.Num(d, "premium_pana");
            a.CheckedAt = DateTime.Now;
        }

        static string ErrorText(int code, string resp, string err)
        {
            Dictionary<string, object> d = MiniJson.Parse(resp) as Dictionary<string, object>;
            string m = MiniJson.Str(d, "eroare");
            if (m.Length > 0) return m;
            if (code == 0) return "Nu mă pot conecta la " + Server + ". Verifică internetul. (" + err + ")";
            return "Serverul a răspuns cu eroarea " + code + ".";
        }

        static int Http(string method, string url, string token, string body, out string resp, out string err)
        {
            resp = ""; err = "";
            try
            {
                ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072; // TLS 1.2
                HttpWebRequest rq = (HttpWebRequest)WebRequest.Create(url);
                rq.Method = method;
                rq.Timeout = 20000; rq.ReadWriteTimeout = 30000;
                rq.UserAgent = "WiFiStabil/" + System.Reflection.Assembly.GetExecutingAssembly().GetName().Version.ToString(3);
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
            foreach (char c in s ?? "")
            {
                if (c == '"' || c == '\\') sb.Append('\\').Append(c);
                else if (c < 32) sb.AppendFormat("\\u{0:x4}", (int)c);
                else sb.Append(c);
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
