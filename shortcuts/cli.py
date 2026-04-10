import argparse
import ast
import datetime
import json
import re
import socket
import subprocess
import sys
import warnings
from pathlib import Path

FORMAT_VERSION = 1

WHITELIST = (
    'Super',
    '<Alt>Tab',
    '<Shift><Alt>Tab',
    '<Alt>F4',
    '<Alt>Space',
)

CLEAN_SCHEMAS = (
    'org.cinnamon.desktop.keybindings.wm',
    'org.gnome.desktop.wm.keybindings',
)

DEFAULT_EXPORT_SCHEMAS = (
    'org.cinnamon.desktop.keybindings',
    'org.cinnamon.desktop.keybindings.wm',
    'org.cinnamon.muffin.keybindings',
    'org.gnome.desktop.wm.keybindings',
    'org.gnome.mutter.keybindings',
    'org.gnome.mutter.wayland.keybindings',
    'org.gnome.settings-daemon.plugins.media-keys',
    'org.gnome.shell.keybindings',
)


def _gsettings(args):
    return subprocess.run(
        ['gsettings'] + list(args),
        capture_output=True,
        universal_newlines=True,
    )


def list_keys(schema):
    r = _gsettings(['list-keys', schema])
    if r.returncode != 0:
        return None, r.stderr.strip() or r.stdout.strip()
    keys = [k for k in r.stdout.splitlines() if k.strip()]
    return keys, None


def get_raw(schema, key):
    r = _gsettings(['get', schema, key])
    if r.returncode != 0:
        return None, r.stderr.strip() or 'gsettings get failed'
    return r.stdout.rstrip('\n'), None


def set_raw(schema, key, value, *, dry_run=False):
    if dry_run:
        return True, None
    r = _gsettings(['set', schema, key, value])
    if r.returncode != 0:
        return False, r.stderr.strip() or r.stdout.strip() or 'gsettings set failed'
    return True, None


def _parse_string_list_variant(text):
    """Parse gsettings get output as a list of strings, or return None."""
    s = text.strip()
    if s.startswith('@as '):
        inner = s[4:].strip()
    else:
        inner = s
    try:
        val = ast.literal_eval(inner)
    except (ValueError, SyntaxError):
        return None
    if not isinstance(val, list):
        return None
    if not all(isinstance(x, str) for x in val):
        return None
    return val


def _is_default_array(text):
    return text.strip().startswith('@as ')


def cmd_clean(schemas, whitelist, *, verbose=True):
    for namespace in schemas:
        keys, err = list_keys(namespace)
        if keys is None:
            print(f'warning: skip schema {namespace}: {err}', file=sys.stderr)
            continue
        for keybindings_key in keys:
            raw, gerr = get_raw(namespace, keybindings_key)
            if raw is None:
                print(
                    f'warning: skip {namespace} {keybindings_key}: {gerr}',
                    file=sys.stderr,
                )
                continue
            keybindings = _parse_string_list_variant(raw)
            if keybindings is None:
                continue
            default = _is_default_array(raw)
            if keybindings:
                if verbose:
                    print(f'{keybindings_key} {keybindings}')
                for keybind in keybindings[:]:
                    for ok in whitelist:
                        if ok in keybind:
                            break
                    else:
                        keybindings.remove(keybind)
                        if verbose:
                            print(f'.. removed {keybind}')
                ok_set, serr = set_raw(
                    namespace, keybindings_key, str(keybindings), dry_run=False
                )
                if not ok_set:
                    print(
                        f'warning: set failed {namespace} {keybindings_key}: {serr}',
                        file=sys.stderr,
                    )
            if default and not keybindings:
                ok_set, serr = set_raw(
                    namespace, keybindings_key, '[]', dry_run=False
                )
                if not ok_set:
                    print(
                        f'warning: set failed {namespace} {keybindings_key}: {serr}',
                        file=sys.stderr,
                    )


def _export_schemas(extra):
    seen = set()
    out = []
    for s in DEFAULT_EXPORT_SCHEMAS + tuple(extra):
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _normalize_relocatable_path(path):
    """gsettings requires relocatable paths to end with a slash."""
    p = path.strip()
    if not p.endswith('/'):
        p += '/'
    return p


def _iter_cinnamon_custom_relocatable_schemas():
    """Yields qualified schemas (schema:path) for each slot in custom-list."""
    raw, err = get_raw('org.cinnamon.desktop.keybindings', 'custom-list')
    if raw is None:
        if err:
            print(
                f'warning: cinnamon custom-list unavailable: {err}',
                file=sys.stderr,
            )
        return
    slugs = _parse_string_list_variant(raw)
    if not slugs:
        return
    reloc = 'org.cinnamon.desktop.keybindings.custom-keybinding'
    base = '/org/cinnamon/desktop/keybindings/custom-keybindings/'
    for slug in slugs:
        if not isinstance(slug, str) or not slug.strip():
            continue
        path = _normalize_relocatable_path(f'{base}{slug}')
        yield f'{reloc}:{path}'


def _iter_gnome_media_custom_relocatable_schemas():
    """Yields qualified schemas for GNOME Settings Daemon custom keybindings."""
    raw, err = get_raw(
        'org.gnome.settings-daemon.plugins.media-keys',
        'custom-keybindings',
    )
    if raw is None:
        if err:
            print(
                f'warning: gnome custom-keybindings unavailable: {err}',
                file=sys.stderr,
            )
        return
    paths = _parse_string_list_variant(raw)
    if not paths:
        return
    reloc = 'org.gnome.settings-daemon.plugins.media-keys.custom-keybinding'
    for path in paths:
        if not isinstance(path, str) or not path.strip():
            continue
        yield f'{reloc}:{_normalize_relocatable_path(path)}'


def _export_relocatable_custom_keybindings(entries):
    """Append binding/command/name for each custom shortcut slot (relocatable schemas)."""
    seen = set()
    for qualified in (
        *_iter_cinnamon_custom_relocatable_schemas(),
        *_iter_gnome_media_custom_relocatable_schemas(),
    ):
        if qualified in seen:
            continue
        seen.add(qualified)
        keys, err = list_keys(qualified)
        if keys is None:
            print(
                f'warning: skip relocatable schema {qualified!r}: {err}',
                file=sys.stderr,
            )
            continue
        for key in keys:
            raw, gerr = get_raw(qualified, key)
            if raw is None:
                print(
                    f'warning: skip {qualified} {key}: {gerr}',
                    file=sys.stderr,
                )
                continue
            entries.append({'schema': qualified, 'key': key, 'value': raw})


def cmd_export(schemas, output_stream):
    doc = {
        'format_version': FORMAT_VERSION,
        'meta': {
            'generator': 'shortcuts',
            'hostname': socket.gethostname(),
            'timestamp': datetime.datetime.now(datetime.timezone.utc).isoformat(),
        },
        'entries': [],
    }
    entries = doc['entries']
    for schema in schemas:
        keys, err = list_keys(schema)
        if keys is None:
            print(f'warning: skip schema {schema}: {err}', file=sys.stderr)
            continue
        for key in keys:
            raw, gerr = get_raw(schema, key)
            if raw is None:
                print(
                    f'warning: skip {schema} {key}: {gerr}',
                    file=sys.stderr,
                )
                continue
            entries.append({'schema': schema, 'key': key, 'value': raw})
    _export_relocatable_custom_keybindings(entries)
    json.dump(doc, output_stream, indent=2, sort_keys=True)
    output_stream.write('\n')


def cmd_import(path, *, dry_run=False, strict=False, backup_path=None):
    if backup_path:
        out = open(backup_path, 'w', encoding='utf-8')
        try:
            cmd_export(_export_schemas([]), out)
        finally:
            out.close()
        print(f'backup written to {backup_path}', file=sys.stderr)

    with open(path, encoding='utf-8') as f:
        doc = json.load(f)
    version = doc.get('format_version')
    if version != FORMAT_VERSION:
        print(
            f'warning: format_version is {version!r}, expected {FORMAT_VERSION}',
            file=sys.stderr,
        )
    entries = doc.get('entries')
    if not isinstance(entries, list):
        print('error: invalid JSON: missing entries array', file=sys.stderr)
        return 1
    exit_code = 0
    for i, ent in enumerate(entries):
        if not isinstance(ent, dict):
            msg = f'entry {i}: not an object'
            print(f'error: {msg}', file=sys.stderr)
            if strict:
                return 1
            exit_code = 1
            continue
        schema = ent.get('schema')
        key = ent.get('key')
        value = ent.get('value')
        if not isinstance(schema, str) or not isinstance(key, str):
            msg = f'entry {i}: missing schema or key'
            print(f'error: {msg}', file=sys.stderr)
            if strict:
                return 1
            exit_code = 1
            continue
        if not isinstance(value, str):
            msg = f'entry {i}: value must be a string'
            print(f'error: {msg}', file=sys.stderr)
            if strict:
                return 1
            exit_code = 1
            continue
        if dry_run:
            print(f'gsettings set {schema} {key} {value!r}')
            continue
        ok, err = set_raw(schema, key, value, dry_run=False)
        if not ok:
            print(
                f'warning: import failed {schema} {key}: {err}',
                file=sys.stderr,
            )
            if strict:
                return 1
            exit_code = 1
    return exit_code


def _backup_filepath(user_path):
    if user_path == 'AUTO':
        ts = datetime.datetime.now(datetime.timezone.utc).strftime(
            '%Y%m%dT%H%M%SZ'
        )
        return f'shortcuts-backup-{ts}.json'
    return user_path


DCONF_ENABLED_APPLETS = '/org/cinnamon/enabled-applets'
_GROUPED_WINDOW_LIST_RE = re.compile(r'grouped-window-list(?:@[^:]+)?')


def _dconf_read(key):
    """Run ``dconf read``. On success returns ``(text, None)``; on failure ``(None, err)``."""
    try:
        r = subprocess.run(
            ['dconf', 'read', key],
            capture_output=True,
            universal_newlines=True,
        )
    except FileNotFoundError:
        return None, 'dconf not found in PATH'
    if r.returncode != 0:
        msg = r.stderr.strip() or r.stdout.strip() or 'dconf read failed'
        return None, msg
    return r.stdout.rstrip('\n'), None


def _grouped_window_list_applet_ids(enabled_applets_text):
    return sorted(set(_GROUPED_WINDOW_LIST_RE.findall(enabled_applets_text or '')))


def _iter_grouped_window_list_json_files(home, applet_ids):
    bases = (
        home / '.config' / 'cinnamon' / 'spices',
        home / '.config' / 'cinnamon' / 'applets',
    )
    seen = set()
    for aid in applet_ids:
        for base in bases:
            jdir = base / aid
            if not jdir.is_dir():
                continue
            for p in sorted(jdir.glob('*.json')):
                if p.is_file() and p not in seen:
                    seen.add(p)
                    yield p


def _apply_super_num_hotkeys_disable(doc):
    """If ``super-num-hotkeys.value`` exists, set to false. Returns whether *doc* changed."""
    snh = doc.get('super-num-hotkeys')
    if not isinstance(snh, dict) or 'value' not in snh:
        return False
    if snh['value'] is False:
        return False
    snh['value'] = False
    return True


def cmd_clean_cinnamon_super(*, dry_run=False):
    print(
        'Disabling Grouped Window List Super+number shortcuts (all instances)...'
    )
    raw, err = _dconf_read(DCONF_ENABLED_APPLETS)
    if err == 'dconf not found in PATH':
        print(f'error: {err}', file=sys.stderr)
        return 1
    if err is not None:
        print(
            f'warning: could not read {DCONF_ENABLED_APPLETS}: {err}',
            file=sys.stderr,
        )
        enabled_text = ''
    else:
        enabled_text = raw or ''

    applet_ids = _grouped_window_list_applet_ids(enabled_text)
    if not applet_ids:
        print('No Grouped Window List applets found in enabled-applets.')
        return 0

    home = Path.home()
    paths = list(_iter_grouped_window_list_json_files(home, applet_ids))
    if not paths:
        print('No config JSON files found for Grouped Window List applets.')
        return 0

    exit_code = 0
    for path in paths:
        print(f'Processing {path}')
        try:
            with open(path, encoding='utf-8') as f:
                doc = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f'warning: skip {path}: {e}', file=sys.stderr)
            exit_code = 1
            continue
        if not isinstance(doc, dict):
            print(f'warning: skip {path}: root must be a JSON object', file=sys.stderr)
            exit_code = 1
            continue
        if not _apply_super_num_hotkeys_disable(doc):
            continue
        if dry_run:
            print('  would set super-num-hotkeys.value to false')
            continue
        try:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(doc, f, indent=2, sort_keys=True)
                f.write('\n')
        except OSError as e:
            print(f'warning: write failed {path}: {e}', file=sys.stderr)
            exit_code = 1
    return exit_code


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    parser = argparse.ArgumentParser(
        prog='shortcuts',
        description='Export, import, and clean GNOME/Cinnamon keyboard shortcuts via gsettings.',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_clean = sub.add_parser('clean', help='Remove non-whitelisted keybindings from WM schemas')
    p_clean.add_argument(
        '--schemas',
        nargs='+',
        metavar='SCHEMA',
        default=None,
        help='Override default clean schemas (default: wm keybindings for GNOME and Cinnamon)',
    )

    p_export = sub.add_parser('export', help='Dump shortcuts to JSON')
    p_export.add_argument(
        '-o',
        '--output',
        default='-',
        metavar='PATH',
        help='Output file (default: stdout, use - for stdout)',
    )
    p_export.add_argument(
        '--extra-schema',
        action='append',
        default=[],
        metavar='SCHEMA',
        help='Additional gsettings schema to include (repeatable)',
    )

    p_import = sub.add_parser('import', help='Apply shortcuts from JSON')
    p_import.add_argument('path', help='JSON file produced by export')
    p_import.add_argument(
        '--dry-run',
        action='store_true',
        help='Print gsettings set commands without applying',
    )
    p_import.add_argument(
        '--strict',
        action='store_true',
        help='Exit on first error instead of warning and continuing',
    )
    p_import.add_argument(
        '--backup',
        nargs='?',
        const='AUTO',
        default=None,
        metavar='PATH',
        help='Export current settings before import; path optional (default: shortcuts-backup-<utc>.json)',
    )

    p_cinnamon_super = sub.add_parser(
        'clean-cinnamon-super',
        help='Disable Grouped Window List applet Super+number hotkeys (spice JSON)',
    )
    p_cinnamon_super.add_argument(
        '--dry-run',
        action='store_true',
        help='Show files that would be updated without writing',
    )

    args = parser.parse_args(argv)

    if args.command == 'clean':
        schemas = tuple(args.schemas) if args.schemas else CLEAN_SCHEMAS
        cmd_clean(schemas, WHITELIST)
        return 0

    if args.command == 'export':
        schemas = _export_schemas(args.extra_schema)
        if args.output in ('-', ''):
            cmd_export(schemas, sys.stdout)
        else:
            with open(args.output, 'w', encoding='utf-8') as out:
                cmd_export(schemas, out)
        return 0

    if args.command == 'import':
        backup = None
        if args.backup is not None:
            backup = _backup_filepath(args.backup)
        return cmd_import(
            args.path,
            dry_run=args.dry_run,
            strict=args.strict,
            backup_path=backup,
        )

    if args.command == 'clean-cinnamon-super':
        return cmd_clean_cinnamon_super(dry_run=args.dry_run)

    return 0
