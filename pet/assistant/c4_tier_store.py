"""Bounded derived excerpts; authority and original text remain in Harness."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import tempfile
import threading
from pathlib import Path

from ..config_write_lock import config_write_lock

log = logging.getLogger(__name__)
_LOCK = threading.RLock()
_LIMIT = 256 * 1024
# A load that could not read the signed document has no basis to publish from.
_UNVERIFIED = object()


def canonical_root(root: Path) -> Path:
    return root.resolve(strict=True)


class TierStore:
    def __init__(self, root: Path, identity):
        self.directory = canonical_root(root) / 'c4-derived-v1'
        session = (identity.profile_id, identity.backend_id, identity.session_id)
        self.session = self.directory / _key(session)
        self.path = self.session / (_key((identity.branch_id,)) + '.json')
        self._proof_path = self.session / '.proof-v1'

    def _proof(self, document, secret):
        body = json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
        return hmac.digest(secret, self.path.name.encode() + b'\0' + body, 'sha256').hex()

    def _secret(self):
        with self._proof_path.open('rb') as handle:
            value = handle.read(33)
        if len(value) != 32:
            raise ValueError('invalid C4 cache proof key')
        return value

    def _verified_document(self):
        """The signed document, the identity of its bytes, the key, and how it read.

        ``verdict`` is one of ``missing`` (no file), ``verified``, ``corrupt`` (bytes this
        store did not sign), or ``unreadable`` (a read did not finish).  ``token``
        identifies the bytes that were on disk, whether or not they verified; ``None``
        means there was no file.  ``key`` is the proof key that was read, or ``None`` when
        the key file is definitely absent or short.

        Only ``corrupt`` may be replaced.  ``unreadable`` is a failed read, not a damaged
        document: neither the watermark check nor the key may be rebuilt from it.
        """
        try:
            with self.path.open('rb') as handle:
                raw = handle.read(_LIMIT + 1)
        except FileNotFoundError:
            raw = None
        except OSError:
            log.warning('C4 derived cache unavailable: reading the document failed')
            return {}, None, None, 'unreadable'
        token = None if raw is None else hashlib.sha256(raw).hexdigest()
        value = None
        if raw is not None and len(raw) <= _LIMIT:
            try:
                value = json.loads(raw)
            except ValueError:
                value = None
        parsed = isinstance(value, dict) and isinstance(value.get('boundary'), dict)
        try:
            key = self._secret()
        except (FileNotFoundError, ValueError):
            key = None
        except OSError:
            log.warning('C4 derived cache unavailable: reading the integrity key failed')
            return {}, token, None, 'unreadable'
        if raw is None:
            return {}, None, key, 'missing'
        if not parsed:
            log.warning('C4 derived cache rejected: invalid document')
            return {}, token, key, 'corrupt'
        if key is None:
            log.warning('C4 derived cache rejected: integrity proof differs or is missing')
            return {}, token, None, 'corrupt'
        proof = value.pop('proof', None)
        if isinstance(proof, str) and hmac.compare_digest(proof, self._proof(value, key)):
            return value, token, key, 'verified'
        log.warning('C4 derived cache rejected: integrity proof differs or is missing')
        return {}, token, key, 'corrupt'

    def load(self, authority):
        with _LOCK:
            value, token, _key, verdict = self._verified_document()
            if verdict == 'unreadable':
                return _UNVERIFIED, {}
            return token, value if verdict == 'verified' and value.get('boundary') == authority else {}

    def publish(self, generation, authority, value):
        """Replace the document only if it is still the one ``load`` returned.

        ``generation`` is the token from that ``load``.  A different token means another
        round published the rows, cursor or refusal cleanup first; this write is refused
        and the caller recomputes from the newer document next round.  A document whose
        proof could not be read is neither compared nor replaced: a transient read failure
        must not turn into a watermark-free rewrite or a new proof key.
        """
        with _LOCK, config_write_lock(self.session):
            previous, current, key, verdict = self._verified_document()
            if verdict == 'unreadable':
                log.warning('C4 derived cache unavailable: this round keeps the document it cannot verify')
                return False
            if generation is _UNVERIFIED:
                log.warning('C4 derived cache was unreadable at load: this round does not publish')
                return False
            if current != generation:
                log.warning('C4 derived cache published elsewhere: this round keeps the newer document')
                return False
            boundary = previous.get('boundary') or {}
            if any(boundary.get(name, 0) > authority.get(name, 0)
                   for name in ('historyFloor', 'historyRevision', 'forgetRevision', 'forgetThroughRow')):
                return False
            if key is None:
                key = secrets.token_bytes(32)
                _atomic(self._proof_path, key)
            document = {**value, 'boundary': authority}
            document['proof'] = self._proof(document, key)
            _atomic(self.path, json.dumps(document, ensure_ascii=False).encode())
            return True


def _key(parts):
    return hashlib.sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


def _atomic(path, raw):
    if len(raw) > _LIMIT:
        raise ValueError('C4 derived state exceeds its storage budget')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
    try:
        with os.fdopen(fd, 'wb') as file:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
