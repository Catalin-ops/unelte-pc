<?php
// Server de rezervă: trimite date aleatoare pentru măsurarea download-ului (max 25 MB pe cerere).
@set_time_limit(60);
@ini_set('zlib.output_compression', '0');
if (function_exists('apache_setenv')) @apache_setenv('no-gzip', '1');
$n = min(max((int)($_GET['bytes'] ?? 0), 0), 25 * 1024 * 1024);
header('Content-Type: application/octet-stream');
header('Cache-Control: no-store, no-transform');
header('Content-Length: ' . $n);
while (ob_get_level()) ob_end_clean();
$block = random_bytes(65536);
for ($sent = 0; $sent < $n && !connection_aborted(); $sent += 65536) {
    echo $n - $sent >= 65536 ? $block : substr($block, 0, $n - $sent);
    flush();
}
