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

import gzip
import http.client
import io
import json
import re
import time
import zlib

try:
    import xbmc
except ModuleNotFoundError:
    # only used for logging HTTP calls, not available nor needed for testing
    xbmc = None

# from pprint import pformat
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode
from typing import Text, Optional, Union, List, Dict, Any  # pylint: disable=unused-import
InfoType = Dict[Text, Any]  # pylint: disable=invalid-name

HEADERS = {}

TIMEOUT = 15  # seconds, for connecting and for each read
RETRY_PAUSE = 1.0  # seconds before the one retry
MAX_RETRY_AFTER = 30  # the longest Retry-After honoured, in seconds
_KEY_IN_URL = re.compile(r'(api_?key=)[^&]+', re.IGNORECASE)


def set_headers(headers):
    HEADERS.clear()
    HEADERS.update(headers)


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

    Reference: https://www.themoviedb.org/talk/6a0cf9a5dd8f54b8836a3750
    """
    if not isinstance(data, (bytes, bytearray)):
        return data
    is_gzip_header = content_encoding == 'gzip'
    is_deflate_header = content_encoding == 'deflate'
    is_gzip_magic = len(data) >= 2 and bytes(data[:2]) == b'\x1f\x8b'
    if is_gzip_header or is_gzip_magic:
        try:
            return gzip.GzipFile(fileobj=io.BytesIO(bytes(data))).read()
        except (IOError, OSError, EOFError) as e:
            if xbmc:
                xbmc.log('[metadata.universal.python] gzip decompress failed: {}'.format(e),
                         xbmc.LOGWARNING)
            return data
    if is_deflate_header:
        try:
            return zlib.decompress(data)
        except zlib.error:
            # Some servers send raw deflate (no zlib header)
            try:
                return zlib.decompress(data, -zlib.MAX_WBITS)
            except zlib.error as e:
                if xbmc:
                    xbmc.log('[metadata.universal.python] deflate decompress failed: {}'.format(e),
                             xbmc.LOGWARNING)
                return data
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


def load_info(url, params=None, default=None, resp_type = 'json'):
    # type: (Text, Optional[Dict[Text, Union[Text, List[Text]]]]) -> Union[dict, list]
    """
    Load info from external api

    :param url: API endpoint URL
    :param params: URL query params
    :default: object to return if there is an error
    :resp_type: what to return to the calling function
    :return: API response or default on error
    """
    if params:
        url = url + '?' + urlencode(params)
    if xbmc:
        xbmc.log('Calling URL "{}"'.format(_mask_keys(url)), xbmc.LOGDEBUG)
        if HEADERS:
            # Without the values of the key headers: api-key, client-key, trakt-api-key
            xbmc.log(str({name: '...' if 'key' in name.lower() else value
                          for name, value in HEADERS.items()}), xbmc.LOGDEBUG)
    # Request uncompressed content where supported; we still gunzip defensively
    # in case the server (e.g. CloudFront) ignores this and ships gzip anyway.
    request_headers = dict(HEADERS)
    if 'Accept-Encoding' not in request_headers and 'accept-encoding' not in request_headers:
        request_headers['Accept-Encoding'] = 'identity'
    req = Request(url, headers=request_headers)
    resp, error = fetch(req, json.loads if resp_type.lower() == 'json' else None)
    if error is None:
        return resp
    return default if default is not None else error


def fetch(req, parse=None, timeout=None, context=None):
    """Make a request, and try once more after a failure that may pass.

    :param req: the urllib Request
    :param parse: optional callable applied to the body, such as json.loads
    :param timeout: seconds allowed for connecting and for each read (default TIMEOUT)
    :param context: optional ssl.SSLContext for an HTTPS request
    :return: (result, None), or (None, error dict) when the request failed. The error dict
        has 'error', and 'code' when the server answered with an HTTP error status.
    """
    timeout = timeout or TIMEOUT
    for attempt in (1, 2):
        delay = RETRY_PAUSE
        try:
            with urlopen(req, timeout=timeout, context=context) as response:
                body = read_response_body(response)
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
            # a body that is not JSON, such as a proxy's error page
            error = {'error': 'the remote site sent a reply that could not be read\nReason: {}'.format(e)}
            retry = True
        _log_failure(req.full_url, error['error'], attempt, retry)
        if attempt == 1 and retry and not _stop_requested_during(delay):
            continue
        return None, error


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
