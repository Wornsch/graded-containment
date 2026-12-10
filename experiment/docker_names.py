"""Normalize experiment names passed to Docker and Docker Compose."""

import re


def sanitize_docker_name(value):
    # Collapse runs of hyphens and unsupported characters. Keep underscore separators.
    name = re.sub(r"[^a-z0-9_]+", "-", value.lower())
    return name.lstrip("-_") or "run"


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        sys.exit("Usage: python3 docker_names.py NAME")
    print(sanitize_docker_name(sys.argv[1]))
