from __future__ import annotations

import re
import sqlite3
import sys
import types
from pathlib import Path

import pytest

import ast_ingest.ingester as ingester
from resource_index.tool import IndexAction, IndexRequest, execute

ROOT = Path(__file__).parents[1]
MIGRATIONS = ('050_resource_index.sql', '051_resource_terms_compact.sql', '052_resource_watches.sql')
FILES = 5


@pytest.fixture
def db(tmp_path):
    connection = sqlite3.connect(tmp_path / 'index.db')
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA foreign_keys=OFF')
    for name in MIGRATIONS:
        connection.executescript((ROOT / 'migrations' / name).read_text(encoding='utf-8'))
    yield connection
    connection.close()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    for number in range(FILES):
        (root / f'module{number}.py').write_text(f'def function_{number}():\n    return {number}\n', encoding='utf-8')
    return root


@pytest.fixture
def no_parser(monkeypatch):
    def unavailable(language):
        raise RuntimeError('offline grammar')

    monkeypatch.setattr(ingester, '_get_parser', unavailable)
    monkeypatch.setattr(ingester, 'parser_unavailable_reason', lambda: 'forced test reason')
    monkeypatch.setattr('resource_index.service.parser_unavailable_reason', lambda: 'forced test reason')


@pytest.mark.parametrize('action', [IndexAction.INDEX, IndexAction.PREVIEW])
def test_warning_counts_every_file_when_parser_unavailable(db, project, no_parser, monkeypatch, action):
    monkeypatch.setenv('TAM_INDEX_MAX_RESULTS', '2')
    result = execute(db, IndexRequest(project, action=action, sample_limit=1))
    assert len(result['files']) == 2 and result['files_truncated']
    assert len(result['warnings']) == 1
    warning = result['warnings'][0]
    assert f'{FILES} file(s)' in warning
    assert 'forced test reason' in warning
    assert ingester.LANGUAGE_PACK_REQUIREMENT in warning


@pytest.mark.skipif(ingester.parser_unavailable_reason() is not None, reason='needs a usable language pack')
@pytest.mark.parametrize('action', [IndexAction.INDEX, IndexAction.PREVIEW])
def test_no_warning_when_files_parse(db, project, action):
    result = execute(db, IndexRequest(project, action=action))
    assert 'warnings' not in result
    assert all('parser_unavailable' not in item['detail'] for item in result['files'])


@pytest.mark.skipif(ingester.parser_unavailable_reason() is not None, reason='needs a usable language pack')
def test_reindex_after_recovery_drops_the_warning(db, project, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(ingester, '_get_parser', lambda language: (_ for _ in ()).throw(RuntimeError('x')))
        assert execute(db, IndexRequest(project))['warnings']
    assert 'warnings' not in execute(db, IndexRequest(project))


def test_incompatible_version_message_names_version_and_range(monkeypatch):
    fake = types.ModuleType('tree_sitter_language_pack')
    monkeypatch.setitem(sys.modules, 'tree_sitter_language_pack', fake)
    monkeypatch.setattr(ingester, '_parser_cache', {})
    monkeypatch.setattr(ingester, 'version', lambda name: '2.2.0')
    with pytest.raises(RuntimeError) as raised:
        ingester._get_parser('python')
    message = str(raised.value)
    assert '2.2.0' in message and 'get_parser' in message
    assert ingester.LANGUAGE_PACK_REQUIREMENT in message
    assert 'not installed' not in message


def test_missing_package_message_says_not_installed(monkeypatch):
    monkeypatch.setitem(sys.modules, 'tree_sitter_language_pack', None)
    monkeypatch.setattr(ingester, '_parser_cache', {})
    with pytest.raises(RuntimeError) as raised:
        ingester._get_parser('python')
    assert 'not installed' in str(raised.value)
    assert ingester.LANGUAGE_PACK_REQUIREMENT in str(raised.value)


def test_requirement_is_declared_identically_everywhere():
    constant = ingester.LANGUAGE_PACK_REQUIREMENT
    assert re.search(r',\s*<\s*\d', constant), 'the supported range needs an upper bound'
    pyproject = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    requirements = (ROOT / 'requirements.txt').read_text(encoding='utf-8').splitlines()
    assert f'"{constant}"' in pyproject
    assert constant in requirements
