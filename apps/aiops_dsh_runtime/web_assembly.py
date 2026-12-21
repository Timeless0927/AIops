"""Opt-in runtime Web configuration and local dependency assembly."""
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import time

from .web_access.grants import AtomicGrantPublisher, HostWebAccess, WebGrants


class WebConfigurationError(ValueError):
    def __init__(self):
        super().__init__('DSH Web configuration is missing or invalid')


@dataclass(frozen=True, repr=False)
class RuntimeWebConfig:
    enabled: bool = False
    hmac_key_path: Path | None = None

    @classmethod
    def from_environ(cls, environ, *, profile, separate_key_paths=()):
        flag = environ.get('AIOPS_DSH_WEB_ENABLED', 'false')
        if flag not in {'true', 'false'}:
            raise WebConfigurationError()
        if flag == 'false':
            return cls()
        try:
            key = Path(environ.get('AIOPS_DSH_WEB_HMAC_KEY_PATH', ''))
            if profile != 'aiops-web' or not key.is_absolute():
                raise ValueError('profile or path')
            _validate_key(key)
            if any(key.samefile(other) for other in separate_key_paths if other is not None):
                raise ValueError('HMAC must be independent of other credentials')
            return cls(True, key)
        except (OSError, ValueError, TypeError):
            raise WebConfigurationError() from None


def _validate_key(path):
    # Inspect the opened file, reject symlinks/FIFOs, and bound the read. The
    # deployment retains this same reference for all Hosts; no secret copy.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
                or info.st_uid not in {0, os.geteuid()} or not 32 <= info.st_size <= 4096
                or not 32 <= len(source.read(4097)) <= 4096):
            raise ValueError('Invalid HMAC file')


@dataclass(frozen=True)
class RuntimeWebAssembly:
    host_access: HostWebAccess | None = None
    grants: WebGrants | None = None


def assemble_runtime_web(config, *, runtime_dir, clock=time.time):
    """Create exactly one empty publisher before any runtime/Host is started."""
    if not config.enabled:
        return RuntimeWebAssembly()
    try:
        directory = Path(runtime_dir).resolve() / 'native-history' / 'web-access'
        # Never replace the HMAC reference while initializing the empty snapshot.
        if config.hmac_key_path.resolve() == directory / 'grants.json':
            raise ValueError('HMAC collides with publication')
        publisher = AtomicGrantPublisher(directory)
        return RuntimeWebAssembly(HostWebAccess(config.hmac_key_path, publisher.grants_file),
                                  WebGrants(clock=clock, publish=publisher))
    except (OSError, ValueError, TypeError):
        raise WebConfigurationError() from None
