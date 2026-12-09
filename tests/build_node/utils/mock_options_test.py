"""build_node.utils.mock_options module unit tests."""

import pytest
from albs_common_lib.errors import BuildConfigurationError

from build_node.utils.mock_options import (
    validate_definitions,
    validate_platform_data,
)


@pytest.mark.parametrize(
    'platform_data',
    [
        {},
        {'mock': {}, 'yum': {}, 'definitions': {}},
        {
            'mock': {
                'target_arch': 'x86_64_v2',
                'module_enable': ['nodejs:18', 'perl:5.32', 'python39:3.9/x'],
                'chroot_setup_cmd': 'install bash',
            },
            'yum': {'exclude': 'kernel* foo-1.0~rc1 gcc-c++ perl-[A-Z]*'},
            'definitions': {
                'dist': '.el9.alma',
                '%rhel': '9',
                '_with_tests': '--with-tests',
                '_without_docs': '--without-docs',
                'vendor': 'AlmaLinux %{?_vendor}',
                'number': 10,
            },
        },
        {
            'mock': {'module_enable': 'nodejs:18'},
            'yum': {'exclude': ['a', 'b']},
        },
    ],
)
def test_valid_platform_data(platform_data):
    validate_platform_data(platform_data)


@pytest.mark.parametrize(
    'platform_data',
    [
        {'mock': {'target_arch': 'x86_64"; import os; #'}},
        {'mock': {'target_arch': ['x86_64']}},
        {'mock': {'module_enable': ['nodejs:18', 'a b']}},
        {'mock': {'module_enable': ['x"]']}},
        {'mock': {'module_enable': {'a': 1}}},
        {'mock': 'string'},
        {'yum': {'exclude': 'pkg"""\nimport os\n"""'}},
        {'yum': {'exclude': ['ok', 'bad;id']}},
        {'yum': {'exclude': 42}},
        {'yum': 'string'},
        {'definitions': {'dist': '%(touch /tmp/pwned)'}},
        {'definitions': {'dist': '%{lua:os.execute("id")}'}},
        {'definitions': {'dist': '%{ LUA:os.execute("id")}'}},
        {'definitions': {'dist': '%{?lua:os.execute("id")}'}},
        {'definitions': {'dist': '%[1+1]'}},
        {'definitions': {'dist': '%{expand:%%%{nil}(id)}'}},
        {'definitions': {'dist': '.el9\n%define x 1'}},
        {'definitions': {'bad name': '1'}},
        {'definitions': {'dist': {'nested': 'dict'}}},
        {'definitions': {'dist': True}},
        {'definitions': ['dist']},
    ],
)
def test_invalid_platform_data(platform_data):
    with pytest.raises(BuildConfigurationError):
        validate_platform_data(platform_data)


def test_empty_definitions():
    validate_definitions(None)
    validate_definitions({})
