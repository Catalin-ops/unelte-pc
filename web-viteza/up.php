<?php
// Server de rezervă: primește și aruncă datele pentru măsurarea upload-ului.
@set_time_limit(60);
header('Content-Type: text/plain');
header('Cache-Control: no-store');
$in = fopen('php://input', 'rb');
$n = 0;
while ($in && !feof($in)) { $c = fread($in, 65536); if ($c === false) break; $n += strlen($c); }
echo $n;
