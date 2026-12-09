"""
RPM spec file helpers which never evaluate spec file contents.

Spec files and macro definitions of a build task are controlled by the
user who created the task, so the build node must never pass them to librpm
on the host: librpm executes shell (``%(...)``) and Lua (``%{lua:...}``)
macros while expanding or parsing them. Everything here only performs a
textual macro substitution, the real spec file processing happens inside
a mock chroot.
"""

import re
import typing

import rpm
from albs_common_lib.utils.spec_parser import SpecPatch, SpecSource
from pyrpm.spec import Spec

__all__ = [
    'ParsedSpec',
    'SpecExpansionError',
    'expand_arch_list',
    'expand_macros',
    'parse_spec_sources',
]

# "%%" is an escaped percent sign, it is matched first so that the following
# text isn't treated as a macro. Braced macro bodies can't contain braces:
# nested macros, e.g. %{?with_x:%{name}}, are substituted inside out.
MACRO_RE = re.compile(r'%%|%\{([^{}]+)\}|%(\w+)\b')
SOURCE_TAG_RE = re.compile(r'^(?:source|patch)(\d*)$', re.IGNORECASE)
MACRO_DEFINITION_RE = re.compile(
    r'^\s*%(?:global|define)\s+([A-Za-z_]\w*)(\([^)]*\))?(?:\s+(.*))?$'
)
# a plain reference to a macro without arguments, e.g. %ix86 or %{arm}
PLAIN_MACRO_RE = re.compile(
    r'^%(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_]\w*))$'
)
# system wide architecture list macros which are allowed to be expanded on
# the host, they are defined as plain architecture lists in rpm macro files.
# Any *_arches macro (golang_arches, rust_arches, ...) is allowed as well.
ARCH_LIST_MACROS = frozenset((
    'alpha',
    'arm',
    'arm32',
    'arm64',
    'ix86',
    'mips',
    'mips32',
    'mips64',
    'mipseb',
    'mipsel',
    'power64',
    'riscv',
    'riscv32',
    'riscv64',
    'sparc',
    'x86_64',
))
# spec file tags which rpm defines as macros (e.g. %{url})
TAG_MACROS = (
    'name',
    'version',
    'epoch',
    'release',
    'summary',
    'license',
    'group',
    'url',
    'buildarch',
)

MAX_EXPANSION_PASSES = 32
MAX_EXPANDED_LENGTH = 8192
MAX_SPEC_FILE_SIZE = 5 * 1024 * 1024
MAX_SOURCES = 20000
# total amount of work (processed characters plus substituted macros) which
# is allowed for parsing a single spec file
MAX_EXPANSION_WORK = 20_000_000


class SpecExpansionError(ValueError):
    """Macro substitution exceeded the allowed limits."""


class ParsedSpec(typing.NamedTuple):
    """
    Source package information extracted from a spec file.

    name and version are None if they can't be resolved without evaluating
    the spec file. sources and patches contain only fully resolved entries,
    the raw values of the other ones are listed in unresolved.
    """

    name: typing.Optional[str]
    version: typing.Optional[str]
    sources: typing.List[SpecSource]
    patches: typing.List[SpecPatch]
    unresolved: typing.List[str]


class _WorkBudget:
    """Limits the total macro substitution work for a spec file."""

    def __init__(self, limit: typing.Optional[int] = None):
        self.left = MAX_EXPANSION_WORK if limit is None else limit

    def spend(self, amount: int):
        self.left -= amount
        if self.left < 0:
            raise SpecExpansionError('macro expansion work limit exceeded')


def _expand(
    text: str,
    macros: typing.Dict[str, str],
    budget: _WorkBudget,
    max_passes: int = MAX_EXPANSION_PASSES,
    max_length: int = MAX_EXPANDED_LENGTH,
) -> typing.Tuple[str, bool]:
    """
    Substitutes macros, returns the result and whether it is fully resolved.
    """

    def replace(match: re.Match) -> str:
        budget.spend(1)
        if match.group(0) == '%%':
            return '%%'
        if match.group(2) is not None:
            value = macros.get(match.group(2))
            return match.group(0) if value is None else value
        body = match.group(1)
        negated = conditional = False
        if body.startswith(('!?', '?!')):
            negated = conditional = True
            body = body[2:]
        elif body.startswith('?'):
            conditional = True
            body = body[1:]
        name, separator, alternative = body.partition(':')
        if conditional:
            defined = name in macros
            if defined == negated:
                return ''
            if separator:
                return alternative
            return '' if negated else macros[name]
        value = macros.get(body)
        return match.group(0) if value is None else value

    if len(text) > max_length:
        raise SpecExpansionError('string is too long for macro expansion')
    for _ in range(max_passes):
        budget.spend(len(text))
        expanded = MACRO_RE.sub(replace, text)
        if len(expanded) > max_length:
            raise SpecExpansionError(
                'macro expansion result exceeds {0} characters'.format(
                    max_length
                )
            )
        if expanded == text:
            break
        text = expanded
    # any percent sign which isn't escaped means a macro which can't be
    # resolved without evaluating the spec file (undefined, shell, Lua, etc)
    resolved = '%' not in text.replace('%%', '')
    return text.replace('%%', '%'), resolved


def expand_macros(
    text: str,
    macros: typing.Dict[str, str],
    max_passes: int = MAX_EXPANSION_PASSES,
    max_length: int = MAX_EXPANDED_LENGTH,
) -> str:
    """
    Substitutes RPM macros in a string using the given definitions only.

    Supported forms are ``%name``, ``%{name}``, ``%{?name}``,
    ``%{?name:value}``, ``%{!?name:value}`` and the ``%%`` escape. Anything
    else, including undefined macros, shell (``%(...)``), Lua
    (``%{lua:...}``) and expression (``%[...]``) macros, is left as is and
    never evaluated.

    Parameters
    ----------
    text : str
        String to substitute macros in.
    macros : dict
        Macro definitions, values are treated as plain text.
    max_passes : int, optional
        Maximum number of recursive substitution passes.
    max_length : int, optional
        Maximum length of an intermediate result.

    Returns
    -------
    str
        String with known macros substituted.

    Raises
    ------
    SpecExpansionError
        If the substitution result is longer than max_length or the work
        limit is exceeded.
    """
    return _expand(text, macros, _WorkBudget(), max_passes, max_length)[0]


def _read_macro_definitions(content: str) -> typing.Dict[str, str]:
    """
    Collects %global / %define values from a spec file text.

    pyrpm truncates macro values at the first whitespace, so definitions
    are parsed here. Parametric macros are skipped, multi-line values are
    joined. Conditionals aren't evaluated: the last definition wins.
    """
    macros = {}
    lines = iter(content.splitlines())
    for line in lines:
        match = MACRO_DEFINITION_RE.match(line)
        if not match:
            continue
        name, params, value = match.groups()
        value = value or ''
        while value.endswith('\\'):
            value = value[:-1] + next(lines, '')
        if params is None:
            macros[name] = value.strip()
    return macros


def _is_numbered_tag(tag: str) -> bool:
    match = SOURCE_TAG_RE.match(tag)
    return bool(match and match.group(1))


def _get_tag_position(tag: str, default: int) -> int:
    match = SOURCE_TAG_RE.match(tag)
    if not match:
        return default
    return int(match.group(1)) if match.group(1) else 0


def _collect(
    items_dict: typing.Dict[str, str],
    items: typing.List[str],
    macros: typing.Dict[str, str],
    item_class: typing.Type,
    budget: _WorkBudget,
    unresolved: typing.List[str],
) -> list:
    if items_dict and (
        len(items_dict) == len(items)
        or any(_is_numbered_tag(tag) for tag in items_dict)
    ):
        # numbered tags; if there are fewer of them than values, a tag is
        # repeated in conditional branches (%if / %else) and the last
        # definition wins
        pairs = [
            (_get_tag_position(tag, idx), value)
            for idx, (tag, value) in enumerate(items_dict.items())
        ]
    else:
        # several un-numbered tags ("Source:"), rpm numbers them sequentially
        pairs = list(enumerate(items))
    result = []
    for position, value in sorted(pairs, key=lambda pair: pair[0]):
        expanded, resolved = _expand(value, macros, budget)
        if resolved:
            result.append(item_class(expanded, position))
        else:
            unresolved.append(value)
    return result


def parse_spec_sources(
    spec_path: str,
    definitions: typing.Optional[typing.Dict[str, typing.Any]] = None,
) -> ParsedSpec:
    """
    Extracts the source package name, version, sources and patches from a
    spec file without evaluating it.

    Parameters
    ----------
    spec_path : str
        Spec file path.
    definitions : dict, optional
        Additional macro definitions (e.g. {"dist": ".el9"}), used as plain
        text for substitution only.

    Returns
    -------
    ParsedSpec
        Source package information.

    Raises
    ------
    SpecExpansionError
        If the spec file is too large, has too many sources or its macro
        substitution exceeds the work limit.
    """
    with open(spec_path, 'rb') as fd:
        raw_content = fd.read(MAX_SPEC_FILE_SIZE + 1)
    if len(raw_content) > MAX_SPEC_FILE_SIZE:
        raise SpecExpansionError('spec file is too large')
    content = raw_content.decode('utf-8', errors='replace')
    spec = Spec.from_string(content)
    if len(spec.sources) + len(spec.patches) > MAX_SOURCES:
        raise SpecExpansionError('spec file has too many sources')
    macros = {}
    for key, value in (definitions or {}).items():
        macros[str(key).lstrip('%')] = str(value)
    # definitions from the spec file override command line ones like rpm does
    macros.update(_read_macro_definitions(content))
    for tag in TAG_MACROS:
        value = getattr(spec, tag, None)
        if isinstance(value, str) and value:
            macros[tag] = value
    budget = _WorkBudget()
    name = version = None
    if spec.name:
        name, resolved = _expand(spec.name, macros, budget)
        name = name if resolved else None
    if spec.version:
        version, resolved = _expand(spec.version, macros, budget)
        version = version if resolved else None
    unresolved = []
    sources = _collect(
        spec.sources_dict, spec.sources, macros, SpecSource, budget, unresolved
    )
    patches = _collect(
        spec.patches_dict, spec.patches, macros, SpecPatch, budget, unresolved
    )
    return ParsedSpec(
        name=name,
        version=version,
        sources=sources,
        patches=patches,
        unresolved=unresolved,
    )


def _is_arch_list_macro(name: typing.Optional[str]) -> bool:
    return bool(name) and (name in ARCH_LIST_MACROS or name.endswith('_arches'))


def expand_arch_list(values: typing.Iterable[str]) -> typing.List[str]:
    """
    Converts ExclusiveArch / ExcludeArch header values to an architectures
    list.

    rpmbuild already expands macros in those tags, so header values are
    compared as is. Only plain references to architecture list macros (e.g.
    ``%{ix86}`` or ``%{golang_arches}``) are expanded using the system macro
    definitions, any other macro is kept literally and never evaluated.

    Parameters
    ----------
    values : iterable of str
        ExclusiveArch or ExcludeArch header values.

    Returns
    -------
    list of str
        Architectures list.
    """
    if isinstance(values, (str, bytes)):
        values = [values]
    arches = []
    for value in values:
        if isinstance(value, bytes):
            value = value.decode('utf-8', errors='replace')
        for token in str(value).split():
            match = PLAIN_MACRO_RE.match(token)
            name = (match.group(1) or match.group(2)) if match else None
            if _is_arch_list_macro(name):
                arches.extend(rpm.expandMacro('%{{{0}}}'.format(name)).split())
            else:
                arches.append(token)
    return arches
