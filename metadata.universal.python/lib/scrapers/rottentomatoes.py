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
# Words before a part number, and the numbers titles write without digits
PART_MARKERS = ('part', 'vol', 'volume', 'chapter')
PART_NUMBERS = {form: number for number, forms in enumerate((
    ('i', 'one'), ('ii', 'two'), ('iii', 'three'), ('iv', 'four'), ('v', 'five'), ('vi', 'six'),
    ('vii', 'seven'), ('viii', 'eight'), ('ix', 'nine'), ('x', 'ten')), 1) for form in forms}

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
    title finds no page that can be used), year the release date or year. cast (actor names)
    decides between search results; directors must share a name with the page's directors when
    both are known.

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
    html, movie = _find_movie_page(title, original_title, want_year, directors, cast)
    if html is None:
        return result

    tomatometer, reviewcount = _parse_jsonld_ratings(movie)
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

    consensus = _find_consensus(html, movie)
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


def _directors_match(movie, directors):
    """True when the directors in the movie's JSON-LD and directors share a name, or when either
    list is empty and there is nothing to compare."""
    people = movie.get('director') or []
    if isinstance(people, dict):
        people = [people]
    page = {_normalize(person.get('name', '')) for person in people if isinstance(person, dict)} - {''}
    wanted = {_normalize(name) for name in directors or []} - {''}
    return not page or not wanted or bool(page & wanted)


def _parse_jsonld_movie(html):
    """The JSON-LD object of the movie on an RT page, or None on a page without one."""
    ld_matches = re.findall(
        r'<script\s+type="application/ld\+json"[^>]*>(.*?)</script>',
        html, re.DOTALL)
    for ld_text in ld_matches:
        try:
            data = json.loads(ld_text)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict) and data.get('@type') == 'Movie':
            return data
    return None


def _find_movie_page(title, original_title, year, directors, cast):
    """The HTML of the movie's RT page and its JSON-LD object, or None for both. Searches with the English title first, and with
    the original one when that gives no page, or one that cannot be read, has no movie data or
    lists other directors."""
    queries = [title]
    if original_title and _normalize_title(original_title) != _normalize_title(title):
        queries.append(original_title)
    tried = set()
    for query in queries:
        url = _search_once(query, queries, year, cast)
        if not url or url in tried:
            continue
        tried.add(url)
        html = _fetch_page(url)
        if html is None:
            continue
        movie = _parse_jsonld_movie(html)
        if movie is None:
            _log('RT page {} has no movie data, not used'.format(url), xbmc.LOGWARNING if xbmc else None)
            continue
        if _directors_match(movie, directors):
            return html, movie
        _log('RT page {} lists other directors than {}, not used'.format(
            url, ', '.join(directors)), xbmc.LOGWARNING if xbmc else None)
    _log('No RT page found for "{}" ({})'.format(title, year), xbmc.LOGWARNING if xbmc else None)
    return None, None


def _part_numbers(title):
    """The part numbers in a title: the one after "Part", "Vol.", "Volume" or "Chapter", and the
    one at the end without such a word, as in "Saw III". None for each that is missing."""
    words = re.findall(r'\w+', re.sub(r'\s*\(\d{4}\)\s*$', '', unescape(title or '').casefold()))
    marked = next((_to_number(number) for marker, number in zip(words, words[1:])
                   if marker in PART_MARKERS and _to_number(number) is not None), None)
    last = None
    # "one" or a single letter at the end is more often a word than a number
    if words and (words[-1].isdecimal() or words[-1] in ('ii', 'iii', 'iv', 'vi', 'vii', 'viii', 'ix')) \
            and not (len(words) > 1 and words[-2] in PART_MARKERS):
        last = _to_number(words[-1])
    return marked, last


def _to_number(word):
    """A part number written as 2, II or two, or None. Longer numbers are years and the like."""
    if word.isdecimal():
        return int(word) if len(word) <= 2 else None
    return PART_NUMBERS.get(word)


def _is_other_part(name, titles):
    """True when name carries a part number, and the movie's titles carry only others of the same
    kind. The kinds are not compared: "Mesrine: Public Enemy #1" is "Mesrine: Part II - Public
    Enemy 1" on RT."""
    known = [_part_numbers(title) for title in titles]
    for kind, number in enumerate(_part_numbers(name)):
        numbers = {part[kind] for part in known} - {None}
        if number is not None and numbers and number not in numbers:
            return True
    return False


def _search_once(query, titles, year, cast):
    """One RT search, movie results only, within a year of the movie. titles are all the titles
    known for the movie, query is one of them.

    A result named as the query wins; among several, the one with the most cast members in
    common, and none when they share no cast member. Without such a result, one that shares at
    least MIN_CAST_OVERLAP cast members: RT names some movies by their US title, such as
    "Harry Potter and the Sorcerer's Stone". That one must not be another part by its number,
    since the parts of a series share their cast. RT's own order decides between equal results.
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
        if _normalize_title(name_m.group(1)) == want_title:
            named.append(entry)
        elif not _is_other_part(name_m.group(1), titles):
            others.append(entry)

    if named:
        named.sort(key=lambda entry: entry[:2], reverse=True)
        if len(named) == 1 or named[0][0]:
            _log('Found RT page by search: {}'.format(named[0][2]), xbmc.LOGINFO if xbmc else None)
            return named[0][2]
        _log('{} RT results named "{}" ({}) share no cast member with the movie, none used'.format(
            len(named), query, year), xbmc.LOGWARNING if xbmc else None)
        return ''
    others = [entry for entry in others if entry[0] >= MIN_CAST_OVERLAP]
    if others:
        others.sort(key=lambda entry: entry[:2], reverse=True)
        _log('Found RT page by year and cast: {}'.format(others[0][2]), xbmc.LOGINFO if xbmc else None)
        return others[0][2]
    return ''


def _find_consensus(html, movie):
    for i, pattern in enumerate(CONSENSUS_PATTERNS):
        match = pattern.search(html)
        if match:
            text = match.group(1).strip()
            text = _clean_html(text)
            if text and len(text) > 10 and not text.startswith('Discover reviews'):
                _log('Found consensus with pattern {}: "{}"'.format(i, text[:100]),
                     xbmc.LOGINFO if xbmc else None)
                return text

    consensus = _parse_jsonld_consensus(movie)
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


def _parse_jsonld_ratings(movie):
    """The Tomatometer (All Critics) score and review count in the movie's JSON-LD."""
    rating = movie.get('aggregateRating')
    if not isinstance(rating, dict):
        return None, None
    try:
        score = int(rating.get('ratingValue'))
    except (ValueError, TypeError):
        return None, None
    if not 0 <= score <= 100:
        return None, None
    try:
        count = int(rating.get('reviewCount') or rating.get('ratingCount'))
    except (ValueError, TypeError):
        count = None
    return score, count


def _parse_jsonld_consensus(movie):
    """The Critics' Consensus in the movie's JSON-LD, or an empty text."""
    review = movie.get('review')
    for text in (movie.get('criticsConsensus'), movie.get('reviewBody'),
                 review.get('reviewBody') if isinstance(review, dict) else None):
        if isinstance(text, str) and text and not text.startswith('Discover reviews'):
            return _clean_html(text)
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
