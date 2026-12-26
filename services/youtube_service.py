import os
import time
import logging
import tempfile
import subprocess
import threading
import re
import requests

from services.api_usage_tracker import record_api_usage
from services.key_rotation import KeyRotator

logger = logging.getLogger(__name__)

# Le fournisseur decoupe lui-meme, cote serveur. On ne demande donc que 30 secondes de son
# a partir de la 30e, au lieu de telecharger 4 minutes pour en jeter 95%. Demarrer a 30s et
# non a 0 evite les intros et les tags vocaux, qui degradent l'empreinte ACRCloud.
#
# Le fichier rendu fait ~730 Ko en Ogg/Opus 64 kbps. Mesure du 20/08 sur b6sEej3QfyU :
# 115,0 s et 2 043 233 octets sans decoupage, 40,0 s et 732 722 octets avec. Le decoupage
# est donc bien applique cote serveur, meme si le champ "size" de la reponse, lui, renvoie
# la taille du morceau entier dans les deux cas.
TRIM_START_S = 30
TRIM_DURATION_S = 30
AUDIO_QUALITY = 251          # itag YouTube : opus 64 kbps

# Le lien renvoye repond 404 tant que le fichier n'est pas fabrique, exactement comme chez
# le fournisseur precedent. La difference est le DELAI : l'endpoint rend la main en ~18 s
# et le fichier est disponible ~2 s plus tard, soit 20 s en tout. Mesure du 20/08 sur
# 6GmJfKJoFm0, une video jamais demandee a ce fournisseur, donc sans cache possible.
#
# Chez le fournisseur precedent la meme mesure donnait ~300 s, ce qui consommait a lui seul
# la totalite du budget d'un scan et ne laissait rien a ACRCloud ni a Spotify. C'etait la
# cause de l'incident des 19 et 20 aout, pas un bug de ce fichier.
#
# 90 s de budget, soit 45 fois le delai constate. Il ne s'agit pas d'esperer mieux : si le
# fichier n'est pas la au bout de 90 s, c'est que le fournisseur est en panne, et attendre
# davantage ne fait que retarder l'echec.
PREP_BUDGET_S = 90
# A longer clip (several ACRCloud samples cut from one download). The provider builds the file BEFORE
# it answers with the links, so the file is there at once: at most 1.2 s after them on 38 scans from
# 24/11 to 07/12. The one scan that waited (08/12) got links to a file that never came, through 150 s.
# 30 s is therefore enough; past it, the caller falls back to the single 30 s sample (founder, 08/12).
LONG_PREP_BUDGET_S = 30
POLL_EVERY_S = 3
SEGMENT_LEN_S = 30
# Shorter than this and a sample is just the tail of the clip: not worth an ACRCloud request.
MIN_SEGMENT_BYTES = {'mp3': 128 * 1024, 'wav': 256 * 1024}

# 2026-12-20 18:26 UTC: youtube-video-fast-downloader-24-7 went down on its own side (120 s read timeouts on every
# account, a Cloudflare 522, a 500 after 105 s, "cURL Error: Operation timed out") and, with no second provider,
# every scan failed after about 6 minutes. Two answers:
#  * a provider-side failure (network error, timeout, any answer but 200, 403 or 429) sets the provider aside for
#    SYNC_DOWN_PAUSE_S: the next scans skip it at once instead of waiting 2 x 120 s for the same failure;
#  * the full track is then taken from youtube-mp3-audio-video-downloader (/get_mp3_download_link), the provider
#    used before 2026-08-20, and the samples are cut from it locally. Measured that evening: link in 3.8 s, the
#    2.7 MB MP3 of the beat that had failed served 47.5 s later. One request of its quota per beat; only the
#    accounts subscribed to it answer (777asthma on 2026-12-20, Basic plan, 100 a month), the others 403.
SYNC_DOWN_PAUSE_S = 5 * 60
FALLBACK_HOST = "youtube-mp3-audio-video-downloader.p.rapidapi.com"
FALLBACK_PREP_BUDGET_S = 150
FALLBACK_POLL_EVERY_S = 4
# 2026-12-21 (engine 2.0.18): from 17:27 UTC both providers above failed on every video (the first one 500, 429 "Maximum
# proxy retries" or 120 s timeouts; FALLBACK_HOST 404 on every video), for more than two hours. They share one infrastructure
# (see __init__), so they fall together. youtube-mp3-2025 serves its files from another CDN (cdn-ytb-*.zm.io.vn) and kept
# working: measured at 19:40 UTC on b3fNM7W_JT4, a beat both others had failed, link in 5.4 s and the 2.95 MB M4A 50 s later.
# It is the provider this engine used before 2026-08-20 (commits 1b5add0, 89b8afc). Asked first among the fallbacks, on
# 777asthma (Basic plan, 300 a month on 2026-12-21) then the other accounts subscribed to it.
MP3_2025_HOST = "youtube-mp3-2025.p.rapidapi.com"
MP3_2025_ASKS = 3            # asks per download, each on the next account ("Not found data" at random, 2026-12-21)
MP3_2025_ASK_AGAIN_S = 6     # wait before the next ask
# 2026-12-26 (engine 2.0.20): youtube-mp36 (rapidapi.com/niketagup/api/youtube-mp36) is asked FIRST. Measured that day on
# type beats never scanned by BeatLink: the whole track as an MP3 128 kbps in 0.4 to 4.6 s (median 0.85 s, 10 of 10) when the
# provider had already converted it, 3.7 to 10 s (6 of 6) for videos uploaded under an hour before, against about 50 s for the
# fast-downloader above (36 s before it even answers, 18 s in August). GET /dl?id= answers status "processing" until the file
# is built (ask again after 1 s, its own documentation), then "ok" with a link. The link answers 404 unless the request carries
# a browser User-Agent AND its Referer (the provider's anti-hotlink rule, its tutorial "how to whitelist and solve 404"); that
# is why it was rejected on 2026-12-21. On ryuklol724 (founder, 2026-12-26: free plan, 300 requests a month, every "processing"
# poll is one; he upgrades to Pro, 20 USD for 300,000, when it gets close). Its quota headers are singular
# (X-RateLimit-Request-*), renamed below so the usage row and the step-aside at 1 left work as for the other APIs: once spent,
# every scan goes back to the providers below by itself.
MP36_HOST = "youtube-mp36.p.rapidapi.com"
MP36_HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
                              'Chrome/120.0 Safari/537.36',
                'Referer': f'https://{MP36_HOST}/'}
MP36_POLL_EVERY_S = 1
MP36_BUDGET_S = 30           # 10 s at most on 16 measured; past 30 s the next provider is asked
MP36_MIN_BYTES = 50 * 1024

# A beat whose fallback download just failed is not asked again for this long (the segments path and the single
# sample path would otherwise spend two requests and two waits on the same failure).
FALLBACK_RETRY_AFTER_S = 10 * 60

def _iso8601_seconds(duration):
    """PT4M13S → 253. Returns 0 for anything unparseable, which drops the video rather
    than letting an unknown length through as if it were a full beat."""
    m = re.match(r'^P(?:(\d+)D)?T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$', duration or '')
    if not m:
        return 0
    d, h, mi, sec = (int(x) if x else 0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + sec


class YouTubeService:
    """
    YouTube service using:
    1. YouTube Data API v3 for metadata
    2. RapidAPI (youtube-mp3-2025) for M4A download
    """

    def __init__(self):
        self._tl = threading.local()   # per-scan timing of the last download (see last_timing)
        self.temp_dir = tempfile.gettempdir()
        self.api_key = os.getenv("YOUTUBE_API_KEY")
        # RapidAPI key (account-wide, same key covers both hosts below). Set RAPIDAPI_KEY on Render.
        self.rapidapi_key = os.getenv("RAPIDAPI_KEY")
        # youtube-video-fast-downloader-24-7. Une seule requete par scan : l'endpoint
        # /download_audio rend un lien, et les sondages de ce lien tapent directement le CDN
        # du fournisseur, hors marketplace, donc ne consomment pas de quota.
        #
        # Le fournisseur precedent (youtube-mp3-audio-video-downloader) a ete retire. Ce
        # n'etait pas une panne passagere : sa route synchrone /download-m4a est classee
        # Deprecated chez lui et repond 524 apres 125 s, et sa route asynchrone mettait
        # jusqu'a 300 s a fabriquer le fichier alors qu'un scan entier n'a que 300 s. Les
        # deux fournisseurs partagent d'ailleurs la meme infrastructure (memes hotes CDN
        # s7.12388101.xyz et s7.postixx.de, meme format de hash) : c'est le meme service
        # revendu deux fois. Ce qui change ici, et qui seul justifie la bascule, c'est que
        # cette fiche expose trim_start_time / trim_duration, donc un fragment a fabriquer
        # au lieu d'un morceau entier.
        self.rapidapi_sync_host = "youtube-video-fast-downloader-24-7.p.rapidapi.com"
        # Le rotateur prend toujours le premier compte utilisable de la liste. Un compte non
        # abonne a cette API repond 403 et est redemande une heure plus tard : l'abonner sur
        # RapidAPI suffit, sans code ni redemarrage.
        # Since 2026-12-20 (founder: "on peut arreter les rotations et ce focus sur ryuk"), every download goes through ryuklol724,
        # the account on the Pro plan (12,000 a month, renews on the 19th), and through no other account. Before, the rotation took
        # the first usable account of prodconnect512 > 777asthma > ... > ryuklol724: when 777asthma's free quota reset, it took the
        # downloads back, timed out on Wiktor's scan of 20:19 UTC and failed it while ryuklol724 had 11,950 left.
        self.sync_key_rotator = KeyRotator('youtube-video-fast-downloader-24-7',
                                           'ryuklol724@gmail.com', 'RAPIDAPI_KEY_POOL_4', use_pool=False)
        # The second provider, used only while the first is set aside (see SYNC_DOWN_PAUSE_S). One account, the only one subscribed
        # to it (777asthma, Basic plan, 100 a month): no rotation through accounts that answer 403 either.
        self.fallback_key_rotator = KeyRotator('youtube-mp3-audio-video-downloader',
                                               '777asthma@gmail.com', 'RAPIDAPI_KEY_POOL_2', use_pool=False)
        # The third provider (MP3_2025_HOST), asked first while the first one is set aside. A free account answers 403 when it is not
        # subscribed and is skipped for an hour, so the pool costs nothing on the accounts that are not.
        self.mp3_2025_key_rotator = KeyRotator('youtube-mp3-2025', '777asthma@gmail.com', 'RAPIDAPI_KEY_POOL_2', use_pool=True)
        # The first provider since 2026-12-26 (MP36_HOST), on ryuklol724 only, no rotation (founder, 2026-12-20).
        self.mp36_key_rotator = KeyRotator('youtube-mp36', 'ryuklol724@gmail.com', 'RAPIDAPI_KEY_POOL_4', use_pool=False)
        self._sync_down_until = 0.0
        self._fallback_failed = {}   # video_id -> epoch of its last failed fallback download
        self._sync_failed = {}       # video_id -> epoch of the first provider's last 4xx on it (that video only)

        if self.api_key:
            logger.info("✅ YOUTUBE_API_KEY configured")
        else:
            logger.warning("⚠️ YOUTUBE_API_KEY not set")
        
        if self.rapidapi_key:
            logger.info("✅ RAPIDAPI_KEY configured (YouTube Downloader)")
        else:
            logger.error("❌ RAPIDAPI_KEY not set")
        
        logger.info(f"📁 Temp directory: {self.temp_dir}")
        logger.info(f"🎬 Using RapidAPI: {self.rapidapi_sync_host} (trim {TRIM_START_S}s+{TRIM_DURATION_S}s, quality {AUDIO_QUALITY})")

    def _extract_video_id(self, url):
        """Extract video ID from various YouTube URL formats"""
        patterns = [
            r'(?:v=|\/)([0-9A-Za-z_-]{11})',
            r'youtu\.be\/([0-9A-Za-z_-]{11})',
            r'^([0-9A-Za-z_-]{11})$'
        ]
        for pattern in patterns:
            match = re.search(pattern, url)
            if match:
                return match.group(1)
        return None

    def search_type_beats(self, niche, published_after, min_views=30000, want=10):
        """Find the most-watched "{niche} type beat" videos published since a date.

        Used to auto-fill the scanner's suggestions for a niche nobody has curated by
        hand. Ordered by view count, never by date: views are the only signal available
        up front that a beat had enough reach to have real buyers behind it.

        QUOTA — the reason this must never be called per user. search.list costs 100 units
        against a 10,000/day quota, while the videos.list below and every scan's metadata
        lookup cost 1. One careless call per session would starve the scanner itself, so
        the caller is expected to cache the result per niche, not per user.

        Two calls on purpose: search.list won't return view counts, so the ids it gives
        back are re-read through videos.list (1 unit for up to 50) to get statistics and
        duration. That is also what lets Shorts be dropped — a 40-second clip is not a
        beat anyone bought.
        """
        if not self.api_key:
            return {'success': False, 'error': 'missing_api_key', 'message': 'YOUTUBE_API_KEY non configurée'}

        query = f"{niche} type beat".strip()
        try:
            search = requests.get(
                "https://www.googleapis.com/youtube/v3/search",
                params={
                    "part": "id",
                    "type": "video",
                    "q": query,
                    "order": "viewCount",
                    "publishedAfter": published_after,
                    "maxResults": 50,
                    "key": self.api_key,
                },
                timeout=20,
            )
            record_api_usage('youtube-data-api', search.headers)
            if search.status_code != 200:
                logger.error(f"❌ YouTube search failed ({search.status_code}) for '{query}': {search.text[:300]}")
                return {'success': False, 'error': 'api_error', 'message': f'YouTube search error: {search.status_code}'}

            ids = [i['id']['videoId'] for i in search.json().get('items', []) if i.get('id', {}).get('videoId')]
            if not ids:
                return {'success': True, 'query': query, 'videos': []}

            details = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={
                    "id": ",".join(ids[:50]),
                    "part": "snippet,statistics,contentDetails",
                    "key": self.api_key,
                },
                timeout=20,
            )
            record_api_usage('youtube-data-api', details.headers)
            if details.status_code != 200:
                logger.error(f"❌ YouTube videos lookup failed ({details.status_code})")
                return {'success': False, 'error': 'api_error', 'message': f'YouTube API error: {details.status_code}'}

            out = []
            for item in details.json().get('items', []):
                stats = item.get('statistics', {})
                snip = item.get('snippet', {})
                views = int(stats.get('viewCount', 0) or 0)
                if views < min_views:
                    continue
                if _iso8601_seconds(item.get('contentDetails', {}).get('duration', '')) < 90:
                    continue  # Short / teaser, not a beat
                thumbs = snip.get('thumbnails', {})
                thumb = (thumbs.get('high') or thumbs.get('medium') or thumbs.get('default') or {}).get('url')
                out.append({
                    'video_id': item['id'],
                    'youtube_url': f"https://www.youtube.com/watch?v={item['id']}",
                    'title': snip.get('title'),
                    'author': snip.get('channelTitle'),
                    'thumbnail_url': thumb,
                    'views_number': views,
                    'published_at': snip.get('publishedAt'),
                })

            out.sort(key=lambda v: v['views_number'], reverse=True)
            logger.info(f"🔎 '{query}' → {len(out)} usable of {len(ids)} results (min {min_views} views)")
            return {'success': True, 'query': query, 'videos': out[:want]}

        except Exception as e:
            logger.error(f"❌ YouTube search error for '{query}': {e}", exc_info=True)
            return {'success': False, 'error': 'search_failed', 'message': str(e)}


    def get_video_info(self, youtube_url):
        """
        Fetch video metadata using YouTube Data API v3
        """
        video_id = self._extract_video_id(youtube_url)
        
        if not video_id:
            return {
                'success': False,
                'error': 'invalid_url',
                'message': 'URL YouTube invalide'
            }
        
        if not self.api_key:
            return {
                'success': False,
                'error': 'missing_api_key',
                'message': 'YOUTUBE_API_KEY non configurée'
            }
        
        try:
            logger.info(f"📋 Fetching metadata for video {video_id}...")
            
            response = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={
                    "id": video_id,
                    "part": "snippet,statistics",
                    "key": self.api_key
                },
                timeout=15
            )
            
            if response.status_code != 200:
                logger.error(f"❌ YouTube API error: {response.status_code}")
                try:
                    error_data = response.json()
                    logger.error(f"Error details: {error_data}")
                except:
                    logger.error(f"Response text: {response.text[:500]}")
                return {
                    'success': False,
                    'error': 'api_error',
                    'message': f'YouTube API error: {response.status_code}'
                }
            
            data = response.json()
            items = data.get('items', [])
            
            if not items:
                return {
                    'success': False,
                    'error': 'video_unavailable',
                    'message': 'Vidéo introuvable, privée ou supprimée'
                }
            
            snippet = items[0].get('snippet', {})
            statistics = items[0].get('statistics', {})
            thumbnails = snippet.get('thumbnails', {})
            
            # Get best quality thumbnail
            thumbnail = ''
            for quality in ('maxres', 'high', 'medium', 'default'):
                if quality in thumbnails:
                    thumbnail = thumbnails[quality].get('url', '')
                    break
            
            title = snippet.get('title', 'Unknown Title')
            logger.info(f"✅ Metadata retrieved: {title[:60]}")
            
            return {
                'success': True,
                'title': title,
                'author': snippet.get('channelTitle', 'Unknown Author'),
                'views': int(statistics.get('viewCount', 0)),
                'thumbnail': thumbnail,
                'duration': 0,
                # ISO time the video went online: a song released before it cannot be one of its buyers.
                'published_at': snippet.get('publishedAt'),
            }
            
        except requests.exceptions.Timeout:
            logger.error("❌ YouTube API timeout (15s)")
            return {
                'success': False,
                'error': 'timeout',
                'message': 'YouTube API timeout'
            }
            
        except Exception as e:
            logger.error(f"❌ Error fetching video info: {str(e)}", exc_info=True)
            return {
                'success': False,
                'error': 'unknown_error',
                'message': f'Error: {str(e)}'
            }

    def _fetch_raw_via_sync_api(self, video_id, raw_path, trim_start=None, trim_duration=None):
        """Une requete RapidAPI, puis le fichier deja decoupe a 30 secondes.

        GET /download_audio/{id}?quality=251&trim_start_time=30&trim_duration=30 bloque
        ~18 s puis repond :

            {"size": ..., "bitrate": 64000, "type": "audio",
             "mime": "audio/m4a; codecs=...",          <- mensonge, le fichier est de l'Opus
             "file":          "https://s2-audio.<hote>/dl_<id>-<hash>.opus",
             "reserved_file": "https://s7.<miroir>/dl_<id>-<hash>.opus"}

        Le champ "mime" annonce du m4a alors que l'extension et le contenu reel sont de
        l'Ogg/Opus (en-tete "OggS", verifie a ffprobe). On ne s'y fie donc pas, et c'est la
        raison pour laquelle l'etape suivante reencode au lieu de copier le flux.

        Les deux liens sont essayes a chaque tour : ce sont deux hotes pour le meme fichier
        et l'un peut le publier avant l'autre.
        """
        url = (f"https://{self.rapidapi_sync_host}/download_audio/{video_id}"
               f"?quality={AUDIO_QUALITY}&trim_start_time={TRIM_START_S if trim_start is None else trim_start}"
               f"&trim_duration={TRIM_DURATION_S if trim_duration is None else trim_duration}")
        prep_budget = PREP_BUDGET_S if (trim_duration or TRIM_DURATION_S) <= TRIM_DURATION_S else LONG_PREP_BUDGET_S

        # ── 1. Le lien : une seule requete RapidAPI par beat ─────────────────
        #
        # Boucle sur usable_accounts() plutot que sur current() seul : un timeout ou une
        # erreur reseau ne dit rien du quota du compte (voir la docstring de
        # usable_accounts), donc il ne doit ni le marquer "spent" ni arreter le
        # telechargement — juste faire essayer un compte voisin. C'est exactement le trou
        # qui a fait echouer tous les scans le 19/09 : un seul timeout de 120 s sur le
        # premier compte terminait le telechargement (return False immediat), sans jamais
        # essayer les 6 autres comptes du pool alors qu'ils etaient disponibles.
        # Depuis le 20/12 un timeout ou une erreur reseau ne passe plus au compte suivant : la
        # panne du 20/12 etait celle du fournisseur (120 s sur chaque compte). Il est mis de cote
        # (SYNC_DOWN_PAUSE_S) et le second fournisseur prend le relais (_fetch_full_via_fallback).
        # Le 403 et le 429, eux, restent propres au compte et font toujours tourner la liste.
        if time.time() < self._sync_down_until:
            logger.warning(f"⏭️ [dl] {self.rapidapi_sync_host} set aside for {int(self._sync_down_until - time.time())}s more "
                           f"(provider-side failure), skipped for {video_id}")
            return False
        if self._sync_failed_on(video_id):
            logger.warning(f"⏭️ [dl] {video_id} refused by {self.rapidapi_sync_host} "
                           f"{int(time.time() - self._sync_failed[video_id])}s ago, not asked again")
            return False
        t_req0 = time.time()
        r = None
        for label, key in self.sync_key_rotator.usable_accounts():
            headers = {
                'Content-Type': 'application/json',
                'x-rapidapi-host': self.rapidapi_sync_host,
                'x-rapidapi-key': key,
            }
            try:
                logger.info(f"🚀 [dl] Requesting download link: id={video_id} (account: {label})")
                # 120 s de lecture et non 60 : l'endpoint fabrique le fragment AVANT de
                # repondre, il bloque donc ~18 s, parfois plus sur une longue video.
                resp = requests.get(url, headers=headers, timeout=(10, 120))
            except requests.exceptions.RequestException as e:
                # A timeout or a network error is the provider's, not the account's: another account of the same
                # provider meets the same failure (2026-12-20: 120 s on each), so it is set aside and the caller
                # goes to the fallback provider.
                self._set_sync_down(f"request failed on '{label}': {e}")
                return False

            switched = self.sync_key_rotator.note_response(resp.headers, used_label=label)

            if resp.status_code in (403, 429):
                logger.warning(f"⚠️ [dl] {resp.status_code} on '{label}': {resp.text[:160]}")
                if not switched:
                    throttled = resp.status_code == 429
                    self.sync_key_rotator.mark_unusable(
                        label,
                        'is rate limited' if throttled else 'is not subscribed to this API',
                        throttled=throttled)
                continue

            r = resp
            break

        req_secs = time.time() - t_req0
        if r is None:
            logger.error("❌ [dl] Every usable RapidAPI account failed or is spent")
            return False

        if r.status_code != 200:
            # 2026-12-21 (engine 2.0.17): a 4xx answers for this video only (05:10 UTC: a 404 on a public video that both
            # providers could not fetch from YouTube), so the provider stays in use for every other scan and only this
            # video goes to the fallback. A 5xx or a timeout is the provider's and still sets it aside.
            if 400 <= r.status_code < 500:
                self._sync_failed[video_id] = time.time()
                logger.warning(f"⚠️ [dl] {r.status_code} for {video_id} only, provider kept: {r.text[:200]}")
                return False
            self._set_sync_down(f"non-200: {r.status_code} - {r.text[:200]}")
            return False

        try:
            data = r.json()
        except ValueError:
            logger.error(f"❌ [dl] non-JSON response: {r.text[:200]}")
            return False

        links = [u for u in (data.get('file'), data.get('reserved_file')) if u]
        if not links:
            logger.error(f"❌ [dl] no download link in response: {str(data)[:200]}")
            return False
        logger.info(f"🔎 [dl] link ready in ~{prep_budget}s max ({len(links)} host(s))")

        # ── 2. L'attente : le 404 veut dire "pas encore pret" ────────────────
        deadline = time.time() + prep_budget
        started = time.time()
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            for i, link in enumerate(links):
                which = 'primary' if i == 0 else 'mirror'
                try:
                    fr = requests.get(link, timeout=(10, 120), stream=True)
                except requests.exceptions.RequestException as e:
                    logger.warning(f"⚠️ [dl] {which} host failed: {e}")
                    continue

                if fr.status_code == 404:
                    fr.close()
                    continue        # en cours de fabrication, c'est normal

                # 'ogg' ajoute a la liste : c'est le type que ce fournisseur renvoie.
                ctype = fr.headers.get('content-type', '')
                if fr.status_code != 200 or not ('audio' in ctype or 'ogg' in ctype
                                                 or 'mpeg' in ctype or 'mp4' in ctype
                                                 or 'octet-stream' in ctype):
                    logger.warning(f"⚠️ [dl] {which} host: status={fr.status_code} type={ctype}")
                    fr.close()
                    continue

                t_tx = time.time()
                written = 0
                with open(raw_path, 'wb') as f:
                    for chunk in fr.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                            written += len(chunk)
                fr.close()
                # Where the time goes, for the scan logs: the provider's own request, the wait
                # until its file is served, then the transfer of the file itself.
                self._tl.timing = {'request': round(req_secs, 1), 'prep_wait': round(t_tx - started, 1),
                                   'transfer': round(time.time() - t_tx, 1), 'kb': written // 1024}
                logger.info(f"✅ [dl] downloaded from {which} after {attempt} poll(s), "
                            f"{int(time.time() - started)}s ({written // 1024} KB)")
                return True

            logger.info(f"⏳ [dl] not ready yet (poll {attempt})")
            time.sleep(POLL_EVERY_S)

        logger.error(f"❌ [dl] file never became available within {prep_budget}s")
        return False

    def _fetch_full_via_mp36(self, video_id, raw_path):
        """The whole track as an MP3 from MP36_HOST, into raw_path. True when written; False sends the caller to the
        providers it used before 2026-12-26."""
        accounts = self.mp36_key_rotator.usable_accounts(limit=1)
        if not accounts:
            return False
        label, key = accounts[0]
        headers = {'x-rapidapi-host': MP36_HOST, 'x-rapidapi-key': key}
        t0 = time.time()
        polls = 0
        link = None
        try:
            while time.time() - t0 < MP36_BUDGET_S:
                polls += 1
                resp = requests.get(f"https://{MP36_HOST}/dl", params={'id': video_id}, headers=headers, timeout=(5, 20))
                h = resp.headers
                self.mp36_key_rotator.note_response({
                    'X-RateLimit-Requests-Limit': h.get('X-RateLimit-Requests-Limit') or h.get('X-RateLimit-Request-Limit'),
                    'X-RateLimit-Requests-Remaining': h.get('X-RateLimit-Requests-Remaining') or h.get('X-RateLimit-Request-Remaining'),
                    'X-RateLimit-Requests-Reset': h.get('X-RateLimit-Requests-Reset') or h.get('X-RateLimit-Request-Reset'),
                }, used_label=label)
                if resp.status_code in (403, 429):
                    logger.warning(f"⚠️ [dl-36] {resp.status_code} on '{label}': {resp.text[:160]}")
                    self.mp36_key_rotator.mark_unusable(label, 'is rate limited' if resp.status_code == 429
                                                        else 'is not subscribed to this API', throttled=resp.status_code == 429)
                    return False
                try:
                    data = resp.json() if resp.status_code == 200 else {}
                except ValueError:
                    data = {}
                status = data.get('status')
                if status == 'ok' and data.get('link'):
                    link = data['link']
                    break
                if status != 'processing':
                    logger.warning(f"⚠️ [dl-36] no link for {video_id}: {resp.status_code} - {resp.text[:160]}")
                    return False
                time.sleep(MP36_POLL_EVERY_S)
            if not link:
                logger.warning(f"⚠️ [dl-36] {video_id} still processing after {MP36_BUDGET_S}s ({polls} polls)")
                return False
            req_secs = time.time() - t0
            t_tx = time.time()
            written = 0
            fr = requests.get(link, headers=MP36_HEADERS, timeout=(5, 60), stream=True)
            ctype = fr.headers.get('content-type', '')
            if fr.status_code != 200 or not ('audio' in ctype or 'mpeg' in ctype or 'octet-stream' in ctype):
                logger.warning(f"⚠️ [dl-36] file of {video_id}: status={fr.status_code} type={ctype}")
                fr.close()
                return False
            with open(raw_path, 'wb') as f:
                for chunk in fr.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
                        written += len(chunk)
            fr.close()
            if written < MP36_MIN_BYTES:
                logger.warning(f"⚠️ [dl-36] file of {video_id} too small ({written} bytes)")
                return False
            self._tl.timing = {'request': round(req_secs, 1), 'prep_wait': 0, 'transfer': round(time.time() - t_tx, 1),
                               'kb': written // 1024, 'provider': 'mp36', 'polls': polls}
            logger.info(f"✅ [dl-36] {video_id} in {time.time() - t0:.1f}s ({polls} poll(s), {written // 1024} KB)")
            return True
        except requests.exceptions.RequestException as e:
            logger.warning(f"⚠️ [dl-36] {video_id}: {e}")
            return False

    def _sync_failed_on(self, video_id):
        """True while the first provider's last 4xx on this video is under FALLBACK_RETRY_AFTER_S old."""
        failed_at = self._sync_failed.get(video_id)
        return bool(failed_at) and time.time() - failed_at < FALLBACK_RETRY_AFTER_S

    def _set_sync_down(self, why):
        self._sync_down_until = time.time() + SYNC_DOWN_PAUSE_S
        logger.warning(f"⚠️ [dl] {self.rapidapi_sync_host} set aside for {SYNC_DOWN_PAUSE_S}s, {why}")

    def _fetch_full_via_fallback(self, video_id, raw_path):
        """The whole track as an MP3 from the second provider (FALLBACK_HOST), into raw_path. True when written.

        GET /get_mp3_download_link/{id} answers at once with two links to a file it is still building (404 until
        ready, like the first provider), so the links are polled up to FALLBACK_PREP_BUDGET_S."""
        failed_at = self._fallback_failed.get(video_id)
        if failed_at and time.time() - failed_at < FALLBACK_RETRY_AFTER_S:
            logger.warning(f"⏭️ [dl-fb] {video_id} failed on the fallback {int(time.time() - failed_at)}s ago, not asked again")
            return False
        if self._fetch_full_via_mp3_2025(video_id, raw_path):
            return True
        url = f"https://{FALLBACK_HOST}/get_mp3_download_link/{video_id}?quality=low"
        t_req0 = time.time()
        r = None
        for label, key in self.fallback_key_rotator.usable_accounts():
            try:
                logger.info(f"🛟 [dl-fb] Requesting download link: id={video_id} (account: {label})")
                resp = requests.get(url, headers={'x-rapidapi-host': FALLBACK_HOST, 'x-rapidapi-key': key}, timeout=(10, 60))
            except requests.exceptions.RequestException as e:
                logger.warning(f"⚠️ [dl-fb] Request failed on '{label}': {e}")
                break
            switched = self.fallback_key_rotator.note_response(resp.headers, used_label=label)
            if resp.status_code in (403, 429):
                logger.warning(f"⚠️ [dl-fb] {resp.status_code} on '{label}': {resp.text[:160]}")
                if not switched:
                    throttled = resp.status_code == 429
                    self.fallback_key_rotator.mark_unusable(
                        label, 'is rate limited' if throttled else 'is not subscribed to this API', throttled=throttled)
                continue
            r = resp
            break
        req_secs = time.time() - t_req0

        links = []
        if r is not None and r.status_code == 200:
            try:
                data = r.json()
                links = [u for u in (data.get('file'), data.get('reserved_file')) if u]
            except ValueError:
                pass
        if not links:
            detail = 'no usable account' if r is None else f'{r.status_code} - {r.text[:200]}'
            logger.error(f"❌ [dl-fb] no download link for {video_id}: {detail}")
            self._fallback_failed[video_id] = time.time()
            return False

        started = time.time()
        attempt = 0
        while time.time() - started < FALLBACK_PREP_BUDGET_S:
            attempt += 1
            for i, link in enumerate(links):
                try:
                    fr = requests.get(link, timeout=(10, 120), stream=True)
                except requests.exceptions.RequestException as e:
                    logger.warning(f"⚠️ [dl-fb] host {i} failed: {e}")
                    continue
                if fr.status_code != 200:
                    fr.close()
                    continue        # 404: still being built
                t_tx = time.time()
                written = 0
                with open(raw_path, 'wb') as f:
                    for chunk in fr.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                            written += len(chunk)
                fr.close()
                if written == 0:
                    continue
                self._tl.timing = {'request': round(req_secs, 1), 'prep_wait': round(t_tx - started, 1),
                                   'transfer': round(time.time() - t_tx, 1), 'kb': written // 1024, 'provider': 'fallback'}
                logger.info(f"✅ [dl-fb] downloaded {video_id} after {attempt} poll(s), {int(time.time() - started)}s "
                            f"({written // 1024} KB)")
                return True
            time.sleep(FALLBACK_POLL_EVERY_S)

        logger.error(f"❌ [dl-fb] file of {video_id} never became available within {FALLBACK_PREP_BUDGET_S}s")
        self._fallback_failed[video_id] = time.time()
        return False

    def _fetch_full_via_mp3_2025(self, video_id, raw_path):
        """The whole track as an M4A from MP3_2025_HOST, into raw_path. True when written.

        GET /v1/social/youtube/audio answers with linkDownload (or linkStream), a file it may still be building (404 until
        ready), so the link is polled up to FALLBACK_PREP_BUDGET_S, like the other fallback."""
        url = f"https://{MP3_2025_HOST}/v1/social/youtube/audio"
        params = {'id': video_id, 'ext': 'm4a', 'quality': '128kbps'}
        t_req0 = time.time()
        r = None
        link = None
        # 2026-12-21: it answers 200 {"error":true,"status":404,"message":"Not found data"} at random for videos that exist
        # (xdnTvWkTZzQ at 22:08, qQV9cOyofmU twice on one account at 22:43 and 22:55, both fine on a later ask or another
        # account), which failed 5 scans. Such an answer is asked again on the next account, MP3_2025_ASKS times in all.
        asks = 0
        for label, key in self.mp3_2025_key_rotator.usable_accounts():
            if asks >= MP3_2025_ASKS:
                break
            if asks:
                time.sleep(MP3_2025_ASK_AGAIN_S)
            try:
                logger.info(f"🛟 [dl-25] Requesting download link: id={video_id} (account: {label})")
                resp = requests.get(url, params=params, headers={'x-rapidapi-host': MP3_2025_HOST, 'x-rapidapi-key': key},
                                    timeout=(10, 60))
            except requests.exceptions.RequestException as e:
                logger.warning(f"⚠️ [dl-25] Request failed on '{label}': {e}")
                break
            switched = self.mp3_2025_key_rotator.note_response(resp.headers, used_label=label)
            if resp.status_code in (403, 429):
                logger.warning(f"⚠️ [dl-25] {resp.status_code} on '{label}': {resp.text[:160]}")
                if not switched:
                    throttled = resp.status_code == 429
                    self.mp3_2025_key_rotator.mark_unusable(
                        label, 'is rate limited' if throttled else 'is not subscribed to this API', throttled=throttled)
                continue
            r = resp
            asks += 1
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    link = data.get('linkDownload') or data.get('linkStream')
                except ValueError:
                    pass
            if link:
                break
            logger.warning(f"⚠️ [dl-25] no link for {video_id} on '{label}' (ask {asks}/{MP3_2025_ASKS}): "
                           f"{resp.status_code} - {resp.text[:120]}")
        req_secs = time.time() - t_req0

        if not link:
            detail = 'no usable account' if r is None else f'{r.status_code} - {r.text[:200]}'
            logger.error(f"❌ [dl-25] no download link for {video_id}: {detail}")
            return False

        started = time.time()
        attempt = 0
        while time.time() - started < FALLBACK_PREP_BUDGET_S:
            attempt += 1
            try:
                fr = requests.get(link, timeout=(10, 120), stream=True, headers={'User-Agent': 'Mozilla/5.0'})
            except requests.exceptions.RequestException as e:
                logger.warning(f"⚠️ [dl-25] file request failed: {e}")
                time.sleep(FALLBACK_POLL_EVERY_S)
                continue
            if fr.status_code == 200:
                t_tx = time.time()
                written = 0
                with open(raw_path, 'wb') as f:
                    for chunk in fr.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                            written += len(chunk)
                fr.close()
                if written > 0:
                    self._tl.timing = {'request': round(req_secs, 1), 'prep_wait': round(t_tx - started, 1),
                                       'transfer': round(time.time() - t_tx, 1), 'kb': written // 1024, 'provider': 'mp3-2025'}
                    logger.info(f"✅ [dl-25] downloaded {video_id} after {attempt} poll(s), {int(time.time() - started)}s "
                                f"({written // 1024} KB)")
                    return True
            else:
                fr.close()      # 404: still being built
            time.sleep(FALLBACK_POLL_EVERY_S)

        logger.error(f"❌ [dl-25] file of {video_id} never became available within {FALLBACK_PREP_BUDGET_S}s")
        return False

    def _to_acr_sample(self, raw_path, video_id):
        """Normalise le fichier telecharge en un echantillon que ACRCloud recevra.

        On REENCODE, la ou l'ancienne version copiait le flux. Copier imposait de deviner
        le conteneur juste, et c'est exactement ce qui a casse le 19/08 : un flux MP3 n'a
        pas de tag dans un conteneur MP4, ffmpeg refusait, et l'echec declenchait un
        retelechargement complet. Le reencodage de 30 secondes coute une seconde de
        processeur et supprime toute la classe de bugs.

        MP3 vise en premier parce que services/acrcloud_service.py etiquette le fichier en
        dur ('audio.mp3', 'audio/mpeg') quel que soit son contenu : lui envoyer du MP3 est
        le seul cas ou l'etiquette dit la verite.

        Repli en WAV PCM si l'encodage MP3 echoue. libmp3lame est une bibliotheque externe,
        absente de certaines compilations de ffmpeg, alors que pcm_s16le est interne et
        toujours present. render.yaml n'installe pas ffmpeg (il vient de l'image de base),
        donc le depot ne peut rien garantir sur les encodeurs disponibles : le repli n'est
        pas de la prudence decorative, c'est la seule reponse a une inconnue reelle.
        """
        if not os.path.exists(raw_path) or os.path.getsize(raw_path) == 0:
            logger.error("❌ Downloaded file is missing or empty")
            return None
        return self._encode_sample(raw_path, video_id)

    def _encode_sample(self, raw_path, video_id, ss=0, tag='', min_bytes=None):
        """Encode 30 seconds of raw_path starting at `ss` seconds (MP3, WAV as the fallback).
        `tag` keeps the names of several samples cut from one clip apart; `min_bytes` rejects a
        sample that ran past the end of the clip."""
        for codec, ext, extra in (('libmp3lame', 'mp3', ['-b:a', '128k']),
                                  ('pcm_s16le', 'wav', ['-ar', '16000', '-ac', '1'])):
            out_path = os.path.join(self.temp_dir, f'beatlink_{video_id}{tag}.{ext}')
            try:
                logger.info(f"🔄 Encoding ACR sample as {ext} ({codec}) from {ss}s")
                res = subprocess.run(
                    ['ffmpeg', '-y', '-v', 'error', '-ss', str(ss), '-i', raw_path,
                     '-t', str(SEGMENT_LEN_S), '-vn', '-c:a', codec] + extra + [out_path],
                    capture_output=True, timeout=90,
                )
            except Exception as e:
                logger.warning(f"⚠️ FFmpeg {ext} encode raised: {e}")
                continue

            if res.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > (min_bytes or {}).get(ext, 0):
                logger.info(f"✅ ACR sample ready: {out_path} "
                            f"({os.path.getsize(out_path) // 1024} KB)")
                return out_path

            logger.warning(f"⚠️ FFmpeg {ext} encode failed (rc={res.returncode}): "
                           f"{res.stderr.decode('utf-8', 'replace')[:200]}")

        logger.error("❌ Could not produce an ACR sample in any format")
        return None

    def download_segments(self, youtube_url, starts):
        """ONE download for several ACRCloud samples: the provider prepares a single clip that
        spans every requested window, and each window is cut from it locally. Returns
        [{'start': s, 'path': p}, ...] in order (a window past the end of a short video is
        left out), or None when the download failed (the caller falls back to the usual
        single 30 s sample)."""
        video_id = self._extract_video_id(youtube_url)
        if not video_id or not starts:
            return None
        first = starts[0]
        span = starts[-1] + SEGMENT_LEN_S - first
        raw_path = os.path.join(self.temp_dir, f'beatlink_{video_id}_long.opus')
        if os.path.exists(raw_path):
            os.remove(raw_path)
        out = []
        try:
            logger.info(f"🎵 Downloading one {span}s clip for {len(starts)} segments of {video_id}...")
            offset = first   # where raw_path starts in the track
            if self._fetch_full_via_mp36(video_id, raw_path):
                offset = 0   # the whole track (2026-12-26): each window is cut at its own time
            elif not self._fetch_raw_via_sync_api(video_id, raw_path, trim_start=first, trim_duration=span):
                # Only while the first provider is set aside: any other failure of the long clip (a file that never
                # came, 08/12) still falls back to its single 30 s sample first, as before.
                # The whole track from the second provider: the windows are cut at their own time in it.
                # Since 2.0.17, also when the first provider refused this video alone (a 4xx): the fallback is asked at once.
                if (time.time() >= self._sync_down_until and not self._sync_failed_on(video_id)) \
                        or not self._fetch_full_via_fallback(video_id, raw_path):
                    return None
                offset = 0
            if not os.path.exists(raw_path) or os.path.getsize(raw_path) == 0:
                return None
            for i, s in enumerate(starts):
                path = self._encode_sample(raw_path, video_id, ss=s - offset, tag=f'_seg{i}', min_bytes=MIN_SEGMENT_BYTES)
                if path:
                    out.append({'start': s, 'path': path})
                else:
                    break   # this window ran past the end of the clip, so will the next ones
            return out or None
        except Exception as e:
            logger.error(f"❌ Segment download error: {str(e)}", exc_info=True)
            return None
        finally:
            try:
                if os.path.exists(raw_path):
                    os.remove(raw_path)
            except OSError:
                pass

    def download_audio(self, youtube_url, trim_start=None):
        """Rend un echantillon de 30 secondes pour ACRCloud, ou None.

        Le chemin est desormais unique et lineaire : une requete, un fichier deja decoupe,
        un reencodage. Tout ce qui l'entourait a disparu avec la cause qui le justifiait.

        Le telechargement partiel (PARTIAL_CAP_BYTES) coupait le fichier a 1,5 Mo pour ne
        pas tirer 4 minutes de son inutiles. Le fournisseur decoupe maintenant lui-meme :
        le fichier fait 730 Ko et il est entierement utile.

        Le retelechargement complet en cas d'echec d'extraction existait parce qu'une coupe
        partielle pouvait tomber au mauvais endroit d'un conteneur MP4. Il n'y a plus de
        coupe partielle, et le reencodage ne depend plus du conteneur : ce repli couteux
        (210 s de plus pour reproduire le meme echec) n'a plus d'objet.
        """
        video_id = self._extract_video_id(youtube_url)

        if not video_id:
            logger.error("❌ Could not extract video ID from URL")
            return None

        # Un restant d'un scan precedent sur le meme beat serait relu tel quel : on nettoie
        # les trois noms que ce beat peut produire avant de commencer.
        for name in (f'beatlink_{video_id}_raw.opus',
                     f'beatlink_{video_id}.mp3',
                     f'beatlink_{video_id}.wav'):
            stale = os.path.join(self.temp_dir, name)
            if os.path.exists(stale):
                os.remove(stale)

        raw_path = os.path.join(self.temp_dir, f'beatlink_{video_id}_raw.opus')

        try:
            logger.info(f"🎵 Downloading audio for {video_id}...")
            ss = 0
            if self._fetch_full_via_mp36(video_id, raw_path):
                # The whole track (2026-12-26): the 30 seconds are cut where the trimmed clip would have started.
                ss = TRIM_START_S if trim_start is None else trim_start
            elif not self._fetch_raw_via_sync_api(video_id, raw_path, trim_start):
                # The whole track from the second provider: the 30 seconds are cut where the first one would have.
                if not self._fetch_full_via_fallback(video_id, raw_path):
                    logger.error("❌ Audio download failed")
                    return None
                ss = TRIM_START_S if trim_start is None else trim_start
            t_enc = time.time()
            sample = self._to_acr_sample(raw_path, video_id) if ss == 0 else self._encode_sample(raw_path, video_id, ss=ss)
            if isinstance(getattr(self._tl, 'timing', None), dict):
                self._tl.timing['encode'] = round(time.time() - t_enc, 1)
            return sample
        except Exception as e:
            logger.error(f"❌ Download error: {str(e)}", exc_info=True)
            return None

    def last_timing(self):
        """Breakdown (seconds) of this thread's last download: provider request, wait for the
        file, transfer, encode. Empty when none was measured."""
        return dict(getattr(self._tl, 'timing', None) or {})

    def cut_sample(self, src_path, seconds, from_end=False, tag='_cut'):
        """A shorter ACR sample taken from an already encoded one: the first `seconds` of it, or
        its last `seconds` when from_end. Used to compare what ACRCloud answers to samples of
        different lengths. Returns the new MP3 path or None."""
        out = os.path.join(self.temp_dir, f'{os.path.splitext(os.path.basename(src_path))[0]}{tag}{seconds}{"e" if from_end else "s"}.mp3')
        cmd = ['ffmpeg', '-y', '-v', 'error']
        if from_end:
            cmd += ['-sseof', f'-{seconds}']
        cmd += ['-i', src_path, '-t', str(seconds), '-vn', '-c:a', 'libmp3lame', '-b:a', '128k', out]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=60)
        except Exception:
            return None
        return out if res.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0 else None

    def cleanup_audio(self, audio_path):
        """Delete temporary audio file"""
        try:
            if audio_path and os.path.exists(audio_path):
                os.remove(audio_path)
                logger.info(f"🗑️ Cleaned up: {audio_path}")
                return True
        except Exception as e:
            logger.warning(f"⚠️ Cleanup failed: {str(e)}")
        return False
