"""letter_send — building the body of `tabc send` when a letter format is involved.

`choose_body` decides what `send` puts in the body: the given text unchanged, a v1
letter made from text (--plain) or from text and files (--file), or the verbatim
bytes of a letter file (--letter-file). Every refusal is a SendBodyError whose
message is one line; the caller prints it and exits 1. Nothing is sent from here.
"""

import hashlib
import json
import mimetypes
import os
import stat

from . import letter

DEFAULT_MIME = "application/octet-stream"
IMAGE_TYPE, FILE_TYPE = letter.ATTACHMENT_TYPES


class SendBodyError(Exception):
    """A body that must not be sent; the message is the one line shown to the user."""


def refuse_reserved(text: str) -> None:
    """Raises SendBodyError when plain text would be read as a tabc letter.

    Text whose top-level `format` starts with "tabc.letter." (valid or not) is
    reserved: --plain sends it as text and --letter-file sends it as a letter.
    """
    kind = letter.classify(letter.body_bytes(text))
    if kind != letter.KIND_PLAIN:
        raise SendBodyError(
            f"this text reads as a tabc letter ({kind}): use --letter-file to send it as a "
            "letter, or --plain to send it as text"
        )


def _read_letter_file(path: str) -> bytes:
    """Bytes of the file, no newline conversion; at most MAX_BODY_BYTES + 1 are read."""
    try:
        with open(path, "rb") as f:
            return f.read(letter.MAX_BODY_BYTES + 1)
    except OSError as e:
        raise SendBodyError(f"cannot read {path}: {e.strerror}") from None


def letter_file_body(path: str) -> str:
    """The body string of a --letter-file: its exact bytes, once they pass `letter.parse`
    and `letter.check`. Raises SendBodyError with the first problem otherwise."""
    raw = _read_letter_file(path)
    try:
        obj = letter.parse(raw)
    except letter.LetterError as e:
        raise SendBodyError(f"{path}: {e}") from None
    problem = letter.check(obj)
    if problem:
        raise SendBodyError(f"{path}: {problem}")
    return raw.decode("utf-8")


def _mime_of(name: str) -> str:
    guessed = mimetypes.guess_type(name, strict=False)[0]
    return guessed if guessed and letter.MIME_RE.fullmatch(guessed) else DEFAULT_MIME


def _attachment(path: str) -> dict:
    """The attachment record of one file: type, mime, name, sha256, bytes and real path
    (absolute, with every link on the way resolved).

    Raises SendBodyError when the file cannot be read, is not a regular file, or is over
    letter.MAX_ATTACHMENT_BYTES.
    """
    if path.endswith("/"):
        raise SendBodyError(f"{path}: not a regular file")
    absolute = os.path.realpath(path)
    try:
        fd = os.open(absolute, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        raise SendBodyError(f"cannot read {path}: {e.strerror}") from None
    digest, size = hashlib.sha256(), 0
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SendBodyError(f"{path}: not a regular file")
        too_large = SendBodyError(f"{path}: larger than {letter.MAX_ATTACHMENT_BYTES} bytes")
        if info.st_size > letter.MAX_ATTACHMENT_BYTES:
            raise too_large
        while True:
            chunk = os.read(fd, letter.READ_CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            if size > letter.MAX_ATTACHMENT_BYTES:
                raise too_large
            digest.update(chunk)
    except OSError as e:
        raise SendBodyError(f"cannot read {path}: {e.strerror}") from None
    finally:
        os.close(fd)
    name = os.path.basename(absolute)
    mime = _mime_of(name)
    return {
        "type": IMAGE_TYPE if mime.startswith("image/") else FILE_TYPE,
        "mime": mime,
        "name": name,
        "sha256": digest.hexdigest(),
        "bytes": size,
        "path": absolute,
    }


def build_letter(text, files=()) -> str:
    """A v1 letter body: `format`, `text`, and `attachments` when files are given.

    The serialized UTF-8 bytes must pass `letter.judge` as v1 and be at most
    letter.MAX_BODY_BYTES; otherwise SendBodyError with the first problem.
    """
    if not text:
        raise SendBodyError("a letter needs text: give --body or --body-file")
    if len(files) > letter.MAX_ATTACHMENTS:
        raise SendBodyError(f"at most {letter.MAX_ATTACHMENTS} files per letter")
    obj = {"format": letter.FORMAT_V1, "text": text}
    if files:
        obj["attachments"] = [_attachment(p) for p in files]
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    try:
        raw = body.encode("utf-8")
    except UnicodeEncodeError:
        raise SendBodyError("the text is not valid UTF-8") from None
    if len(raw) > letter.MAX_BODY_BYTES:
        raise SendBodyError(
            f"the letter is {len(raw)} bytes; the limit is {letter.MAX_BODY_BYTES}"
        )
    verdict = letter.judge(raw)
    if verdict.kind != letter.KIND_V1:
        raise SendBodyError(f"the letter would not be valid: {verdict.error or verdict.kind}")
    return body


def choose_body(text, files=(), letter_file=None, plain=False):
    """The body string `send` puts on the wire, or SendBodyError.

    letter_file: that file's bytes verbatim (text, files and plain must be absent).
    files: a v1 letter with text and attachments.   plain: a v1 letter with text only.
    Otherwise `text` unchanged, after `refuse_reserved`. None stays None.
    """
    if letter_file is not None:
        if text is not None or files or plain:
            raise SendBodyError(
                "--letter-file is sent as it is: do not combine it with --body, --body-file, --file or --plain"
            )
        return letter_file_body(letter_file)
    if files or plain:
        return build_letter(text, files)
    if text is not None:
        refuse_reserved(text)
    return text
