# Unelte PC — DigitalSecureIt

Aplicații Windows (.exe), fără instalare:

- **Recuperare Fișiere** — recuperează PDF, Word, Excel, PowerPoint și poze JPG șterse sau pierdute (căutare rapidă NTFS cu nume originale + căutare profundă sector cu sector). Discul sursă e deschis doar pentru citire; împiedică intrarea PC-ului în repaus în timpul scanării.
- **Sănătate PC** — procesor, placă de bază, RAM, placă video, discuri (SMART HDD/SSD/NVMe), monitoare, baterie, rețea, Windows și stabilitate, fiecare cu model și stare; raport text pentru client. În Pro: raport PDF cu logo și **Raport 3D** — o pagină .html interactivă (model 3D desktop sau laptop, starea fiecărei componente, ce trebuie făcut, istoricul verificărilor), care merge fără internet și se trimite clientului pe WhatsApp sau e-mail direct din aplicație.
- **Wi-Fi Stabil** — lași calculatorul pornit și vezi dacă rețeaua cade: fiecare întrerupere cu ora, durata și cauza (Wi-Fi, router sau internet), semnal, latență, grafic și raport HTML pentru client. Free: teste de până la 1 oră; Premium (cont pe wifi.dsecure.ro): teste nelimitate, raport și export Excel. Site și server în `wifiserver`, pachet MSIX în `store_wifi`.
- **Test Viteză Internet** — identifică providerul (ISP, ASN, IP public, locație), măsoară download, upload, ping, jitter și pierderi de pachete (spre internet și până la router, plus ping sub încărcare) și arată toate datele rețelei locale și Wi-Fi (semnal, canal, bandă, standard, securitate). Diagnostic automat, istoric și raport A4/PDF cu antet Dsecure. Scris în Go (dosarul `TestViteza`), fără drepturi de administrator.

Executabilele se construiesc automat de GitHub Actions la fiecare push (tab-ul **Actions** → ultima rulare → **unelte-pc**). Local: `powershell -ExecutionPolicy Bypass -File build.ps1`.
