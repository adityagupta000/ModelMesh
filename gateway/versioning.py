"""Pure bounded numeric ordering shared by inference and the manual guard."""
import re

MAX_VERSION_LENGTH = 32


class AmbiguousVersions(ValueError):
    pass


def version_number(version: str) -> int:
    # Legacy zero-padded numeric labels can still be pinned exactly.
    if len(version) > MAX_VERSION_LENGTH or re.fullmatch(r"v[0-9]+", version) is None:
        raise AmbiguousVersions("Malformed legacy version requires operator remediation")
    return int(version[1:])


def select_stable_and_canary(models):
    def value(model, key):
        return model[key] if isinstance(model, dict) else getattr(model, key)

    active = [model for model in models if value(model, 'status') == 'active']
    numbered = [(version_number(value(model, 'version')), model) for model in active]
    if len({number for number, _ in numbered}) != len(numbered):
        raise AmbiguousVersions("Ambiguous numeric versions require operator remediation")
    if len(numbered) < 2:
        return None
    numbered.sort(key=lambda item: item[0])
    return numbered[0][1], numbered[-1][1]
