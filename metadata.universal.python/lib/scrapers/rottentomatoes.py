# -*- coding: UTF-8 -*-
#
# Copyright (C) 2024, Team Kodi
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Rotten Tomatoes Critics' Consensus scraper.
# Fetches the consensus text and Tomatometer data from a Rotten Tomatoes movie page.

"""
Scrapes the Critics' Consensus text and rating data from a Rotten Tomatoes movie page.
"""

import json
import re
import ssl
import unicodedata

from html import unescape
from urllib.parse import quote
from urllib.request import Request

try:
    import xbmc
except ModuleNotFoundError:
    xbmc = None

from . import api_utils

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.5',
    'Accept-Encoding': 'identity',
}

# RT sits behind Akamai, which rejects the TLS handshake of Python < 3.10 (legacy default
# cipher list) with HTTP 403. Python 3.10+ default cipher string, used on every version.
SSL_CIPHERS = ('@SECLEVEL=2:ECDH+AESGCM:ECDH+CHACHA20:ECDH+AES:DHE+AES:'
               '!aNULL:!eNULL:!aDSS:!SHA1:!AESCCM')

RT_SEARCH_URL = 'https://www.rottentomatoes.com/search?search={}'
# Cast members a search result named otherwise must share with the movie
MIN_CAST_OVERLAP = 2

# Patterns to find Critics' Consensus on RT page
CONSENSUS_PATTERNS = [
    re.compile(r'id="critics-consensus"[^>]*>.*?<p>(.*?)</p>', re.DOTALL),
    re.compile(r'data-qa="critics-consensus"[^>]*>([^<]+)<', re.DOTALL),
    re.compile(r'<span\s+data-qa="critics-consensus">([^<]+)</span>', re.DOTALL),
    re.compile(r'"criticsConsensus"\s*:\s*"([^"]+)"', re.DOTALL),
    re.compile(r'class="what-to-know__section-body"[^>]*>([^<]+)<', re.DOTALL),
    re.compile(r'class="mop-ratings-wrap__text--concensus"[^>]*>([^<]+)<', re.DOTALL),
    re.compile(r'class="critics-consensus[^"]*"[^>]*>([^<]+)<', re.DOTALL),
    re.compile(r'Critics Consensus:?\s*</span>\s*([^<]+)<', re.DOTALL | re.IGNORECASE),
]


def _log(msg, level=None):
    if xbmc:
        if level is None:
            level = xbmc.LOGDEBUG
        xbmc.log('[metadata.universal.python] RT: {}'.format(msg), level)


def get_rt_data(title, original_title, year, directors, cast):
    """Find a movie's Rotten Tomatoes page by search, and read the Critics' Consensus and all
    RT score variants from it.

    title is the English title, original_title the original one (searched when the English
    title finds nothing), year the release date or year. cast (actor names) decides between
    search results; directors must share a name with the page's directors when both are known.

    Returns dict with keys:
        consensus, tomatometer, reviewcount,
        topcriticsscore, topcriticscount,
        audiencescore, audiencecount.
    """
    result = {'consensus': '', 'tomatometer': None, 'reviewcount': None,
              'topcriticsscore': None, 'topcriticscount': None,
              'audiencescore': None, 'audiencecount': None}

    want_year = _parse_year(year)
    if not title or want_year is None:
        _log('No title or year to search RT with', xbmc.LOGWARNING if xbmc else None)
        return result
    rt_url = _search_rt_url(title, original_title, want_year, cast)
    if not rt_url:
        return result
    html = _fetch_page(rt_url)
    if html is None:
        return result
    if not _directors_match(html, directors):
        _log('RT page {} lists other directors than {}, not used'.format(
            rt_url, ', '.join(directors)), xbmc.LOGWARNING if xbmc else None)
        return result

    tomatometer, reviewcount = _parse_jsonld_ratings(html)
    result['tomatometer'] = tomatometer
    result['reviewcount'] = reviewcount
    if tomatometer is not None:
        _log('Found Tomatometer: {}% ({} reviews)'.format(tomatometer, reviewcount),
             xbmc.LOGINFO if xbmc else None)

    scorecard = _parse_media_scorecard_json(html)
    audiencescore = _parse_audience_score(html, scorecard=scorecard)
    audiencecount = _parse_audience_count(html, scorecard=scorecard)
    result['audiencescore'] = audiencescore
    result['audiencecount'] = audiencecount
    if audiencescore is not None:
        _log('Found Popcornmeter: {}% ({} ratings)'.format(audiencescore, audiencecount),
             xbmc.LOGINFO if xbmc else None)

    topcriticsscore, topcriticscount = _parse_topcritics(scorecard)
    result['topcriticsscore'] = topcriticsscore
    result['topcriticscount'] = topcriticscount
    if topcriticsscore is not None:
        _log('Found Top Critics: {}% ({} reviews)'.format(topcriticsscore, topcriticscount),
             xbmc.LOGINFO if xbmc else None)

    consensus = _find_consensus(html)
    result['consensus'] = consensus

    return result


def _fetch_page(url):
    """Fetch an RT page: its HTML, or None on any error (fetch() logs it)."""
    _log('Fetching data from {}'.format(url))
    req = Request(url)
    for k, v in HEADERS.items():
        req.add_header(k, v)

    try:
        context = ssl.create_default_context()
        context.set_ciphers(SSL_CIPHERS)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    except (ssl.SSLError, ValueError) as e:
        _log('Cannot set up TLS for RT: {}'.format(e), xbmc.LOGWARNING if xbmc else None)
        return None
    # 15 s timeout, one retry after a failure that may pass; fetch() logs the failures
    html, error = api_utils.fetch(req, timeout=15, context=context)
    return html if error is None else None


def _normalize(text):
    """Lowercase, without accents, punctuation and spaces, for comparing titles and names."""
    text = unicodedata.normalize('NFKD', unescape(text or ''))
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[\W_]+', '', text.casefold())


def _normalize_title(title):
    """_normalize() of a title without a trailing "(YYYY)", which RT adds to some names."""
    return _normalize(re.sub(r'\s*\(\d{4}\)\s*$', '', unescape(title or '').strip()))


def _parse_year(value):
    m = re.match(r'\s*(\d{4})', str(value or ''))
    return int(m.group(1)) if m else None


def _directors_match(html, directors):
    """True when the page's JSON-LD directors and directors share a name, or when either list
    is empty and there is nothing to compare."""
    page = {_normalize(name) for name in _parse_jsonld_directors(html)} - {''}
    wanted = {_normalize(name) for name in directors or []} - {''}
    return not page or not wanted or bool(page & wanted)


def _parse_jsonld_directors(html):
    """The director names in the JSON-LD of an RT page."""
    ld_matches = re.findall(
        r'<script\s+type="application/ld\+json"[^>]*>(.*?)</script>',
        html, re.DOTALL)
    for ld_text in ld_matches:
        try:
            data = json.loads(ld_text)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict) and data.get('name'):
            people = data.get('director') or []
            if isinstance(people, dict):
                people = [people]
            return [person.get('name', '') for person in people if isinstance(person, dict)]
    return []


def _search_rt_url(title, original_title, year, cast):
    """Find the RT movie page by search: with the English title first, then the original one."""
    url = _search_once(title, year, cast)
    if not url and original_title and _normalize_title(original_title) != _normalize_title(title):
        url = _search_once(original_title, year, cast)
    if not url:
        _log('No RT search result matches "{}" ({})'.format(title, year),
             xbmc.LOGWARNING if xbmc else None)
    return url


def _search_once(query, year, cast):
    """One RT search, movie results only, within a year of the movie.

    A result named as the query wins; among several, the one with the most cast members in
    common, and none when they share no cast member. Without such a result, one that shares at
    least MIN_CAST_OVERLAP cast members: RT names some movies by their US title, such as
    "Harry Potter and the Sorcerer's Stone".
    """
    html = _fetch_page(RT_SEARCH_URL.format(quote(query)))
    if html is None:
        return ''
    section = re.search(
        r'<search-page-result\b[^>]*\btype="movie"[^>]*>(.*?)</search-page-result>',
        html, re.DOTALL)
    if not section:
        return ''
    want_title = _normalize_title(query)
    want_cast = {_normalize(name) for name in cast or []} - {''}
    named, others = [], []
    for attrs, body in re.findall(
            r'<search-page-media-row\b([^>]*)>(.*?)</search-page-media-row>',
            section.group(1), re.DOTALL):
        url_m = re.search(r'href="(https://www\.rottentomatoes\.com/m/[^"]+)"', body)
        name_m = re.search(r'data-qa="info-name"[^>]*>\s*([^<]+)', body)
        year_m = re.search(r'\brelease-year="(\d{4})"', attrs)
        if not (url_m and name_m and year_m) or abs(int(year_m.group(1)) - year) > 1:
            continue
        cast_m = re.search(r'\bcast="([^"]*)"', attrs)
        row_cast = {_normalize(name) for name in unescape(cast_m.group(1)).split(',')} \
            if cast_m else set()
        entry = (len(want_cast & row_cast), int(year_m.group(1)) == year, url_m.group(1))
        (named if _normalize_title(name_m.group(1)) == want_title else others).append(entry)

    if named:
        named.sort(reverse=True)
        if len(named) == 1 or named[0][0]:
            _log('Found RT page by search: {}'.format(named[0][2]), xbmc.LOGINFO if xbmc else None)
            return named[0][2]
        _log('{} RT results named "{}" ({}) share no cast member with the movie, none used'.format(
            len(named), query, year), xbmc.LOGWARNING if xbmc else None)
        return ''
    others = [entry for entry in others if entry[0] >= MIN_CAST_OVERLAP]
    if others:
        others.sort(reverse=True)
        _log('Found RT page by year and cast: {}'.format(others[0][2]), xbmc.LOGINFO if xbmc else None)
        return others[0][2]
    return ''


def _find_consensus(html):
    for i, pattern in enumerate(CONSENSUS_PATTERNS):
        match = pattern.search(html)
        if match:
            text = match.group(1).strip()
            text = _clean_html(text)
            if text and len(text) > 10 and not text.startswith('Discover reviews'):
                _log('Found consensus with pattern {}: "{}"'.format(i, text[:100]),
                     xbmc.LOGINFO if xbmc else None)
                return text

    consensus = _parse_jsonld_consensus(html)
    if consensus:
        _log('Found consensus in JSON-LD: "{}"'.format(consensus[:100]),
             xbmc.LOGINFO if xbmc else None)
        return consensus

    broad_match = re.search(
        r'(?:critics.?consensus|what.to.know)[^>]*>([^<]{20,500})',
        html, re.IGNORECASE)
    if broad_match:
        text = _clean_html(broad_match.group(1).strip())
        if text and len(text) > 15 and not text.startswith('Discover reviews'):
            _log('Found consensus with broad search: "{}"'.format(text[:100]),
                 xbmc.LOGINFO if xbmc else None)
            return text

    _log('No consensus found on page', xbmc.LOGWARNING if xbmc else None)
    return ''


def _parse_media_scorecard_json(html):
    """Extract and parse the media-scorecard JSON blob embedded in the RT page."""
    m = re.search(
        r'<script\b[^>]*id="media-scorecard-json"[^>]*>\s*(\{.*?\})\s*</script>',
        html, re.DOTALL | re.IGNORECASE)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except (json.JSONDecodeError, ValueError):
        return None


def _parse_topcritics(scorecard):
    """Extract Top Critics score and count from scorecard['overlay']['criticsTop']."""
    if not scorecard:
        return None, None
    overlay = scorecard.get('overlay') or {}
    top = overlay.get('criticsTop') or {}

    score = None
    score_raw = top.get('scorePercent')
    if score_raw is not None:
        try:
            val = int(str(score_raw).replace('%', '').strip())
            if 0 <= val <= 100:
                score = val
        except (ValueError, TypeError):
            pass

    count = None
    count_raw = top.get('ratingCount') or top.get('reviewCount')
    if count_raw is not None:
        try:
            count = int(count_raw)
        except (ValueError, TypeError):
            pass

    return score, count


def _parse_audience_score(html, scorecard=None):
    """Extract Popcornmeter (audience) score. Returns int 0-100 or None."""
    if scorecard is None:
        scorecard = _parse_media_scorecard_json(html)
    if scorecard:
        audience = scorecard.get('audienceScore') or {}
        score = audience.get('scorePercent')
        if score is not None:
            try:
                val = int(str(score).replace('%', '').strip())
                if 0 <= val <= 100:
                    return val
            except (ValueError, TypeError):
                pass

    return None


def _parse_audience_count(html, scorecard=None):
    """Extract Popcornmeter audience rating count. Returns int or None."""
    if scorecard is None:
        scorecard = _parse_media_scorecard_json(html)
    if scorecard:
        audience = scorecard.get('audienceScore') or {}
        banded = audience.get('bandedRatingCount')
        if banded:
            digits = re.sub(r'[^\d]', '', str(banded))
            if digits:
                try:
                    return int(digits)
                except (ValueError, TypeError):
                    pass

    return None


def _parse_jsonld_ratings(html):
    """Extract Tomatometer (All Critics) score and review count from JSON-LD aggregateRating."""
    try:
        ld_matches = re.findall(
            r'<script\s+type="application/ld\+json"[^>]*>(.*?)</script>',
            html, re.DOTALL)
        for ld_text in ld_matches:
            try:
                data = json.loads(ld_text)
                if not isinstance(data, dict):
                    continue
                agg = data.get('aggregateRating')
                if not agg or not isinstance(agg, dict):
                    continue
                score = agg.get('ratingValue')
                count = agg.get('reviewCount') or agg.get('ratingCount')
                if score is not None:
                    try:
                        return int(score), int(count) if count else None
                    except (ValueError, TypeError):
                        pass
            except (json.JSONDecodeError, ValueError):
                continue
    except Exception:
        pass
    return None, None


def _parse_jsonld_consensus(html):
    """Try to extract consensus from JSON-LD structured data on RT page."""
    try:
        ld_matches = re.findall(
            r'<script\s+type="application/ld\+json"[^>]*>(.*?)</script>',
            html, re.DOTALL)
        for ld_text in ld_matches:
            try:
                data = json.loads(ld_text.replace('\n', ''))
                if isinstance(data, dict):
                    for key in ('criticsConsensus', 'reviewBody'):
                        val = data.get(key)
                        if val and not val.startswith('Discover reviews'):
                            return _clean_html(str(val).strip())
                    review = data.get('review', {})
                    if isinstance(review, dict) and review.get('reviewBody'):
                        body = review['reviewBody']
                        if not body.startswith('Discover reviews'):
                            return _clean_html(body.strip())
            except (json.JSONDecodeError, ValueError):
                continue
    except Exception:
        pass
    return ''


def _clean_html(text):
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('&amp;', '&')
    text = text.replace('&lt;', '<')
    text = text.replace('&gt;', '>')
    text = text.replace('&quot;', '"')
    text = text.replace('&#39;', "'")
    text = text.replace('&apos;', "'")
    text = text.replace('&#x27;', "'")
    text = text.replace('&mdash;', '—')
    text = text.replace('&ndash;', '–')
    text = text.replace('\n', ' ')
    text = re.sub(r'\s+', ' ', text)
    return text.strip()
