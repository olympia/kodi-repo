import re
import unicodedata
from datetime import datetime, timedelta
from . import api_utils, tmdbapi

ENGLISH = 'en-US'  # what TMDb answers in when a request has no language
MOVIE_PARTS = 'trailers,images,releases,credits,keywords'
# Languages that are not written in Latin letters, or not always
OTHER_ALPHABETS = ('ar', 'be', 'bg', 'bn', 'el', 'fa', 'he', 'hi', 'ja', 'ka', 'ko', 'ml', 'ru', 'sr',
                   'ta', 'th', 'uk', 'zh')

class TMDBMovieScraper(object):
    def __init__(self, url_settings, language, certification_country, search_language="",
                 plot_language=None, tagline_language=None, set_language=None,
                 genres_language=None, originaltitle_language=None, artwork_language=None,
                 trailer_language=None, fetch_sets=True):
        self.url_settings = url_settings
        self.language = language
        self.certification_country = certification_country
        if(search_language == ""):
            self.search_language = language
        else:
            self.search_language = search_language
        self.plot_language = plot_language or language
        self.tagline_language = tagline_language or language
        self.set_language = set_language or language
        self.genres_language = genres_language or language
        self.originaltitle_language = originaltitle_language or 'Original'
        self.artwork_language = artwork_language or language
        self.trailer_language = trailer_language or language
        self.fetch_sets = fetch_sets
        self._urls = None

    @property
    def urls(self):
        if not self._urls:
            self._urls = _load_base_urls(self.url_settings)
        return self._urls

    def search(self, title, year=None):

        def named_as_asked(item):
            return _same_title(item.get('title'), title) or _same_title(item.get('original_title'), title)

        def released_in_year(item):
            return bool(year) and (item.get('release_date') or '').startswith(year)

        def is_best(item):
            return named_as_asked(item) and (not year or released_in_year(item))

        search_media_id = _parse_media_id(title)
        if search_media_id:
            if search_media_id['type'] == 'tmdb':
                result = tmdbapi.get_movie(search_media_id['id'])
                if 'error' in result:
                    return result
                result = [result]
            else:
                result = tmdbapi.find_movie_by_external_id(search_media_id['id'], language=self.search_language)
                if 'error' in result:
                    return result
                result = result.get('movie_results')
        else:
            response = tmdbapi.search_movie(query=title, year=year, language=self.search_language)
            if 'error' in response:
                return response
            result = response['results']
            # get second page if available and if first page doesn't contain an `is_best` result with popularity > 5
            if response['total_pages'] > 1:
                bests = [item for item in result if is_best(item) and item.get('popularity',0) > 5]
                if not bests:
                    response = tmdbapi.search_movie(query=title, year=year, language=self.search_language, page=2)
                    if not 'error' in response:
                        result += response['results']
        urls = self.urls

        if result:
            # A result named as asked comes first, then one first released in the year asked. TMDb
            # matches the year against any of a movie's release dates, so its own order can put
            # Part 1 (2010) before Part 2 (2011) for "Part 2" in 2011, and Kodi takes the first
            # result. Among the best the most popular comes first; otherwise TMDb's order is kept.
            result = sorted(result, key=lambda item: (
                not named_as_asked(item), not released_in_year(item),
                -(item.get('popularity') or 0) if is_best(item) else 0))

        for item in result:
            if item.get('poster_path'):
                item['poster_path'] = urls['preview'] + item['poster_path']
            if item.get('backdrop_path'):
                item['backdrop_path'] = urls['preview'] + item['backdrop_path']
        return result

    def get_details(self, uniqueids):
        media_id = uniqueids.get('tmdb')
        if not media_id:
            imdb_id = uniqueids.get('imdb')
            if not imdb_id:
                return None

            find_results = tmdbapi.find_movie_by_external_id(imdb_id)
            if 'error' in find_results:
                return find_results
            if find_results.get('movie_results'):
                movie = find_results['movie_results'][0]
                media_id = movie['id']
            if not media_id:
                return None

        details = self._gather_details(media_id)
        if not details:
            return None
        if details.get('error'):
            return details
        return self._assemble_details(**details)

    def _gather_details(self, media_id):
        # A request without a language brings the English (en-US) texts, and the images of every
        # language: one with a language brings only the images in that language.
        movie = tmdbapi.get_movie(media_id, append_to_response=MOVIE_PARTS,
                                  language=None if self.language == ENGLISH else self.language)
        if not movie or movie.get('error'):
            return movie
        movie_fallback = movie
        if self.language != ENGLISH:
            movie_fallback = tmdbapi.get_movie(media_id, append_to_response='trailers,images,credits')
            if not movie_fallback or movie_fallback.get('error'):
                # Go on with the first reply: no English texts, and only the images TMDb sent with it
                movie_fallback = {}
        movie['images'] = _merge_images(movie, movie_fallback)

        # The movie in each language a field is wanted in: those above, and a request for each other
        localized = {self.language: movie}
        if movie_fallback:
            localized[ENGLISH] = movie_fallback
        wanted = {self.plot_language, self.tagline_language, self.genres_language,
                  self.originaltitle_language, self.trailer_language} - {'Original'}
        for lang in sorted(wanted.difference(localized)):
            resp = tmdbapi.get_movie(media_id, language=lang, append_to_response='trailers'
                                     if lang == self.trailer_language else None)
            if resp and not resp.get('error'):
                localized[lang] = resp

        # Collection: use set_language (skip if sets are disabled)
        collection = None
        collection_fallback = None
        if self.fetch_sets and movie.get('belongs_to_collection'):
            collection, collection_fallback = self._get_set(movie['belongs_to_collection'].get('id'))

        # Trailer: in trailer_language, falling back to main language then English
        trailer = None
        for source in (localized.get(self.trailer_language), movie, movie_fallback):
            trailer = trailer or _parse_trailer((source or {}).get('trailers') or {})

        return {'movie': movie, 'movie_fallback': movie_fallback, 'collection': collection,
            'collection_fallback': collection_fallback, 'localized': localized, 'trailer': trailer}

    def _get_set(self, collection_id):
        """A movie set in set_language, or None, and in English. As for a movie, the request without
        a language brings the English texts and the images of every language."""
        english = _get_moviecollection(collection_id)
        if self.set_language == ENGLISH:
            collection = english
        else:
            collection = _get_moviecollection(collection_id, self.set_language)
        if not collection or collection.get('error'):
            return None, None  # no set, rather than one without a name
        if not english or english.get('error'):
            english = {}
        collection['images'] = _merge_images(collection, english)
        return collection, english

    def _assemble_details(self, movie, movie_fallback, collection, collection_fallback, localized,
                          trailer):
        credits = movie.get('credits') or movie.get('casts') or {}
        credits_en = movie_fallback.get('credits') or credits
        if self.language.split('-')[0] not in OTHER_ALPHABETS:
            credits = _with_latin_names(credits, credits_en)

        # Pick fields from the per-field language responses, falling back to main, then English
        plot_movie = localized.get(self.plot_language, movie)
        tagline_movie = localized.get(self.tagline_language, movie)
        genres_movie = localized.get(self.genres_language, movie)

        # Determine originaltitle based on language setting
        if self.originaltitle_language == 'Original':
            originaltitle = movie['original_title']
        elif self.originaltitle_language == self.language:
            originaltitle = movie['title']
        else:
            ot_movie = localized.get(self.originaltitle_language)
            originaltitle = ot_movie.get('title', movie['original_title']) if ot_movie else movie['original_title']

        info = {
            'title': movie['title'],
            'originaltitle': originaltitle,
            'plot': plot_movie.get('overview') or movie.get('overview') or movie_fallback.get('overview'),
            'tagline': tagline_movie.get('tagline') or movie.get('tagline') or movie_fallback.get('tagline'),
            'studio': _get_names(movie['production_companies']),
            'genre': _get_names(genres_movie.get('genres', movie.get('genres', []))),
            'country': _get_names(movie['production_countries']),
            'credits': _get_cast_members(credits, 'crew', 'Writing', ['Screenplay', 'Writer', 'Author', 'Novel', 'Story', 'Book', 'Original Story']),
            'director': _get_cast_members(credits, 'crew', 'Directing', ['Director']),
            'premiered': movie['release_date'],
            'tag': _get_names((movie.get('keywords') or {}).get('keywords'))
        }

        certcountry = self.certification_country.upper()
        for country in (movie.get('releases') or {}).get('countries', []):
            if country['iso_3166_1'] == certcountry and country['certification']:
                info['mpaa'] = country['certification']
                break

        if trailer:
            info['trailer'] = trailer
        if collection:
            info['set'] = collection.get('name') or collection_fallback.get('name')
            info['setoverview'] = collection.get('overview') or collection_fallback.get('overview')
        if movie.get('runtime'):
            info['duration'] = movie['runtime'] * 60

        ratings = {'themoviedb': {'rating': float(movie['vote_average']), 'votes': int(movie['vote_count'])}}
        uniqueids = _parse_uniqueids(movie)
        cast = [{
                'name': actor['name'],
                'role': actor['character'],
                'thumbnail': self.urls['original'] + actor['profile_path']
                    if actor['profile_path'] else "",
                'order': actor['order']
            }
            for actor in credits.get('cast', [])
        ]
        available_art = _parse_artwork(movie, collection, self.urls, self.artwork_language)

        # Names in English for the Rotten Tomatoes search: TMDb translates some of them, such as
        # Hayao Miyazaki to Mijazaki Hajao in Hungarian
        _info = {'set_tmdbid': movie['belongs_to_collection'].get('id') if collection else None,
            # for the Rotten Tomatoes search
            'title_en': movie_fallback.get('title') or movie['title'],
            'original_title': movie.get('original_title', ''),
            'year': movie.get('release_date', ''),
            'directors': _get_cast_members(credits_en, 'crew', 'Directing', ['Director']),
            'cast': _get_names(credits_en.get('cast'))}

        return {'info': info, 'ratings': ratings, 'uniqueids': uniqueids, 'cast': cast,
            'available_art': available_art, '_info': _info}

_PUNCTUATION = re.compile(r'[^\w\s]')

def _title_forms(text):
    """A title's forms to compare: lower case, with punctuation dropped, and as spaces.

    So "Harry Potter and the Deathly Hallows: Part 2" matches "... Hallows Part 2", "Spider-Man"
    matches "spider man", and "M*A*S*H" matches "mash".
    """
    text = text.lower()
    return {' '.join(_PUNCTUATION.sub('', text).split()),
            ' '.join(_PUNCTUATION.sub(' ', text).split())}

def _same_title(a, b):
    return bool(a) and bool(b) and not _title_forms(a).isdisjoint(_title_forms(b))

def _parse_media_id(title):
    if title.startswith('tt') and title[2:].isdigit():
        return {'type': 'imdb', 'id':title} # IMDB ID works alone because it is clear
    title = title.lower()
    if title.startswith('tmdb/') and title[5:].isdigit(): # TMDB ID
        return {'type': 'tmdb', 'id':title[5:]}
    elif title.startswith('imdb/tt') and title[7:].isdigit(): # IMDB ID with prefix to match
        return {'type': 'imdb', 'id':title[5:]}
    return None

def _parse_uniqueids(movie):
    uniqueids = {'tmdb': str(movie['id'])}
    if movie.get('imdb_id'):
        uniqueids['imdb'] = movie['imdb_id']
    return uniqueids

def _get_moviecollection(collection_id, language=None):
    if not collection_id:
        return None
    # kept for the other movies of the set
    return api_utils.SESSION.kept(
        ('set', collection_id, language),
        lambda: tmdbapi.get_collection(collection_id, language=language, append_to_response='images'))

def _merge_images(localized, fallback):
    """The images of the fallback reply, which has every language, or for a type missing from it
    those of the localized one."""
    images = localized.get('images') or {}
    all_images = fallback.get('images') or {}
    return {arttype: all_images.get(arttype) or images.get(arttype) or []
            for arttype in ('posters', 'backdrops', 'logos')}

def _parse_artwork(movie, collection, urlbases, language):
    if language:
        # Image languages don't have regional variants
        language = language.split('-')[0]
    posters = []
    landscape = []
    logos = []
    fanart = []
    keyart = []

    if 'images' in movie:
        posters = _build_image_list_with_fallback(movie['images']['posters'], urlbases, language)
        landscape = _build_image_list_with_fallback(movie['images']['backdrops'], urlbases, language)
        logos = _build_image_list_with_fallback(movie['images']['logos'], urlbases, language)
        fanart = _build_list_without_titles(movie['images']['backdrops'], urlbases)
        keyart = _build_list_without_titles(movie['images']['posters'], urlbases)

    setposters = []
    setlandscape = []
    setfanart = []
    setkeyart = []
    if collection and 'images' in collection:
        setposters = _build_image_list_with_fallback(collection['images']['posters'], urlbases, language)
        setlandscape = _build_image_list_with_fallback(collection['images']['backdrops'], urlbases, language)
        setfanart = _build_list_without_titles(collection['images']['backdrops'], urlbases)
        setkeyart = _build_list_without_titles(collection['images']['posters'], urlbases)

    return {'poster': posters, 'landscape': landscape, 'fanart': fanart,
        'set.poster': setposters, 'set.landscape': setlandscape, 'set.fanart': setfanart,
        'clearlogo': logos, 'keyart': keyart, 'set.keyart': setkeyart}

def _build_image_list_with_fallback(imagelist, urlbases, language, language_fallback='en'):
    images = _build_image_list(imagelist, urlbases, [language])

    # Add backup images
    if language != language_fallback:
        images.extend(_build_image_list(imagelist, urlbases, [language_fallback]))

    # Add any images if nothing set so far
    if not images:
        images = _build_image_list(imagelist, urlbases)

    return images

def _build_list_without_titles(imagelist, urlbases):
    return _build_image_list(imagelist, urlbases, ['xx', None])

def _build_image_list(imagelist, urlbases, languages=[]):
    result = []
    for img in imagelist:
        if languages and img['iso_639_1'] not in languages:
            continue
        if img['file_path'].endswith('.svg'):
            continue
        result.append({
            'url': urlbases['original'] + img['file_path'],
            'preview': urlbases['preview'] + img['file_path'],
            'lang': img['iso_639_1']
        })
    return result

def _get_date_numeric(datetime_):
    return (datetime_ - datetime(1970, 1, 1)).total_seconds()

# TMDb's documented image base, used when its configuration cannot be read
TMDB_IMAGE_BASE = 'https://image.tmdb.org/t/p/'

def _load_base_urls(url_settings):
    urls = {}
    urls['original'] = url_settings.getSettingString('originalUrl')
    urls['preview'] = url_settings.getSettingString('previewUrl')
    last_updated = url_settings.getSettingString('lastUpdated')
    try:
        stale = float(last_updated) < _get_date_numeric(datetime.now() - timedelta(days=30))
    except ValueError:
        stale = True
    if urls['original'] and urls['preview'] and not stale:
        return urls
    conf = tmdbapi.get_configuration()
    base = None
    if conf and 'error' not in conf:
        base = (conf.get('images') or {}).get('secure_base_url')
    if not base:
        # The URLs stored, or TMDb's documented base. Nothing is saved, so a later call asks
        # TMDb again.
        if urls['original'] and urls['preview']:
            return urls
        return {'original': TMDB_IMAGE_BASE + 'original', 'preview': TMDB_IMAGE_BASE + 'w780'}
    fetched = {'original': base + 'original', 'preview': base + 'w780'}
    if fetched != urls:
        url_settings.setSetting('originalUrl', fetched['original'])
        url_settings.setSetting('previewUrl', fetched['preview'])
    url_settings.setSetting('lastUpdated', str(_get_date_numeric(datetime.now())))
    return fetched

def _parse_trailer(trailers):
    if trailers.get('youtube'):
        return 'plugin://plugin.video.youtube/play/?video_id='+trailers['youtube'][0]['source']
    return None

def _get_names(items):
    return [item['name'] for item in items] if items else []

def _is_latin(name):
    return any('LATIN' in unicodedata.name(char, '') for char in name or '')

def _with_latin_names(credits, credits_en):
    """The credits with the English name of each person who has none in Latin letters: for some
    people without a name in the language asked for, TMDb sends the original one, such as the
    Korean one of Park Chan-wook."""
    names_en = {person.get('id'): person['name'] for part in ('cast', 'crew')
                for person in credits_en.get(part) or [] if _is_latin(person['name'])}
    return {part: [person if _is_latin(person['name'])
                   else dict(person, name=names_en.get(person.get('id'), person['name']))
                   for person in credits.get(part) or []]
            for part in ('cast', 'crew')}

def _get_cast_members(casts, casttype, department, jobs):
    result = []
    if casttype in casts:
        for cast in casts[casttype]:
            if cast['department'] == department and cast['job'] in jobs and cast['name'] not in result:
                result.append(cast['name'])
    return result
