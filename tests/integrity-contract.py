"""Check persistent feature coverage, executable test selection and manifests."""
import ast
import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent


def registry_consistency():
    features = (ROOT / 'FEATURES.md').read_text()
    tests = (ROOT / 'TESTS.md').read_text()
    entries = re.findall(r'^\s*-\s+\*\*(F\d+)\b', features, re.MULTILINE)
    if not entries:
        raise AssertionError('FEATURES.md contains no numbered feature')
    duplicates = sorted(identity for identity in set(entries) if entries.count(identity) > 1)
    references = set(re.findall(r'\bF\d+\b', tests))
    missing = set(entries) - references
    unknown = references - set(entries)
    if duplicates or missing or unknown:
        raise AssertionError(f'Duplicate features: {duplicates}; without tests: {sorted(missing)}; unknown: {sorted(unknown)}')
    return len(entries), []


def forbidden_calls(path, source):
    found = []
    if path.suffix == '.py':
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                function = node.func
                name = function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else ''
                if name in {'skip', 'skipIf', 'skipUnless', 'skipTest', 'only', 'fixme', 'runIf'}:
                    found.append(str(node.lineno) + ': ' + name)
    elif path.suffix in {'.js', '.mjs', '.ts', '.tsx'}:
        source = re.sub(r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`|//[^\n]*|/\*[\s\S]*?\*/)', '', source)
        for match in re.finditer(r'\b(?:test|it|describe)\s*\.\s*(?:skip|only|fixme|skipIf|runIf)\s*\(', source):
            found.append(str(source.count('\n', 0, match.start()) + 1) + ': ' + match.group())
        for match in re.finditer(r'\b(?:xit|xdescribe)\s*\(', source):
            found.append(str(source.count('\n', 0, match.start()) + 1) + ': ' + match.group())
    return found


def no_skipped_tests():
    findings = []
    inspected = 0
    for directory, subdirectories, filenames in os.walk(ROOT / 'tests'):
        subdirectories[:] = [name for name in subdirectories if name not in {'__pycache__', 'node_modules', 'vendor'}]
        for filename in filenames:
            path = Path(directory) / filename
            if path.suffix not in {'.py', '.js', '.mjs', '.ts', '.tsx'}:
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(ROOT):
                raise AssertionError('A test source resolves outside the project')
            inspected += 1
            findings.extend(str(path.relative_to(ROOT)) + ':' + finding
                            for finding in forbidden_calls(path, path.read_text()))
    if findings:
        raise AssertionError('\n'.join(findings))
    return inspected, []


def skip_detection_retains_literal_fixtures():
    assert forbidden_calls(Path('literal.py'), "text = 'test.skip( and unittest.skip('\n") == []
    assert forbidden_calls(Path('actual.py'), '@unittest.skip("reason")\ndef test_example(): pass\n')
    assert forbidden_calls(Path('literal.js'), 'const example = "test.skip(";') == []
    assert forbidden_calls(Path('actual.js'), 'test.skip("case", () => {});')
    return 4, []


def dependency_manifest_audit():
    manifest = json.loads((ROOT / 'package.json').read_text())
    dependencies = {section: manifest.get(section, {}) for section in
                    ('dependencies', 'optionalDependencies', 'peerDependencies', 'devDependencies')
                    if manifest.get(section)}
    if dependencies:
        raise AssertionError('Dependency manifests require their package audit: ' + json.dumps(dependencies, sort_keys=True))
    if (ROOT / 'package-lock.json').exists():
        raise AssertionError('package-lock.json requires npm audit in the complete regression')
    return 1, []


CASES = {'integrity.feature-test-registry': registry_consistency,
         'integrity.no-skipped-tests': no_skipped_tests,
         'integrity.skip-detector': skip_detection_retains_literal_fixtures,
         'integrity.dependency-manifest': dependency_manifest_audit}


if __name__ == '__main__':
    import sys
    from regression import main
    raise SystemExit(main(['--suite', 'integrity', *sys.argv[1:]]))
