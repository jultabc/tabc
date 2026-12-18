"""letter_file — copying one letter attachment to a folder after checking it (`tabc file get`).

`fetch` copies the local file an attachment names, if and only if every check passes:
the path lies under one of the allowed folders, no folder or file on the way is a
link, the file is a regular file with one link and the size and sha256 the letter
states, and the output folder is not a state or ledger folder. The copy is written
to a temporary file in the output folder and published with a hard link, so an
existing file of the same name is never replaced.

Files are opened one path component at a time with O_NOFOLLOW from a directory
descriptor; a path is never checked and then opened again by name.

Refusals: FetchRefused (this attachment is not fetched; exit 1) and FetchSetup (the
folder settings cannot be used; exit 2). The copy is a local file: the letter does not
prove it came from the sender's machine.
"""

import errno
import hashlib
import os
import secrets
import stat
from typing import NamedTuple, Optional

from . import letter

TEMP_PREFIX = ".tabc-part-"
TEMP_FILE_MODE = 0o600  # permission bits of the copy
TEMP_NAME_RANDOM_BYTES = 8  # random bytes in the temporary file name, written as hex
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class FetchRefused(Exception):
    """This attachment is not fetched; the message is the reason."""


# stat errors that mean "this path does not exist"; any other error means it could not be checked.
_MISSING_ERRNOS = (errno.ENOENT, errno.ENOTDIR)
# link errors that mean the file system has no hard links
_NO_LINK_ERRNOS = (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV)


class Fetched(NamedTuple):
    """A copy that was made: its path, and why a temporary file is left beside it (None when none is)."""

    path: str
    left: Optional[str]


class FetchSetup(Exception):
    """An allowed folder or the output folder cannot be used; the message says which."""


def _why(e: OSError) -> str:
    if e.errno in (errno.ELOOP, errno.ENOTDIR):
        return "a link, or not a folder, on the way"
    if e.errno == errno.ENOENT:
        return "not found"
    if e.errno in (errno.EACCES, errno.EPERM):
        return "cannot read"
    return e.strerror or "cannot read"


def _components(path: str):
    return [c for c in path.split("/") if c]


def _open_dir(path: str):
    """Opens an absolute folder path from "/" one component at a time with O_NOFOLLOW.

    Returns (descriptor of the folder, [(st_dev, st_ino) of "/" and of every component,
    the folder itself last]). Raises OSError if any component is a link or cannot be opened.
    """
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    chain = []
    try:
        info = os.fstat(fd)
        chain.append((info.st_dev, info.st_ino))
        for name in _components(path):
            nxt = os.open(name, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
            info = os.fstat(fd)
            chain.append((info.st_dev, info.st_ino))
    except OSError:
        os.close(fd)
        raise
    return fd, chain


def _identity_chain(real: str):
    """([(st_dev, st_ino) of "/" and of each existing component of `real`], whether the
    whole path exists). A component that does not exist ends the chain; any other stat
    error is raised as OSError."""
    chain, current = [], "/"
    try:
        info = os.stat(current)
        chain.append((info.st_dev, info.st_ino))
        for name in _components(real):
            current = os.path.join(current, name)
            info = os.stat(current)
            chain.append((info.st_dev, info.st_ino))
    except OSError as e:
        if e.errno not in _MISSING_ERRNOS:
            raise
        return chain, False
    return chain, True


def forbidden_dirs():
    """Real paths of the folders no attachment may be read from or written to: the state
    folder and the folders holding the main ledger, the doorbell ledger and the codex
    receipts."""
    from . import bus, codex_round, doorbell_poll, paths

    state = os.path.dirname(paths.config_path())
    files = (
        bus.DB_PATH,
        doorbell_poll.LEDGER_DB,
        os.path.join(state, codex_round.RECEIPT_DB_NAME),
    )
    folders = [state] + [os.path.dirname(os.path.abspath(f)) for f in files]
    return sorted({os.path.realpath(f) for f in folders})


def _open_checked(path: str, forbidden, label: str, must_exist=True):
    """Opens `path` once and returns (descriptor, chain), or None when it is missing and
    must_exist is false. Raises FetchSetup when it has a link on the way, cannot be
    opened, by file identity is, contains or lies inside a forbidden folder, or a
    forbidden folder cannot be checked for a reason other than not existing.

    The caller keeps using the returned descriptor; the folder is never opened by name again.
    """
    try:
        fd, chain = _open_dir(path)
    except OSError as e:
        if e.errno == errno.ENOENT and not must_exist:
            return None
        real = os.path.realpath(path)
        hint = f" (real path: {real})" if real != path else ""
        raise FetchSetup(f"{label} {path}: {_why(e)}{hint}") from None
    for bad in forbidden:
        try:
            bad_chain, exists = _identity_chain(bad)
        except OSError as e:
            os.close(fd)
            raise FetchSetup(f"{label} {path}: cannot check tabc state folder {bad}: {_why(e)}") from None
        if (exists and bad_chain[-1] in chain) or chain[-1] in bad_chain:
            os.close(fd)
            raise FetchSetup(f"{label} {path}: it holds or lies inside tabc state ({bad})")
    return fd, chain


def _allowed_dir_for(path: str, allowed):
    """The longest allowed folder that contains `path`, or None."""
    best = None
    for d in allowed:
        prefix = d.rstrip("/") + "/"
        if path.startswith(prefix) and (best is None or len(d) > len(best)):
            best = d
    return best


def _read_source(att, directory, rel, before_open):
    """Bytes of the file at `rel` under the open folder `directory`, checked against the
    letter's size and sha256. Raises FetchRefused."""
    parent = os.dup(directory)
    try:
        for name in rel[:-1]:
            try:
                nxt = os.open(name, _DIR_FLAGS, dir_fd=parent)
            except OSError as e:
                raise FetchRefused(_why(e)) from None
            os.close(parent)
            parent = nxt
        if before_open:
            before_open()
        try:
            fd = os.open(
                rel[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
        except OSError as e:
            raise FetchRefused(_why(e)) from None
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FetchRefused("not a regular file")
        if info.st_nlink != 1:
            raise FetchRefused("file has more than one hard link")
        want = int(att["bytes"])
        if info.st_size != want:
            raise FetchRefused("size differs from the letter")
        data, digest = bytearray(), hashlib.sha256()
        while len(data) <= want:
            chunk = os.read(fd, min(letter.READ_CHUNK_BYTES, want + 1 - len(data)))
            if not chunk:
                break
            data += chunk
            digest.update(chunk)
        if len(data) != want:
            raise FetchRefused("size differs from the letter")
        if digest.hexdigest() != att["sha256"]:
            raise FetchRefused("sha256 differs from the letter")
        return bytes(data)
    except OSError as e:
        raise FetchRefused(f"cannot read ({_why(e)})") from None
    finally:
        os.close(fd)


def _publish(out_fd, name, data, before_publish, link):
    """Writes `data` to a temporary file in the open folder `out_fd` and hard-links it
    to `name`, then removes the temporary file. Returns None, or the reason the temporary
    file is still there when only its removal failed after `name` was made. Raises
    FetchRefused when `name` was not made; the reason a temporary file could not be removed
    is then added to that reason."""
    temp = TEMP_PREFIX + secrets.token_hex(TEMP_NAME_RANDOM_BYTES)
    try:
        fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            TEMP_FILE_MODE,
            dir_fd=out_fd,
        )
    except OSError as e:
        raise FetchRefused(f"cannot write in the output folder ({_why(e)})") from None
    first = None
    published = False
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        if before_publish:
            before_publish()
        try:
            link(temp, name, src_dir_fd=out_fd, dst_dir_fd=out_fd, follow_symlinks=False)
        except FileExistsError:
            raise FetchRefused(f"{name} already exists in the output folder") from None
        except NotImplementedError as e:
            raise FetchRefused(f"this file system cannot publish a copy without replacing ({e})") from None
        except OSError as e:
            if e.errno not in _NO_LINK_ERRNOS:
                raise
            raise FetchRefused(
                f"this file system cannot publish a copy without replacing ({_why(e)})"
            ) from None
        published = True
    except FetchRefused as e:
        first = e
        raise
    except OSError as e:
        first = FetchRefused(f"cannot write the copy ({_why(e)})")
        raise first from None
    finally:
        try:
            os.unlink(temp, dir_fd=out_fd)
        except FileNotFoundError:
            pass
        except OSError as e:
            left = f"could not remove the temporary file {temp} ({_why(e)})"
            if not published:
                raise FetchRefused(f"{first}; {left}" if first else left) from None
            return left
    return None


def fetch(att, allowed_dirs, out_dir, forbidden=None, before_open=None, before_publish=None,
          link=os.link, after_check=None):
    """Copies the file `att` (a checked v1 attachment) into `out_dir`; returns a Fetched.

    allowed_dirs: absolute folder paths from the settings; out_dir: the output folder.
    forbidden: folders to refuse (default `forbidden_dirs()`), compared by file identity.
    Each allowed folder and the output folder is opened once; the source is read from the
    held allowed-folder descriptor and the copy is written through the held output descriptor.
    after_check, before_open, before_publish and link replace or follow the steps they name,
    so a test can change the file system between two steps or make publishing fail.
    Raises FetchSetup for a folder that cannot be used and FetchRefused for this attachment.
    """
    if not allowed_dirs:
        raise FetchSetup("no allowed folder is set")
    forbidden = forbidden_dirs() if forbidden is None else forbidden
    held = {}
    out_fd = None
    try:
        for d in allowed_dirs:
            opened = _open_checked(d, forbidden, "allowed folder", must_exist=False)
            if opened and d in held:
                os.close(opened[0])
            elif opened:
                held[d] = opened[0]
        out_dir = os.path.abspath(out_dir)
        out_fd = _open_checked(out_dir, forbidden, "output folder")[0]
        if int(att["bytes"]) > letter.MAX_ATTACHMENT_BYTES:
            raise FetchRefused(f"larger than {letter.MAX_ATTACHMENT_BYTES} bytes")
        root = _allowed_dir_for(att["path"], allowed_dirs)
        if root is None:
            raise FetchRefused("path is outside the allowed folders")
        if root not in held:
            raise FetchSetup(f"allowed folder {root}: not found")
        if after_check:
            after_check()
        rel = _components(att["path"][len(root.rstrip("/")) :])
        if not rel or att["path"].endswith("/"):
            raise FetchRefused("path does not name a file")
        data = _read_source(att, held[root], rel, before_open)
        left = _publish(out_fd, att["name"], data, before_publish, link)
    finally:
        for fd in list(held.values()) + ([out_fd] if out_fd is not None else []):
            os.close(fd)
    return Fetched(os.path.join(out_dir, att["name"]), left)
