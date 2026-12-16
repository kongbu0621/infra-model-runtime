"""Bounded subprocess HTTP transport: deadline also covers DNS and slow peers."""
from dataclasses import dataclass
import http.client
import json
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

from . import configuration as config
from .protocol import MAX_RESPONSE
from ._boundary import encoded

HEADER_LIMIT = 16384
FRAMING_LIMIT = 65536
_TOKEN = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_QUOTED = rb'"(?:[\t \x21\x23-\x5b\x5d-\x7e\x80-\xff]|\\[\t \x21-\x7e\x80-\xff])*"'
_CHUNK_LINE = re.compile(rb'([0-9A-Fa-f]+)(?:[ \t]*;[ \t]*'+_TOKEN+
    rb'(?:[ \t]*=[ \t]*(?:'+_TOKEN+rb'|'+_QUOTED+rb'))?)*\r\n')
_STATUS_LINE = re.compile(rb'HTTP/1\.[01] ([0-9]{3})(?: [\t \x21-\x7e\x80-\xff]*)?\r\n')


class _HeadReader:
    """Validate wire head lines before the email-based stdlib parser sees them.

    Malformed fields can make that parser silently discard later framing fields.
    Count the complete raw head, including any skipped 100 Continue responses.
    Only used during HTTPResponse.begin; body reads retain the original stream.
    """
    def __init__(self, stream):
        self.stream=stream
        self.total=0
        self.status_line=True
        self.interim=False

    def __getattr__(self, name):
        return getattr(self.stream,name)

    def readline(self, limit=-1):
        maximum=HEADER_LIMIT-self.total+1
        line=self.stream.readline(maximum if limit<0 else min(limit,maximum))
        self.total+=len(line)
        if self.total>HEADER_LIMIT or not line.endswith(b'\r\n'):
            raise ValueError('incomplete or oversized response head')
        if self.status_line:
            match=_STATUS_LINE.fullmatch(line)
            if match is None:raise ValueError('invalid response status line')
            self.interim=match[1]==b'100'
            self.status_line=False
        elif line==b'\r\n':
            self.status_line=self.interim
        else:
            name,colon,value=line[:-2].partition(b':')
            if (not colon or re.fullmatch(_TOKEN,name) is None
                or (self.interim and name.lower() in (b'content-length',b'transfer-encoding'))
                or any(byte<32 and byte!=9 or byte==127 for byte in value)):
                raise ValueError('invalid response header field')
        return line


class _Response(http.client.HTTPResponse):
    def begin(self):
        if self.headers is not None:return
        reader=_HeadReader(self.fp)
        self.fp=reader
        try:
            super().begin()
        finally:
            if self.fp is reader:self.fp=reader.stream


class _ChunkedBody:
    """RFC 9112 framing with finite metadata; EOF cannot stand in for CRLF.

    http.client accepts some malformed chunk delimiters and missing trailer
    termination. Use the response's buffered body stream to verify these facts
    before reporting a complete model response; never merge trailers into headers.
    """
    def __init__(self, stream):
        self.stream=stream
        self.left=0
        self.separator=False
        self.done=False
        self.metadata_bytes=0

    def _account(self, count):
        self.metadata_bytes+=count
        if self.metadata_bytes>FRAMING_LIMIT:
            raise ValueError('chunk metadata limit')

    def _line(self):
        line=self.stream.readline(min(HEADER_LIMIT+1,FRAMING_LIMIT-self.metadata_bytes+1))
        self._account(len(line))
        if len(line)>HEADER_LIMIT or not line.endswith(b'\r\n'):
            raise ValueError('incomplete or oversized chunk metadata line')
        return line

    def _trailers(self):
        total=0
        while True:
            line=self._line();total+=len(line)
            if total>HEADER_LIMIT:
                raise ValueError('trailer limit')
            if line==b'\r\n':return
            name, colon, value=line[:-2].partition(b':')
            if (not colon or re.fullmatch(_TOKEN,name) is None
                or name.lower() in (b'content-length',b'transfer-encoding',b'content-encoding')
                or any(byte<32 and byte!=9 or byte==127 for byte in value)):
                raise ValueError('unsupported trailer field')

    def read1(self, maximum):
        if self.done:return b''
        if self.left==0:
            if self.separator:
                separator=self.stream.read(2);self._account(len(separator))
                if separator!=b'\r\n':raise ValueError('invalid chunk data delimiter')
            match=_CHUNK_LINE.fullmatch(self._line())
            if match is None:raise ValueError('invalid chunk size or extension')
            self.left=int(match[1],16)
            if self.left==0:
                self._trailers();self.done=True
                return b''
            self.separator=True
        block=self.stream.read1(min(maximum,self.left))
        if not block:raise ValueError('incomplete chunk data')
        self.left-=len(block)
        return block


def _stop(process):
    # Cleanup cannot replace a timeout or caller interruption, nor wait forever.
    try:
        process.kill()
    except BaseException:
        pass
    try:
        process.communicate(timeout=1)
    except BaseException:
        pass


# Match only JSON escape spellings. Credentials are printable ASCII, so non-ASCII
# escapes cannot contribute a credential byte and remain untouched. Each pass
# shrinks or preserves the bounded input; never recursively parse peer JSON.
_JSON_ESCAPE = re.compile(rb'\\(?:u([0-9a-fA-F]{4})|(["\\/bfnrt]))')
_JSON_SIMPLE = {b'"':b'"', b'\\':b'\\', b'/':b'/', b'b':b'\b',
                b'f':b'\f', b'n':b'\n', b'r':b'\r', b't':b'\t'}


def _ascii_json_escape(match):
    if match[1] is not None:
        value = int(match[1], 16)
        return bytes((value,)) if value < 128 else match[0]
    return _JSON_SIMPLE[match[2]]


def _echoes_secret(raw, secret):
    token = secret.encode('ascii')
    if token in raw:
        return True
    # Inspect the provider envelope and one embedded JSON encoding even when
    # framing, UTF-8, duplicate keys, or JSON limits make full parsing impossible.
    # Scan a private copy only; non-secret captures retain their exact wire bytes.
    for _ in range(2):
        decoded = _JSON_ESCAPE.sub(_ascii_json_escape, raw)
        if token in decoded:
            return True
        if decoded == raw:
            break
        raw = decoded
    return False


def _clock_pair(clock, last_ms=None, *, limits=None):
    """Bound the wall-to-monotonic conversion without charging a pause twice."""
    tick = clock.monotonic_ns()
    offset = None
    while True:
        wall = clock.time_ns() // 1_000_000
        if last_ms is not None and wall < last_ms:
            return tick, None
        after = clock.monotonic_ns()
        wall_ns = wall * 1_000_000
        if after - tick < 1_000_000:
            return (tick if offset is None else min(tick, offset + wall_ns)), wall

        # A slow read may already include the entire scheduling pause. Its
        # closing tick bounds the deadline. Never discard an earlier bound.
        bound = after - wall_ns
        if limits is None and offset is not None:
            # Before preflight we have no task yet. This provisional upper
            # bound grants nothing. Issue must sample with both limits.
            return min(offset, bound) + wall_ns, wall
        offset = bound if offset is None else min(offset, bound)
        if limits is not None:
            end_ns, end_ms = limits
            # Each additional observation costs at least 1 ms of the
            # original window. Stop even if every wall read is delayed.
            if after >= min(end_ns, offset + end_ms * 1_000_000):
                return offset + wall_ns, wall
        tick, last_ms = after, wall


@dataclass
class Deadline:
    """Ephemeral limits shared with the local worker, never persisted or sent over HTTP."""
    end_ns: int
    last_ms: int
    end_ms: int

    def monotonic_remaining(self):
        # Subtract in integer nanoseconds before converting to I/O seconds.
        return (self.end_ns - time.monotonic_ns()) / 1_000_000_000

    def remaining(self):
        left = self.sample()
        return 0.0 if left is None else left

    def sample(self) -> float | None:
        """Return remaining seconds, or None if the wall clock regressed."""
        # Both processes use the same monotonic clock on Linux. A later wall
        # sample can shorten this window but can never grant more time.
        sampled_ns, now = _clock_pair(time, self.last_ms, limits=(self.end_ns, self.end_ms))
        if now is None:
            return None
        self.last_ms = now
        self.end_ns = min(self.end_ns, sampled_ns + (self.end_ms - now) * 1_000_000)
        return self.monotonic_remaining()


def _child():
    import base64
    limits, payload = sys.stdin.buffer.read(131073).split(b'\n', 1)
    deadline = Deadline(**json.loads(limits))
    request = json.loads(payload)
    raw = base64.b64decode(request['wire'], validate=True)
    uri = urlsplit(request['url'])
    connection = None
    captured = b''
    status, complete, sent = None, False, 'not_sent'
    try:
        remaining = deadline.remaining()
        if remaining <= 0:
            raise TimeoutError()
        factory = http.client.HTTPSConnection if uri.scheme == 'https' else http.client.HTTPConnection
        proxy = request.get('http_proxy')
        address = config.proxy_address(proxy) if proxy is not None else (uri.hostname, uri.port)
        connection = factory(*address, timeout=remaining)
        if proxy is not None:
            # HTTPSConnection negotiates TLS with the original origin after
            # CONNECT. No request headers or body belong to the tunnel setup.
            connection.set_tunnel(uri.hostname, uri.port or 443)
        connection.response_class = _Response
        # HTTPS setup can load trust roots before connect starts.
        remaining = deadline.remaining()
        if remaining <= 0:
            raise TimeoutError()
        connection.timeout = remaining
        connection.connect()  # Parent deadline also covers blocking DNS.
        headers = {'Content-Type':'application/json','Accept':'application/json','Accept-Encoding':'identity','Connection':'close'}
        if request['secret'] is not None:
            headers['Authorization'] = 'Bearer '+request['secret']
        remaining = deadline.remaining()
        if remaining <= 0:
            raise TimeoutError()
        connection.sock.settimeout(remaining)
        sent = 'maybe_sent'
        connection.request('POST', uri.path or '/', body=raw, headers=headers)
        response = connection.getresponse()
        sent, status = 'response_received', response.status
        pairs = response.getheaders()
        if sum(len(k)+len(v)+4 for k,v in pairs) > HEADER_LIMIT:
            raise ValueError('header limit')
        lengths = [v.strip(' \t') for v in response.headers.get_all('Content-Length', [])]
        encodings = response.headers.get_all('Content-Encoding', [])
        transfer = response.headers.get_all('Transfer-Encoding', [])
        if (len(lengths)>1 or (lengths and transfer) or len(transfer)>1
                or (transfer and response.version==10)
                or (transfer and transfer[0].strip(' \t').lower() != 'chunked')
                or (encodings and (len(encodings)!=1 or encodings[0].strip(' \t').lower()!='identity'))
                or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit()))):
            raise ValueError('unsupported response framing')
        body=_ChunkedBody(response.fp) if transfer else response
        # Read one byte beyond the limit to distinguish exact EOF from truncation.
        while len(captured) <= MAX_RESPONSE:
            # Once sent, retain a real response within the monotonic window.
            # A wall-clock adjustment cannot retract the POST.
            remaining = deadline.monotonic_remaining()
            if remaining <= 0:
                raise TimeoutError()
            if connection.sock is not None:
                connection.sock.settimeout(remaining)
            block = body.read1(min(8192, MAX_RESPONSE+1-len(captured)))
            if not block:
                complete = not lengths or len(captured) == int(lengths[0])
                break
            captured += block
        if len(captured)>MAX_RESPONSE:
            captured, complete = captured[:MAX_RESPONSE], False
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        if connection is not None:
            try:
                connection.close()
            except OSError:
                # The worker exits after reporting. A close error cannot
                # change whether the POST started or erase a response.
                pass
    metadata = encoded(dict(status=status, complete=complete, sent=sent))+b'\n'
    sys.stdout.buffer.write(metadata+captured)
    sys.stdout.buffer.flush()


def invoke(profile, suffix, wire, secret):
    """Exactly one POST. No redirects, ambient proxy, automatic retry or fallback."""
    import base64
    local = config.endpoint(profile['base_url'])
    options = config.adapter_options(profile, local)
    config.check_proxy_target(profile)
    deadline = profile.get('_deadline')
    if deadline is None:
        start_ns = time.monotonic_ns()
        now = time.time_ns() // 1_000_000
        timeout = profile['timeout_seconds']
        deadline = Deadline(start_ns + int(timeout * 1_000_000_000), now, now + int(timeout * 1000))
    not_sent = dict(status=None, complete=False, sent='not_sent'), b''
    # Python can report None or an empty path when it cannot locate itself.
    # No worker has received a request, and a different interpreter is not a fallback.
    executable = sys.executable
    if not executable:
        return not_sent
    request = encoded(dict(url=profile['base_url'].rstrip('/')+suffix,
                           wire=base64.b64encode(wire).decode(), secret=secret,
                           http_proxy=options.get('http_proxy')))
    if deadline.remaining() <= 0:
        return not_sent
    # Bind the child to this exact package, including unpacked-wheel validation.
    from pathlib import Path
    # -m puts the caller's cwd ahead of PYTHONPATH. Isolate Python startup and
    # explicitly load the parent's package; credentials still travel only on stdin.
    bootstrap = ('import sys; sys.path.insert(0, sys.argv[1]); '
                 'from infra_model_runtime.transport import _child; _child()')
    try:
        package = str(Path(__file__).resolve().parents[1])
        process = subprocess.Popen([executable,'-I','-B','-c',bootstrap,package], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True)
    except (OSError, subprocess.SubprocessError):
        # Only the subsequent stdin handoff can disclose a request to the worker.
        # A launch failure cannot have sent it. Never apply this to communicate.
        return not_sent
    try:
        # Until the first communicate the worker has no request. Do not grant
        # a minimum grace period after expiry, even for an already running child.
        if deadline.remaining() <= 0:
            _stop(process)
            return not_sent
        # Frame the final wall sample separately from the pre-encoded request.
        # From here until handoff, only measure elapsed time on the shared clock.
        payload = encoded(vars(deadline)) + b'\n' + request
        remaining = deadline.monotonic_remaining()
        if remaining <= 0:
            _stop(process)
            return not_sent
        output, _ = process.communicate(payload, timeout=remaining)
    except subprocess.TimeoutExpired:
        _stop(process)
        return dict(status=None, complete=False, sent='maybe_sent'), b''
    except BaseException:
        _stop(process)
        raise
    if process.returncode != 0 or len(output)>MAX_RESPONSE+512 or b'\n' not in output:
        return dict(status=None, complete=False, sent='maybe_sent'), b''
    header, raw = output.split(b'\n',1)
    try:
        meta = json.loads(header)
        if set(meta) != {'status','complete','sent'} or type(meta['complete']) is not bool or meta['sent'] not in ('not_sent','maybe_sent','response_received'):
            raise ValueError()
        if meta['status'] is not None and (type(meta['status']) is not int or not 100 <= meta['status'] <= 999):
            raise ValueError()
    except (ValueError, TypeError):
        return dict(status=None, complete=False, sent='maybe_sent'), b''
    if secret is not None and _echoes_secret(raw,secret):
        # A peer echo of the credential must not enter persistent evidence or user output.
        return dict(status=meta['status'], complete=False, sent=meta['sent']), b''
    return meta, raw


if __name__ == '__main__':
    _child()
