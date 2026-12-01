"""Logging configuration helper following operator_web.py pattern.

Provides consistent logging setup for orchestrator modules:
- File output to logs/{module}.log
- Format: timestamp [LEVEL] [module] message
- Permissions: 0o600 (owner read/write only)
- Symlink safety check

Zero external dependencies - Python 3.10+ stdlib only.
"""
import logging
import os
import hashlib
import threading
from pathlib import Path

_setup_lock = threading.RLock()

class AppendHandler(logging.Handler):
    """Own no persistent file descriptor (also permits Windows run cleanup)."""
    def __init__(self, path):
        super().__init__()
        self.path = path

    def emit(self, record):
        try:
            if self.path.is_symlink():
                raise ValueError('Log path cannot be a symlink: ' + str(self.path))
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                         | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            with os.fdopen(fd, 'a', encoding='utf-8') as stream:
                stream.write(self.format(record) + '\n')
        except Exception:
            self.handleError(record)


def setup_logger(name: str, log_dir: Path) -> logging.Logger:
    """Create logger with file handler following operator_web.py pattern.

    Args:
        name: Logger name (typically __name__ from calling module)
        log_dir: Directory for log files (typically Path(__file__).parent / 'logs')

    Returns:
        Configured logger instance

    Raises:
        ValueError: If log path is a symlink (security check)
    """
    with _setup_lock:
        return _setup_logger(name, log_dir)


def _setup_logger(name, log_dir):
    log_dir = Path(log_dir).absolute()
    # Different runs in one process must not write into the first run's log.
    identity = hashlib.sha256(str(log_dir).encode()).hexdigest()[:24]
    logger = logging.getLogger(name + '.' + identity)

    log_dir.mkdir(exist_ok=True)

    module_name = name.split('.')[-1]
    log_path = log_dir / f'{module_name}.log'

    if log_path.is_symlink():
        raise ValueError(f'Log path cannot be a symlink: {log_path}')

    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    logger.propagate = False

    handler = AppendHandler(log_path)
    handler.setFormatter(
        logging.Formatter('%(asctime)s [%(levelname)s] [%(name)s] %(message)s')
    )

    logger.addHandler(handler)

    return logger


def get_logger(name: str) -> logging.Logger:
    """Get existing logger or create inline logger for one-off use.

    Args:
        name: Logger name

    Returns:
        Logger instance (may not have handlers configured)
    """
    return logging.getLogger(name)
