"""Run id, run directory and logger setup.

Each invocation gets a short random run id and a private run directory that
holds the log file (and, later, other run artifacts). Records are redacted by
:class:`SensitiveLogFilter` before they reach any handler, so credentials do
not end up in the console or in the log file.
"""

import logging
import os
import re
import secrets
import string
import sys
import tempfile
from pathlib import Path
from typing import Optional

from cephforge.core.exceptions import LoggerInitializationError, ValidationError

LOGGER_NAME = "cephforge"
LOG_FILE_NAME = "cephforge.log"
RUN_DIR_PREFIX = "cephforge-run-"
RUN_ID_LENGTH = 6
LOG_FORMAT = (
    "%(asctime)s - %(name)s - %(module)s:%(lineno)d - %(levelname)s - %(message)s"
)
LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}

_RUN_ID_ALPHABET = string.ascii_uppercase + string.digits
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9]{1,32}$")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    re.DOTALL,
)
_SENSITIVE_WORDS = (
    "access-key",
    "access_key",
    "api-key",
    "api_key",
    "apikey",
    "keyring",
    "passphrase",
    "password",
    "passwd",
    "secret",
    "token",
)
_SENSITIVE_RE = re.compile(
    r"("
    + "|".join(_SENSITIVE_WORDS)
    + r")(\"|')?(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}][^,;}\r\n]*)",
    re.IGNORECASE,
)
_MASK = "<masked>"


def generate_run_id(length: int = RUN_ID_LENGTH) -> str:
    """Return a random run id of upper-case letters and digits.

    Args:
        length: Number of characters; must be a positive integer.

    Raises:
        ValidationError: If length is not a positive integer.
    """
    if not isinstance(length, int) or length < 1:
        raise ValidationError("Run id length must be a positive integer")
    return "".join(secrets.choice(_RUN_ID_ALPHABET) for _ in range(length))


def create_run_dir(run_id: str, log_dir: Optional[str] = None) -> Path:
    """Create (if needed) and return the directory for this run's logs.

    The directory is created with mode 0700 because logs may describe the
    environment under test. When ``log_dir`` is given it is used as is
    (relative paths are resolved against the current directory); otherwise
    ``<tmp>/cephforge-run-<run_id>`` is used.

    Raises:
        ValidationError: If run_id or log_dir is malformed.
        LoggerInitializationError: If the directory cannot be created.
    """
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise ValidationError("Run id must be 1-32 alphanumeric characters")

    if log_dir:
        if "\0" in log_dir:
            raise ValidationError("Log directory contains an invalid character")
        run_dir = Path(log_dir).expanduser()
        if not run_dir.is_absolute():
            run_dir = Path.cwd() / run_dir
    else:
        run_dir = Path(tempfile.gettempdir()) / f"{RUN_DIR_PREFIX}{run_id}"

    try:
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_dir.chmod(0o700)
    except OSError as exc:
        raise LoggerInitializationError("Unable to create the log directory") from exc
    return run_dir


def redact(text: str) -> str:
    """Mask private key blocks and values that follow sensitive key names.

    A quoted value is masked up to its closing quote. An unquoted value may
    contain spaces, so it is masked up to the next ``,``, ``;``, ``}`` or end
    of line; text after the secret on the same line can be masked too, which
    is preferred over leaking part of a secret.
    """
    text = _PRIVATE_KEY_RE.sub(_MASK, text)
    return _SENSITIVE_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2) or ''}{m.group(3)}{_MASK}", text
    )


class SensitiveLogFilter(logging.Filter):
    """Redact sensitive values from messages and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Render the record, mask sensitive data and always keep the record."""
        record.msg = redact(record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


def _parse_level(log_level: str) -> int:
    """Map a level name (case-insensitive) to a logging level."""
    try:
        return LOG_LEVELS[str(log_level).lower()]
    except KeyError:
        raise ValidationError(
            f"Log level must be one of: {', '.join(LOG_LEVELS)}"
        ) from None


def setup_logger(
    run_dir: Path,
    log_level: str = "info",
    disable_console_log: bool = False,
) -> logging.Logger:
    """Configure and return the package logger.

    A file handler writes ``<run_dir>/cephforge.log`` (mode 0600). A console
    handler on stderr is added unless ``disable_console_log`` is set. Calling
    this again replaces the handlers installed by a previous call.

    Raises:
        ValidationError: If log_level is not supported.
        LoggerInitializationError: If the log file cannot be opened.
    """
    level = _parse_level(log_level)
    log_path = Path(run_dir) / LOG_FILE_NAME

    try:
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
    except OSError as exc:
        raise LoggerInitializationError("Unable to open the log file") from exc

    handlers: list[logging.Handler] = [file_handler]
    if not disable_console_log:
        handlers.append(logging.StreamHandler(sys.stderr))

    logger = logging.getLogger(LOGGER_NAME)
    close_handlers(logger)
    logger.setLevel(level)
    logger.propagate = False
    formatter = logging.Formatter(LOG_FORMAT)
    for handler in handlers:
        handler.setLevel(level)
        handler.setFormatter(formatter)
        handler.addFilter(SensitiveLogFilter())
        logger.addHandler(handler)
    return logger


def close_handlers(logger: Optional[logging.Logger] = None) -> None:
    """Close and detach every handler of the package logger."""
    logger = logger or logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)


def get_logger(name: Optional[str] = None) -> logging.Logger:
    """Return the package logger or a child of it (``cephforge.<name>``)."""
    return logging.getLogger(f"{LOGGER_NAME}.{name}" if name else LOGGER_NAME)
