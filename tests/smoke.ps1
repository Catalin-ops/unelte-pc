# Test de pornire in CI: incarca fiecare exe ca assembly, verifica ca XAML-ul se parseaza
# si ruleaza colectorii Sanatate PC (fara interfata), ca sa prindem erori inainte de livrare.
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot)
Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase, System.Xaml

foreach ($exe in 'RecuperareFisiere', 'SanatatePC', 'GeneratorLicente') {
    $asm = [Reflection.Assembly]::LoadFrom((Resolve-Path "dist\$exe.exe"))
    foreach ($rn in $asm.GetManifestResourceNames() | Where-Object { $_ -like '*.xaml' }) {
        $w = [Windows.Markup.XamlReader]::Load($asm.GetManifestResourceStream($rn))
        Write-Host "$exe : $rn OK ($($w.Title))"
    }
}

$asm = [Reflection.Assembly]::LoadFrom((Resolve-Path 'dist\SanatatePC.exe'))
$c = $asm.GetType('InfoPcDisk.Collect')
$st = $c.GetMethod('ReadStability').Invoke($null, @())
$sn = $c.GetMethod('ReadSensors').Invoke($null, @())
$secs = @(
    $c.GetMethod('SystemInfo').Invoke($null, @($st)),
    $c.GetMethod('Cpu').Invoke($null, @($sn, $st)),
    $c.GetMethod('Board').Invoke($null, @($sn)),
    $c.GetMethod('Ram').Invoke($null, @($st)),
    $c.GetMethod('Gpu').Invoke($null, @($sn, $st)),
    $c.GetMethod('Monitors').Invoke($null, @()),
    $c.GetMethod('Network').Invoke($null, @()),
    $c.GetMethod('StabilitySection').Invoke($null, @($st))
)
foreach ($sec in $secs) {
    Write-Host ("[{0}] {1} - {2}" -f $sec.Status, $sec.Name, $sec.Summary)
    foreach ($card in $sec.Cards) {
        Write-Host ("    {0} | {1} | {2}" -f $card.Title, $card.Subtitle, $card.Status)
        foreach ($kv in $card.Props) { Write-Host ("        {0}: {1}" -f $kv.Key, $kv.Value) }
        foreach ($n in $card.NoteList) { Write-Host ("        ! {0}" -f $n) }
    }
}

# raport 3D: se construieste din datele reale ale masinii de test, cu three.js inclus
$secT = $asm.GetType('InfoPcDisk.Section')
$ls = [Activator]::CreateInstance([Collections.Generic.List`1].MakeGenericType($secT))
$sum = [Activator]::CreateInstance($secT, @('sumar', 'Sumar', ''))
$hc = $sum.AddCard('Calculatorul este in stare buna', 'test CI'); $hc.Badge = '92'; $hc.SetLevel(0, $null)
$ls.Add($sum)
foreach ($sec in $secs) { $ls.Add($sec) }
$dl = [Activator]::CreateInstance([Collections.Generic.List`1].MakeGenericType($asm.GetType('InfoPcDisk.DiskReport')))
$rl = [Activator]::CreateInstance([Collections.Generic.List`1].MakeGenericType($asm.GetType('InfoPcDisk.Rec')))
$stg = [Activator]::CreateInstance($asm.GetType('InfoPcDisk.Settings'))
$stg.Company = 'DigitalSecureIt'; $stg.Technician = 'Test CI'; $stg.Dir = Join-Path $env:TEMP 'spc_test_istoric'
$r3 = $asm.GetType('InfoPcDisk.Raport3D')
$html = $r3.GetMethod('Build').Invoke($null, [object[]]@($ls, $dl, $rl, $stg, 'Client test', 'Observatie de test', $true))
$html = $r3.GetMethod('Build').Invoke($null, [object[]]@($ls, $dl, $rl, $stg, 'Client test', 'Observatie de test', $true))
Write-Host "Raport 3D: $($html.Length) caractere, model 3D inclus: $($r3.GetProperty('HasModel').GetValue($null))"
if ($html -notmatch '"parts":\[\{' -or $html -match '/\*DATE_RAPORT\*/' -or $html -match '/\*THREE_JS\*/') { throw 'Raportul 3D nu a primit datele' }
if (-not $r3.GetProperty('HasModel').GetValue($null) -or $html.Length -lt 500000) { throw 'Raportul 3D nu contine three.js' }
if (([regex]::Matches($html, '"hist":\[\{"d"')).Count -ne 1 -or ([regex]::Matches($html, '\{"d":"')).Count -ne 1) { throw 'Istoricul raportului 3D trebuie sa aiba o singura intrare pe zi' }
New-Item -ItemType Directory -Force shots | Out-Null
[IO.File]::WriteAllText((Join-Path (Resolve-Path shots) 'Raport3D_test.html'), $html, (New-Object Text.UTF8Encoding($false)))

# monitorizare: datele trimise serverului (fara sa trimita nimic)
$M = $asm.GetType('InfoPcDisk.Monitorizare')
$cfg = [Activator]::CreateInstance($asm.GetType('InfoPcDisk.MonitorConfig'))
$cfg.Server = 'https://test.invalid'; $cfg.Key = 'TEST'; $cfg.Label = 'PC test'
$pl = $M.GetMethod('Payload').Invoke($null, [object[]]@($ls, $dl, $rl, $cfg))
Write-Host "Monitorizare: $($pl.Length) caractere"
if ($pl -notmatch '"machine_id":"' -or $pl -notmatch '"day":\{"bsod":' -or $pl -notmatch '"parts":\[\{') { throw 'Datele de monitorizare sunt incomplete' }
[IO.File]::WriteAllText((Join-Path (Resolve-Path shots) 'monitorizare_test.json'), $pl, (New-Object Text.UTF8Encoding($false)))

# cont Dsecure: aplicatia vorbeste cu serverul real (Python) pornit local
$J = $asm.GetType('InfoPcDisk.MiniJson')
$pj = $J.GetMethod('Parse').Invoke($null, @('{"a":"școală","n":[1,2.5,-3],"t":true,"x":null,"o":{"k":"v\"q"}}'))
if ($pj['a'] -ne 'școală' -or $pj['n'].Count -ne 3 -or $pj['o']['k'] -ne 'v"q' -or $pj['t'] -ne $true) { throw 'Cititorul JSON greseste' }
$py = (Get-Command python -ErrorAction SilentlyContinue)
if ($py) {
    $env:PYTHONUTF8 = '1'
    $srvLog = Join-Path $env:TEMP 'spc_server_ci.log'
    $proc = Start-Process python -ArgumentList 'server\tests\serve_ci.py' -PassThru -WindowStyle Hidden -RedirectStandardOutput $srvLog -RedirectStandardError "$srvLog.err"
    try {
        $up = $false
        for ($i = 0; $i -lt 60 -and -not $up; $i++) { Start-Sleep -Milliseconds 500; try { $up = (Invoke-WebRequest 'http://127.0.0.1:18766/sanatate' -UseBasicParsing -TimeoutSec 2).Content -eq 'ok' } catch { } }
        if (-not $up) { Get-Content "$srvLog.err" -ErrorAction SilentlyContinue; throw 'Serverul de test nu a pornit' }
        $K = $asm.GetType('InfoPcDisk.Cont')
        $a = [object[]]@('http://127.0.0.1:18766', 'tehnician@test.ro', 'gresita-123456', $null)
        $err = $K.GetMethod('Login').Invoke($null, $a)
        Write-Host "Cont, parola gresita: $err"
        if (-not $err) { throw 'Login-ul a mers cu parola gresita' }
        $a = [object[]]@('http://127.0.0.1:18766', 'tehnician@test.ro', 'parola-test-123', $null)
        $err = $K.GetMethod('Login').Invoke($null, $a)
        $acct = $a[3]
        Write-Host "Cont: err=$err nume=$($acct.Name) Pro=$($acct.IsPro) institutii=$($acct.Orgs.Count)"
        if ($err -or -not $acct.IsPro -or $acct.Orgs.Count -ne 1 -or $acct.Orgs[0].Name -ne 'Școala de test') { throw 'Login-ul cu contul a esuat' }
        $lic = $acct.AsLicense()
        if (-not $lic.IsPro -or $lic.Raw -ne 'cont') { throw 'Licenta din cont nu e Pro' }
        $re = $K.GetMethod('Load').Invoke($null, @())
        if ($re.Token -ne $acct.Token -or $re.Email -ne 'tehnician@test.ro' -or $re.Orgs.Count -ne 1) { throw 'Contul nu s-a salvat criptat corect' }
        $oid = $acct.Orgs[0].Id
        $body = $K.GetMethod('AuditBody').Invoke($null, [object[]]@($oid, 'PC test CI', '', $pl))
        $a = [object[]]@($acct, $body, $null)
        $err = $K.GetMethod('UploadAudit').Invoke($null, $a)
        Write-Host "Audit trimis: err=$err url=$($a[2])"
        if ($err -or $a[2] -notmatch '/audit/1$') { throw 'Auditul nu a ajuns in cont' }
        # fara internet: auditul ramane in coada si pleaca la urmatoarea conectare
        $srvOk = $acct.Server; $acct.Server = 'http://127.0.0.1:9'
        $q0 = $K.GetProperty('QueueCount').GetValue($null)
        $a = [object[]]@($acct, $body, $null)
        $err = $K.GetMethod('UploadAudit').Invoke($null, $a)
        $q1 = $K.GetProperty('QueueCount').GetValue($null)
        Write-Host "Fara server: $err, coada $q0 -> $q1"
        if ($err -ne 'coada' -or $q1 -ne $q0 + 1) { throw 'Auditul nu a fost pus in coada' }
        $acct.Server = $srvOk
        $sent = $K.GetMethod('FlushQueue').Invoke($null, @($acct))
        Write-Host "Trimise din coada: $sent"
        if ($sent -lt 1 -or $K.GetProperty('QueueCount').GetValue($null) -ne 0) { throw 'Coada nu s-a golit' }
        $a = [object[]]@($acct, 'Liceul CI', 3, 0, $null)
        $err = $K.GetMethod('CreateOrg').Invoke($null, $a)
        Write-Host "Institutie noua din aplicatie: err=$err id=$($a[3]) mesaj=$($a[4]) firma=$($acct.Firm)"
        if ($err -or $a[3] -le 0 -or $acct.Orgs.Count -ne 2 -or $acct.Firm -ne 'Firma CI') { throw 'Institutia noua nu a fost creata din aplicatie' }
        $a = [object[]]@($acct, $oid, $null, $null)
        $err = $K.GetMethod('MonitorKey').Invoke($null, $a)
        Write-Host "Cod monitorizare: err=$err server=$($a[2]) cheie=$($a[3])"
        if ($err -or $a[3] -ne 'CHEIECI') { throw 'Codul institutiei nu a venit din cont' }
        $err = $K.GetMethod('Refresh').Invoke($null, @($acct))
        if ($err) { throw "Reverificarea contului a esuat: $err" }
        $K.GetMethod('Logout').Invoke($null, @($acct)) | Out-Null
        $re = $K.GetMethod('Load').Invoke($null, @())
        if ($re.LoggedIn) { throw 'Deconectarea nu a sters contul' }
        $err = $K.GetMethod('Refresh').Invoke($null, @($acct))
        if (-not $err) { throw 'Tokenul a ramas valid dupa deconectare' }
        Write-Host 'Cont Dsecure: OK'
    } finally { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
} else { Write-Warning 'Python lipseste: sar testul contului' }

# licenta: cheie valida, expirata, modificata
$L = $asm.GetType('InfoPcDisk.Licensing')
$keys = @{}
foreach ($line in Get-Content 'tests\licente_test.txt') { if ($line -match '^\w+=') { $k, $val = $line -split '=', 2; $keys[$k] = $val } }
$v = $L.GetMethod('Parse').Invoke($null, @($keys['screenshot']))
$x = $L.GetMethod('Parse').Invoke($null, @($keys['expired']))
$t = $L.GetMethod('Parse').Invoke($null, @($keys['tampered']))
Write-Host "Licenta capturi: Valid=$($v.Valid) IsPro=$($v.IsPro) Nume=$($v.Name) Expira=$($v.ExpiresText)"
Write-Host "Licenta expirata: Valid=$($x.Valid) Expired=$($x.Expired) IsPro=$($x.IsPro)"
Write-Host "Licenta modificata: Valid=$($t.Valid) Eroare=$($t.Error)"
if (-not $v.Valid -or $x.IsPro -or -not $x.Valid -or -not $x.Expired -or $t.Valid) { throw 'Testul de licenta a esuat' }

# licenta pe stick: salvata doar pe PC, la pornire se copiaza langa aplicatie
if ($v.IsPro) {
    $exeLic = Join-Path (Split-Path (Resolve-Path 'dist\SanatatePC.exe')) 'licenta.spc'
    if (Test-Path $exeLic) { Remove-Item $exeLic -Force }
    [void]$L.GetMethod('Save').Invoke($null, [object[]]@($v, $false))
    $copied = $L.GetMethod('CopyToExeDirIfMissing').Invoke($null, [object[]]@($v))
    Write-Host "Licenta copiata langa aplicatie: $copied, exista: $(Test-Path $exeLic)"
    if (-not $copied -or -not (Test-Path $exeLic)) { throw 'Licenta nu a fost copiata langa aplicatie' }
    $attr = (Get-Item $exeLic -Force).Attributes
    Write-Host "Atribute licenta: $attr"
    if (($attr -band [IO.FileAttributes]::Hidden) -eq 0) { throw 'Licenta de pe stick nu e ascunsa' }
    $re = $L.GetMethod('Load').Invoke($null, @())
    if (-not $re.IsPro) { throw 'Licenta ascunsa nu mai poate fi citita' }
    $L.GetMethod('Remove').Invoke($null, @()) | Out-Null
    if (Test-Path $exeLic) { throw 'Licenta ascunsa nu s-a putut sterge din aplicatie' }
    $L.GetMethod('Remove').Invoke($null, @()) | Out-Null
} else { Write-Host 'Licenta de test a expirat: sar testul de copiere pe stick' }

# raport PDF din sectiunile citite mai sus
New-Item -ItemType Directory -Force shots | Out-Null
$R = $asm.GetType('InfoPcDisk.Report')
$secT = $asm.GetType('InfoPcDisk.Section')
$list = [Activator]::CreateInstance([Collections.Generic.List``1].MakeGenericType($secT))
foreach ($sec in $secs) { $list.Add($sec) }
$dl = [Activator]::CreateInstance([Collections.Generic.List``1].MakeGenericType($asm.GetType('InfoPcDisk.DiskReport')))
$set = [Activator]::CreateInstance($asm.GetType('InfoPcDisk.Settings'))
$set.Company = 'DigitalSecureIt'; $set.Phone = '0700 000 000'; $set.Email = 'catalin.muscalu92@gmail.com'; $set.Website = ''; $set.Address = 'Rediu, jud. Neamt'; $set.Technician = 'Test CI'
$doc = $R.GetMethod('Build').Invoke($null, @($list, $dl, $v, $set, 'Client Test SRL', 'Recomand curatarea de praf si inlocuirea pastei termoconductoare.'))
$pdfPath = [string](Join-Path (Get-Location).Path 'shots\raport_test.pdf')
$pages = $R.GetMethod('SavePdf').Invoke($null, [object[]]@($doc, $pdfPath, [string]'DigitalSecureIt - Sanatate PC Pro'))
Write-Host "PDF: $pages pagini, $((Get-Item shots\raport_test.pdf).Length) octeti"
if ($pages -lt 1) { throw 'PDF gol' }

# test RAM in aplicatie: memorie buna (0 erori) si un bit stricat intentionat (trebuie gasit)
$RT = $asm.GetType('InfoPcDisk.RamTester')
foreach ($flip in @(-1, 123457)) {
    $t = [Activator]::CreateInstance($RT)
    $t.TargetBytes = [long](1GB); $t.Passes = 1; $t.SimulateFlipAt = [long]$flip
    $t.StartAsync()
    $w = 0; while (-not $t.Finished -and $w -lt 1200) { Start-Sleep -Milliseconds 100; $w++ }
    $sec = ((Get-Date) - $t.Start).TotalSeconds
    Write-Host ("Test RAM (bit stricat la {0}): {1:0.0} GB in {2:0.0} s, {3} erori, blocat in RAM: {4}, eroare: {5}" -f $flip, ($t.AllocatedBytes / 1GB), $sec, $t.Errors, $t.LockedInRam, $t.Error)
    foreach ($l in $t.LogLines()) { Write-Host "   $l" }
    if ($t.Error) { throw "Testul RAM a esuat: $($t.Error)" }
    if ($flip -lt 0 -and $t.Errors -ne 0) { throw 'Testul RAM a raportat erori pe memorie buna' }
    if ($flip -ge 0 -and $t.Errors -lt 1) { throw 'Testul RAM nu a gasit bitul stricat intentionat' }
}

# audit complet de 1 minut: stres procesor, RAM, citirea suprafetei discului 0, erori de sistem
$AO = [Activator]::CreateInstance($asm.GetType('InfoPcDisk.AuditOptions'))
$AO.Minutes = 1
$DR = $asm.GetType('InfoPcDisk.DiskReport')
$adl = [Activator]::CreateInstance([Collections.Generic.List``1].MakeGenericType($DR))
$d0 = [Activator]::CreateInstance($DR); $d0.Number = 0; $d0.Title = 'Disc de sistem CI'; $adl.Add($d0)
$AR = $asm.GetType('InfoPcDisk.AuditRunner')
$run = [Activator]::CreateInstance($AR, [object[]]@($AO, $adl))
$run.StartAsync()
$w = 0; while (-not $run.Finished -and $w -lt 1800) { Start-Sleep -Milliseconds 100; $w++ }
$res = $run.Result
Write-Host ("Audit: durata reala {0:0.0} s (planificat {1} min), teste: {2}" -f $res.Seconds, $res.PlannedMinutes, $res.Tests)
foreach ($st in $run.Steps) { Write-Host ("   [{0}] {1} | {2}" -f $st.State, $st.Name, $st.Result) }
foreach ($it in $res.Items) {
    Write-Host ("   {0} (nivel {1}) - {2}" -f $it.Title, $it.Level, $it.Subtitle)
    foreach ($kv in $it.Props) { Write-Host ("        {0}: {1}" -f $kv.Key, $kv.Value) }
    foreach ($n in $it.Notes) { Write-Host ("        ! {0}" -f $n) }
}
if (-not $run.Finished) { throw 'Auditul nu s-a terminat' }
if ($res.Items.Count -ne 4) { throw "Auditul ar trebui sa aiba 4 rezultate, are $($res.Items.Count)" }
if ($res.Seconds -lt 50 -or $res.Seconds -gt 150) { throw "Durata auditului nu respecta minutul ales: $($res.Seconds) s" }
foreach ($it in $res.Items) { foreach ($n in $it.Notes) { if ($n -like '*nu a putut rula*') { throw "Test de audit esuat: $n" } } }
$diskItem = $res.Items | Where-Object { $_.Key -eq 'disc' }
if ($diskItem.Level -lt 0) { throw 'Citirea suprafetei discului nu a rulat' }
$again = $asm.GetType('InfoPcDisk.AuditResult').GetMethod('LoadRecent').Invoke($null, @())
if (-not $again) { throw 'Rezultatul auditului nu a fost salvat' }
$asec = $again.BuildSection()
Write-Host "Sectiune audit: $($asec.Summary)"
$list.Add($asec)
$adoc = $R.GetMethod('Build').Invoke($null, @($list, $dl, $v, $set, 'Client Audit SRL', ''))
$apdf = [string](Join-Path (Get-Location).Path 'shots\raport_audit.pdf')
$ap = $R.GetMethod('SavePdf').Invoke($null, [object[]]@($adoc, $apdf, [string]'DigitalSecureIt - audit'))
Write-Host "PDF audit: $ap pagini"
# fereastra de audit la final, randata in PNG (verificare vizuala)
$aw = [Windows.Markup.XamlReader]::Load($asm.GetManifestResourceStream('Audit.xaml'))
$aw.FindName('StepList').ItemsSource = $run.Steps
$aw.FindName('StateTitle').Text = 'Audit terminat'
$aw.FindName('ClockText').Text = $asm.GetType('InfoPcDisk.AuditResult').GetMethod('Duration').Invoke($null, @([double]$res.Seconds))
$aw.FindName('ClockSub').Text = 'durata reala'
$aw.FindName('Prog').Value = 100
$aw.FindName('SetupBox').IsEnabled = $false
$root = $aw.Content; $aw.Content = $null
$host2 = New-Object Windows.Controls.Grid; $host2.Background = $aw.Background; $host2.Children.Add($root) | Out-Null
[Windows.Documents.TextElement]::SetFontFamily($host2, $aw.FontFamily); [Windows.Documents.TextElement]::SetForeground($host2, $aw.Foreground)
foreach ($i in 1..3) { $host2.Measure((New-Object Windows.Size 780, 900)); $host2.Arrange((New-Object Windows.Rect 0, 0, 780, 900)); $host2.UpdateLayout() }
$rtb = New-Object Windows.Media.Imaging.RenderTargetBitmap 1560, 1800, 192, 192, ([Windows.Media.PixelFormats]::Pbgra32)
$rtb.Render($host2)
$enc = New-Object Windows.Media.Imaging.PngBitmapEncoder; $enc.Frames.Add([Windows.Media.Imaging.BitmapFrame]::Create($rtb))
$fs = [IO.File]::Create((Join-Path (Get-Location).Path 'shots\audit_fereastra.png')); $enc.Save($fs); $fs.Close()

# proiect cu 3 calculatoare + raport pe institutie
$recsT = $asm.GetType('InfoPcDisk.Recs')
$recNow = $recsT.GetMethod('Take').Invoke($null, @())
Write-Host "Recomandari pentru PC-ul de test: $($recNow.Count)"
foreach ($r in $recNow) { Write-Host ("   [{0}] {1} | {2} | {3}" -f $r.PriorityText, $r.Component, $r.Action, $r.Part) }
$P = $asm.GetType('InfoPcDisk.Projects'); $PR = $asm.GetType('InfoPcDisk.PcRecord'); $RecT = $asm.GetType('InfoPcDisk.Rec')
$base = [string](Join-Path $env:RUNNER_TEMP 'proiecte')
$proj = $P.GetMethod('Create').Invoke($null, [object[]]@($base, [string]'Scoala Gimnaziala Test'))
function NewRec($pri, $comp, $act, $det, $part) { $r = [Activator]::CreateInstance($RecT); $r.Priority = $pri; $r.Component = $comp; $r.Action = $act; $r.Detail = $det; $r.Part = $part; return $r }
$labels = @(@('Secretariat PC1', 'Secretariat', 'Maria Ionescu', 0), @('Laborator PC3', 'Sala 12', '', 2), @('Director', 'Direcțiune', 'Director', 1))
foreach ($lb in $labels) {
    $rec = $PR.GetMethod('FromCurrent').Invoke($null, [object[]]@($list, $dl, $recNow, [string]$lb[0], [string]$lb[1], [string]$lb[2], [string]'verificat in CI'))
    $rec.Level = $lb[3]; $rec.Score = @(100, 35, 72)[$lb[3]]
    if ($lb[3] -eq 2) { $rec.Recs.Add((NewRec 1 'Disc' 'Backup imediat și înlocuire disc WDC WD5000 (500 GB)' '12 sectoare instabile.' 'SSD 512 GB SATA 2.5"')) ; $rec.Recs.Add((NewRec 2 'Memorie RAM' 'Upgrade memorie RAM la minim 8 GB' 'Acum 4 GB; există slot liber.' 'Memorie RAM 4 GB DDR4 DIMM')) }
    if ($lb[3] -eq 1) { $rec.Recs.Add((NewRec 2 'Disc' 'Înlocuire HDD de sistem cu SSD' 'Windows rulează de pe HDD.' 'SSD 512 GB SATA 2.5"')) }
    $P.GetMethod('Save').Invoke($null, @($proj, $rec))
}
$all = $P.GetMethod('List').Invoke($null, [object[]]@($base))
$pj = $all[0]
Write-Host "Proiect: $($pj.Name) - $($pj.Sub)"
if ($pj.Pcs.Count -ne 3) { throw "Proiectul ar trebui sa aiba 3 calculatoare, are $($pj.Pcs.Count)" }
$pdoc = $R.GetMethod('BuildProject').Invoke($null, @($pj, $v, $set))
$pdfP = [string](Join-Path (Get-Location).Path 'shots\raport_proiect.pdf')
$np = $R.GetMethod('SavePdf').Invoke($null, [object[]]@($pdoc, $pdfP, [string]'DigitalSecureIt - Scoala Gimnaziala Test'))
Write-Host "PDF proiect: $np pagini"

# motorul de recuperare: test pe o imagine de disc sintetica (doar cautare profunda)
$rec = [Reflection.Assembly]::LoadFrom((Resolve-Path 'dist\RecuperareFisiere.exe'))
$img = Join-Path $env:RUNNER_TEMP 'disk.img'
$out = Join-Path $env:RUNNER_TEMP 'recuperate'
New-Item -ItemType Directory -Force $out | Out-Null
$rnd = New-Object Random 7
$buf = New-Object byte[] (2MB); $rnd.NextBytes($buf)
Add-Type -AssemblyName System.Drawing
$bmp = New-Object Drawing.Bitmap 640, 480
$g = [Drawing.Graphics]::FromImage($bmp); $g.Clear([Drawing.Color]::SteelBlue); $g.FillEllipse([Drawing.Brushes]::Orange, 100, 100, 300, 200); $g.Dispose()
$ms = New-Object IO.MemoryStream; $bmp.Save($ms, [Drawing.Imaging.ImageFormat]::Jpeg); $jpg = $ms.ToArray()
[Array]::Copy($jpg, 0, $buf, 4096, $jpg.Length)
[IO.File]::WriteAllBytes($img, $buf)
$e = [Activator]::CreateInstance($rec.GetType('InfoPcRecover.Engine'))
$e.SourcePath = $img; $e.DestDir = $out; $e.WantJpg = $true; $e.SkipSmallJpg = $false; $e.FreeSpaceOnly = $false
$e.StartDeep()
$t = 0; while (-not $e.Finished -and $t -lt 300) { Start-Sleep -Milliseconds 100; $t++ }
if ($e.Error) { throw "Motor: $($e.Error)" }
$f = Get-ChildItem -Recurse $out -File
Write-Host "Recuperare test: $($f.Count) fisier(e)"
if ($f.Count -ne 1 -or $f[0].Length -ne $jpg.Length) { throw "Recuperarea de test nu a dat fisierul corect" }
Write-Host 'Toate testele au trecut.'
