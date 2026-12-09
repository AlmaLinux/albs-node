"""
Validation of user controlled build task platform options.

Task creators can pass mock options (target architecture, modules to
enable, packages to exclude, RPM macro definitions) which the web server
merges into the task platform data. This module is a second validation
layer on the build node, so a malformed value fails the build early
instead of reaching the mock configuration or a command line.
"""

import re
import typing

from albs_common_lib.errors import BuildConfigurationError
from albs_common_lib.utils.spec_parser import validate_macro_definitions

__all__ = [
    'validate_definitions',
    'validate_platform_data',
]

ARCH_RE = re.compile(r'^[A-Za-z0-9_]+$')
MODULE_RE = re.compile(r'^[A-Za-z0-9_.+:/-]+$')
EXCLUDE_ITEM_RE = re.compile(r'^[A-Za-z0-9_.+*?:~^\[\]-]+$')
MAX_DEFINITION_LENGTH = 4096


def _has_control_chars(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def validate_definitions(definitions: typing.Any):
    """
    Validates RPM macro definitions.

    Parameters
    ----------
    definitions : dict or None
        Macro definitions, names to values.

    Raises
    ------
    BuildConfigurationError
        If a macro name or a value is invalid.
    """
    if not definitions:
        return
    if not isinstance(definitions, dict):
        raise BuildConfigurationError('definitions must be a dictionary')
    normalized = {}
    for name, value in definitions.items():
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise BuildConfigurationError(
                'invalid {0!r} macro definition type'.format(name)
            )
        value = str(value)
        if len(value) > MAX_DEFINITION_LENGTH or _has_control_chars(value):
            raise BuildConfigurationError(
                'invalid {0!r} macro definition value'.format(name)
            )
        normalized[name] = value
    try:
        # rejects invalid names, shell, Lua, expression and expand macros
        validate_macro_definitions(normalized)
    except ValueError as error:
        raise BuildConfigurationError(str(error)) from error


def _validate_exclude(exclude: typing.Any):
    if exclude is None:
        return
    if isinstance(exclude, str):
        items = exclude.replace(',', ' ').split()
    elif isinstance(exclude, (list, tuple)) and all(
        isinstance(item, str) for item in exclude
    ):
        items = [
            part for item in exclude for part in item.replace(',', ' ').split()
        ]
    else:
        raise BuildConfigurationError('yum exclude must be a string or list')
    raw_items = [exclude] if isinstance(exclude, str) else exclude
    if any(_has_control_chars(item) for item in raw_items):
        raise BuildConfigurationError(
            'yum exclude must not contain line breaks or control characters'
        )
    for item in items:
        if not EXCLUDE_ITEM_RE.match(item):
            raise BuildConfigurationError(
                'invalid yum exclude package pattern {0!r}'.format(item)
            )


def _validate_mock_section(mock: typing.Any):
    if not mock:
        return
    if not isinstance(mock, dict):
        raise BuildConfigurationError('mock options must be a dictionary')
    target_arch = mock.get('target_arch')
    if target_arch is not None and (
        not isinstance(target_arch, str) or not ARCH_RE.match(target_arch)
    ):
        raise BuildConfigurationError(
            'invalid mock target_arch {0!r}'.format(target_arch)
        )
    modules = mock.get('module_enable')
    if modules is None:
        return
    if isinstance(modules, str):
        modules = [modules]
    if not isinstance(modules, (list, tuple)):
        raise BuildConfigurationError('mock module_enable must be a list')
    for module in modules:
        if not isinstance(module, str) or not MODULE_RE.match(module):
            raise BuildConfigurationError(
                'invalid mock module_enable item {0!r}'.format(module)
            )


def validate_platform_data(platform_data: typing.Dict[str, typing.Any]):
    """
    Validates the user controllable parts of a build task platform data.

    Parameters
    ----------
    platform_data : dict
        Build task platform data.

    Raises
    ------
    BuildConfigurationError
        If any of the user controllable options is invalid.
    """
    _validate_mock_section(platform_data.get('mock'))
    yum = platform_data.get('yum') or {}
    if not isinstance(yum, dict):
        raise BuildConfigurationError('yum options must be a dictionary')
    _validate_exclude(yum.get('exclude'))
    validate_definitions(platform_data.get('definitions'))
