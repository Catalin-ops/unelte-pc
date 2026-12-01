// Sanatate PC - Dsecure / DigitalSecureIt
// Fereastra "Cont": conectare cu contul de tehnician, salvarea calculatorului verificat in cont
// (pe institutie sau la un client individual) si pornirea monitorizarii la institutie.
using System;
using System.Collections.Generic;
using System.Threading;
using System.Windows;
using System.Windows.Controls;

namespace InfoPcDisk
{
    public partial class MainApp
    {
        License fileLic;          // licenta din fisier (stick / AppData), daca exista
        bool reloadPending;       // licenta s-a schimbat in timp ce se citeau componentele

        // licenta folosita: cea din fisier daca e Pro, altfel cea din cont (daca e activa)
        void ApplyAccountLicense()
        {
            if (fileLic != null && fileLic.IsPro) { lic = fileLic; return; }
            Account a = Cont.Current;
            lic = a.IsPro ? a.AsLicense() : fileLic;
        }

        void AfterLicenseChange(bool wasPro)
        {
            UpdateLicenseUi();
            if (Pro == wasPro) return;
            if (loading) reloadPending = true; else Load();
        }

        // la pornire: reverifica licenta contului si trimite auditurile ramase fara internet
        void StartAccountSync()
        {
            if (!Cont.Current.LoggedIn || Arg("captura") != null) return;
            Account a = Cont.Current;
            Thread t = new Thread(delegate()
            {
                string err = Cont.Refresh(a);
                int sent = err == null ? Cont.FlushQueue(a) : 0;
                win.Dispatcher.BeginInvoke(new Action(delegate
                {
                    bool was = Pro;
                    ApplyAccountLicense();
                    AfterLicenseChange(was);
                    if (err != null && !Cont.Current.LoggedIn)
                        MessageBox.Show(win, err, "Cont Dsecure", MessageBoxButton.OK, MessageBoxImage.Information);
                    if (sent > 0)
                        MessageBox.Show(win, sent == 1 ? "Un audit salvat fără internet a fost trimis în cont." : sent + " audituri salvate fără internet au fost trimise în cont.", "Cont Dsecure", MessageBoxButton.OK, MessageBoxImage.Information);
                }));
            });
            t.IsBackground = true;
            t.Start();
        }

        void ShowAccount()
        {
            Window d = LoadWindow("Cont.xaml");
            d.Owner = win;
            bool wasPro = Pro;
            FrameworkElement loginPanel = (FrameworkElement)d.FindName("LoginPanel"), accPanel = (FrameworkElement)d.FindName("AccountPanel"), clientPanel = (FrameworkElement)d.FindName("ClientPanel");
            TextBox server = (TextBox)d.FindName("ServerBox"), email = (TextBox)d.FindName("EmailBox"), label = (TextBox)d.FindName("LabelBox"), client = (TextBox)d.FindName("ClientBox");
            PasswordBox pass = (PasswordBox)d.FindName("PassBox");
            TextBlock loginMsg = (TextBlock)d.FindName("LoginMsg"), msg = (TextBlock)d.FindName("Msg");
            ListBox orgList = (ListBox)d.FindName("OrgList");
            Button loginBtn = (Button)d.FindName("LoginBtn"), saveBtn = (Button)d.FindName("SaveBtn"), monBtn = (Button)d.FindName("MonitorBtn"),
                   syncBtn = (Button)d.FindName("SyncBtn"), logoutBtn = (Button)d.FindName("LogoutBtn"),
                   newOrgBtn = (Button)d.FindName("NewOrgBtn"), addOrgBtn = (Button)d.FindName("AddOrgBtn");
            FrameworkElement newOrgPanel = (FrameworkElement)d.FindName("NewOrgPanel");
            TextBox newOrgName = (TextBox)d.FindName("NewOrgName");
            Panel monthsPanel = (Panel)d.FindName("MonthsPanel");
            string lastUrl = "";
            int keepOrg = 0;

            Action<string, string> say = delegate(string t, string color)
            {
                msg.Text = t; msg.Foreground = B(color); msg.Visibility = t.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
            };
            Action<bool> busy = delegate(bool b)
            {
                foreach (Button x in new Button[] { loginBtn, saveBtn, monBtn, syncBtn, logoutBtn, newOrgBtn, addOrgBtn }) x.IsEnabled = !b;
                d.Cursor = b ? System.Windows.Input.Cursors.Wait : null;
            };
            Action updateButtons = delegate
            {
                AccountOrg o = orgList.SelectedItem as AccountOrg;
                clientPanel.Visibility = o == null || o.Id == 0 ? Visibility.Visible : Visibility.Collapsed;
                saveBtn.IsEnabled = Cont.Current.IsPro;
                newOrgBtn.IsEnabled = Cont.Current.IsPro;
                monBtn.IsEnabled = Cont.Current.IsPro && o != null && o.Id > 0 && o.Monitor && !Collect.IsPackaged;
            };
            Action show = delegate
            {
                Account a = Cont.Current;
                loginPanel.Visibility = a.LoggedIn ? Visibility.Collapsed : Visibility.Visible;
                accPanel.Visibility = a.LoggedIn ? Visibility.Visible : Visibility.Collapsed;
                if (!a.LoggedIn)
                {
                    server.Text = a.Server.Length > 0 ? a.Server : (settings.MonitorServer.Length > 0 ? settings.MonitorServer : Cont.DefaultServer);
                    if (email.Text.Length == 0) email.Text = a.Email;
                    return;
                }
                ((TextBlock)d.FindName("AccTitle")).Text = a.Name + (a.Firm.Length > 0 ? " · " + a.Firm : "") + (a.Role == "admin" ? " · administrator" : " · tehnician");
                string licTxt = a.IsPro ? "Licență Pro activă (" + a.LicText + ")"
                    : a.OfflineTooLong ? "Licența nu a mai fost verificată de peste " + Account.GraceDays + " zile. Conectează calculatorul la internet și apasă „Actualizează”."
                    : "Licența contului nu e activă (" + a.LicText + "). Contactează administratorul.";
                int q = Cont.QueueCount;
                ((TextBlock)d.FindName("AccSub")).Text = a.Email + " · " + a.Server.Replace("https://", "") + "\n" + licTxt +
                    "\nUltima verificare: " + a.CheckedAt.ToString("dd.MM.yyyy HH:mm") + (q > 0 ? "\n" + q + (q == 1 ? " audit așteaptă" : " audituri așteaptă") + " internetul" : "");
                ((Border)d.FindName("AccBox")).Background = B(a.IsPro ? "#0B2A1F" : "#2A0E0E");
                List<AccountOrg> items = new List<AccountOrg>();
                AccountOrg none = new AccountOrg(); none.Name = "Fără instituție (client individual)"; items.Add(none);
                foreach (AccountOrg o in a.Orgs) { AccountOrg c = new AccountOrg(); c.Id = o.Id; c.Monitor = o.Monitor; c.Name = o.Name + (o.Monitor ? "" : "  (contract expirat)"); items.Add(c); }
                orgList.ItemsSource = items;
                orgList.SelectedIndex = 0;
                foreach (AccountOrg o in items) if (o.Id == keepOrg && keepOrg > 0) orgList.SelectedItem = o;
                if (label.Text.Length == 0)
                {
                    MonitorConfig mc = Monitorizare.Load();
                    label.Text = mc.Label.Length > 0 ? mc.Label : Environment.MachineName;
                }
                updateButtons();
            };
            orgList.SelectionChanged += delegate
            {
                AccountOrg o = orgList.SelectedItem as AccountOrg;
                if (o != null) keepOrg = o.Id;
                updateButtons();
            };

            loginBtn.Click += delegate
            {
                string s = server.Text, em = email.Text.Trim(), pw = pass.Password;
                if (em.Length == 0 || pw.Length == 0) { loginMsg.Text = "Scrie e-mailul și parola."; loginMsg.Visibility = Visibility.Visible; return; }
                busy(true);
                loginMsg.Text = "Mă conectez…"; loginMsg.Foreground = B("#8A96B0"); loginMsg.Visibility = Visibility.Visible;
                Thread t = new Thread(delegate()
                {
                    Account a;
                    string err = Cont.Login(s, em, pw, out a);
                    if (err == null) Cont.FlushQueue(a);
                    d.Dispatcher.BeginInvoke(new Action(delegate
                    {
                        busy(false);
                        if (err != null) { loginMsg.Text = err; loginMsg.Foreground = B("#F87171"); return; }
                        pass.Clear();
                        loginMsg.Visibility = Visibility.Collapsed;
                        settings.MonitorServer = a.Server;
                        try { settings.Save(); } catch (Exception) { }
                        bool was = Pro;
                        ApplyAccountLicense();
                        UpdateLicenseUi();
                        show();
                        if (!a.IsPro) say("Te-ai conectat, dar licența contului nu e activă: " + a.LicText + ".", "#FBBF24");
                        else if (!was) say("Licența Pro din cont e activă pe acest calculator.", "#4ADE80");
                    }));
                });
                t.IsBackground = true;
                t.Start();
            };

            saveBtn.Click += delegate
            {
                if (loading || sections.Count == 0) { say("Așteaptă să se termine citirea componentelor, apoi salvează.", "#FBBF24"); return; }
                if (!wasPro && Pro) { say("Pro tocmai s-a activat: închide fereastra ca să recitesc toate detaliile, apoi salvează.", "#FBBF24"); return; }
                AccountOrg o = orgList.SelectedItem as AccountOrg;
                int orgId = o != null ? o.Id : 0;
                string lb = label.Text.Trim(), cl = orgId == 0 ? client.Text.Trim() : "";
                List<Section> secs = sections; List<DiskReport> dl = disks; List<Rec> rc = currentRecs;
                Account a = Cont.Current;
                busy(true);
                say("Pregătesc datele și le trimit…", "#8A96B0");
                Thread t = new Thread(delegate()
                {
                    string err, url = "";
                    try
                    {
                        MonitorConfig mc = new MonitorConfig(); mc.Label = lb;
                        string body = Cont.AuditBody(orgId, lb, cl, Monitorizare.Payload(secs, dl, rc, mc));
                        err = Cont.UploadAudit(a, body, out url);
                    }
                    catch (Exception ex) { err = ex.Message; }
                    d.Dispatcher.BeginInvoke(new Action(delegate
                    {
                        busy(false);
                        updateButtons();
                        if (err == null) { lastUrl = url; say("Salvat în cont" + (orgId > 0 ? " la " + o.Name.Trim() : "") + ". Îl vezi în panou → Audituri.", "#4ADE80"); }
                        else if (err == "coada") { show(); say("Nu e conexiune la server: auditul e păstrat pe acest calculator și pleacă singur la următoarea pornire cu internet.", "#FBBF24"); }
                        else { if (!Cont.Current.LoggedIn) show(); say(err, "#F87171"); }
                    }));
                });
                t.IsBackground = true;
                t.SetApartmentState(ApartmentState.STA);
                t.Start();
            };

            monBtn.Click += delegate
            {
                AccountOrg o = orgList.SelectedItem as AccountOrg;
                if (o == null || o.Id == 0) return;
                if (!Collect.IsAdmin) { say("Pentru monitorizare pornește Sănătate PC ca administrator (clic dreapta → Executare ca administrator).", "#F87171"); return; }
                string lb = label.Text.Trim();
                Account a = Cont.Current;
                busy(true);
                say("Instalez monitorizarea și trimit primul raport… (durează până la un minut)", "#8A96B0");
                Thread t = new Thread(delegate()
                {
                    string srv, key;
                    string err = Cont.MonitorKey(a, o.Id, out srv, out key);
                    if (err == null) err = Monitorizare.Install(srv, key, lb);
                    if (err == null)
                    {
                        err = Monitorizare.Send(Monitorizare.Load());
                        Monitorizare.Log(err == null ? "raport trimis (din cont)" : "eroare: " + err);
                        if (err != null) err = "Monitorizarea e instalată, dar primul raport nu a plecat: " + err;
                    }
                    d.Dispatcher.BeginInvoke(new Action(delegate
                    {
                        busy(false);
                        updateButtons();
                        if (err == null) say("Monitorizarea e activă: calculatorul raportează la " + o.Name.Trim() + " la fiecare 2 ore și la pornire.", "#4ADE80");
                        else { if (!Cont.Current.LoggedIn) show(); say(err, "#F87171"); }
                    }));
                });
                t.IsBackground = true;
                t.SetApartmentState(ApartmentState.STA);
                t.Start();
            };

            syncBtn.Click += delegate
            {
                Account a = Cont.Current;
                busy(true);
                say("Verific contul…", "#8A96B0");
                Thread t = new Thread(delegate()
                {
                    string err = Cont.Refresh(a);
                    int sent = err == null ? Cont.FlushQueue(a) : 0;
                    d.Dispatcher.BeginInvoke(new Action(delegate
                    {
                        busy(false);
                        ApplyAccountLicense();
                        UpdateLicenseUi();
                        show();
                        if (err != null) say(err, "#F87171");
                        else say("Contul e actualizat." + (sent > 0 ? " Am trimis " + sent + (sent == 1 ? " audit rămas" : " audituri rămase") + " fără internet." : ""), "#4ADE80");
                    }));
                });
                t.IsBackground = true;
                t.Start();
            };

            ((System.Windows.Documents.Hyperlink)d.FindName("RegisterLink")).Click += delegate
            {
                try { System.Diagnostics.Process.Start(Cont.RegisterUrl(server.Text)); } catch (Exception) { }
            };
            newOrgBtn.Click += delegate
            {
                newOrgPanel.Visibility = newOrgPanel.Visibility == Visibility.Visible ? Visibility.Collapsed : Visibility.Visible;
                if (newOrgPanel.Visibility == Visibility.Visible) newOrgName.Focus();
            };
            ((Button)d.FindName("CancelOrgBtn")).Click += delegate { newOrgPanel.Visibility = Visibility.Collapsed; };
            addOrgBtn.Click += delegate
            {
                string name = newOrgName.Text.Trim();
                if (name.Length == 0) { say("Scrie numele instituției.", "#F87171"); newOrgName.Focus(); return; }
                int months = 12;
                foreach (UIElement el in monthsPanel.Children)
                {
                    RadioButton rb = el as RadioButton;
                    if (rb != null && rb.IsChecked == true) int.TryParse(rb.Tag as string, out months);
                }
                Account a = Cont.Current;
                busy(true);
                say("Adaug instituția…", "#8A96B0");
                Thread t = new Thread(delegate()
                {
                    int id; string note;
                    string err = Cont.CreateOrg(a, name, months, out id, out note);
                    d.Dispatcher.BeginInvoke(new Action(delegate
                    {
                        busy(false);
                        if (err != null) { if (!Cont.Current.LoggedIn) show(); say(err, "#F87171"); updateButtons(); return; }
                        keepOrg = id;
                        newOrgName.Text = "";
                        newOrgPanel.Visibility = Visibility.Collapsed;
                        show();
                        say("Instituția „" + name + "” a fost adăugată. " + note + " Acum apasă „Salvează acest PC în cont”.", "#4ADE80");
                    }));
                });
                t.IsBackground = true;
                t.Start();
            };
            ((Button)d.FindName("PanelBtn")).Click += delegate
            {
                try { System.Diagnostics.Process.Start(lastUrl.Length > 0 ? lastUrl : Cont.Current.Server); } catch (Exception) { }
            };
            logoutBtn.Click += delegate
            {
                if (MessageBox.Show(d, "Te deconectezi de la cont pe acest calculator?" + (Cont.QueueCount > 0 ? "\n\nAuditurile care încă așteaptă internetul rămân pe calculator și pleacă după ce te conectezi din nou." : ""),
                    "Cont Dsecure", MessageBoxButton.YesNo, MessageBoxImage.Question) != MessageBoxResult.Yes) return;
                Cont.Logout(Cont.Current);
                ApplyAccountLicense();
                UpdateLicenseUi();
                say("", "#8A96B0");
                show();
            };
            ((Button)d.FindName("CancelBtn")).Click += delegate { d.Close(); };
            ((Button)d.FindName("CloseBtn")).Click += delegate { d.Close(); };
            show();
            d.ShowDialog();
            AfterLicenseChange(wasPro);
        }
    }
}
