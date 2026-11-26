"""Secret redaction shared by the execution event stream and run persistence."""

from collections.abc import Iterable


def secret_values(values: Iterable[str]) -> tuple[str, ...]:
    """Longest first, so a secret containing another is replaced before its prefix."""
    return tuple(sorted({value for value in values if value}, key=len, reverse=True))


def patch_contains_secrets(patch: str, secrets: Iterable[str]) -> bool:
    """Match complete credentials, including those split by unified-diff markers.

    For multiline values, reconstruct each hunk's old and new file versions by
    removing exactly one leading context/addition/deletion marker. Never combine
    versions or hunks and never treat individual key lines as standalone patterns.
    """
    values = secret_values(secrets)
    if any(value in patch for value in values):
        return True
    multiline = tuple(value for value in values if '\n' in value or '\r' in value)
    if not multiline:
        return False

    old: list[str] = []
    new: list[str] = []
    previous: tuple[list[str], ...] = ()
    in_hunk = False

    def matched() -> bool:
        old_text, new_text = ''.join(old), ''.join(new)
        return any(value in old_text or value in new_text for value in multiline)

    for line in patch.splitlines(keepends=True):
        if line.startswith(('diff --git ', '@@ ')):
            if in_hunk and matched():
                return True
            old, new, previous = [], [], ()
            in_hunk = line.startswith('@@ ')
            continue
        if not in_hunk:
            continue
        if line.startswith('+'):
            new.append(line[1:])
            previous = (new,)
        elif line.startswith('-'):
            old.append(line[1:])
            previous = (old,)
        elif line.startswith(' '):
            old.append(line[1:])
            new.append(line[1:])
            previous = (old, new)
        elif line.startswith('\\ No newline at end of file'):
            for version in previous:
                if version:
                    version[-1] = version[-1].removesuffix('\n').removesuffix('\r')
            previous = ()
        else:
            if matched():
                return True
            old, new, previous = [], [], ()
            in_hunk = False
    return in_hunk and matched()


def redact_secrets(value, secrets: Iterable[str]):
    """Recursively replace secrets in strings, dict keys and list items."""
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, '[REDACTED]')
        return value
    if isinstance(value, dict):
        return {redact_secrets(key, secrets): redact_secrets(item, secrets)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_secrets(item, secrets) for item in value]
    return value
