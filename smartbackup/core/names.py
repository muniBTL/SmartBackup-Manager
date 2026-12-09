"""File names that work on Mac, Windows and exFAT drives.

macOS allows characters in file names that exFAT and Windows reject (: * ? " < > | \\, control
characters, and a trailing space or dot). On the backup drive each such character is replaced by a
Unicode private-use look-alike, the same mapping ("SFM") that macOS and Windows use for SMB file
sharing. The manifest always keeps the original name, so restore can put it back exactly.
"""
from __future__ import annotations

import re
import sys

_TO_DRIVE = {chr(c): chr(0xF000 + c) for c in range(0x01, 0x20)}
_TO_DRIVE.update({'"': "", "*": "", ":": "", "<": "", ">": "",
                  "?": "", "\\": "", "|": ""})
_TRAILING = {" ": "", ".": ""}
_FROM_DRIVE = {v: k for k, v in {**_TO_DRIVE, **_TRAILING}.items()}


def encode_name(name: str) -> str:
    """One path component, as stored on the drive."""
    if name in (".", ".."):
        return name
    out = "".join(_TO_DRIVE.get(ch, ch) for ch in name)
    if out and out[-1] in _TRAILING:
        out = out[:-1] + _TRAILING[out[-1]]
    return out


def decode_name(name: str) -> str:
    return "".join(_FROM_DRIVE.get(ch, ch) for ch in name)


def encode_path(rel_path: str) -> str:
    """A "/"-separated relative path, as stored on the drive."""
    return "/".join(encode_name(p) for p in rel_path.split("/")) if rel_path else rel_path


def decode_path(rel_path: str) -> str:
    return "/".join(decode_name(p) for p in rel_path.split("/")) if rel_path else rel_path


def needs_encoding(rel_path: str) -> bool:
    return encode_path(rel_path) != rel_path


def local_path(rel_path: str) -> str:
    """The name to use when restoring onto this computer: the original name, unless this
    computer cannot store it (Windows), in which case the drive's look-alike name."""
    return encode_path(rel_path) if sys.platform == "win32" else rel_path


_UNSAFE_COMPUTER = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def sanitize_computer_name(name: str) -> str:
    """A computer name usable as a folder name on every system, e.g. "Muni's MacBook Pro"."""
    cleaned = _UNSAFE_COMPUTER.sub("-", name or "").strip().rstrip(". ")
    return cleaned[:64] or "Computer"
