import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]

from recovery import catalog  # noqa: E402


@pytest.fixture(scope='session')
def cat():
    """firmware/ 裡的所有版本，測試才有新舊可以比；實際的清單只有最新版"""
    known = json.loads((ROOT / catalog.KNOWN).read_text('utf-8'))
    return catalog.Catalog({'product': [
        {'model': model, 'path': f'firmware/es/{model}', 'versions': [
            {'version': v, 'elf': elf, 'type': 'Release' if v == '26w15a' else 'Pre-Release'}
            for v, elf in versions.items()]} for model, versions in known.items()]}, str(ROOT))


@pytest.fixture(scope='session')
def fw(cat):
    """fw('es-pro', '26w49a') → 已檢查過的韌體"""
    cache = {}

    def get(model, version):
        if (model, version) not in cache:
            cache[model, version] = cat.fetch(next(r for r in cat.of(model) if r.version == version))
        return cache[model, version]
    return get
