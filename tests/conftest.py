import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]

from recovery import catalog  # noqa: E402


@pytest.fixture(scope='session')
def cat():
    return catalog.load(ROOT)


@pytest.fixture(scope='session')
def fw(cat):
    """fw('es-pro', '26w49a') → 已檢查過的韌體"""
    cache = {}

    def get(model, version):
        if (model, version) not in cache:
            cache[model, version] = cat.fetch(next(r for r in cat.of(model) if r.version == version))
        return cache[model, version]
    return get
