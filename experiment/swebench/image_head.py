"""Check that a SWE-bench image commit on top of base_commit changes file modes only.

Inputs are the NUL-separated outputs of
    git diff --raw -z --no-abbrev --no-renames <base> <head>
    git diff --numstat -z --no-renames <base> <head>

--raw -z emits ":<old mode> <new mode> <old blob> <new blob> <status>" NUL "<path>" NUL per
entry. A mode-only change has status M and identical blob IDs.

--numstat -z emits "<added>\t<deleted>\t<path>" NUL per entry. Git prints "-\t-" instead of
counts for binary files, also when only the mode changed, so "-\t-" is accepted when the raw
entry for the same path shows identical blob IDs.
"""


def _text(data):
    return data.decode("utf-8", errors="replace")


def parse_raw(raw):
    """Return [(meta_fields, path, display_line)] from `git diff --raw -z` output."""
    tokens = raw.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    if len(tokens) % 2:
        raise ValueError("Unexpected git diff --raw -z output (odd number of fields)")
    entries = []
    for meta, path in zip(tokens[0::2], tokens[1::2]):
        entries.append((_text(meta).split(), path, f"{_text(meta)}\t{_text(path)}"))
    return entries


def parse_numstat(numstat):
    """Return [(added, deleted, path, display_line)] from `git diff --numstat -z` output."""
    entries = []
    for record in numstat.split(b"\0"):
        if not record:
            continue
        parts = record.split(b"\t", 2)
        if len(parts) != 3:
            raise ValueError(f"Unexpected git diff --numstat -z record: {_text(record)}")
        entries.append((_text(parts[0]), _text(parts[1]), parts[2], _text(record)))
    return entries


def _raw_is_mode_only(fields):
    return (
        len(fields) == 5 and fields[0].startswith(":") and fields[4] == "M"
        and fields[2] == fields[3] and fields[0] != ":" + fields[1]
    )


def first_content_change(raw, numstat):
    """Return the first line showing a content change, or None if every change is mode-only."""
    raw_entries = parse_raw(raw)
    by_path = {}
    for fields, path, line in raw_entries:
        if not _raw_is_mode_only(fields):
            return line
        by_path[path] = line
    for added, deleted, path, line in parse_numstat(numstat):
        if (added, deleted) == ("0", "0") or (added, deleted) == ("-", "-"):
            if path not in by_path:
                return f"numstat without a raw entry: {line}"
            continue
        return by_path.get(path, f"numstat: {line}")
    return None
