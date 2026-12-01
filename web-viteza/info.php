<?php
// Identifică providerul vizitatorului (rezervă când Cloudflare nu răspunde din browser).
// Rezultatul se ține 24h în cache pe server, ca să nu depășim limita gratuită ipinfo.io.
header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');

$ip = $_SERVER['REMOTE_ADDR'] ?? '';
if (!filter_var($ip, FILTER_VALIDATE_IP)) { echo json_encode(['ip' => '']); exit; }

$out = ['ip' => $ip, 'ipv6' => strpos($ip, ':') !== false];
$dir = sys_get_temp_dir() . '/dsecure_viteza';
@mkdir($dir, 0700, true);
$cache = $dir . '/' . md5($ip) . '.json';

if (is_file($cache) && filemtime($cache) > time() - 86400) {
    $info = json_decode((string)@file_get_contents($cache), true);
} else {
    $ctx = stream_context_create(['http' => ['timeout' => 4, 'header' => "Accept: application/json\r\n"]]);
    $raw = @file_get_contents('https://ipinfo.io/' . rawurlencode($ip) . '/json', false, $ctx);
    $info = $raw ? json_decode($raw, true) : null;
    if (is_array($info) && empty($info['error'])) @file_put_contents($cache, json_encode($info));
}
if (is_array($info)) {
    $org = $info['org'] ?? '';
    if (preg_match('/^(AS\d+)\s+(.*)$/', $org, $m)) { $out['asn'] = $m[1]; $out['isp'] = $m[2]; }
    else { $out['isp'] = $org; }
    $out['city'] = $info['city'] ?? '';
    $out['region'] = $info['region'] ?? '';
    $out['country'] = $info['country'] ?? '';
}
echo json_encode($out, JSON_UNESCAPED_UNICODE);
