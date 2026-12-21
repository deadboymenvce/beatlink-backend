import os
import logging
import threading
from datetime import datetime
import time
import uuid
from flask import Flask, request, jsonify
from flask_cors import CORS
from services.youtube_service import YouTubeService
from services.acrcloud_service import ACRCloudService
from services.spotify_service import SpotifyService
from services.brave_search_service import BraveSearchService
from services.scan_logger import ScanLogger
from services import prefetch

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Initialize Flask app
app = Flask(__name__)
CORS(app)

# Initialize services
youtube_service = YouTubeService()
acrcloud_service = ACRCloudService()
spotify_service = SpotifyService()
brave_search_service = BraveSearchService()


# ─────────────────────────────────────────────────────────────────────────────
# Background scans
#
# /scan validates, starts the pipeline on its own thread, and returns a job_id
# immediately; the frontend polls /scan/status/<job_id>. That part works and stays.
#
# WHAT IS GONE, AND WHY
# This used to be a shared queue.PriorityQueue drained by a pool of worker threads
# started at import, so a paying tier could jump ahead of a free one. It broke the
# scanner outright: jobs were accepted, logged, and never picked up, with the
# service returning 200 to every poll while nothing ran. The last log before the
# revert says it exactly — `queued=1, busy=0, workers=4`: four live threads, none
# busy, one job waiting, nobody taking it. A module-level queue and threads started
# at import don't survive gunicorn's fork the way a single process would; the
# producer and the consumers ended up looking at different objects, and no amount
# of respawning workers inside the request fixes a queue nobody is reading.
#
# So there is no queue any more. Each scan gets its own thread, created inside the
# request that asked for it, which is the one place we know is in the right process.
# Nothing is shared between jobs except a semaphore that caps how many run at once,
# and a semaphore has no ordering to get wrong.
#
# Priority went with it. At current volume it was ordering a queue that was almost
# always empty, and it is the feature that took the scanner down. If it comes back
# it belongs in a real broker (Redis/Celery) with the queue outside the process,
# not in application memory shared across forked workers.
#
# Jobs still live in memory, so a Render restart mid-scan loses them — same trade as
# before, and a lost scan just gets re-submitted.

# Concurrent scans. Matches gunicorn's --threads 4, so total in-flight work is what
# it has always been; the semaphore only stops a burst from opening twenty of them.
MAX_CONCURRENT_SCANS = 4
# How long a job will wait for a free slot before giving up. Past this the caller is
# told the service is busy instead of being left on a spinner.
MAX_QUEUE_WAIT_SECONDS = 90
# A job running longer than this is reported as failed. The thread can't be killed
# from outside in Python, so this doesn't free the slot — it stops the API telling a
# caller that something is still working when it has clearly stopped.
# 5 minutes. Le fournisseur audio prepare le fichier en differe (20 a 300s annoncees, ~120s
# mesurees) et renvoie 404 sur le lien tant qu'il n'est pas pret : youtube_service attend
# jusqu'a PREP_BUDGET_S = 210s avant de rendre la main. Les 4 minutes precedentes coupaient
# le job pendant cette attente, donc avant ACRCloud et Spotify.
MAX_JOB_SECONDS = 5 * 60
JOB_RETENTION_SECONDS = 60 * 60  # prune finished jobs after 1h so memory can't grow unbounded

_jobs = {}
_jobs_lock = threading.Lock()
_scan_slots = threading.BoundedSemaphore(MAX_CONCURRENT_SCANS)


def _prune_old_jobs():
    cutoff = time.time() - JOB_RETENTION_SECONDS
    with _jobs_lock:
        stale = [jid for jid, j in _jobs.items() if j['status'] in ('done', 'error') and j['created_at'] < cutoff]
        for jid in stale:
            del _jobs[jid]


# Matches found through a non-Spotify database (Deezer, YouTube Music) go to everyone as of
# 2026-08-14. They were admin-only while they had no contact path: an alt-source row carries
# no Spotify artist page, so it had no listeners, no Instagram and no email, and shipping
# contactless rows would have inflated the result count while lowering what the product
# actually delivers.
#
# ISRC resolution closed that gap. A match's recording code now resolves to its exact Spotify
# counterpart, and the row comes back with real listeners and a real contact — indistinguishable
# from a native Spotify result. What does not resolve falls back to the platform's own artist
# figures rather than being dropped. The gate has no reason to exist any more.
ALT_SOURCE_PLANS = None  # None = every plan; a set would restrict to those plans


# Several ACRCloud samples per beat (opt-in per request: `segments` > 1, see /scan).
# ACRCloud answers at most 10 matches per request, so a beat that fills a window has more
# artists than that window shows. Each later window is cut from the SAME download.
SEGMENT_STARTS_S = (30, 80, 130)   # where each 30 s sample starts, in seconds


# A song released more than this many months before the beat went online is dropped, whatever its score
# (founder, 2026-12-13). The margin covers a beat re-uploaded after an artist had already used it.
DATE_FILTER_MARGIN_MONTHS = 6

# Noisy beat (founder, 2026-12-13): when at least NOISY_BEAT_SHARE of the matches ACRCloud returned for a scan were
# released before the beat, ACRCloud is matching a common element (a drum loop, a kit, a sample) rather than this
# beat, so the remaining matches scored under NOISY_BEAT_KEEP_FROM are noise too and are dropped. An artist who
# really rapped over the beat is matched strongly and stays. Measured 2026-12-13: "minuit" 13 of 14 dropped (93%),
# its one survivor (31%) a false positive; "RESEAUX" 26 of 29 (90%), its 40% survivor false, 88% and 82% right;
# "No Strangers" 50-63% and "Silent Threat" 20%, untouched.
NOISY_BEAT_SHARE = 0.75
NOISY_BEAT_KEEP_FROM = 50


def _months_before(date_str, months):
    """'YYYY-MM-DD' minus `months` calendar months, the day clamped to the target month's length."""
    y, m, d = int(date_str[:4]), int(date_str[5:7]), int(date_str[8:10])
    total = y * 12 + (m - 1) - months
    y, m = total // 12, total % 12 + 1
    days = [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return '%04d-%02d-%02d' % (y, m, min(d, days))


def released_before_beat(release_date, published_at):
    """Whether a song came out more than DATE_FILTER_MARGIN_MONTHS before the beat went online, so it cannot have
    been made on it (founder, 2026-12-12: the date is the one absolute proof; 2026-12-13: every score, 6-month
    margin for re-uploads). release_date is ACRCloud's 'YYYY-MM-DD', 'YYYY-MM' or 'YYYY'; it is compared at its
    own precision, so a song dated only by month or year is dropped only if that whole month or year is before the
    cutoff. An unknown date on either side keeps the song."""
    rd = (release_date or '').strip()
    beat = (published_at or '').strip()[:10]
    if len(beat) != 10 or not beat[:4].isdigit() or len(rd) not in (4, 7, 10) or not rd[:4].isdigit():
        return False
    try:
        cutoff = _months_before(beat, DATE_FILTER_MARGIN_MONTHS)
    except ValueError:
        return False
    return rd < cutoff[:len(rd)]


def _after_first_window(first_count, low_potential):
    """What to do once the FIRST window has been identified:
      - 'rest'  it found something: send every other window (an artist may have used only part
                of the beat, so a window that was not full is not a reason to stop);
      - 'stop'  it found nothing on a low-potential beat: the others are skipped;
      - 'probe' it found nothing on any other beat: ask for the second window only, and the
                third one only if that second one finds something (two empty windows end it).
    `low_potential` is decided by the site with the same score as its "low potential" warning
    (views AND the video's age, lib/potentialScore.ts), never from the view count alone."""
    if first_count > 0:
        return 'rest'
    return 'stop' if low_potential else 'probe'


def _track_key(m):
    return (m.get('spotify_id') or m.get('deezer_id') or m.get('youtube_vid')
            or f"{(m.get('title') or '').strip().lower()}|{(m.get('artists') or '').strip().lower()}")


def _dedupe_matches(matches):
    """One row per recording across the windows, the highest ACRCloud score kept."""
    best = {}
    order = []
    for m in matches:
        k = _track_key(m)
        if k not in best:
            best[k] = m
            order.append(k)
        elif (m.get('score') or 0) > (best[k].get('score') or 0):
            best[k] = m
    return [best[k] for k in order]


def _name_key(song):
    return (song.get('artists') or '').strip().lower()


def _dedupe_artists(songs):
    """An artist is returned once, whatever the number of their tracks found on the beat or of
    the windows that found them. A row whose Spotify artist could not be resolved joins the
    group of a resolved row carrying the same name (the same recording reached through two
    platforms). The row with a photo, then a platform link, then the best ACRCloud score is kept."""
    def rank(s):
        return (bool(s.get('artist_image') or s.get('cover_url')), bool(s.get('spotify_url')), s.get('score') or 0)
    id_by_name = {}
    for s in songs:
        if s.get('spotify_author_ID'):
            id_by_name.setdefault(_name_key(s), s['spotify_author_ID'])
    best = {}
    order = []
    for s in songs:
        k = s.get('spotify_author_ID') or id_by_name.get(_name_key(s)) or _name_key(s) or _track_key(s)
        if k not in best:
            best[k] = s
            order.append(k)
        elif rank(s) > rank(best[k]):
            best[k] = s
    return [best[k] for k in order]


def execute_scan(youtube_url, scan_id, plan=None, min_monthly_listeners=0, trim_start=None, segments=1,
                 low_potential=False, acr_compare=None):
    """The actual pipeline — unchanged from the old inline /scan handler, just
    extracted so it can be called from a worker thread instead of the request
    thread. Returns the same response body /scan always returned on success,
    or raises on a hard failure (caught by the worker loop).

    `plan` is the caller's current plan, used only to decide whether non-Spotify
    matches are included (see ALT_SOURCE_PLANS). `min_monthly_listeners` is the
    producer's own configured floor — see enrich_tracks for how it's used to skip
    an avoidable RapidAPI call, and qualifies() below for how it also drops
    below-floor rows from the result itself (previously only the hardcoded 10-
    listener floor did that)."""
    scan_log = ScanLogger(scan_id, youtube_url)
    try:
        scan_log.log('received', f'Scan requested for {youtube_url}', data={'scan_id': scan_id})

        n_segments = max(1, min(len(SEGMENT_STARTS_S), int(segments or 1)))
        video_id = youtube_service._extract_video_id(youtube_url)
        logger.info("⬇️ Step 1: Getting video metadata...")
        video_info = youtube_service.get_video_info(youtube_url)

        if not video_info['success']:
            scan_log.error('metadata', f"Metadata lookup failed: {video_info.get('message')}", data={'error': video_info.get('error')})
            return {
                'success': False,
                'error': video_info['error'],
                'message': video_info['message'],
            }

        scan_log.log('metadata', f"Resolved \"{video_info['title']}\" by {video_info['author']}", data={
            'title': video_info['title'], 'author': video_info['author'], 'views': video_info['views'],
        })

        logger.info("🎵 Step 2: Downloading audio via Apify...")
        seg_files = None
        t_dl = time.time()
        prefetched = False
        if trim_start is None and video_id:
            # The producer analysed this beat a moment ago: its samples are already here, or their
            # download is under way and this scan joins it.
            seg_files, waited = prefetch.take(video_id, n_segments)
            prefetched = bool(seg_files)
            if prefetched:
                scan_log.log('prefetch', f'Prefetched sample(s) used (waited {waited}s)', data={'waited': waited})
        if not seg_files and n_segments > 1 and trim_start is None:
            t_dl = time.time()
            seg_files = youtube_service.download_segments(youtube_url, list(SEGMENT_STARTS_S[:n_segments]))
            if not seg_files:
                scan_log.warn('download', f'Segment download failed after {round(time.time() - t_dl, 1)}s, falling back to one sample')
        audio_path = None
        if not seg_files:
            t_dl = time.time()
            audio_path = youtube_service.download_audio(youtube_url, trim_start)
            if not audio_path:
                scan_log.error('download', 'Audio download failed (no file returned)')
                return {
                    'success': False,
                    'error': 'download_failed',
                    'message': 'Failed to download audio from YouTube',
                }
        dl_secs = round(time.time() - t_dl, 1)
        scan_log.log('download', 'Audio downloaded', data={'secs': dl_secs, 'segments': len(seg_files) if seg_files else 1,
                                                        'prefetched': prefetched, **youtube_service.last_timing()})

        logger.info("🔍 Step 3: Identifying audio with ACR Cloud...")
        t_acr = time.time()
        seg_report = []

        published_at = video_info.get('published_at')
        dropped_early = []

        def _identify(path, start):
            t = time.time()
            res = acrcloud_service.identify_audio_ex(path)
            # A song released more than DATE_FILTER_MARGIN_MONTHS before the beat went online is not one of its buyers, whatever its score:
            # dropped here, so the window counts only real candidates when the stop rules below decide whether to send the next one.
            kept = [m for m in res['matches'] if not released_before_beat(m.get('release_date'), published_at)]
            early = [m for m in res['matches'] if m not in kept]
            dropped_early.extend(early)
            seg_report.append({'start': start, 'count': len(kept), 'dropped_before_beat': len(early),
                               'status': res['status'] if kept or not early else 'none',
                               'code': res['code'], 'secs': round(time.time() - t, 1)})
            return kept

        compare_report = None
        if seg_files:
            per_window = [_identify(seg_files[0]['path'], seg_files[0]['start'])]
            rest = seg_files[1:]
            action = _after_first_window(len(per_window[0]), low_potential) if rest else 'stop'
            if action == 'rest':
                # ACRCloud's free plan allows two requests at once.
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=2) as ex:
                    for res in ex.map(lambda sf: _identify(sf['path'], sf['start']), rest):
                        per_window.append(res)
            elif action == 'probe':
                per_window.append(_identify(rest[0]['path'], rest[0]['start']))
                if per_window[-1] and len(rest) > 1:
                    per_window.append(_identify(rest[1]['path'], rest[1]['start']))
            skipped = len(seg_files) - len(seg_report)
            if skipped:
                scan_log.log('acrcloud', f'{skipped} window(s) skipped ({action}, low potential: {bool(low_potential)})',
                             data={'skipped': skipped, 'action': action, 'low_potential': bool(low_potential)})
            matches = _dedupe_matches([m for w in per_window for m in w])
            for sf in seg_files:
                youtube_service.cleanup_audio(sf['path'])
        else:
            matches = _identify(audio_path, trim_start if trim_start is not None else 30)
            if acr_compare:
                # Test only: what ACRCloud answers to shorter parts of the SAME sample. "p12" is
                # its first 12 s, "s12" its last 12 s. Nothing here changes the scan's result.
                compare_report = {'full_30s': sorted({(m.get('artists') or '').lower() for m in matches})}
                for spec in acr_compare:
                    try:
                        n = int(str(spec)[1:])
                        cut = youtube_service.cut_sample(audio_path, n, from_end=str(spec)[0] == 's')
                    except (ValueError, IndexError):
                        cut = None
                    if not cut:
                        compare_report[str(spec)] = 'cut failed'
                        continue
                    res = acrcloud_service.identify_audio_ex(cut)
                    youtube_service.cleanup_audio(cut)
                    compare_report[str(spec)] = {'status': res['status'], 'count': len(res['matches']),
                                                 'artists': sorted({(m.get('artists') or '').lower() for m in res['matches']})}
            youtube_service.cleanup_audio(audio_path)
        acr_secs = round(time.time() - t_acr, 1)
        if dropped_early:
            scan_log.log('acrcloud', f'{len(dropped_early)} match(es) released over 6 months before the beat went online dropped', data={
                'beat_published_at': published_at,
                'dropped': [{'title': m.get('title'), 'artists': m.get('artists'), 'release_date': m.get('release_date'),
                             'score': m.get('score')} for m in dropped_early][:20]})

        kept_total = sum(w.get('count', 0) for w in seg_report)
        dropped_total = sum(w.get('dropped_before_beat', 0) for w in seg_report)
        if matches and dropped_total and dropped_total / (dropped_total + kept_total) >= NOISY_BEAT_SHARE:
            noise = [m for m in matches if (m.get('score') or 0) < NOISY_BEAT_KEEP_FROM]
            if noise:
                matches = [m for m in matches if (m.get('score') or 0) >= NOISY_BEAT_KEEP_FROM]
                scan_log.log('acrcloud', f'Noisy beat ({dropped_total} of {dropped_total + kept_total} matches released before it): '
                             f'{len(noise)} match(es) under {NOISY_BEAT_KEEP_FROM}% dropped', data={
                                 'dropped_before_beat': dropped_total, 'kept_by_date': kept_total,
                                 'dropped': [{'title': m.get('title'), 'artists': m.get('artists'), 'release_date': m.get('release_date'),
                                              'score': m.get('score')} for m in noise][:20]})

        # Every window refused (2026-12-18: ACRCloud's 3003 "Request count limit exceeded" from 13:21 UTC, also 3015 QPS, 3001 key, http
        # errors, timeouts): the beat was never heard, so the scan fails instead of telling the producer the beat has no buyers. The site
        # debits nothing, saves no "no match", and emails the admin "Scan failed: recognition_unavailable".
        if not matches and seg_report and all(w.get('status') == 'error' for w in seg_report):
            codes = sorted({str(w.get('code')) for w in seg_report})
            logger.error(f"❌ ACR Cloud refused every window: {codes}")
            scan_log.error('acrcloud', f"ACRCloud refused every window ({', '.join(codes)}): scan failed, not 0 matches",
                           data={'secs': acr_secs, 'segments': seg_report})
            return {
                'success': False,
                'error': 'recognition_unavailable',
                'message': f"Song recognition refused the request ({', '.join(codes)})",
            }

        if not matches:
            logger.info("ℹ️ No matches found in ACR Cloud")
            scan_log.warn('acrcloud', 'ACRCloud returned 0 matches — no buyers for this beat', data={'secs': acr_secs, 'segments': seg_report})
            empty_result = {
                'success': True,
                'uploaded_beat': {
                    'title': video_info['title'],
                    'author': video_info['author'],
                    'youtube_url': youtube_url,
                    'views_number': video_info['views'],
                    'thumbnail': video_info['thumbnail'],
                },
                'matched_songs': [],
                'results_count': 0,
            }
            if compare_report is not None:
                empty_result['acr_compare'] = compare_report
            return empty_result

        logger.info(f"✅ ACR Cloud found {len(matches)} matches")
        scan_log.log('acrcloud', f'ACRCloud found {len(matches)} raw match(es)', data={
            'count': len(matches),
            'titles': [m.get('title') for m in matches][:20],
            'secs': acr_secs, 'segments': seg_report,
        })

        logger.info("🎵 Step 4: Enriching with Spotify metadata...")
        t_enrich = time.time()
        enriched_songs = spotify_service.enrich_tracks(matches, min_monthly_listeners)
        before = len(enriched_songs)
        enriched_songs = _dedupe_artists(enriched_songs)

        logger.info(f"✅ Enriched {len(enriched_songs)} songs with Spotify data")
        scan_log.log('spotify', f'Enriched {len(enriched_songs)} song(s) with Spotify data', data={
            'count': len(enriched_songs), 'duplicates_removed': before - len(enriched_songs),
            'secs': round(time.time() - t_enrich, 1)})

        allow_alt = ALT_SOURCE_PLANS is None or (plan or '') in ALT_SOURCE_PLANS

        # Nothing is dropped any more (2026-10-19): every artist ACRCloud named comes back,
        # whatever its audience, cover, discography or platform link. A tiny artist with no
        # contact is shown as "Theft suspected" (low_signal, set in spotify_service); the site
        # decides what is above the producer's floor. The only rows ACRCloud itself never
        # hands over are the ones scored under MIN_MATCH_SCORE (25, services/acrcloud_service.py), released before the beat (released_before_beat), untitled, or with no artist name.
        filtered_songs = list(enriched_songs)
        dropped = []

        # Provenance breakdown, so the effect of enabling Deezer/YouTube Music is measurable
        # from the scan logs instead of inferred.
        by_source = {}
        for song in filtered_songs:
            key = song.get('source') or ('spotify' if song.get('spotify_url') else 'unknown')
            by_source[key] = by_source.get(key, 0) + 1

        # ISRC coverage, measured rather than assumed. `alt_total` is every non-Spotify match
        # ACRCloud produced, `alt_with_isrc` how many carried an ISRC at all (from ACRCloud or
        # from Deezer), and `alt_resolved` how many of those actually found a counterpart on
        # Spotify — the only ones that end up with listeners and a contact path.
        alt_songs = [s for s in enriched_songs if s.get('source') in ('deezer', 'youtube')]
        alt_with_isrc = sum(1 for s in alt_songs if s.get('isrc'))
        alt_resolved = sum(1 for s in alt_songs if s.get('spotify_author_ID'))
        scan_log.log('sources', f'Kept by source: {by_source} · ISRC {alt_resolved}/{alt_with_isrc} resolved of {len(alt_songs)} alt matches', data={
            'by_source': by_source, 'alt_enabled': allow_alt, 'plan': plan,
            'alt_total': len(alt_songs), 'alt_with_isrc': alt_with_isrc, 'alt_resolved': alt_resolved,
        })

        logger.info(f"🔍 Filtered from {len(enriched_songs)} to {len(filtered_songs)} complete results")
        scan_log.log('filter', f'Kept {len(filtered_songs)} of {len(enriched_songs)} after the completeness/ghost-artist filter', data={
            'kept': len(filtered_songs), 'dropped': len(dropped), 'dropped_detail': dropped[:20],
        })
        scan_log.log('result', f'Scan complete — {len(filtered_songs)} buyer(s) returned', data={'results_count': len(filtered_songs)})

        final_result = {
            'success': True,
            'uploaded_beat': {
                'title': video_info['title'],
                'author': video_info['author'],
                'youtube_url': youtube_url,
                'views_number': video_info['views'],
                'thumbnail': video_info['thumbnail'],
            },
            'matched_songs': filtered_songs,
            'results_count': len(filtered_songs),
        }
        if compare_report is not None:
            final_result['acr_compare'] = compare_report
        return final_result
    finally:
        scan_log.flush()


def _run_job(job_id):
    """One scan, on its own thread. Everything it touches is either local or the
    job's own dict, so there is no shared structure that can be left in a state
    where work is accepted but never performed."""
    if not _scan_slots.acquire(timeout=MAX_QUEUE_WAIT_SECONDS):
        logger.error(f"❌ Job {job_id} found no free slot in {MAX_QUEUE_WAIT_SECONDS}s")
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job is not None:
                job['status'] = 'error'
                job['finished_at'] = time.time()
                job['result'] = {
                    'success': False, 'error': 'queue_stalled',
                    'message': 'The scan service is busy. Please try again in a moment.',
                }
        return

    try:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job is None:
                return  # pruned/unknown — drop
            job['status'] = 'running'
            job['started_at'] = time.time()
            youtube_url, scan_id = job['youtube_url'], job['scan_id']
            plan = job.get('plan')
            min_monthly_listeners = job.get('min_monthly_listeners', 0)

        try:
            result = execute_scan(youtube_url, scan_id, plan, min_monthly_listeners, job.get('trim_start'), job.get('segments', 1),
                                  low_potential=bool(job.get('low_potential')),
                                  acr_compare=job.get('acr_compare'))
            with _jobs_lock:
                job = _jobs.get(job_id)
                if job is not None:
                    job['status'] = 'error' if result.get('success') is False else 'done'
                    job['result'] = result
                    job['finished_at'] = time.time()
        except Exception as e:
            logger.error(f"❌ Unexpected error in scan job {job_id}: {str(e)}", exc_info=True)
            with _jobs_lock:
                job = _jobs.get(job_id)
                if job is not None:
                    job['status'] = 'error'
                    job['result'] = {
                        'success': False,
                        'error': 'internal_error',
                        'message': f'Internal server error: {str(e)}',
                    }
                    job['finished_at'] = time.time()
    finally:
        _scan_slots.release()


@app.route('/health', methods=['GET'])
def health():
    """Health check endpoint"""
    return jsonify({
        'status': 'healthy',
        'message': 'BeatLink API is running',
        'version': '2.0.17'
    }), 200


@app.route('/prefetch', methods=['POST'])
def prefetch_audio():
    """Start downloading a beat's sample in the background, so a scan asked for a moment later
    finds it ready. Called by the site when a producer analyses a beat worth scanning.
    Returns immediately: {'success': true, 'status': 'started' | 'already' | 'capped'}.
    `segments` is how many windows the scan that follows will use (the site sends the same number)."""
    data = request.get_json(silent=True) or {}
    youtube_url = data.get('youtube_url')
    video_id = youtube_service._extract_video_id(youtube_url) if youtube_url else None
    if not video_id:
        return jsonify({'success': False, 'error': 'missing_url'}), 400
    try:
        windows = max(1, min(len(SEGMENT_STARTS_S), int(data.get('segments') or 1)))
    except (TypeError, ValueError):
        windows = 1
    return jsonify({'success': True, 'status': prefetch.start(video_id, youtube_url, youtube_service,
                                                              list(SEGMENT_STARTS_S[:windows]))}), 202


@app.route('/scan', methods=['POST'])
def scan_beat():
    """
    Enqueue a scan of a YouTube Type Beat — returns immediately with a job_id;
    poll GET /scan/status/<job_id> for the result.

    Expected JSON body:
    {
        "youtube_url": "https://www.youtube.com/watch?v=...",
        "scan_id": "optional, correlates scan_logs rows",
        "plan": "optional, e.g. 'ultimate'/'pro'/'starter'/'free' — determines queue priority",
        "min_monthly_listeners": "optional int, the producer's own configured floor"
    }

    Returns (202):
    { "success": true, "job_id": "..." }
    """
    data = request.get_json(silent=True) or {}
    youtube_url = data.get('youtube_url')
    scan_id = data.get('scan_id')
    plan = data.get('plan')
    try:
        min_monthly_listeners = int(data.get('min_monthly_listeners') or 0)
    except (TypeError, ValueError):
        min_monthly_listeners = 0

    # Optional, sent by the site: the beat is low-potential (same score as its warning popup),
    # `acr_compare` (test only) lists sample parts to compare.
    low_potential = bool(data.get('low_potential'))
    acr_compare = data.get('acr_compare') if isinstance(data.get('acr_compare'), list) else None

    # Optional: how many 30 s samples of the beat to send to ACRCloud (1 = today's behaviour,
    # up to len(SEGMENT_STARTS_S)); they are cut from ONE download.
    try:
        segments = max(1, min(len(SEGMENT_STARTS_S), int(data.get('segments') or 1)))
    except (TypeError, ValueError):
        segments = 1

    # Optional: where in the beat (seconds) the 30 s sample starts. Unset = the usual default.
    try:
        trim_start = int(data['trim_start']) if data.get('trim_start') is not None else None
    except (TypeError, ValueError):
        trim_start = None
    if trim_start is not None and not (0 <= trim_start <= 3600):
        trim_start = None

    if not youtube_url:
        return jsonify({
            'success': False,
            'error': 'missing_url',
            'message': 'youtube_url is required in request body',
        }), 400

    _prune_old_jobs()

    job_id = uuid.uuid4().hex
    with _jobs_lock:
        _jobs[job_id] = {
            'status': 'queued',
            'youtube_url': youtube_url,
            'scan_id': scan_id,
            # Carried through to execute_scan, which uses it to decide whether non-Spotify
            # matches are returned (see ALT_SOURCE_PLANS). Previously read off the request
            # and then dropped, since queue priority was the only thing it fed.
            'plan': plan,
            # The producer's own configured floor — see enrich_tracks for how it skips an
            # avoidable RapidAPI call instead of running it for an artist the frontend is
            # going to filter out anyway.
            'min_monthly_listeners': min_monthly_listeners,
            'trim_start': trim_start,
            'segments': segments,
            'low_potential': low_potential,
            'acr_compare': acr_compare,
            'created_at': time.time(),
            'started_at': None,
            'finished_at': None,
            'result': None,
        }
    # Started here, in the process that accepted the request. That is the whole point:
    # a thread created inside the request handler cannot end up on the wrong side of a
    # fork from the work it is supposed to do.
    threading.Thread(target=_run_job, args=(job_id,), daemon=True).start()
    logger.info(f"📥 Started scan job {job_id} for {youtube_url}")

    return jsonify({'success': True, 'job_id': job_id}), 202


@app.route('/scan/status/<job_id>', methods=['GET'])
def scan_status(job_id):
    """Poll the result of a job enqueued via POST /scan.

    A job that has stopped making progress is reported as failed rather than left at
    'queued' or 'running'. The caller can't tell the difference between slow and dead, so
    saying nothing leaves it on a spinner until its own timeout — which is what an infinite
    loading state actually is.
    """
    now = time.time()
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return jsonify({'success': False, 'error': 'not_found', 'message': 'Unknown or expired job_id'}), 404

        if job['status'] == 'queued' and now - job['created_at'] > MAX_QUEUE_WAIT_SECONDS:
            logger.error(f"❌ Job {job_id} waited {int(now - job['created_at'])}s without starting")
            job['status'] = 'error'
            job['finished_at'] = now
            job['result'] = {
                'success': False, 'error': 'queue_stalled',
                'message': 'The scan service is busy. Please try again in a moment.',
            }
        elif job['status'] == 'running' and job['started_at'] and now - job['started_at'] > MAX_JOB_SECONDS:
            logger.error(f"❌ Job {job_id} exceeded {MAX_JOB_SECONDS}s — reporting as timed out")
            job['status'] = 'error'
            job['finished_at'] = now
            job['result'] = {
                'success': False, 'error': 'scan_timeout',
                'message': 'This scan took too long and was stopped. Please try again.',
            }

        body = {'success': True, 'status': job['status']}
        if job['status'] in ('done', 'error'):
            body['result'] = job['result']
        return jsonify(body), 200


@app.route('/scan/queue', methods=['GET'])
def scan_queue():
    """Operational view. The failure this replaces was invisible from outside: the
    service answered 200 to everything while doing nothing at all."""
    with _jobs_lock:
        by_status = {}
        for j in _jobs.values():
            by_status[j['status']] = by_status.get(j['status'], 0) + 1
    return jsonify({
        'max_concurrent': MAX_CONCURRENT_SCANS,
        'jobs': by_status,
    }), 200


@app.route('/admin/probe-usage', methods=['POST'])
def probe_usage():
    """On-demand: sends one real request for ONE configured RapidAPI key (api_name + label
    in the JSON body), reads back RapidAPI's own rate-limit headers, and writes them to
    api_usage_status — see services/usage_probe.py for why this exists and what it costs.
    Never called automatically; the /settings admin panel's per-key "Check" buttons are the
    only caller, one request per click.

    Gated on a shared secret rather than left open: unlike every other route here, this one
    spends real money-metered quota on every call, so it can't be left for anyone to hit.
    Fails closed (503) if ADMIN_API_SECRET isn't set on this service at all, rather than
    silently accepting every request once the header check would otherwise have nothing to
    compare against.
    """
    admin_secret = os.getenv('ADMIN_API_SECRET')
    if not admin_secret:
        return jsonify({'success': False, 'error': 'not_configured',
                         'message': 'ADMIN_API_SECRET is not set on this service'}), 503
    if request.headers.get('X-Admin-Secret') != admin_secret:
        return jsonify({'success': False, 'error': 'unauthorized'}), 401

    data = request.get_json(silent=True) or {}
    api_name = data.get('api_name')
    label = data.get('label')
    if not api_name or not label:
        return jsonify({'success': False, 'error': 'missing_params',
                         'message': 'api_name and label are both required'}), 400

    from services.usage_probe import probe_one_account
    result = probe_one_account(api_name, label)
    return jsonify({'success': True, 'result': result}), 200


@app.route('/youtube/search', methods=['GET'])
def youtube_search():
    """Most-watched "{niche} type beat" videos, for the scanner's auto-suggestions.

    Deliberately stateless: this service owns the YouTube key, the Next.js layer owns the
    database and the caching. Keeping the cache on that side is not a detail — search.list
    costs 100 quota units against a daily 10,000, so this must be called once per niche per
    day, never once per user. See YouTubeService.search_type_beats.

    Query: ?niche=trap&published_after=2026-01-01T00:00:00Z&min_views=30000&limit=10
    """
    niche = (request.args.get('niche') or '').strip()
    if not niche:
        return jsonify({'success': False, 'error': 'missing_niche', 'message': 'niche is required'}), 400

    published_after = request.args.get('published_after') or f"{datetime.utcnow().year}-01-01T00:00:00Z"
    try:
        min_views = max(0, int(request.args.get('min_views', 30000)))
        limit = max(1, min(25, int(request.args.get('limit', 10))))
    except ValueError:
        return jsonify({'success': False, 'error': 'bad_params', 'message': 'min_views and limit must be integers'}), 400

    result = youtube_service.search_type_beats(niche, published_after, min_views=min_views, want=limit)
    return jsonify(result), 200 if result.get('success') else 502


@app.route('/reveal-instagram', methods=['POST'])
def reveal_instagram():
    """
    Endpoint to reveal Instagram contact for an artist
    
    This endpoint is called when user clicks "Reveal Contacts" on an artist
    with empty Instagram field.
    
    Expected JSON body:
    {
        "artist_name": "Drake"
    }
    
    Returns:
    {
        "success": true/false,
        "artist_name": "Drake",
        "instagram_url": "https://instagram.com/champagnepapi" or null,
        "source": "brave_search" or "cache"
    }
    """
    try:
        # Get artist name from request
        data = request.get_json()
        
        if not data or 'artist_name' not in data:
            return jsonify({
                'success': False,
                'error': 'missing_artist_name',
                'message': 'artist_name is required in request body'
            }), 400
        
        artist_name = data['artist_name']
        
        if not artist_name or not artist_name.strip():
            return jsonify({
                'success': False,
                'error': 'empty_artist_name',
                'message': 'artist_name cannot be empty'
            }), 400
        
        logger.info(f"🔍 Revealing Instagram for: {artist_name}")
        
        # Check if artist is in cache
        is_cached = artist_name in brave_search_service.cache
        
        # Search Instagram via Brave Search
        instagram_url = brave_search_service.search_instagram(artist_name)
        
        # Determine source
        source = "cache" if is_cached else "brave_search"
        
        # Return result
        if instagram_url:
            logger.info(f"✅ Found Instagram for '{artist_name}': {instagram_url}")
            return jsonify({
                'success': True,
                'artist_name': artist_name,
                'instagram_url': instagram_url,
                'source': source
            }), 200
        else:
            logger.info(f"ℹ️ No Instagram found for '{artist_name}'")
            return jsonify({
                'success': True,
                'artist_name': artist_name,
                'instagram_url': None,
                'source': source,
                'message': 'No Instagram profile found'
            }), 200
        
    except Exception as e:
        logger.error(f"❌ Unexpected error in reveal_instagram: {str(e)}", exc_info=True)
        return jsonify({
            'success': False,
            'error': 'internal_error',
            'message': f'Internal server error: {str(e)}'
        }), 500


@app.route('/reveal-instagram/batch', methods=['POST'])
def reveal_instagram_batch():
    """
    Batch endpoint to reveal Instagram for multiple artists
    
    Expected JSON body:
    {
        "artists": ["Drake", "Travis Scott", "Lil Baby"]
    }
    
    Returns:
    {
        "success": true,
        "results": [
            {
                "artist_name": "Drake",
                "instagram_url": "https://instagram.com/champagnepapi",
                "source": "brave_search"
            },
            ...
        ]
    }
    
    Note: Respects rate limiting (1 req/sec), so this endpoint may take time
    """
    try:
        # Get artist names from request
        data = request.get_json()
        
        if not data or 'artists' not in data:
            return jsonify({
                'success': False,
                'error': 'missing_artists',
                'message': 'artists array is required in request body'
            }), 400
        
        artist_names = data['artists']
        
        if not isinstance(artist_names, list):
            return jsonify({
                'success': False,
                'error': 'invalid_artists',
                'message': 'artists must be an array of strings'
            }), 400
        
        if len(artist_names) == 0:
            return jsonify({
                'success': False,
                'error': 'empty_artists',
                'message': 'artists array cannot be empty'
            }), 400
        
        logger.info(f"🔍 Batch revealing Instagram for {len(artist_names)} artists")
        
        # Search all artists
        instagram_urls = brave_search_service.batch_search_instagrams(artist_names)
        
        # Build results
        results = []
        for artist_name, instagram_url in zip(artist_names, instagram_urls):
            is_cached = artist_name in brave_search_service.cache
            results.append({
                'artist_name': artist_name,
                'instagram_url': instagram_url,
                'source': 'cache' if is_cached else 'brave_search'
            })
        
        # Stats
        found_count = sum(1 for r in results if r['instagram_url'] is not None)
        
        logger.info(f"✅ Batch reveal complete: {found_count}/{len(artist_names)} found")
        
        return jsonify({
            'success': True,
            'results': results,
            'stats': {
                'total': len(artist_names),
                'found': found_count,
                'not_found': len(artist_names) - found_count
            }
        }), 200
        
    except Exception as e:
        logger.error(f"❌ Unexpected error in batch reveal: {str(e)}", exc_info=True)
        return jsonify({
            'success': False,
            'error': 'internal_error',
            'message': f'Internal server error: {str(e)}'
        }), 500
 
 
if __name__ == '__main__':
    # Log environment variables status
    logger.info("🚀 Starting BeatLink Backend...")
    logger.info(f"✅ APIFY_API_TOKEN: {'Set' if os.getenv('APIFY_API_TOKEN') else 'Missing'}")
    logger.info(f"✅ YOUTUBE_API_KEY: {'Set' if os.getenv('YOUTUBE_API_KEY') else 'Missing'}")
    logger.info(f"✅ ACR Cloud credentials: {'Set' if all([os.getenv('ACR_HOST'), os.getenv('ACR_ACCESS_KEY'), os.getenv('ACR_SECRET_KEY')]) else 'Missing'}")
    logger.info(f"✅ Spotify credentials: {'Set' if all([os.getenv('SPOTIFY_CLIENT_ID'), os.getenv('SPOTIFY_CLIENT_SECRET')]) else 'Missing'}")
    logger.info(f"✅ BRAVE_SEARCH_API_KEY: {'Set' if os.getenv('BRAVE_SEARCH_API_KEY') else 'Missing'}")
    
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', 5000)), debug=False)
