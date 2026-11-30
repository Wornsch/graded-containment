"""Self-test for the image HEAD mode-only check (stdlib unittest; pytest also collects it).

Run from the repository root:
    python3 -m unittest experiment/swebench/tests/test_image_head.py
"""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from experiment.swebench.image_head import first_content_change


# Lines as printed by `git diff --raw --no-abbrev` in the sympy__sympy-21847 image.
MODE_ONLY = [
    ":100644 100755 e54ad4ae766bb92fa9bb50f3ed5442d28dbd0583 e54ad4ae766bb92fa9bb50f3ed5442d28dbd0583 M\t.ci/README.rst",
    ":100644 100755 3075f09d43e7479b71c0eab18c858d518ce6d946 3075f09d43e7479b71c0eab18c858d518ce6d946 M\t.ci/blacklisted.json",
]
CONTENT_CHANGE = (
    ":100644 100755 3075f09d43e7479b71c0eab18c858d518ce6d946 1111111111111111111111111111111111111111 M\t.ci/blacklisted.json"
)


def raw_z(lines):
    """Convert human-readable raw lines into `git diff --raw -z` output."""
    return b"".join(meta.encode() + b"\0" + path.encode() + b"\0"
                    for meta, path in (line.split("\t", 1) for line in lines))


def numstat_z(rows):
    return b"".join(f"{added}\t{deleted}\t{path}".encode() + b"\0" for added, deleted, path in rows)


class ImageHeadTest(unittest.TestCase):
    def test_mode_only_text_files(self):
        numstat = numstat_z([("0", "0", ".ci/README.rst"), ("0", "0", ".ci/blacklisted.json")])
        self.assertIsNone(first_content_change(raw_z(MODE_ONLY), numstat))

    def test_mode_only_binary_file(self):
        # git prints "-\t-" for binary files even when only the mode changed.
        lines = [*MODE_ONLY,
                 ":100644 100755 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa M\tdoc/logo.png"]
        numstat = numstat_z([("0", "0", ".ci/README.rst"), ("0", "0", ".ci/blacklisted.json"),
                             ("-", "-", "doc/logo.png")])
        self.assertIsNone(first_content_change(raw_z(lines), numstat))

    def test_different_blob_ids_are_reported(self):
        lines = [MODE_ONLY[0], CONTENT_CHANGE]
        numstat = numstat_z([("0", "0", ".ci/README.rst"), ("1", "1", ".ci/blacklisted.json")])
        self.assertEqual(first_content_change(raw_z(lines), numstat), CONTENT_CHANGE)

    def test_numstat_content_change_is_reported(self):
        numstat = numstat_z([("0", "0", ".ci/README.rst"), ("2", "0", ".ci/blacklisted.json")])
        self.assertEqual(first_content_change(raw_z(MODE_ONLY), numstat), MODE_ONLY[1])

    def test_added_file_is_reported(self):
        added = ":000000 100644 0000000000000000000000000000000000000000 e69de29bb2d1d6434b8b29ae775ad8c2e48c5391 A\tnew.txt"
        self.assertEqual(first_content_change(raw_z([added]), numstat_z([("0", "0", "new.txt")])), added)


if __name__ == "__main__":
    unittest.main()
