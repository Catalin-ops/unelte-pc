#!/usr/bin/env bash
# Wi-Fi Stabil - instalare / actualizare site + conturi Premium (Dsecure / DigitalSecureIt)
# Ubuntu 22.04 / 24.04, ca root, pe acelasi server cu monitor.dsecure.ro (sau pe unul separat):
#   curl -fsSL https://raw.githubusercontent.com/Catalin-ops/unelte-pc/main/wifiserver/install.sh | bash
# Optional alt domeniu:  ... | bash -s -- wifi.domeniu.ro
set -euo pipefail

REPO=Catalin-ops/unelte-pc
RAW="https://raw.githubusercontent.com/$REPO"
APP_DIR=/opt/wifi-stabil
CONF_DIR=/etc/wifi-stabil
CONF=$CONF_DIR/config.ini
DATA_DIR=/var/lib/wifi-stabil
BACKUP_DIR=/var/backups/wifi-stabil
SVC_USER=wifistabil

say()  { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*"; }
ask()  { local q="$1" d="${2:-}" a; read -r -p "$q${d:+ [$d]}: " a </dev/tty || true; echo "${a:-$d}"; }
ask_secret() { local a; read -r -s -p "$1: " a </dev/tty || true; echo >&2; echo "$a"; }

[ "$(id -u)" -eq 0 ] || { echo "Rulează ca root (sudo -i)."; exit 1; }
FIRST=1; [ -f "$CONF" ] && FIRST=0

say "Pachete de sistem"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 sqlite3 curl ufw fail2ban ca-certificates >/dev/null
if ! command -v caddy >/dev/null; then
  if ! apt-get install -y -qq caddy >/dev/null 2>&1; then
    apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https gnupg >/dev/null
    curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -qq && apt-get install -y -qq caddy >/dev/null
  fi
fi
timedatectl set-timezone Europe/Bucharest || true

say "Utilizator și foldere"
id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home "$DATA_DIR" --shell /usr/sbin/nologin "$SVC_USER"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 750 "$DATA_DIR" "$CONF_DIR"
install -d -m 755 "$APP_DIR"
install -d -m 700 "$BACKUP_DIR"

say "Aplicația web"
curl -fsSL "$RAW/main/wifiserver/app/wifi.py" -o "$APP_DIR/wifi.py.new"
python3 -m py_compile "$APP_DIR/wifi.py.new"
mv "$APP_DIR/wifi.py.new" "$APP_DIR/wifi.py"; chmod 644 "$APP_DIR/wifi.py"

cat > /usr/local/bin/wifi-stabil <<'CMD'
#!/usr/bin/env bash
# wifi-stabil admin-nou EMAIL "NUME" | parola EMAIL [PAROLA] | premium EMAIL ZILE | test-email [ADRESA] | descarca-aplicatia | status | jurnal | actualizare
set -e
CONF=/etc/wifi-stabil/config.ini; DATA=/var/lib/wifi-stabil; RAW=https://raw.githubusercontent.com/Catalin-ops/unelte-pc
run() { sudo -u wifistabil WFS_CONFIG=$CONF python3 /opt/wifi-stabil/wifi.py "$@"; }
case "${1:-}" in
  admin-nou|parola|premium|test-email) run "$@" ;;
  descarca-aplicatia)
    tmp=$(mktemp)
    if curl -fsSL --max-time 300 "https://github.com/Catalin-ops/unelte-pc/releases/download/ultima-versiune/WiFiStabil.exe" -o "$tmp" && [ "$(head -c 2 "$tmp")" = "MZ" ]; then
      install -o wifistabil -g wifistabil -m 644 "$tmp" "$DATA/WiFiStabil.exe"; echo "Aplicația descărcată ($(stat -c %s "$DATA/WiFiStabil.exe") octeți)."
    else echo "Nu am găsit încă WiFiStabil.exe în Release-ul de pe GitHub."; fi
    if curl -fsSL "$RAW/main/WiFiStabil/versiune.txt" -o "$tmp" 2>/dev/null; then install -o wifistabil -g wifistabil -m 644 "$tmp" "$DATA/versiune.txt"; fi
    if curl -fsSL "$RAW/build/wifi/store_1920.png" -o "$tmp" 2>/dev/null && [ -s "$tmp" ]; then install -o wifistabil -g wifistabil -m 644 "$tmp" "$DATA/captura.png"; fi
    rm -f "$tmp" ;;
  status) systemctl --no-pager status wifi-stabil caddy | head -30 ;;
  jurnal) journalctl -u wifi-stabil -n 60 --no-pager ;;
  actualizare) curl -fsSL "$RAW/main/wifiserver/install.sh" | bash ;;
  *) echo "Folosire: wifi-stabil admin-nou EMAIL \"NUME\" | parola EMAIL [PAROLA] | premium EMAIL ZILE | test-email [ADRESA] | descarca-aplicatia | status | jurnal | actualizare" ;;
esac
CMD
chmod 755 /usr/local/bin/wifi-stabil

OLD_DOMAIN=""; [ -f "$CONF" ] && OLD_DOMAIN=$(sed -n 's/^adresa *= *https:\/\///p' "$CONF" | head -1)
DOMAIN="${1:-${OLD_DOMAIN:-wifi.dsecure.ro}}"

if [ "$FIRST" -eq 1 ]; then
  say "Configurare (o singură dată)"
  echo "Datele firmei apar în subsolul site-ului, în termeni și în instrucțiunile de plată."
  F_NAME=$(ask "Numele firmei" "DigitalSecureIt SRL")
  F_CUI=$(ask "CUI (gol dacă încă nu ai)" "")
  F_ADDR=$(ask "Adresa / localitatea" "Piatra Neamț")
  F_MAIL=$(ask "E-mail de contact afișat pe site" "contact@dsecure.ro")
  echo; echo "Plata prin transfer bancar:"
  P_IBAN=$(ask "IBAN-ul firmei" "")
  P_BANK=$(ask "Banca" "")
  P_BEN=$(ask "Beneficiar" "$F_NAME")
  ADMIN_MAIL=$(ask "E-mailul tău (cont de administrator + anunț la fiecare comandă)" "$F_MAIL")
  S_HOST=""; S_PORT=""; S_USER=""; S_PASS=""; S_FROM=""
  if [ -f /etc/sanatate-monitor/config.ini ] && [ "$(ask "Folosesc aceleași setări de e-mail ca la monitor.dsecure.ro? (d/n)" "d")" = "d" ]; then
    eval "$(python3 -c '
import configparser, shlex
c = configparser.ConfigParser(interpolation=None); c.read("/etc/sanatate-monitor/config.ini", encoding="utf-8")
for k, n in (("server", "S_HOST"), ("port", "S_PORT"), ("utilizator", "S_USER"), ("parola", "S_PASS"), ("de_la", "S_FROM")):
    print("%s=%s" % (n, shlex.quote(c.get("smtp", k, fallback=""))))
')"
  else
    echo "Pentru e-mailuri (confirmări de comandă, Premium activ, parolă uitată). Lasă gol ca să configurezi mai târziu."
    S_HOST=$(ask "Server SMTP" "")
    if [ -n "$S_HOST" ]; then
      S_PORT=$(ask "Port SMTP" "587"); S_USER=$(ask "Utilizator SMTP" "$F_MAIL"); S_PASS=$(ask_secret "Parola SMTP"); S_FROM=$(ask "Expeditor" "$S_USER")
    fi
  fi
  WFS_CONFIG=$CONF python3 -c '
import configparser, os, secrets, sys
a = sys.argv[1:]
c = configparser.ConfigParser(interpolation=None)
c["server"] = {"date": "/var/lib/wifi-stabil", "port": "8090", "secret": secrets.token_hex(32), "adresa": "https://" + a[0]}
c["firma"] = {"nume": a[1], "cui": a[2], "adresa": a[3], "email": a[4]}
c["plata"] = {"iban": a[5], "banca": a[6], "beneficiar": a[7], "pret_luna": "25", "pret_zi": "5"}
c["admin"] = {"email": a[8]}
c["smtp"] = {"server": a[9], "port": a[10] or "587", "utilizator": a[11], "parola": a[12], "de_la": a[13]}
with open(os.environ["WFS_CONFIG"], "w", encoding="utf-8") as f: c.write(f)
' "$DOMAIN" "$F_NAME" "$F_CUI" "$F_ADDR" "$F_MAIL" "$P_IBAN" "$P_BANK" "$P_BEN" "$ADMIN_MAIL" "$S_HOST" "$S_PORT" "$S_USER" "$S_PASS" "$S_FROM"
  chown "$SVC_USER:$SVC_USER" "$CONF"; chmod 600 "$CONF"
else
  sed -i "s#^adresa *=.*#adresa = https://$DOMAIN#" "$CONF"
fi

say "Servicii"
printf '%s\n' "[Unit]" "Description=Wi-Fi Stabil - site si conturi Premium" "After=network-online.target" "[Service]" \
  "User=$SVC_USER" "Environment=WFS_CONFIG=$CONF" "ExecStart=/usr/bin/python3 $APP_DIR/wifi.py serve" "Restart=always" "RestartSec=3" \
  "NoNewPrivileges=true" "ProtectSystem=strict" "ProtectHome=true" "ReadWritePaths=$DATA_DIR" "PrivateTmp=true" "[Install]" "WantedBy=multi-user.target" \
  > /etc/systemd/system/wifi-stabil.service
printf '%s\n' "[Unit]" "Description=Wi-Fi Stabil - descarca ultima versiune a aplicatiei" "[Service]" "Type=oneshot" "ExecStart=/usr/local/bin/wifi-stabil descarca-aplicatia" \
  > /etc/systemd/system/wifi-stabil-aplicatie.service
printf '%s\n' "[Unit]" "Description=Wi-Fi Stabil - verifica zilnic versiunea aplicatiei" "[Timer]" "OnCalendar=*-*-* 04:20" "Persistent=true" "[Install]" "WantedBy=timers.target" \
  > /etc/systemd/system/wifi-stabil-aplicatie.timer
printf '%s\n' "[Unit]" "Description=Wi-Fi Stabil - backup baza de date" "[Service]" "Type=oneshot" \
  "ExecStart=/bin/sh -c 'sqlite3 $DATA_DIR/wifi.db \".backup $BACKUP_DIR/wifi-\$\$(date +%%Y%%m%%d).db\" && find $BACKUP_DIR -name \"wifi-*.db\" -mtime +30 -delete'" \
  > /etc/systemd/system/wifi-stabil-backup.service
printf '%s\n' "[Unit]" "Description=Wi-Fi Stabil - backup zilnic" "[Timer]" "OnCalendar=*-*-* 03:25" "Persistent=true" "[Install]" "WantedBy=timers.target" \
  > /etc/systemd/system/wifi-stabil-backup.timer

# Caddy: site separat in /etc/caddy/sites, importat din Caddyfile (nu atingem configurarea monitorului)
install -d -m 755 /etc/caddy/sites
printf '%s\n' "$DOMAIN {" "	encode gzip" "	header Strict-Transport-Security \"max-age=31536000\"" "	reverse_proxy 127.0.0.1:8090" "}" \
  > /etc/caddy/sites/wifi-stabil.caddy
touch /etc/caddy/Caddyfile
if ! grep -q '^import /etc/caddy/sites/\*.caddy' /etc/caddy/Caddyfile; then
  # fara monitor, Caddyfile-ul implicit al pachetului serveste portul 80: il inlocuim
  if grep -q '^:80' /etc/caddy/Caddyfile; then : > /etc/caddy/Caddyfile; fi
  printf '\n# alte site-uri de pe acest server\nimport /etc/caddy/sites/*.caddy\n' >> /etc/caddy/Caddyfile
fi

systemctl daemon-reload
systemctl enable --now wifi-stabil wifi-stabil-aplicatie.timer wifi-stabil-backup.timer >/dev/null
systemctl restart wifi-stabil
caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1 || warn "Atenție: configurarea Caddy are o eroare: caddy validate --config /etc/caddy/Caddyfile"
systemctl enable caddy >/dev/null; systemctl reload caddy 2>/dev/null || systemctl restart caddy

say "Aplicația Windows pentru descărcare"
/usr/local/bin/wifi-stabil descarca-aplicatia || true

say "Firewall"
ufw allow OpenSSH >/dev/null; ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null
systemctl enable --now fail2ban >/dev/null 2>&1 || true

ADMIN_OUT=""
if [ "$FIRST" -eq 1 ]; then ADMIN_OUT=$(sudo -u "$SVC_USER" WFS_CONFIG=$CONF python3 "$APP_DIR/wifi.py" admin-nou "$ADMIN_MAIL" "Administrator"); fi

say "Verificare"
sleep 2
if curl -fsS --max-time 5 http://127.0.0.1:8090/sanatate >/dev/null; then echo "Site-ul rulează."; else warn "Site-ul nu răspunde: wifi-stabil jurnal"; fi
IP=$(curl -4 -fsS --max-time 10 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')
DNS_IP=$(getent ahostsv4 "$DOMAIN" | awk 'NR==1{print $1}' || true)
if [ "$DNS_IP" != "$IP" ]; then warn "Domeniul $DOMAIN nu indică încă spre acest server ($IP). Adaugă în DNS o înregistrare A: ${DOMAIN%%.*} -> $IP"; fi

echo
echo "------------------------------------------------------------"
echo " Site:            https://$DOMAIN"
echo " Administrare:    https://$DOMAIN/admin"
if [ -n "$ADMIN_OUT" ]; then echo "$ADMIN_OUT" | sed 's/^/ /'; echo " (păstrează parola; o schimbi din pagina Contul meu)"; fi
echo " Comenzi:         wifi-stabil (fără argumente vezi lista)"
echo "------------------------------------------------------------"
