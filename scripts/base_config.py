"""Shared exact upstream inputs for reproducible payload builds."""
import json
import os
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]

def load():
    pinned = json.loads((ROOT / 'payload/base.json').read_text())
    base = json.loads(pathlib.Path(os.environ['PLURAL_STAR_BASE']).read_text()) if os.environ.get('PLURAL_STAR_BASE') else pinned
    if not re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', base['version']):
        raise ValueError('Invalid upstream version')
    if not re.fullmatch(r'[0-9a-f]{40}', base['commit']) or not re.fullmatch(r'[0-9a-f]{64}', base['sha256']):
        raise ValueError('Invalid upstream checksums')
    release = json.loads((ROOT / 'payload/release.json').read_text())
    official = f"https://github.com/ByHanyou/Plural-Star/releases/download/v{base['version']}/app-release.apk"
    source = f"https://github.com/sparklecatdev/plural-star-mods/releases/download/compat-v{base['version']}-patches-v{release['version']}/plural-star-{base['version']}-source.apk"
    if base['url'] != (source if base.get('source_built') is True else official):
        raise ValueError('Invalid APK URL')
    if base['sha256'] != pinned['sha256']:
        release['runtime'] = f"plural-star-{base['version']}-{base['sha256'][:12]}-mods-5"
    return base, release
