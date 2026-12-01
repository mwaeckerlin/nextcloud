<?php
declare(strict_types=1);

/**
 * SPDX-FileCopyrightText: 2023 Nextcloud GmbH and Nextcloud contributors
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */

// Known upstream methods are compared as PHP tokens before the release is signed.
function appapiLiteral(string $literal): string {
    if ($literal[0] === 'b' || $literal[0] === 'B') {
        $literal = substr($literal, 1);
    }
    $quote = $literal[0];
    $text = substr($literal, 1, -1);
    $result = '';
    $escapes = ['n' => "\n", 'r' => "\r", 't' => "\t", 'v' => "\v", 'e' => "\x1b", 'f' => "\f",
        '\\' => '\\', '$' => '$', '"' => '"'];
    for ($index = 0, $length = strlen($text); $index < $length; $index++) {
        $character = $text[$index];
        if ($character !== '\\' || $index + 1 === $length) {
            $result .= $character;
            continue;
        }
        $next = $text[$index + 1];
        if ($quote === "'") {
            if ($next === '\\' || $next === "'") {
                $result .= $next;
                $index++;
            } else {
                $result .= '\\';
            }
        } elseif (isset($escapes[$next])) {
            $result .= $escapes[$next];
            $index++;
        } elseif (str_contains('01234567', $next)) {
            $digits = strspn($text, '01234567', $index + 1, 3);
            $result .= chr(octdec(substr($text, $index + 1, $digits)) & 255);
            $index += $digits;
        } elseif ($next === 'x' && ($digits = strspn($text, '0123456789abcdefABCDEF', $index + 2, 2)) > 0) {
            $result .= chr(hexdec(substr($text, $index + 2, $digits)));
            $index += 1 + $digits;
        } elseif ($next === 'u' && ($text[$index + 2] ?? '') === '{') {
            $end = strpos($text, '}', $index + 3);
            $hex = $end === false ? '' : substr($text, $index + 3, $end - $index - 3);
            if ($hex === '' || preg_match('/\A[0-9a-fA-F]+\z/', $hex) !== 1) {
                throw new RuntimeException('The AppAPI method contains an unsupported Unicode string escape');
            }
            $value = hexdec($hex);
            if ($value > 0x10ffff || ($value >= 0xd800 && $value <= 0xdfff)) {
                throw new RuntimeException('The AppAPI method contains an invalid Unicode code point');
            }
            if ($value < 0x80) {
                $result .= chr($value);
            } elseif ($value < 0x800) {
                $result .= chr(0xc0 | ($value >> 6)) . chr(0x80 | ($value & 0x3f));
            } elseif ($value < 0x10000) {
                $result .= chr(0xe0 | ($value >> 12)) . chr(0x80 | (($value >> 6) & 0x3f)) . chr(0x80 | ($value & 0x3f));
            } else {
                $result .= chr(0xf0 | ($value >> 18)) . chr(0x80 | (($value >> 12) & 0x3f))
                    . chr(0x80 | (($value >> 6) & 0x3f)) . chr(0x80 | ($value & 0x3f));
            }
            $index = $end;
        } else {
            $result .= '\\' . $next;
            $index++;
        }
    }
    return $result;
}

function appapiTrivia(array|string $token): bool {
    return is_array($token) && in_array($token[0], [T_WHITESPACE, T_COMMENT, T_DOC_COMMENT], true);
}

function appapiTokens(string $code): array {
    $result = [];
    foreach (token_get_all('<?php ' . $code) as $token) {
        if (appapiTrivia($token) || (is_array($token) && $token[0] === T_OPEN_TAG)) {
            continue;
        }
        if (is_array($token)) {
            $result[] = [$token[0], $token[0] === T_CONSTANT_ENCAPSED_STRING ? appapiLiteral($token[1]) : $token[1]];
        } else {
            $result[] = $token;
        }
    }
    return $result;
}

function appapiMethods(string $source): array {
    $tokens = token_get_all($source, TOKEN_PARSE);
    $offsets = [];
    $offset = 0;
    foreach ($tokens as $index => $token) {
        $offsets[$index] = $offset;
        $offset += strlen(is_array($token) ? $token[1] : $token);
    }
    $methods = [];
    $wanted = ['runOccCommand', 'runOccCommandInternal'];
    foreach ($tokens as $index => $token) {
        if (!is_array($token) || $token[0] !== T_FUNCTION) {
            continue;
        }
        $nameIndex = $index + 1;
        while (isset($tokens[$nameIndex]) && appapiTrivia($tokens[$nameIndex])) {
            $nameIndex++;
        }
        $name = $tokens[$nameIndex] ?? null;
        if (!is_array($name) || $name[0] !== T_STRING || !in_array($name[1], $wanted, true)) {
            continue;
        }
        if (isset($methods[$name[1]])) {
            throw new RuntimeException('The AppAPI service declares a command method more than once');
        }
        $start = $index;
        for ($previous = $index - 1; $previous >= 0; $previous--) {
            if (appapiTrivia($tokens[$previous])) {
                continue;
            }
            if (is_array($tokens[$previous]) && in_array($tokens[$previous][0], [T_PUBLIC, T_PROTECTED, T_PRIVATE, T_FINAL, T_STATIC, T_ABSTRACT], true)) {
                $start = $previous;
                continue;
            }
            break;
        }
        $brace = $nameIndex + 1;
        while (isset($tokens[$brace]) && $tokens[$brace] !== '{' && $tokens[$brace] !== ';') {
            $brace++;
        }
        if (($tokens[$brace] ?? null) !== '{') {
            throw new RuntimeException('The AppAPI command method has no supported implementation body');
        }
        $depth = 1;
        $end = $brace + 1;
        for (; isset($tokens[$end]); $end++) {
            $current = $tokens[$end];
            if ($current === '{' || (is_array($current) && in_array($current[0], [T_CURLY_OPEN, T_DOLLAR_OPEN_CURLY_BRACES], true))) {
                $depth++;
            } elseif ($current === '}' && --$depth === 0) {
                break;
            }
        }
        if (!isset($tokens[$end])) {
            throw new RuntimeException('The AppAPI command method has no complete closing brace');
        }
        $begin = $offsets[$start];
        $length = $offsets[$end] + 1 - $begin;
        $methods[$name[1]] = ['offset' => $begin, 'length' => $length, 'code' => substr($source, $begin, $length)];
    }
    if (count($methods) !== count($wanted)) {
        throw new RuntimeException('The shipped AppAPI service has no supported public and internal command methods');
    }
    return $methods;
}

$root = realpath($argv[1] ?? '/app');
if ($root === false || !is_dir($root)) {
    throw new RuntimeException('The AppAPI build patch requires a Nextcloud release directory');
}
$app = $root . '/apps/app_api';
if (!file_exists($app) && !is_link($app)) {
    fwrite(STDOUT, "AppAPI process patch: this release does not ship AppAPI\n");
    exit(0);
}
if (!function_exists('token_get_all')) {
    throw new RuntimeException('The AppAPI build adapter requires the PHP tokenizer');
}
$path = $app . '/lib/Service/AppAPIService.php';
if (!is_dir($app) || is_link($app) || !is_file($path) || is_link($path) || realpath($path) !== $path) {
    throw new RuntimeException('The shipped AppAPI service must be a regular file inside the release');
}
$source = file_get_contents($path);
if ($source === false) {
    throw new RuntimeException('The shipped AppAPI service could not be read');
}

$stringCaller = <<<'APPAPI_STRINGCALLER'
	public function runOccCommand(string $command): bool {
		$args = array_map(function ($arg) {
			return escapeshellarg($arg);
		}, explode(' ', $command));
		$args[] = '--no-ansi --no-warnings';
		return $this->runOccCommandInternal($args);
	}
APPAPI_STRINGCALLER;

$arrayCaller = <<<'APPAPI_ARRAYCALLER'
	public function runOccCommand(array $commandParts): bool {
		$args = array_filter($commandParts, static fn ($part) => $part !== null);
		$args[] = '--no-ansi';
		$args[] = '--no-warnings';
		return $this->runOccCommandInternal($args);
	}
APPAPI_ARRAYCALLER;

$discardedProcess = <<<'APPAPI_DISCARDEDPROCESS'
	public function runOccCommandInternal(array $args): bool {
		$args = implode(' ', $args);
		$descriptors = [
			0 => ['pipe', 'r'],
			1 => ['pipe', 'w'],
			2 => ['pipe', 'w'],
		];
		$occDirectory = null;
		if (!file_exists("console.php")) {
			$occDirectory = dirname(__FILE__, 5);
		}
		$this->logger->info(sprintf('Calling occ(directory=%s): %s', $occDirectory ?? 'null', $args));
		$process = proc_open('php console.php ' . $args, $descriptors, $pipes, $occDirectory);
		if (!is_resource($process)) {
			$this->logger->error(sprintf('Error calling occ(directory=%s): %s', $occDirectory ?? 'null', $args));
			return false;
		}
		fclose($pipes[0]);
		fclose($pipes[1]);
		fclose($pipes[2]);
		return true;
	}
APPAPI_DISCARDEDPROCESS;

$collectedProcess = <<<'APPAPI_COLLECTEDPROCESS'
	public function runOccCommandInternal(array $args): bool {
		$escapedArgs = array_map('escapeshellarg', $args);
		$args = implode(' ', $escapedArgs);
		$descriptors = [
			0 => ['pipe', 'r'],
			1 => ['pipe', 'w'],
			2 => ['pipe', 'w'],
		];
		$occDirectory = null;
		if (!file_exists('console.php')) {
			$occDirectory = dirname(__FILE__, 5);
		}
		$this->logger->info(sprintf('Calling occ(directory=%s): %s', $occDirectory ?? 'null', $args));
		$process = proc_open('php console.php ' . $args, $descriptors, $pipes, $occDirectory);

		if (!is_resource($process)) {
			$this->logger->error(sprintf('Error calling occ(directory=%s): %s', $occDirectory ?? 'null', $args));
			return false;
		}

		$stdout = stream_get_contents($pipes[1]);
		$stderr = stream_get_contents($pipes[2]);

		fclose($pipes[0]);
		fclose($pipes[1]);
		fclose($pipes[2]);

		$returnCode = proc_close($process);

		if ($returnCode !== 0) {
			$this->logger->error(sprintf('Error executing occ command. Return code: %d, stdout: %s, stderr: %s', $returnCode, $stdout, $stderr));
			return false;
		}

		$this->logger->info(sprintf('OCC command executed successfully. stdout: %s, stderr: %s', $stdout, $stderr));

		return true;
	}
APPAPI_COLLECTEDPROCESS;

$patchedStringCaller = <<<'APPAPI_PATCHEDSTRINGCALLER'
	public function runOccCommand(string $command): bool {
		$args = explode(' ', $command);
		$args[] = '--no-ansi';
		$args[] = '--no-warnings';
		return $this->runOccCommandInternal($args);
	}
APPAPI_PATCHEDSTRINGCALLER;

$patchedDiscardedProcess = <<<'APPAPI_PATCHEDDISCARDEDPROCESS'
	public function runOccCommandInternal(array $args): bool {
		$processArgs = array_merge(['/usr/bin/php', 'console.php'], array_values($args));
		$args = implode(' ', array_map('escapeshellarg', $args));
		$descriptors = [
			0 => ['pipe', 'r'],
			1 => ['pipe', 'w'],
			2 => ['pipe', 'w'],
		];
		$occDirectory = null;
		if (!file_exists("console.php")) {
			$occDirectory = dirname(__FILE__, 5);
		}
		$this->logger->info(sprintf('Calling occ(directory=%s): %s', $occDirectory ?? 'null', $args));
		$process = proc_open($processArgs, $descriptors, $pipes, $occDirectory);
		if (!is_resource($process)) {
			$this->logger->error(sprintf('Error calling occ(directory=%s): %s', $occDirectory ?? 'null', $args));
			return false;
		}
		fclose($pipes[0]);
		fclose($pipes[1]);
		fclose($pipes[2]);
		return true;
	}
APPAPI_PATCHEDDISCARDEDPROCESS;

$patchedProcess = <<<'APPAPI_PATCHEDPROCESS'
	public function runOccCommandInternal(array $args): bool {
		$processArgs = array_merge(['/usr/bin/php', 'console.php'], array_values($args));
		$escapedArgs = array_map('escapeshellarg', $args);
		$args = implode(' ', $escapedArgs);
		$descriptors = [
			0 => ['pipe', 'r'],
			1 => ['pipe', 'w'],
			2 => ['pipe', 'w'],
		];
		$occDirectory = null;
		if (!file_exists('console.php')) {
			$occDirectory = dirname(__FILE__, 5);
		}
		$this->logger->info(sprintf('Calling occ(directory=%s): %s', $occDirectory ?? 'null', $args));
		$process = proc_open($processArgs, $descriptors, $pipes, $occDirectory);

		if (!is_resource($process)) {
			$this->logger->error(sprintf('Error calling occ(directory=%s): %s', $occDirectory ?? 'null', $args));
			return false;
		}

		fclose($pipes[0]);
		$output = [1 => '', 2 => ''];
		$open = [1 => $pipes[1], 2 => $pipes[2]];
		$readFailed = false;
		while ($open !== []) {
			$read = array_values($open);
			$write = $except = null;
			if (stream_select($read, $write, $except, null) === false) {
				$readFailed = true;
				foreach ($open as $pipe) {
					fclose($pipe);
				}
				$open = [];
				break;
			}
			foreach ($open as $channel => $pipe) {
				if (!in_array($pipe, $read, true)) {
					continue;
				}
				$chunk = fread($pipe, 65536);
				if ($chunk === false || ($chunk === '' && feof($pipe))) {
					$readFailed = $readFailed || $chunk === false;
					fclose($pipe);
					unset($open[$channel]);
				} else {
					$output[$channel] .= $chunk;
				}
			}
		}
		$stdout = $output[1];
		$stderr = $output[2];

		$returnCode = proc_close($process);

		if ($returnCode !== 0) {
			$this->logger->error(sprintf('Error executing occ command. Return code: %d, stdout: %s, stderr: %s', $returnCode, $stdout, $stderr));
			return false;
		}

		if ($readFailed) {
			$this->logger->error(sprintf('Error reading occ command output. Return code: %d, stdout: %s, stderr: %s', $returnCode, $stdout, $stderr));
			return false;
		}

		$this->logger->info(sprintf('OCC command executed successfully. stdout: %s, stderr: %s', $stdout, $stderr));

		return true;
	}
APPAPI_PATCHEDPROCESS;

$methods = appapiMethods($source);
$internal = $methods['runOccCommandInternal'];
$caller = $methods['runOccCommand'];
$internalTokens = appapiTokens($internal['code']);
$callerTokens = appapiTokens($caller['code']);
$asynchronous = $internalTokens === appapiTokens($discardedProcess) || $internalTokens === appapiTokens($patchedDiscardedProcess);
$replacementProcess = $asynchronous ? $patchedDiscardedProcess : $patchedProcess;
$alreadyPatched = $internalTokens === appapiTokens($replacementProcess);
if (!$alreadyPatched && !$asynchronous && $internalTokens !== appapiTokens($collectedProcess)) {
    throw new RuntimeException('The shipped AppAPI runOccCommandInternal implementation changed; review its process and pipe handling before updating this build adapter');
}
$stringNeedsPatch = $callerTokens === appapiTokens($stringCaller);
if (!$stringNeedsPatch && $callerTokens !== appapiTokens($arrayCaller) && $callerTokens !== appapiTokens($patchedStringCaller)) {
    throw new RuntimeException('The shipped AppAPI runOccCommand caller changed; review its argument handling before updating this build adapter');
}
$changes = [];
if (!$alreadyPatched) {
    $changes[] = $internal + ['replacement' => ltrim($replacementProcess, " \t")];
}
if ($stringNeedsPatch) {
    $changes[] = $caller + ['replacement' => ltrim($patchedStringCaller, " \t")];
}
if ($changes === []) {
    fwrite(STDOUT, "AppAPI process patch: the shipped methods already match\n");
    exit(0);
}
usort($changes, static fn(array $left, array $right): int => $right['offset'] <=> $left['offset']);
$updated = $source;
foreach ($changes as $change) {
    $updated = substr_replace($updated, $change['replacement'], $change['offset'], $change['length']);
}
token_get_all($updated, TOKEN_PARSE);
if (file_put_contents($path, $updated, LOCK_EX) !== strlen($updated)) {
    throw new RuntimeException('The AppAPI process patch could not write the complete service');
}
fwrite(STDOUT, 'AppAPI process patch: direct PHP arguments applied; ' . ($asynchronous ? 'asynchronous launch preserved' : 'stdout/stderr collected together') . "\n");
