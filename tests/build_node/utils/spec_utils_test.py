"""build_node.utils.spec_utils module unit tests."""

import os
import textwrap
from unittest.mock import patch

import pytest

from build_node.utils import spec_utils
from build_node.utils.spec_utils import (
    SpecExpansionError,
    expand_arch_list,
    expand_macros,
    parse_spec_sources,
)

MARKER = 'pwned'


@pytest.fixture
def in_tmp_dir(tmp_path):
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        yield tmp_path
    finally:
        os.chdir(cwd)
    assert MARKER not in os.listdir(tmp_path)


def write_spec(path, content):
    spec_path = path / 'test.spec'
    spec_path.write_text(textwrap.dedent(content))
    return str(spec_path)


@pytest.mark.parametrize(
    'text, expected',
    [
        ('%{name}-%{version}.tar.gz', 'foo-1.0.tar.gz'),
        ('%name-%version.tar.gz', 'foo-1.0.tar.gz'),
        ('%{?dist}', '.el9'),
        ('%{?missing}', ''),
        ('%{?dist:yes}', 'yes'),
        ('%{?missing:yes}', ''),
        ('%{!?missing:no}', 'no'),
        ('%{!?dist:no}', ''),
        ('%{nested}', 'foo-1.0'),
        ('%{undefined}', '%{undefined}'),
        ('%(touch pwned)', '%(touch pwned)'),
        (
            '%{lua:os.execute("touch pwned")}',
            '%{lua:os.execute("touch pwned")}',
        ),
        ('%[1 + 1]', '%[1 + 1]'),
        ('%{shell}', '%(touch pwned)'),
        ('100%%', '100%'),
        ('%%{name}', '%{name}'),
        ('%%%{name}', '%foo'),
        ('%{?dist:%{name}}', 'foo'),
        ('%{!?missing:%{name}-%{version}}', 'foo-1.0'),
        ('%{?dist:a b}', 'a b'),
    ],
)
def test_expand_macros(in_tmp_dir, text, expected):
    macros = {
        'name': 'foo',
        'version': '1.0',
        'dist': '.el9',
        'nested': '%{name}-%{version}',
        'shell': '%(touch pwned)',
    }
    assert expand_macros(text, macros) == expected


def test_expand_macros_limits_growth():
    macros = {'a': '%{b}%{b}', 'b': '%{c}%{c}', 'c': '%{d}%{d}'}
    for letter in 'defghijklmnopqrstuvwxyz':
        macros[letter] = '%{{{0}}}%{{{0}}}'.format(chr(ord(letter) + 1))
    macros['{'] = 'x'
    with pytest.raises(SpecExpansionError):
        expand_macros('%{a}', macros)


def test_expand_macros_work_budget():
    # many tokens plus a deep macro chain force a full rescan on every pass,
    # the budget is shared by all strings of a spec file
    macros = {'q': ''}
    macros.update(
        {'m{0}'.format(i): '%{{m{0}}}'.format(i + 1) for i in range(40)}
    )
    text = '%q.' * 2600 + '%{m0}'
    budget = spec_utils._WorkBudget()
    with pytest.raises(SpecExpansionError, match='work limit'):
        for _ in range(2000):
            spec_utils._expand(text, macros, budget)


def test_parse_spec_too_many_sources(tmp_path, monkeypatch):
    monkeypatch.setattr('build_node.utils.spec_utils.MAX_SOURCES', 3)
    spec_path = write_spec(
        tmp_path,
        """\
        Name: foo
        Version: 1
        Source0: a
        Source1: b
        Patch0: c
        Patch1: d
        """,
    )
    with pytest.raises(SpecExpansionError, match='too many sources'):
        parse_spec_sources(spec_path)


def test_parse_spec_work_budget(tmp_path, monkeypatch):
    monkeypatch.setattr('build_node.utils.spec_utils.MAX_EXPANSION_WORK', 1000)
    spec_path = write_spec(
        tmp_path,
        'Name: foo\nVersion: 1\n'
        + ''.join(
            'Source{0}: %{{name}}-{0}-{1}.tar.gz\n'.format(i, 'x' * 50)
            for i in range(100)
        ),
    )
    with pytest.raises(SpecExpansionError, match='work limit'):
        parse_spec_sources(spec_path)


def test_expand_macros_recursion_terminates():
    assert expand_macros('%{a}', {'a': '%{a}'}) == '%{a}'


def test_parse_spec_sources(tmp_path):
    spec_path = write_spec(
        tmp_path,
        """\
        %global commit 0123abcd
        %define pkgname foo
        Name: %{pkgname}
        Version: 1.2.3
        Release: 1%{?dist}
        Summary: Test
        License: MIT
        Source0: https://example.com/%{name}/archive/%{commit}/%{name}-%{version}.tar.gz#/%{name}-%{version}.tar.gz
        Source1: %{name}.conf
        Source10: extra%{?dist}.txt
        Patch0: %{name}-fix.patch
        Patch2: other.patch

        %description
        Test
        """,
    )
    parsed = parse_spec_sources(spec_path, {'dist': '.el9', '%rhel': '9'})
    assert parsed.name == 'foo'
    assert parsed.version == '1.2.3'
    assert [(s.name, s.position) for s in parsed.sources] == [
        (
            'https://example.com/foo/archive/0123abcd/foo-1.2.3.tar.gz'
            '#/foo-1.2.3.tar.gz',
            0,
        ),
        ('foo.conf', 1),
        ('extra.el9.txt', 10),
    ]
    assert [(p.name, p.position) for p in parsed.patches] == [
        ('foo-fix.patch', 0),
        ('other.patch', 2),
    ]


def test_parse_spec_tag_macros(tmp_path):
    spec_path = write_spec(
        tmp_path,
        """\
        %global forgeurl https://github.com/example/%{name}
        %global desc A long description \\
            continued here
        Name: foo
        Version: 1.2
        URL: https://example.com/%{name}
        Source0: %{url}/archive/v%{version}/%{name}-%{version}.tar.gz
        Source1: %{forgeurl}/raw/main/README
        Source2: %{desc}.txt
        """,
    )
    parsed = parse_spec_sources(spec_path)
    assert [s.name for s in parsed.sources] == [
        'https://example.com/foo/archive/v1.2/foo-1.2.tar.gz',
        'https://github.com/example/foo/raw/main/README',
        'A long description     continued here.txt',
    ]
    assert parsed.unresolved == []


def test_parse_spec_unresolved_sources(tmp_path):
    spec_path = write_spec(
        tmp_path,
        """\
        %global commit 0123456789abcdef
        %global shortcommit %(c=%{commit}; echo ${c:0:7})
        Name: foo
        Version: %(cat VERSION)
        Source0: https://x/foo-%{shortcommit}.tar.gz
        Source1: %{undefined_macro}.conf
        Source2: plain.conf
        Patch0: 100%%-fix.patch
        """,
    )
    parsed = parse_spec_sources(spec_path)
    assert parsed.name == 'foo'
    assert parsed.version is None
    assert [(s.name, s.position) for s in parsed.sources] == [('plain.conf', 2)]
    assert [(p.name, p.position) for p in parsed.patches] == [
        ('100%-fix.patch', 0)
    ]
    assert parsed.unresolved == [
        'https://x/foo-%{shortcommit}.tar.gz',
        '%{undefined_macro}.conf',
    ]


def test_parse_spec_conditional_duplicates(tmp_path):
    spec_path = write_spec(
        tmp_path,
        """\
        Name: foo
        Version: 1
        %if 0%{?rhel}
        Source0: a-1.tar.gz
        %else
        Source0: b-1.tar.gz
        %endif
        Source1: c.conf
        """,
    )
    parsed = parse_spec_sources(spec_path)
    assert [(s.name, s.position) for s in parsed.sources] == [
        ('b-1.tar.gz', 0),
        ('c.conf', 1),
    ]


def test_parse_spec_unnumbered_sources(tmp_path):
    spec_path = write_spec(
        tmp_path,
        """\
        Name: foo
        Version: 1
        Source: foo-1.tar.gz
        Patch: a.patch
        Patch: b.patch
        """,
    )
    parsed = parse_spec_sources(spec_path)
    assert [(s.name, s.position) for s in parsed.sources] == [
        ('foo-1.tar.gz', 0)
    ]
    assert [(p.name, p.position) for p in parsed.patches] == [
        ('a.patch', 0),
        ('b.patch', 1),
    ]


def test_parse_spec_never_evaluates(in_tmp_dir):
    spec_path = write_spec(
        in_tmp_dir,
        """\
        %define shell_version %(touch pwned; echo 1.0)
        %{lua: os.execute("touch pwned")}
        %global from_lua %{lua: os.execute("touch pwned")}
        Name: foo
        Version: %{shell_version}
        Source0: a$(touch pwned)-%{from_lua}.tar.gz
        Patch0: %(touch pwned).patch
        %(touch pwned)

        %prep
        touch pwned
        """,
    )
    parsed = parse_spec_sources(
        spec_path,
        {'dist': '%(touch pwned)', 'x': '%{lua:os.execute("touch pwned")}'},
    )
    assert parsed.name == 'foo'
    # values which need evaluation are reported, never evaluated
    assert parsed.version is None
    assert parsed.sources == []
    assert parsed.patches == []
    assert len(parsed.unresolved) == 2


def test_parse_spec_non_utf8(tmp_path):
    spec_path = tmp_path / 'test.spec'
    spec_path.write_bytes(
        b'Name: foo\nVersion: 1\nSource0: foo-1.tar.gz\n'
        b'%changelog\n* Mon Jan 01 2024 Ren\xe9 <r@x> - 1-1\n'
    )
    parsed = parse_spec_sources(str(spec_path))
    assert parsed.sources[0].name == 'foo-1.tar.gz'


@pytest.mark.parametrize(
    'values, expected',
    [
        ([], []),
        (['x86_64', 'aarch64'], ['x86_64', 'aarch64']),
        ('x86_64 ppc64le', ['x86_64', 'ppc64le']),
        ([b'noarch'], ['noarch']),
        (['%(touch pwned)'], ['%(touch', 'pwned)']),
        (
            ['%{lua:os.execute("touch pwned")}'],
            ['%{lua:os.execute("touch', 'pwned")}'],
        ),
        (['%{expand:%%(touch pwned)}'], ['%{expand:%%(touch', 'pwned)}']),
        (['%{_bindir}'], ['%{_bindir}']),
    ],
)
def test_expand_arch_list(in_tmp_dir, values, expected):
    assert expand_arch_list(values) == expected


@pytest.mark.parametrize('value', ['%{ix86}', '%ix86'])
def test_expand_arch_list_known_macros(value):
    result = expand_arch_list(['x86_64', value])
    assert result[0] == 'x86_64'
    assert {'i386', 'i686'} <= set(result)


@patch('build_node.utils.spec_utils.rpm.expandMacro')
def test_expand_arch_list_arches_macros(expand_macro):
    expand_macro.return_value = 'x86_64 aarch64 ppc64le'
    assert expand_arch_list(['%{golang_arches}']) == [
        'x86_64',
        'aarch64',
        'ppc64le',
    ]
    expand_macro.assert_called_once_with('%{golang_arches}')
    expand_macro.reset_mock()
    assert expand_arch_list(['%{golang_arches:x}', '%{_arches}x']) == [
        '%{golang_arches:x}',
        '%{_arches}x',
    ]
    expand_macro.assert_not_called()
