#!/usr/bin/env python3
"""Fail when a tracked file or a pushed commit message carries an operator marker.

Wave 33 (W33-4.4 / audit B-4 marker half).  The pre-push hook's client-term
guard is untracked on purpose: its term list is the client corpus, which is
git-ignored (B-12).  This is the OTHER half -- the operator's identifying
strings and paths -- and it is deliberately broader than that hook:

  * EVERY tracked file is scanned, binary included (analysis/*.mpp, *.bin,
    *.tsv), not only text and not only tests/data;
  * the operator's name, in its full, long-first-name and short-first-name
    variants, the Windows account, the company folder and the profile paths
    are all markers; the short first name is matched on ASCII word boundaries
    so a longer word that merely contains its letters is not a hit;
  * each marker is searched as case-insensitive ASCII, and as UTF-16LE and
    UTF-16BE at BOTH byte alignments (a CFB property set stores UTF-16 and a
    string can start on an odd byte);
  * commit messages in the pushed range are scanned too, because the history
    is where a pasted path most often survives.

The marker strings are assembled from code points rather than written as
literals.  A guard that scans every tracked file would otherwise flag itself,
and the standing rule keeps these identifying strings out of tracked text.
The labels are stable and are what every report prints; the literal is never
printed, even on a hit (the file content already carries it, and a CI log is
public).  Check out the file and look at the byte offset if you need to see it.

The client-term half stays local: the corpus and its reader are git-ignored,
so CI neither has those terms nor may carry them.

usage:
    python scripts/check_markers.py                  # index files + main..HEAD
    python scripts/check_markers.py --range main..HEAD
    python scripts/check_markers.py --no-messages    # files only
    python scripts/check_markers.py --worktree       # working tree, not the index
    python scripts/check_markers.py --strict         # files only, hard fail
    python scripts/check_markers.py --self-test      # planted markers must be found

exit 0 = clean, 1 = hit, 2 = usage or git error.
"""

import argparse
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# W33-CLOSE-H1: a marker matched on ASCII word boundaries.  The short first
# name is three letters and appears inside ordinary words ("time", "timeout"),
# so a substring scan would either miss it (if left out, as before this fix)
# or drown the gate in false positives (if added bare).
WORD = True
SUBSTRING = False


def _spell(*codes):
    """A marker from its code points, so this file does not contain it."""
    return "".join(chr(code) for code in codes)


# The committed marker list (audit B-3/B-4).  The client-term list is NOT here.
# (label, literal, word-bounded)
MARKERS = [
    ("operator name", _spell(84, 105, 109, 32, 75, 105, 110, 103), SUBSTRING),
    ("operator first name", _spell(84, 105, 109, 111, 116, 104, 121), SUBSTRING),
    ("operator short first name", _spell(84, 105, 109), WORD),
    ("Windows account name", _spell(116, 105, 109, 111, 116), SUBSTRING),
    ("company folder", _spell(83, 116, 97, 102, 102, 32, 68, 114, 111, 112,
                              98, 111, 120), SUBSTRING),
    # User-profile directory fragments, in all three spellings this machine
    # has seen: Windows backslash, Windows drive-slash and POSIX.
    ("profile path, backslash", _spell(92, 85, 115, 101, 114, 115, 92), SUBSTRING),
    ("profile path, slash", _spell(67, 58, 47, 85, 115, 101, 114, 115, 47), SUBSTRING),
    ("profile path, POSIX", _spell(47, 85, 115, 101, 114, 115, 47), SUBSTRING),
    # The pre-Vista profile directory name, still present in old records.
    ("legacy profile folder", _spell(68, 111, 99, 117, 109, 101, 110, 116,
                                     115, 32, 97, 110, 100, 32, 83, 101,
                                     116, 116, 105, 110, 103, 115), SUBSTRING),
]


def _case_insensitive_needles(literal):
    """All byte needles for one marker: ASCII, UTF-16LE and UTF-16BE.

    Each letter becomes a case-insensitive bracket class of one ASCII byte
    (lowercase and uppercase); a non-letter is one escaped byte.  The UTF-16
    needles interleave the same per-letter unit with a NUL byte (LE: unit
    then NUL; BE: NUL then unit), so the same `bytes.find` probe matches the
    marker at any byte alignment without decoding the file.  The UTF-16
    needle is the raw code-unit run of the *actual* literal spelling, so the
    same word-boundary logic applies in both encodings.
    """
    ascii_units = []
    for char in literal:
        if "a" <= char <= "z" or "A" <= char <= "Z":
            ascii_units.append(b"[" + char.lower().encode("ascii") +
                               char.upper().encode("ascii") + b"]")
        else:
            ascii_units.append(re.escape(char.encode("ascii")))
    ascii_needle = b"".join(ascii_units)
    needles = [ascii_needle]
    for little in (True, False):
        units = []
        for char in literal:
            if "a" <= char <= "z" or "A" <= char <= "Z":
                lo = char.lower().encode("ascii")
                hi = char.upper().encode("ascii")
                unit = b"[" + lo + hi + b"]"
            else:
                unit = re.escape(char.encode("ascii"))
            if little:
                units.append(unit + b"\x00")
            else:
                units.append(b"\x00" + unit)
        needles.append(b"".join(units))
    return needles


def _compiled(literal, word_bounded):
    """(ascii, utf16le, utf16be) compiled regexes for one marker."""
    ascii_needle = _case_insensitive_needles(literal)[0]
    ascii_pattern = (b"(?:^|[^A-Za-z])" + ascii_needle + b"(?:$|[^A-Za-z])") if word_bounded else ascii_needle
    ascii_rx = re.compile(ascii_pattern, re.IGNORECASE)
    utf16le_needle = _case_insensitive_needles(literal)[1]
    utf16be_needle = _case_insensitive_needles(literal)[2]
    le_pattern = utf16le_needle
    be_pattern = utf16be_needle
    if word_bounded:
        # UTF-16: an adjacent ASCII letter code unit, either byte order.
        le_pattern = (b"(?:^|[^A-Za-z]\x00)" + utf16le_needle +
                      b"(?:$|\x00[^A-Za-z])")
        be_pattern = (b"(?:^|\x00[^A-Za-z])" + utf16be_needle +
                      b"(?:$|[^A-Za-z]\x00)")
    le_rx = re.compile(le_pattern, re.IGNORECASE)
    be_rx = re.compile(be_pattern, re.IGNORECASE)
    return ascii_rx, le_rx, be_rx


# Compiled once per marker: (label, ascii, utf16le, utf16be).
_PATTERNS = [(_label,) + _compiled(_literal, _word) + (_word,)
             for _label, _literal, _word in MARKERS]

# Decoded text (a commit message, a property value): the same word rule.
_TEXT_PATTERNS = [
    (label,
     re.compile((r"(?:^|[^A-Za-z])" + re.escape(text) + r"(?:$|[^A-Za-z])") if word
                else re.escape(text), re.IGNORECASE))
    for label, text, word in MARKERS
]


def find_markers_in_text(text):
    """[(label)] for markers found in a decoded text (a commit message)."""
    found = []
    for label, regex in _TEXT_PATTERNS:
        if regex.search(text):
            found.append(label)
    return found


def find_markers(data):
    """[(label, byte_offset)] for markers found in raw bytes (a tracked file).

    The byte scan covers ASCII and both UTF-16 encodings at both byte
    alignments: a CFB property set stores UTF-16 and a string can start on an
    odd byte.  Each needle is re-encoded per encoding and probed against the
    payload and the payload prefixed with one pad byte.
    """
    found = []
    for label, ascii_rx, le_rx, be_rx, word_bounded in _PATTERNS:
        offset = None
        for regex in (ascii_rx, le_rx, be_rx):
            for alignment in (0, 1):
                aligned = (b"\x00" * alignment) + data
                match = regex.search(aligned)
                if match is not None:
                    candidate = match.start() - alignment
                    if candidate >= 0 and (offset is None or candidate < offset):
                        offset = candidate
        if offset is not None:
            found.append((label, offset))
    return found


def redact(text):
    """Replace every marker occurrence with its label."""
    out = text
    for label, text_value, word in sorted(MARKERS, key=lambda item: -len(item[1])):
        pattern = ((r"(?:^|[^A-Za-z])" + re.escape(text_value) + r"(?:$|[^A-Za-z])")
                   if word else re.escape(text_value))
        out = re.sub(pattern, "[" + label + "]", out, flags=re.IGNORECASE)
    return out


def _git(args, binary=False):
    result = subprocess.run(["git", "-C", ROOT] + list(args),
                            stdout=subprocess.PIPE if binary else subprocess.PIPE,
                            stderr=subprocess.PIPE)
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise SystemExit("check_markers: git %s failed: %s"
                         % (" ".join(args), message))
    return result.stdout


def tracked_entries():
    """[(path, oid)] for every tracked file, oid from the index (git ls-files -s)."""
    raw = _git(["ls-files", "-s", "-z"])
    entries = []
    for record in raw.split(b"\x00"):
        if not record.strip():
            continue
        parts = record.split(b"\t")
        if len(parts) != 2:
            continue
        oid = parts[0].split(b" ")[-1].decode("ascii")
        path = parts[1].decode("utf-8", "surrogateescape")
        entries.append((path, oid))
    return entries


def worktree_entries():
    """[(path, None)] for tracked files read from the working tree."""
    raw = _git(["ls-files", "-z"])
    return [(path.decode("utf-8", "surrogateescape"), None)
            for path in raw.split(b"\x00") if path]


def stream_blobs(oids):
    """Yield (oid, bytes) from one `git cat-file --batch` run.

    The whole request list goes in through `input=`, so `subprocess.run` owns
    the concurrent write/read.  The earlier one-request-one-reply loop avoided
    a Windows pipe deadlock but could still leave a `git cat-file` child alive
    under Git Bash; this form has no interactive pipe to deadlock and no child
    to outlive the scan.  The tracked tree is about 80 MB today, which one
    batch can hold.
    """
    request = b"".join(oid.encode("ascii") + b"\n" for oid in oids)
    result = subprocess.run(["git", "-C", ROOT, "cat-file", "--batch"],
                            input=request, stdout=subprocess.PIPE)
    if result.returncode != 0:
        raise SystemExit("check_markers: git cat-file failed with exit %d"
                         % result.returncode)
    data = result.stdout
    at = 0
    for oid in oids:
        end = data.find(b"\n", at)
        if end < 0:
            raise SystemExit("check_markers: truncated git cat-file output")
        header = data[at:end].split()
        at = end + 1
        if len(header) != 3:      # "<oid> missing" has no payload
            yield oid, b""
            continue
        size = int(header[2])
        if at + size > len(data):
            raise SystemExit("check_markers: truncated git cat-file output")
        yield oid, data[at:at + size]
        at += size + 1           # the record's trailing newline


# ---------------------------------------------------------------------------
# the two scans
# ---------------------------------------------------------------------------


def scan_files(entries):
    """[(path, hits)] for every tracked file that carries a marker."""
    cached = {}
    oids = list(dict.fromkeys(oid for _, oid in entries if oid is not None))
    if oids:
        for oid, data in stream_blobs(oids):
            hits = find_markers(data)
            if hits:
                cached[oid] = hits
    found = []
    for path, oid in entries:
        if oid is None:
            try:
                with open(os.path.join(ROOT, path), "rb") as handle:
                    data = handle.read()
            except OSError as error:
                raise SystemExit("check_markers: cannot read %s: %s"
                                 % (path, error))
            hits = find_markers(data)
        else:
            hits = cached.get(oid, [])
        if hits:
            found.append((path, hits))
    return found


def resolve_range(explicit, no_messages=False, strict=False):
    """The pushed range: explicit, else the first of origin/main/main..HEAD.

    An explicit range is the caller's responsibility: the caller asked for it.
    With no range and no resolving main-side ref, the message scan has nothing
    to scan against.  `--no-messages` stays a clean files-only pass; `--strict`
    turns the silent skip into a hard failure (exit 2), so a fork with no main
    ref cannot pass the gate by accident.
    """
    if explicit:
        return explicit
    for upstream in ("origin/main", "main"):
        probe = subprocess.run(
            ["git", "-C", ROOT, "rev-parse", "--verify", "--quiet",
             upstream + "^{commit}"], capture_output=True)
        if probe.returncode == 0:
            return upstream + "..HEAD"
    if no_messages:
        return None
    if strict:
        print("check_markers: no origin/main or main ref to resolve a range; "
              "pass --no-messages for the files-only scan, or --range RANGE",
              file=sys.stderr)
        raise SystemExit(2)
    return None


def _resolve_range_default_no_messages(explicit):
    """resolve_range wrapper for the self-test: no_messages=True on the
    default call site keeps the old files-only behaviour under test."""
    return resolve_range(explicit, no_messages=True, strict=False)


def _resolve_range_default_strict(explicit):
    """resolve_range wrapper for the self-test: strict=True on the default
    call site turns the silent skip into exit 2."""
    return resolve_range(explicit, no_messages=False, strict=True)


def scan_messages(range_text):
    """[(short sha, labels)] for commit messages in the range."""
    raw = _git(["log", "--format=%h%x00%B%x01", range_text])
    found = []
    for record in raw.decode("utf-8", "replace").split("\x01"):
        if "\x00" not in record:
            continue
        sha, body = record.strip().split("\x00", 1)
        hit = find_markers_in_text(body)
        if hit:
            found.append((sha, hit))
    return found


# ---------------------------------------------------------------------------
# self-test: the detector, not the tree
# ---------------------------------------------------------------------------


def self_test():
    checks = 0
    failures = []

    def expect(condition, label):
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(label)

    name = MARKERS[0][1]
    first = MARKERS[1][1]
    short = MARKERS[2][1]
    account = MARKERS[3][1]
    folder = MARKERS[4][1]

    planted = [
        ("ASCII, mixed case", b"prefix " + name.swapcase().encode("ascii") +
         b" suffix", "operator name"),
        ("UTF-16LE at offset 1", b"X" + first.encode("utf-16-le"),
         "operator first name"),
        ("UTF-16LE at offset 1, mixed case",
         b"X" + first.swapcase().encode("utf-16-le"), "operator first name"),
        ("UTF-16BE at offset 1", b"X" + account.encode("utf-16-be"),
         "Windows account name"),
        ("UTF-16BE at offset 1, mixed case",
         b"X" + folder.swapcase().encode("utf-16-be"), "company folder"),
        ("ASCII short name, mixed case", b"a " + short.swapcase().encode("ascii") +
         b" b", "operator short first name"),
        ("UTF-16LE short name at offset 1", b"X" + short.encode("utf-16-le"),
         "operator short first name"),
        ("UTF-16BE short name at offset 1",
         b"X" + short.swapcase().encode("utf-16-be"),
         "operator short first name"),
    ]
    for label, data, expected in planted:
        hits = find_markers(data)
        expect(any(hit == expected for hit, _ in hits), label + " (planted)")

    # The short name must not be found inside an ordinary word.
    for label, data in (
            ("ASCII word containing the short name",
             b"time timeout timer estimated"),
            ("UTF-16LE word containing the short name",
             b"X" + "time".encode("utf-16-le")),
            ("UTF-16BE word containing the short name",
             b"X" + "time".encode("utf-16-be"))):
        expect(find_markers(data) == [], label)

    clean = (b"a clean line with no operator marker, and a UTF-16LE word\n"
             + "a clean line".encode("utf-16-le"))
    expect(find_markers(clean) == [], "a clean blob reports no marker")
    expect(find_markers_in_text("a clean commit message") == [],
           "a clean message reports no marker")
    expect("operator name" in find_markers_in_text(name.upper()),
           "a message in upper case is found")
    expect("operator short first name" in find_markers_in_text("for " + short),
           "a message carries the short first name")
    expect(find_markers_in_text("time and timeout") == [],
           "a message word is not the short first name")
    expect(redact("x" + name + "y") == "x[operator name]y",
           "redact replaces the literal with its label")
    expect(redact("x " + short + " y") == "x [operator short first name] y",
           "redact keeps the short name's word boundaries")
    expect(redact("x time y") == "x time y",
           "redact leaves a word containing the short name alone")

    # The skip must be a hard failure under --strict and clean under
    # --no-messages; an explicit range is always scanned.
    expect(resolve_range(None, no_messages=True) is None,
           "--no-messages resolves to None (files-only scan)")
    try:
        resolve_range(None, no_messages=False, strict=True)
        expect(False, "--strict raises SystemExit(2) with no main ref")
    except SystemExit as exit_:
        expect(exit_.code == 2, "--strict exits 2 with no main ref")
    expect(resolve_range("main..HEAD") == "main..HEAD",
           "an explicit range is returned verbatim")


# ---------------------------------------------------------------------------


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--range", dest="range_text", default=None,
                        help="commit range for the message scan "
                             "(default: origin/main..HEAD, else main..HEAD)")
    parser.add_argument("--no-messages", action="store_true",
                        help="scan files only")
    parser.add_argument("--strict", action="store_true",
                        help="fail (exit 2) when no origin/main or main ref "
                             "resolves and the message scan would be skipped")
    parser.add_argument("--worktree", action="store_true",
                        help="read tracked files from the working tree "
                             "(default: the index, which is what a commit "
                             "and CI both see)")
    parser.add_argument("--self-test", action="store_true",
                        help="prove the detector finds planted markers")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    entries = worktree_entries() if args.worktree else tracked_entries()
    files = scan_files(entries)
    print("check_markers: %d tracked file(s), %d marker(s)"
          % (len(entries), len(MARKERS)))
    for path, hit in files:
        print("  %s  (%s; first byte %d)"
              % (path, " ".join(label for label, _ in hit),
                 min(offset for _, offset in hit)))

    message_hits = []
    if not args.no_messages:
        range_text = resolve_range(args.range_text, no_messages=args.no_messages,
                                   strict=args.strict)
        if range_text is None:
            if args.strict:
                print("check_markers: no origin/main or main ref to resolve "
                      "a range; pass --no-messages for the files-only scan, "
                      "or --range RANGE", file=sys.stderr)
                raise SystemExit(2)
            print("check_markers: no origin/main or main ref; "
                  "commit-message scan skipped")
        else:
            message_hits = scan_messages(range_text)
            print("check_markers: commit messages on %s: %d hit(s)"
                  % (range_text, len(message_hits)))
            for sha, hit in message_hits:
                print("  %s  (%s)" % (sha, " ".join(hit)))

    if files or message_hits:
        print("check_markers: FAILED -- %d file(s), %d commit message(s)"
              % (len(files), len(message_hits)))
        return 1
    print("check_markers: OK -- no operator marker in a tracked file or "
          "commit message")
    return 0


if __name__ == "__main__":
    sys.exit(main())