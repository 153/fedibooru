<?php
/*
 * Packs everything a Fedibooru server can take from a Shimmie2 booru into one file, shimmie.tar.
 * It only reads: nothing in your Shimmie changes. It needs PHP 5.4 or later. Public domain, like Fedibooru.
 *
 * 1. Put this file in Shimmie's main folder, next to its index.php.
 *
 * 2a. If you can run commands on that server:
 *         php shimmie-export.php shimmie.tar
 *
 * 2b. If you can't, put a long password of your own between the quotes below, and then open
 *         https://your-shimmie/shimmie-export.php
 *     It asks for the password and downloads shimmie.tar. A large booru may take too long for this.
 *
 * 3. Delete this file from the server.
 *
 * What's packed: pictures (JPEG, PNG, GIF, WebP), sound (MP3) and video (MP4, WebM), tags, tag aliases and auto tags, ratings, sources, titles,
 * dates, comments, and the names of those who posted them. What isn't: passwords, email and IP addresses, other kinds
 * of video, Flash, and posts that were in the
 * trash, private or not approved.
 */

$PASSWORD = '';

// ---------------------------------------------------------------------------------------------------------------

error_reporting(E_ALL);
ini_set('display_errors', PHP_SAPI === 'cli' ? 'stderr' : '0');      // a warning in the middle would spoil the file
ini_set('zlib.output_compression', '0');
@set_time_limit(0);
$cli = PHP_SAPI === 'cli';

function stop($message)
{
    global $cli, $out;
    if ($cli) {
        fwrite(STDERR, "\nSTOPPED: $message\n");
    } elseif (!$out) {
        header('HTTP/1.1 500 Internal Server Error');
        header('Content-Type: text/plain; charset=utf-8');
        echo "STOPPED: $message\n";
    }
    exit(1);
}

function same($a, $b)
{
    return hash('sha256', $a) === hash('sha256', $b);
}

$out = null;
if ($cli) {
    if (!isset($argv[1]) || $argv[1][0] === '-') {
        stop("say where to write it: php {$argv[0]} shimmie.tar");
    }
    $target = $argv[1];
    if (file_exists($target)) {
        stop("$target is already there. Delete it or choose another name.");
    }
    $target = (dirname($target) === '.' ? getcwd() . '/' : '') . $target;
} else {
    if (strlen($PASSWORD) < 12) {
        stop('put a password of at least 12 characters in this file first. Its first lines say how.');
    }
    if (!isset($_POST['password']) || !is_string($_POST['password']) || !same($_POST['password'], $PASSWORD)) {
        if (isset($_POST['password'])) {
            sleep(2);
        }
        header('Content-Type: text/html; charset=utf-8');
        echo '<!DOCTYPE html><title>Shimmie export</title><form method="post"><label>Password '
            . '<input type="password" name="password" autofocus></label> <button>Download shimmie.tar</button></form>';
        exit;
    }
}

// ---- Shimmie's settings and database --------------------------------------------------------------------------

chdir(__DIR__);
$found = false;
foreach (array('data/config/shimmie.conf.php', 'config.php') as $file) {
    if (!$found && is_file($file)) {
        ob_start();
        include $file;
        ob_end_clean();
        $found = true;
    }
}
if (!defined('DATABASE_DSN') && getenv('SHM_DATABASE_DSN')) {        // how Shimmie in Docker is told
    define('DATABASE_DSN', getenv('SHM_DATABASE_DSN'));
}
if (!defined('DATABASE_DSN')) {
    stop($found ? "Shimmie's settings don't say where its database is (DATABASE_DSN)."
        : "Shimmie's settings aren't here. Put this file in Shimmie's main folder, next to its index.php.");
}
if (is_file('data/config/extensions.conf.php')) {
    ob_start();
    include_once 'data/config/extensions.conf.php';
    ob_end_clean();
}

function connect($dsn)
{
    $user = preg_match('/user=([^;]*)/', $dsn, $m) ? $m[1] : null;
    $pass = preg_match('/password=([^;]*)/', $dsn, $m) ? $m[1] : null;
    $kind = substr($dsn, 0, strpos($dsn, ':'));
    if (!in_array($kind, PDO::getAvailableDrivers())) {
        stop("this PHP can't use $kind databases. It needs the extension pdo_$kind.");
    }
    if ($kind === 'sqlite') {
        $path = substr($dsn, 7);
        if (!is_file($path)) {
            stop("the database $path isn't there.");
        }
    } else {
        $dsn = $kind . ':' . implode(';', array_filter(explode(';', substr($dsn, strlen($kind) + 1)), function ($part) {
            return $part !== '' && !preg_match('/^(user|password|charset)=/', $part);
        }));
    }
    $options = array(PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION, PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC);
    $last = '';
    foreach ($kind === 'mysql' ? array(';charset=utf8mb4', ';charset=utf8') : array('') as $charset) {
        try {
            $db = new PDO($dsn . $charset, $user, $pass, $options);
            if ($kind === 'pgsql') {
                $db->exec("SET client_encoding TO 'UTF8'");
            }
            return $db;
        } catch (PDOException $e) {
            $last = $e->getMessage();
        }
    }
    stop("the database can't be opened: $last");
}

function rows($sql, $values = array())
{
    global $db;
    $q = $db->prepare($sql);
    $q->execute($values);
    return $q->fetchAll();
}

/** Whether a yes-or-no column says yes. Versions and databases write it as 1, t, true or Y. */
function yes($row, $column)
{
    return isset($row[$column]) && in_array(strtolower((string)$row[$column]), array('1', 't', 'true', 'y'), true);
}

/** What kind of file a post is, as its extension: from Shimmie's ext column, or its mime column, or the file's name. */
function kind_of($row)
{
    static $mimes = array('image/jpeg' => 'jpg', 'image/pjpeg' => 'jpg', 'image/png' => 'png', 'image/gif' => 'gif',
        'image/webp' => 'webp', 'audio/mpeg' => 'mp3', 'audio/mp3' => 'mp3', 'video/mp4' => 'mp4', 'video/x-m4v' => 'm4v',
        'video/webm' => 'webm');
    if (isset($row['ext']) && trim($row['ext'], ". \t") !== '') {
        return strtolower(trim($row['ext'], ". \t"));
    }
    $mime = isset($row['mime']) ? strtolower(trim(preg_replace('/;.*/', '', $row['mime']))) : '';
    if (isset($mimes[$mime])) {
        return $mimes[$mime];
    }
    $name = isset($row['filename']) ? strtolower(pathinfo((string)$row['filename'], PATHINFO_EXTENSION)) : '';
    return $name !== '' ? $name : ($mime !== '' ? $mime : 'unknown');
}

/** Text that is certain to be UTF-8. */
function text($value)
{
    $value = (string)$value;
    if (preg_match('//u', $value)) {
        return $value;
    }
    $value = @iconv('Windows-1252', 'UTF-8//IGNORE', $value);
    return $value === false ? '' : $value;
}

// ---- a tar file ------------------------------------------------------------------------------------------------

function put($bytes)
{
    global $out;
    for ($at = 0, $length = strlen($bytes); $at < $length; $at += $n) {
        $n = fwrite($out, $at ? substr($bytes, $at) : $bytes);
        if (!$n) {
            stop('the file can\'t be written. Is the disk full?');
        }
    }
}

function head($name, $size)
{
    $h = str_pad($name, 100, "\0") . "0000644\0" . "0000000\0" . "0000000\0" . sprintf("%011o\0", $size)
        . sprintf("%011o\0", time()) . '        ' . '0' . str_repeat("\0", 100) . "ustar\0" . '00' . str_repeat("\0", 247);
    $sum = 0;
    for ($i = 0; $i < 512; $i++) {
        $sum += ord($h[$i]);
    }
    put(substr($h, 0, 148) . sprintf("%06o\0 ", $sum) . substr($h, 156));
}

function fill($size)
{
    if ($size % 512) {
        put(str_repeat("\0", 512 - $size % 512));
    }
}

function put_json($name, $data)
{
    $json = json_encode($data);
    if ($json === false) {
        stop("$name can't be written: " . json_last_error_msg());
    }
    head($name, strlen($json));
    put($json);
    fill(strlen($json));
}

function put_file($name, $path, $size)
{
    $in = fopen($path, 'rb');
    if (!$in) {
        return false;
    }
    head($name, $size);
    $left = $size;
    while ($left > 0 && ($bytes = fread($in, min($left, 262144))) !== false && $bytes !== '') {
        put($bytes);
        $left -= strlen($bytes);
    }
    fclose($in);
    while ($left > 0) {                                              // it got shorter while it was read
        put(str_repeat("\0", min($left, 262144)));
        $left -= min($left, 262144);
    }
    fill($size);
    return true;
}

/** Where a picture is. Versions before 2.7 had their folders outside data/. */
function picture($hash)
{
    $splits = defined('WH_SPLITS') ? (int)WH_SPLITS : 1;
    foreach (array_unique(array($splits, 1, 2, 0)) as $n) {
        $path = '';
        for ($i = 0; $i < $n; $i++) {
            $path .= substr($hash, $i * 2, 2) . '/';
        }
        foreach (array('data/images/', 'images/') as $folder) {
            if (is_file($folder . $path . $hash)) {
                return $folder . $path . $hash;
            }
        }
    }
    return null;
}

// ---- go --------------------------------------------------------------------------------------------------------

try {
    $db = connect(DATABASE_DSN);
    $total = rows('SELECT COUNT(*) AS n FROM images');
    $total = (int)$total[0]['n'];
    $title = rows("SELECT value FROM config WHERE name = 'title'");
} catch (PDOException $e) {
    stop("this database doesn't look like Shimmie's: " . $e->getMessage());
}
$comments = true;
try {
    rows('SELECT id FROM comments WHERE id = 0');
} catch (PDOException $e) {
    $comments = false;                                               // the extension was never turned on
}
// Posts only need approval while that extension is on. Without it, the column says "no" for all new ones.
$extensions = (defined('EXTRA_EXTS') ? EXTRA_EXTS : '') . ',' . (defined('ENABLED_EXTS') ? ENABLED_EXTS : '');
$approval = in_array('approval', array_map('trim', explode(',', $extensions)), true);

if ($cli) {
    $out = fopen($target, 'xb');
} else {
    while (ob_get_level()) {
        ob_end_clean();
    }
    header('Content-Type: application/x-tar');
    header('Content-Disposition: attachment; filename="shimmie.tar"');
    header('X-Accel-Buffering: no');
    $out = fopen('php://output', 'wb');
}
if (!$out) {
    stop("$target can't be written here.");
}

$names = array();
foreach (rows('SELECT id, name FROM users') as $row) {
    $names[$row['id']] = text($row['name']);
}
put_json('shimmie.json', array('format' => 'fedibooru-shimmie-export', 'version' => 1,
    'title' => $title ? text($title[0]['value']) : '', 'posts' => $total));

$aliases = array();
try {
    foreach (rows('SELECT oldtag, newtag FROM aliases') as $row) {
        $aliases[] = array(text($row['oldtag']), text($row['newtag']));
    }
} catch (PDOException $e) {
    // a Shimmie without the aliases extension
}
put_json('aliases.json', $aliases);

$implications = array();
try {
    foreach (rows('SELECT tag, additional_tags FROM auto_tag') as $row) {
        foreach (preg_split('/\s+/', text($row['additional_tags']), -1, PREG_SPLIT_NO_EMPTY) as $more) {
            $implications[] = array(text($row['tag']), $more);
        }
    }
} catch (PDOException $e) {
    // a Shimmie without the Auto Tagger extension
}
put_json('implications.json', $implications);

$kinds = array('jpg' => 1, 'jpeg' => 1, 'png' => 1, 'gif' => 1, 'webp' => 1, 'mp3' => 1, 'mp4' => 1, 'm4v' => 1, 'webm' => 1);
// Fedibooru takes these as they are. Other kinds (Flash, other video, other sound) are counted and left out.
$left = array('hidden' => 0, 'missing' => 0, 'other' => array());
$done = $last = $seen = 0;
try {
    while ($some = rows('SELECT * FROM images WHERE id > ? ORDER BY id LIMIT 200', array($last))) {
        $ids = array();
        foreach ($some as $row) {
            $ids[] = (int)$row['id'];
        }
        $in = implode(',', $ids);
        $tags = $said = array();
        foreach (rows("SELECT it.image_id, t.tag FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE it.image_id IN ($in)") as $row) {
            $tags[$row['image_id']][] = text($row['tag']);
        }
        if ($comments) {
            foreach (rows("SELECT image_id, owner_id, posted, comment FROM comments WHERE image_id IN ($in) ORDER BY id") as $row) {
                $said[$row['image_id']][] = array('by' => isset($names[$row['owner_id']]) ? $names[$row['owner_id']] : '',
                    'posted' => (string)$row['posted'], 'text' => text($row['comment']));
            }
        }
        foreach ($some as $row) {
            $id = $last = (int)$row['id'];
            $seen++;
            $ext = kind_of($row);
            if (yes($row, 'trash') || yes($row, 'private') || ($approval && isset($row['approved']) && !yes($row, 'approved'))) {
                $left['hidden']++;
                continue;
            }
            if (!isset($kinds[$ext])) {
                $left['other'][$ext] = (isset($left['other'][$ext]) ? $left['other'][$ext] : 0) + 1;
                continue;
            }
            $path = preg_match('/^[0-9a-f]{32}$/i', $row['hash']) ? picture($row['hash']) : null;
            if ($path === null || !is_readable($path) || !($size = filesize($path))) {
                $left['missing']++;
                if ($cli) {
                    fwrite(STDERR, "\nPost $id: its file isn't there.\n");
                }
                continue;
            }
            put_json("posts/$id.json", array(
                'id' => $id, 'by' => isset($names[$row['owner_id']]) ? $names[$row['owner_id']] : '',
                'posted' => (string)$row['posted'], 'rating' => isset($row['rating']) ? trim($row['rating']) : '',
                'source' => isset($row['source']) ? text($row['source']) : '', 'title' => isset($row['title']) ? text($row['title']) : '',
                'locked' => yes($row, 'locked'), 'tags' => isset($tags[$id]) ? $tags[$id] : array(),
                'comments' => isset($said[$id]) ? $said[$id] : array()));
            if (!put_file("posts/$id.$ext", $path, $size)) {
                stop("$path can't be read.");
            }
            $done++;
            if ($cli && $seen % 50 === 0) {
                fwrite(STDERR, "\r$seen of $total");
            }
        }
        if (!$cli) {
            flush();
        }
    }
} catch (PDOException $e) {
    stop('the database gave an error: ' . $e->getMessage());
}
put_json('end.json', array('packed' => $done, 'left_out' => array('hidden' => $left['hidden'], 'missing' => $left['missing'],
    'other' => (object)$left['other'])));
put(str_repeat("\0", 1024));
fclose($out);

if ($cli) {
    fwrite(STDERR, "\rDone. $done of $total posts are in $target.\n");
    if ($left['hidden']) {
        fwrite(STDERR, "Left out: {$left['hidden']} in the trash, private or not approved.\n");
    }
    if ($left['missing']) {
        fwrite(STDERR, "Left out: {$left['missing']} whose file is missing.\n");
    }
    foreach ($left['other'] as $ext => $n) {
        fwrite(STDERR, "Left out: $n of the kind .$ext, which Fedibooru doesn't take yet.\n");
    }
    fwrite(STDERR, "Delete this script from the server when you're finished.\n");
}
