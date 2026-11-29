import re
import socket
import ssl
from enum import StrEnum

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from paperless.settings.search_publication import read_password


class Code(StrEnum):
    UNAVAILABLE = "broker_unavailable"
    UNCERTAIN = "acceptance_uncertain"
    AUTH = "credentials_rejected"
    TLS = "tls_invalid"
    REJECTED = "broker_rejection"
    LARGE = "envelope_too_large"
    INVALID = "invalid_envelope"
    CONFIG = "invalid_configuration"

    @property
    def permanent(self):
        return self in {Code.LARGE, Code.INVALID}


class TransportFailure(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code.value)


def client(config):
    options = {}
    if config.tls:
        try:
            password = read_password(config.password_file)
        except (ValueError, OSError):
            raise TransportFailure(Code.CONFIG) from None
        options.update(
            ssl=True,
            ssl_cert_reqs="required",
            ssl_check_hostname=True,
            ssl_ca_certs=str(config.ca_file),
            username=config.username,
            password=password,
        )
    return redis.Redis(
        host=config.host,
        port=config.port,
        socket_timeout=config.timeout,
        socket_connect_timeout=config.timeout,
        retry=Retry(NoBackoff(), 0),
        protocol=2,
        lib_name=None,
        lib_version=None,
        **options,
    )


def send(config, envelope):
    payload = bytes(envelope)
    if len(payload) > config.max_payload_bytes:
        raise TransportFailure(Code.LARGE)
    try:
        payload.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise TransportFailure(Code.INVALID) from None
    try:
        with client(config) as broker:
            result = broker.xadd(config.stream, {"envelope": payload})
        if not isinstance(result, bytes) or not re.fullmatch(
            rb"[0-9]{1,20}-[0-9]{1,20}",
            result,
        ):
            raise TransportFailure(Code.UNCERTAIN)
        return result.decode("ascii")
    except redis.AuthenticationError:
        code = Code.AUTH
    except (TimeoutError, redis.TimeoutError):
        code = Code.UNCERTAIN
    except ssl.SSLError:
        code = Code.TLS
    except redis.ConnectionError as exc:
        cause = exc
        code = Code.UNCERTAIN
        while cause is not None:
            if isinstance(cause, ssl.SSLError):
                code = Code.TLS
                break
            if isinstance(cause, (ConnectionRefusedError, socket.gaierror)):
                code = Code.UNAVAILABLE
                break
            cause = cause.__cause__ or cause.__context__
    except redis.RedisError:
        code = Code.REJECTED
    raise TransportFailure(code)
