# -*- coding: UTF-8 -*-
#
# Copyright (C) 2024, Team Kodi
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
#
# IMDb GraphQL API client for fetching plot, tagline, outline, cast,
# certifications, and other data.

"""
Fetches movie data from IMDb's GraphQL API (api.graphql.imdb.com).
"""

import json

from urllib.request import Request

try:
    import xbmc
except ModuleNotFoundError:
    xbmc = None

from . import get_imdb_id
from . import api_utils

# api.graphql.imdb.com is the host IMDb's own clients use for API traffic and it
# accepts plain server-side requests. graphql.imdb.com (the website's endpoint)
# sits behind a WAF that answers 403 to any request without browser cookies.
GRAPHQL_URL = 'https://api.graphql.imdb.com/'

# x-imdb-client-name identifies the caller as an IMDb web client; without it the
# endpoint rejects the request.
HEADERS = {
    'Content-Type': 'application/json',
    'x-imdb-client-name': 'imdb-web-next-localized',
    'User-Agent': 'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:47.0) '
                  'Gecko/20100101 Firefox/47.0',
    'Accept': 'application/json',
    'Accept-Encoding': 'identity',
}

# Name of the operation in MOVIE_QUERY, sent as operationName in the payload.
MOVIE_QUERY_NAME = 'GetMovieDetails'

# Full GraphQL query — plot, outline, tagline, cast with photos, certifications
MOVIE_QUERY = '''
query GetMovieDetails($id: ID!) {
  title(id: $id) {
    titleText { text }
    originalTitleText { text }
    releaseDate { year month day }
    countriesOfOrigin { countries { id text } }
    primaryImage { url }
    plot {
      plotText { plainText }
    }
    summaries: plots(first: 5, filter: {spoilers: EXCLUDE_SPOILERS}) {
      edges {
        node {
          plotText { plainText }
        }
      }
    }
    allPlots: plots(first: 10) {
      edges {
        node {
          plotText { plainText }
        }
      }
    }
    taglines(first: 3) {
      edges {
        node {
          text
        }
      }
    }
    ratingsSummary {
      aggregateRating
      voteCount
      topRanking { rank }
    }
    metacritic {
      metascore { score reviewCount }
    }
    titleGenres {
      genres {
        genre {
          text
        }
      }
    }
    runtime {
      seconds
    }
    certificate {
      rating
      country {
        id
        text
      }
    }
    certificates(first: 50) {
      edges {
        node {
          rating
          country {
            id
            text
          }
        }
      }
    }
    credits(first: 50, filter: { categories: ["actor", "actress"] }) {
      edges {
        node {
          name {
            id
            nameText { text }
            primaryImage {
              url
              width
              height
            }
          }
          ... on Cast {
            characters {
              name
            }
          }
        }
      }
    }
    directors: credits(first: 10, filter: { categories: ["director"] }) {
      edges {
        node {
          name {
            id
            nameText { text }
          }
        }
      }
    }
    writers: credits(first: 10, filter: { categories: ["writer"] }) {
      edges {
        node {
          name {
            id
            nameText { text }
          }
        }
      }
    }
  }
}
'''

# Small stand-alone query used only when genres are wanted in a language other
# than English. It is sent as a separate request because the localization
# headers affect the whole response (title, outline and certificate too), and
# the main query must stay in the source language the other settings expect.
GENRES_QUERY = '''
query GetMovieGenres($id: ID!) {
  title(id: $id) {
    titleGenres {
      genres {
        genre {
          text
        }
      }
    }
  }
}
'''

GENRES_QUERY_NAME = 'GetMovieGenres'

# Languages IMDb actually translates genre names into. Anything else silently
# returns English, so there is no point spending a request on it. Measured
# against the live API, 2026-09-13.
LOCALIZED_GENRE_LANGUAGES = (
    'de-DE', 'en-US', 'es-ES', 'es-MX', 'fr-CA', 'fr-FR', 'hi-IN',
    'it-IT', 'ja-JP', 'ko-KR', 'pt-BR', 'pt-PT', 'zh-CN', 'zh-TW',
)


def _log(msg, level=None):
    if xbmc:
        if level is None:
            level = xbmc.LOGDEBUG
        xbmc.log('[metadata.universal.python] IMDb GraphQL: {}'.format(msg), level)


def _graphql_request(query, variables, operation_name=None, extra_headers=None):
    """Send a GraphQL request to IMDb and return parsed JSON response."""
    body_dict = {'query': query, 'variables': variables}
    if operation_name:
        body_dict['operationName'] = operation_name
    payload = json.dumps(body_dict).encode('utf-8')
    req = Request(GRAPHQL_URL, data=payload)
    headers = dict(HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    for k, v in headers.items():
        req.add_header(k, v)
    # 15 s timeout, one retry after a failure that may pass; fetch() logs the failures
    result, error = api_utils.fetch(req, json.loads, timeout=15)
    return error if error is not None else result


def _get_names(edges):
    """The names of the people in the edges of a credits connection, without empty ones."""
    names = [(((edge.get('node') or {}).get('name') or {}).get('nameText') or {}).get('text')
             for edge in edges]
    return [name for name in names if name]


def _require_texts(values):
    """Raise TypeError when a value is not text. It has to fail here, where scraper.py keeps the
    movie without this source, and not later when the value reaches Kodi."""
    for value in values:
        if not isinstance(value, str):
            raise TypeError('IMDb sent {!r} instead of a text'.format(value))


def _require_text_fields(result):
    """_require_texts() for every text in the result of get_details()."""
    info = result.get('info', {})
    texts = [info[key] for key in ('title', 'premiered', 'poster_url', 'outline', 'plot', 'tagline',
                                   'mpaa') if key in info]
    texts += info.get('genres', []) + info.get('countries', [])
    texts += result.get('certifications', {}).values()
    texts += result.get('directors', []) + result.get('writers', [])
    texts += [actor[key] for actor in result.get('cast', []) for key in ('name', 'role', 'thumbnail')]
    if 'original_title' in result:
        texts.append(result['original_title'])
    _require_texts(texts)


def get_details(uniqueids, include_spoilers=False):
    """Fetch movie details from IMDb GraphQL API.

    Args:
        uniqueids: dict with 'imdb' key
        include_spoilers: if True, the 'plot' field returns the best spoiler
            summary (IMDb's full synopsis) when available; otherwise it returns
            the best spoiler-free summary. 'outline' is always the short
            outline shown at the top of IMDb's title page.

    Returns dict with optional keys:
      'info': plot, outline, tagline, genres, mpaa, title, premiered, ...
      'ratings': imdb rating/votes
      'cast': list of cast dicts with name, role, thumbnail, order
      'directors': list of director names
      'writers': list of writer names
      'certifications': dict of country_code -> rating
    """
    imdb_id = get_imdb_id(uniqueids)
    if not imdb_id:
        return {}

    _log('Fetching details for {}'.format(imdb_id))
    response = _graphql_request(MOVIE_QUERY, {'id': imdb_id},
                                operation_name=MOVIE_QUERY_NAME)

    if 'error' in response:
        return {'error': response['error']}

    # Check for GraphQL-level errors
    if 'errors' in response and response['errors']:
        messages = [e.get('message', 'Unknown GraphQL error') for e in response['errors']]
        error_msg = ' | '.join(messages)
        _log('GraphQL error for {}: {}'.format(imdb_id, error_msg),
             xbmc.LOGERROR if xbmc else None)
        # Still try to use partial data if available
        if not (response.get('data') or {}).get('title'):
            return {'error': error_msg}

    title_data = (response.get('data') or {}).get('title')
    if not title_data:
        _log('No title data in response for {}'.format(imdb_id))
        return {}

    result = {}
    info = {}

    # Title
    title_text = (title_data.get('titleText') or {}).get('text', '')
    if title_text:
        info['title'] = title_text

    # Release date → premiered (YYYY-MM-DD)
    release = title_data.get('releaseDate')
    if release and release.get('year'):
        y = release['year']
        m = release.get('month')
        d = release.get('day')
        if m and d:
            info['premiered'] = '{:04d}-{:02d}-{:02d}'.format(y, m, d)
        elif m:
            info['premiered'] = '{:04d}-{:02d}-01'.format(y, m)
        else:
            info['premiered'] = '{:04d}-01-01'.format(y)

    # Countries of origin
    countries_data = (title_data.get('countriesOfOrigin') or {}).get('countries', [])
    if countries_data:
        info['countries'] = [c['text'] for c in countries_data if c.get('text')]

    # Primary image (poster)
    primary_image = title_data.get('primaryImage')
    if primary_image and primary_image.get('url'):
        info['poster_url'] = primary_image['url']

    # Plot outline — always the short text shown at the top of IMDb's title
    # page (title.plot scalar). This is the IMDb "Outline" plot type.
    outline_text = ''
    plot_data = title_data.get('plot')
    if plot_data and plot_data.get('plotText'):
        outline_text = plot_data['plotText'].get('plainText', '') or ''
    if outline_text:
        info['outline'] = outline_text

    # Longer plot — choose from the plots connection.
    #   summaries: best spoiler-free summary
    #   synopsis:  best spoiler summary (IMDb's full "Synopsis" plot type),
    #              computed as allPlots minus summaries
    summary_texts = []
    for edge in ((title_data.get('summaries') or {}).get('edges', []) or []):
        text = ((edge.get('node') or {}).get('plotText') or {}).get('plainText', '')
        if text:
            summary_texts.append(text)

    all_texts = []
    for edge in ((title_data.get('allPlots') or {}).get('edges', []) or []):
        text = ((edge.get('node') or {}).get('plotText') or {}).get('plainText', '')
        if text:
            all_texts.append(text)

    best_summary = max(summary_texts, key=len) if summary_texts else ''
    summary_set = set(summary_texts)
    spoiler_candidates = [t for t in all_texts if t not in summary_set]
    best_spoiler = max(spoiler_candidates, key=len) if spoiler_candidates else ''

    if include_spoilers:
        plot_text = best_spoiler or best_summary or outline_text
    else:
        plot_text = best_summary or outline_text
    if plot_text:
        info['plot'] = plot_text

    # Tagline
    taglines_edges = (title_data.get('taglines') or {}).get('edges', [])
    first_tagline = next((edge['node']['text'] for edge in taglines_edges
                          if (edge.get('node') or {}).get('text')), '')
    if first_tagline:
        info['tagline'] = first_tagline

    # Genres
    # Title.titleGenres -> genres[] -> genre { text }. There is no plain
    # `genres` field on Title; requesting one makes IMDb reject the whole query.
    genres_data = (title_data.get('titleGenres') or {}).get('genres', [])
    if genres_data:
        info['genres'] = [g['genre']['text'] for g in genres_data
                          if (g.get('genre') or {}).get('text')]

    # Default certification
    cert_data = title_data.get('certificate')
    if cert_data and cert_data.get('rating'):
        info['mpaa'] = cert_data['rating']

    # Top 250 rank — only if the movie is actually in the top 250
    ratings_summary = title_data.get('ratingsSummary') or {}
    top_ranking = ratings_summary.get('topRanking') or {}
    rank = top_ranking.get('rank')
    if isinstance(rank, int) and 1 <= rank <= 250:
        info['top250'] = rank

    if info:
        result['info'] = info

    # Certifications by country
    certs_edges = (title_data.get('certificates') or {}).get('edges', [])
    if certs_edges:
        certifications = {}
        for edge in certs_edges:
            node = edge.get('node') or {}
            country = (node.get('country') or {}).get('id', '')
            rating = node.get('rating', '')
            if country and rating:
                certifications[country.upper()] = rating
        if certifications:
            result['certifications'] = certifications

    # Ratings
    ratings_data = title_data.get('ratingsSummary')
    if ratings_data and ratings_data.get('aggregateRating'):
        result['ratings'] = {
            'imdb': {
                'rating': float(ratings_data['aggregateRating']),
                'votes': int(ratings_data.get('voteCount', 0))
            }
        }

    # MetaCritic score (0-100) and its review count
    metascore = (title_data.get('metacritic') or {}).get('metascore') or {}
    if metascore.get('score') is not None:
        result.setdefault('ratings', {})['metacritic'] = {
            'rating': float(metascore['score']) / 10.0,
            'votes': int(metascore.get('reviewCount') or 0)
        }

    # Original title, for the Rotten Tomatoes search in the IMDb fallback mode
    original_text = (title_data.get('originalTitleText') or {}).get('text', '')
    if original_text:
        result['original_title'] = original_text

    # Cast with photos
    cast_edges = (title_data.get('credits') or {}).get('edges', [])
    if cast_edges:
        cast = []
        for i, edge in enumerate(cast_edges):
            node = edge.get('node') or {}
            name_data = node.get('name') or {}
            name = (name_data.get('nameText') or {}).get('text', '')
            if not name:
                continue
            characters = node.get('characters')
            role = (characters[0] or {}).get('name') or '' if characters else ''
            thumbnail = ''
            primary_image = name_data.get('primaryImage')
            if primary_image and primary_image.get('url'):
                thumbnail = primary_image['url']
            cast.append({
                'name': name,
                'role': role,
                'thumbnail': thumbnail,
                'order': i
            })
        if cast:
            result['cast'] = cast

    # Directors
    dir_edges = (title_data.get('directors') or {}).get('edges', [])
    if dir_edges:
        result['directors'] = _get_names(dir_edges)

    # Writers
    wr_edges = (title_data.get('writers') or {}).get('edges', [])
    if wr_edges:
        result['writers'] = _get_names(wr_edges)

    _require_text_fields(result)
    return result


def get_genres(uniqueids, language):
    """Fetch genre names in `language` with a separate, localized request.

    Only genres are requested, because the IMDb localization headers also
    change the title, the outline and the certificate in the response.

    Returns a list of genre names, or [] when the language is not one IMDb
    translates, when there is no IMDb ID, or when the request fails. The caller
    then keeps whatever the main (English) query returned.
    """
    if not language or language == 'en-US':
        return []
    if language not in LOCALIZED_GENRE_LANGUAGES:
        _log('IMDb does not translate genres into {}, keeping English'.format(language))
        return []

    imdb_id = get_imdb_id(uniqueids)
    if not imdb_id:
        return []

    country = language.split('-')[-1]
    extra_headers = {
        'X-Imdb-User-Language': language,
        'X-Imdb-User-Country': country,
    }
    _log('Fetching {} genres for {}'.format(language, imdb_id))
    response = _graphql_request(GENRES_QUERY, {'id': imdb_id},
                                operation_name=GENRES_QUERY_NAME,
                                extra_headers=extra_headers)

    if 'error' in response:
        _log('Localized genre request failed: {}'.format(response['error']),
             xbmc.LOGWARNING if xbmc else None)
        return []

    title_data = (response.get('data') or {}).get('title')
    if not title_data:
        return []

    genres_data = (title_data.get('titleGenres') or {}).get('genres', [])
    genres = [g['genre']['text'] for g in genres_data
              if (g.get('genre') or {}).get('text')]
    _require_texts(genres)
    return genres
