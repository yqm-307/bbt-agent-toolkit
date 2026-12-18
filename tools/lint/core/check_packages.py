"""Load only explicitly trusted, pinned Python rule packages. Not a sandbox."""
import hashlib
import inspect
import json
from pathlib import Path
import sys
from types import ModuleType

from design import Check, aliases, canonical_key
import rules


API = 1
VERSION = '1.0'


def require_sync(callback):
    if (not callable(callback) or inspect.iscoroutinefunction(callback)
            or inspect.isasyncgenfunction(callback) or inspect.isgeneratorfunction(callback)):
        raise ValueError(f'expected synchronous callback, got {callback!r}')


def invoke(callback, *args):
    # Decorators and callable instances can hide a deferred callback at registration.
    value = callback(*args)
    if value is not None:
        if inspect.iscoroutine(value) or inspect.isgenerator(value):
            value.close()
        raise ValueError(f'expected synchronous callback returning None, got {type(value).__name__}')


def unique_fields(pairs):
    fields = dict(pairs)
    if len(pairs) != len(fields):
        raise ValueError('duplicate field in plugin manifest')
    return fields


def pinned_bytes(path, digest):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'expected a regular file: {path}')
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f'SHA-256 mismatch: {path}')
    return data


def load_plugin(path, root, installed, header_roots=None):
    if not path.is_absolute() or path.is_relative_to(root) or path.resolve() != path:
        raise ValueError('use an absolute trusted installation path outside --root')
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError('expected a manifest file')
    pin = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_fields)
    if set(pin) != {'version', 'package', 'contract', 'sha256', 'api', 'headers'}:
        raise ValueError('manifest requires exactly package, version, contract, sha256, api and headers')
    for field in ('version', 'package', 'contract', 'sha256'):
        if not isinstance(pin[field], str) or not pin[field].strip():
            raise ValueError(f'expected non-empty {field}')
    if pin['package'] in installed:
        raise ValueError(f"duplicate package: {pin['package']}")
    if type(pin['api']) is not int or pin['api'] != API:
        raise ValueError(f"{pin['package']}: API {pin['api']!r} incompatible with API {API}")
    headers = pin['headers']
    header_roots = header_roots or {}
    package = pin['package']
    hroot = header_roots.get(package, root)
    if not isinstance(headers, dict) or (not headers and pin['contract'] != 'none'):
        raise ValueError(f"contract {pin['contract']} requires pinned headers")
    if package in header_roots and (pin['contract'] == 'none' or not headers):
        raise ValueError(f'--header-root for {package!r} requires a contract with pinned headers')
    pinned = {}
    for relative, digest in headers.items():
        path_relative = Path(relative)
        file = hroot / path_relative
        if (path_relative.is_absolute() or '..' in path_relative.parts
                or not file.is_relative_to(hroot) or file.resolve() != file):
            raise ValueError(f'invalid contract header: {relative}')
        pinned[relative] = pinned_bytes(file, digest)

    # Compile exactly the bytes checked above, never an adjacent bytecode cache.
    source = path.with_name('plugin.py')
    payload = pinned_bytes(source, pin['sha256'])
    module = ModuleType('_bbt_check_' + pin['sha256'])
    module.__file__ = str(source)
    sys.modules[module.__name__] = module
    exec(compile(payload, str(source), 'exec'), vars(module))
    if (type(module.API) is not int or module.API != API or module.VERSION != pin['version']
            or module.CONTRACT != pin['contract']):
        raise ValueError(f"{pin['package']}: expected API {API}, version {pin['version']}, contract {pin['contract']}; "
                         f"got API {module.API!r}, version {module.VERSION!r}, contract {module.CONTRACT!r}")
    for callback in ('prepare', 'inspect'):
        if hasattr(module, callback):
            require_sync(getattr(module, callback))
    if hasattr(module, 'prepare') and not hasattr(module, 'inspect'):
        raise ValueError('declaration probes require inspect')
    return pin, module, hroot, pinned


def register(existing, checks):
    if not isinstance(checks, (list, tuple)) or not checks:
        raise ValueError('expected a nonempty CHECKS list')
    updated = existing.copy()
    for check in checks:
        if not isinstance(check, Check) or check.kind not in ('clue', 'contract'):
            raise ValueError(f'invalid check: {check!r}')
        require_sync(check.run)
        if not all(isinstance(alias, str) and alias.strip() for alias in check.aliases):
            raise ValueError('invalid rule alias')
        if check.key in updated:
            raise ValueError(f'duplicate rule: {check.key}')
        updated[check.key] = check
    aliases(updated)
    return updated


def select(root, manifests, requested, report, header_roots=None):
    """Register a package atomically. A rejected package never displaces a working check."""
    registry = register({}, rules.CHECKS)
    generic = dict(package='generic', version=VERSION, api=API, contract='none', headers={})
    packages = {'generic': (generic, rules, root, {})}
    header_roots = header_roots or {}
    if 'generic' in header_roots:
        report.gap('PLUGIN', "--header-root for 'generic' requires a contract with pinned headers")
    for path in manifests:
        try:
            pin, module, hroot, pinned = load_plugin(path, root, packages, header_roots)
            registry = register(registry, module.CHECKS)
            packages[pin['package']] = (pin, module, hroot, pinned)
        except (Exception, SystemExit) as error:
            report.gap('PLUGIN', f'{path}: {error!r}; restore the pinned plugin and matching headers')
    for package in sorted(header_roots.keys() - packages.keys()):
        report.gap('PLUGIN', f'--header-root for package {package!r} did not match a loaded plugin')
    names = aliases(registry)
    enabled = set()
    for name in requested or registry:
        try:
            enabled.add(canonical_key(name, registry, names))
        except ValueError as error:
            report.gap('UNKNOWN_CHECK', f'{error}; verify --check and installed packages')
    report.data['checks'] = sorted(registry[k].source_ref for k in enabled)
    for pin, module, hroot, pinned in packages.values():
        selected = [c for c in module.CHECKS if c.key in enabled]
        report.data['packages'].append(dict(pin, header_root=str(hroot), checks=[c.key for c in selected]))
        if selected:
            yield pin, module, selected, hroot, pinned
