# coding: utf-8
#
# Copyright (C) 2020, Team Kodi
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Functions to interact with various web site APIs."""

import copy
import gzip
import http.client
import io
import json
import re
import select
import ssl
import time
import zlib

from collections import OrderedDict

try:
    import xbmc
except ModuleNotFoundError:
    # only used for logging HTTP calls, not available nor needed for testing
    xbmc = None

# from pprint import pformat
from urllib.request import Request, getproxies, proxy_bypass, urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from typing import Text, Optional, Union, List, Dict, Any  # pylint: disable=unused-import
InfoType = Dict[Text, Any]  # pylint: disable=invalid-name

TIMEOUT = 15  # seconds, for connecting and for each read
RETRY_PAUSE = 1.0  # seconds before the one retry
MAX_RETRY_AFTER = 30  # the longest Retry-After honoured, in seconds
KEEP_CONNECTION = 60  # seconds a connection may be idle and still be used again
KEEP_ANSWER = 15 * 60  # seconds an answer is kept for later movies
KEEP_ANSWERS = 32  # how many answers are kept
# How a kept connection that the server has closed meanwhile shows when it is used
_CLOSED = (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError,
           ConnectionAbortedError, BrokenPipeError, ssl.SSLEOFError, ssl.SSLZeroReturnError)
_KEY_IN_URL = re.compile(r'(api_?key=)[^&]+', re.IGNORECASE)


def _get_content_encoding(response):
    """Return Content-Encoding header value (lowercased) or empty string."""
    encoding = ''
    try:
        encoding = response.headers.get('Content-Encoding', '') or ''
    except AttributeError:
        try:
            encoding = response.info().get('Content-Encoding', '') or ''
        except Exception:
            encoding = ''
    return encoding.lower().strip()


def _maybe_decompress(data, content_encoding):
    """Decompress bytes if Content-Encoding indicates gzip/deflate, or if
    the body itself starts with the gzip magic number even though no header
    advertised it. The latter handles a known CloudFront edge case where
    cached gzipped responses are sometimes served even to clients that did
    not send Accept-Encoding: gzip.

    A body that is gzip but not marked so is recognised by its magic number; one marked
    gzip without the magic number is not compressed. Raises ValueError for a damaged body,
    which fetch() treats like any other reply it cannot read.

    Reference: https://www.themoviedb.org/talk/6a0cf9a5dd8f54b8836a3750
    """
    if not isinstance(data, (bytes, bytearray)):
        return data
    if bytes(data[:2]) == b'\x1f\x8b':
        try:
            return gzip.GzipFile(fileobj=io.BytesIO(bytes(data))).read()
        except (OSError, EOFError, zlib.error) as e:
            raise ValueError('gzip decompress failed: {}'.format(e)) from e
    if content_encoding == 'deflate':
        try:
            return zlib.decompress(data)
        except zlib.error:
            # Some servers send raw deflate (no zlib header)
            try:
                return zlib.decompress(data, -zlib.MAX_WBITS)
            except zlib.error as e:
                raise ValueError('deflate decompress failed: {}'.format(e)) from e
    return data


def read_response_body(response):
    """Read a urlopen() response and return the body as a decoded UTF-8 string.

    Transparently decompresses gzip/deflate-encoded responses, including
    responses where the Content-Encoding header is missing but the body is
    in fact gzipped (CloudFront caching anomaly).
    """
    raw = response.read()
    encoding = _get_content_encoding(response)
    decompressed = _maybe_decompress(raw, encoding)
    if isinstance(decompressed, (bytes, bytearray)):
        return bytes(decompressed).decode('utf-8', errors='replace')
    return decompressed


class Session(object):
    """The add-on's requests: each tried once more after a failure that may pass, one connection
    kept open to each site, and answers kept a while for later movies (kept()).

    Kodi runs the add-on's calls one after the other in an interpreter it keeps for them
    (reuselanguageinvoker), so one instance, SESSION, serves them all. Built after the class of
    the same name in metadata.themoviedb.org.python 4.0.0.
    """

    def __init__(self):
        self._connections = {}  # (scheme, host, port, ciphers) -> (connection, time of last use)
        self._ssl_contexts = {}  # ciphers -> context
        self._proxies = None
        self._kept = OrderedDict()  # key -> (time, answer)

    def load_info(self, url, params=None, default=None, headers=None):
        # type: (Text, Optional[Dict[Text, Union[Text, List[Text]]]]) -> Union[dict, list]
        """
        Load info from external api

        :param url: API endpoint URL
        :param params: URL query params
        :param default: object to return if there is an error
        :param headers: the request's headers
        :return: API response or default on error
        """
        headers = dict(headers or {})
        if params:
            url = url + '?' + urlencode(params)
        if xbmc:
            xbmc.log('Calling URL "{}"'.format(_mask_keys(url)), xbmc.LOGDEBUG)
            if headers:
                # Without the values of the key headers: api-key, client-key, trakt-api-key
                xbmc.log(str({name: '...' if 'key' in name.lower() else value
                              for name, value in headers.items()}), xbmc.LOGDEBUG)
        resp, error = self.fetch(Request(url, headers=headers), json.loads)
        if error is None:
            return resp
        return default if default is not None else error

    def fetch(self, req, parse=None, ciphers=None):
        """Make a request, and try once more after a failure that may pass.

        :param req: the urllib Request
        :param parse: optional callable applied to the body, such as json.loads
        :param ciphers: optional OpenSSL cipher list for a site that refuses Python's default one
        :return: (result, None), or (None, error dict) when the request failed. The error dict
            has 'error', and 'code' when the server answered with an HTTP error status.
        """
        for attempt in (1, 2):
            delay = RETRY_PAUSE
            try:
                body = self._send(req, ciphers)
                return (parse(body) if parse else body), None
            except HTTPError as e:  # before OSError, of which it is a kind
                error = {'error': 'remote site unable to fulfill the request\nError code: {}'.format(
                    e.code), 'code': e.code}
                retry = e.code == 429 or 500 <= e.code <= 599
                if e.code == 429:
                    delay = _retry_after(e.headers)
                e.close()
            except (OSError, http.client.HTTPException) as e:
                # no connection, resets, timeouts, and a body cut short
                error = {'error': 'failed to reach the remote site\nReason: {}'.format(
                    getattr(e, 'reason', None) or e)}
                retry = True
            except ValueError as e:
                # a body that is not JSON, such as a proxy's error page, or damaged compression
                error = {'error': 'the remote site sent a reply that could not be read\nReason: {}'.format(e)}
                retry = True
            _log_failure(req.full_url, error['error'], attempt, retry)
            if attempt == 1 and retry and not _stop_requested_during(delay):
                continue
            return None, error

    def kept(self, key, load):
        """load()'s answer, or the one it gave for the same key within KEEP_ANSWER: for what
        several movies ask for, such as their set. A failure is not kept, but a 404 is: there is
        nothing there."""
        now = time.monotonic()
        entry = self._kept.get(key)
        if entry and now - entry[0] < KEEP_ANSWER:
            return copy.deepcopy(entry[1])
        answer = load()
        if 'error' not in answer or answer.get('code') == 404:
            self._kept[key] = (now, copy.deepcopy(answer))
            self._kept.move_to_end(key)
            while len(self._kept) > KEEP_ANSWERS:
                self._kept.popitem(last=False)
        return answer

    def _send(self, req, ciphers):
        """The body of a request's answer, on a connection kept open to its site. An error status
        raises HTTPError, as urlopen() does."""
        parts = urlsplit(req.full_url)
        if self._is_proxied(parts.scheme, parts.hostname):
            return self._urlopen(req, ciphers)
        key = (parts.scheme, parts.hostname, parts.port, ciphers)
        target = (parts.path or '/') + ('?' + parts.query if parts.query else '')
        headers = {name.title(): value for name, value in req.header_items()}  # as urlopen() does
        for conn in (self._take_connection(key), None):
            reused = conn is not None
            if not reused:
                conn = self._connect(*key)
            keep = False
            try:
                conn.request(req.get_method(), target, body=req.data, headers=headers)
                response = conn.getresponse()
                if response.status < 300:
                    body = read_response_body(response)
                    keep = not response.will_close
                    return body
            except _CLOSED:
                if reused:
                    # The server closed it while it was kept: sent again on a new connection,
                    # which is not the request's one retry
                    continue
                raise
            finally:
                if keep:
                    self._connections[key] = (conn, time.monotonic())
                else:
                    conn.close()
            if response.status >= 400:
                raise HTTPError(req.full_url, response.status, response.reason, response.headers,
                                io.BytesIO())
            return self._urlopen(req, ciphers)  # follows the redirect

    def _urlopen(self, req, ciphers):
        with urlopen(req, timeout=TIMEOUT, context=self._ssl_context(ciphers)) as response:
            return read_response_body(response)

    def _take_connection(self, key):
        """The connection kept open to a site, or None when there is none that can be used"""
        conn, last_use = self._connections.pop(key, (None, 0))
        if conn is None:
            return None
        # One idle for long may be gone without a sign, and would only answer with a timeout.
        # One that is readable while no answer is awaited was closed by the server.
        try:
            usable = (time.monotonic() - last_use < KEEP_CONNECTION and conn.sock is not None
                      and not select.select([conn.sock], [], [], 0)[0])
        except (OSError, ValueError):
            usable = False
        if usable:
            return conn
        conn.close()
        return None

    def _connect(self, scheme, host, port, ciphers):
        if scheme == 'https':
            conn = http.client.HTTPSConnection(host, port, timeout=TIMEOUT,
                                               context=self._ssl_context(ciphers))
        else:
            conn = http.client.HTTPConnection(host, port, timeout=TIMEOUT)
        try:
            conn.connect()
        except BaseException:
            conn.close()
            raise
        return conn

    def _ssl_context(self, ciphers):
        """The TLS setup, made once for each cipher list, as reading the certificates takes time"""
        context = self._ssl_contexts.get(ciphers)
        if context is None:
            context = ssl.create_default_context()
            if ciphers:
                context.set_ciphers(ciphers)
                context.minimum_version = ssl.TLSVersion.TLSv1_2
            else:
                context.set_alpn_protocols(['http/1.1'])  # as urlopen() does
            self._ssl_contexts[ciphers] = context
        return context

    def _is_proxied(self, scheme, host):
        """True when the system has a proxy for the site, which urlopen() goes through"""
        if self._proxies is None:
            self._proxies = getproxies()
        return scheme in self._proxies and not proxy_bypass(host)


SESSION = Session()


def _mask_keys(url):
    """The URL with the values of api_key and apikey parameters hidden, for the log."""
    return _KEY_IN_URL.sub(r'\1...', url)


def _retry_after(headers):
    """Seconds a 429 answer asks to wait, within limits."""
    try:
        return min(MAX_RETRY_AFTER, max(RETRY_PAUSE, float(headers.get('Retry-After'))))
    except (AttributeError, TypeError, ValueError):
        return RETRY_PAUSE


def _stop_requested_during(seconds):
    """Wait, returning True early if Kodi asks the add-on to stop."""
    if xbmc:
        return xbmc.Monitor().waitForAbort(seconds)
    time.sleep(seconds)
    return False


def _log_failure(url, reason, attempt, retry):
    if xbmc:
        xbmc.log('[metadata.universal.python] request failed{}: {} ({})'.format(
            ', trying again' if attempt == 1 and retry else '',
            _mask_keys(url), reason.replace('\n', ' ')), xbmc.LOGWARNING)
