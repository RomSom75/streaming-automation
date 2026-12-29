#!/usr/bin/env python3
"""Add the latest MDBList watches to Trakt; never delete from either service."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

from sync_trakt_mdblist import (
    API, SyncError, chunks, normalize, read_history, required, watched_date,
    watched_snapshot,
)


def precision(date):
    # Trakt's history may round sub-second timestamps. Compare at second precision.
    return date.replace(microsecond=0)


def trakt_api(client_id, token):
    return API('Trakt', 'https://api.trakt.tv', {
        'trakt-api-version': '2', 'trakt-api-key': client_id,
        'Authorization': 'Bearer ' + token,
    })


def confirm_account(api, username):
    data, _ = api.call('/users/settings')
    if not isinstance(data, dict) or not isinstance(data.get('user'), dict):
        raise SyncError('Trakt: compte authentifié non vérifiable.')
    actual = data['user'].get('username')
    if not isinstance(actual, str) or actual.casefold() != username.casefold():
        raise SyncError('Trakt: le compte autorisé ne correspond pas à TRAKT_USERNAME.')


def save_secret(repo, name, value):
    # The GitHub CLI encrypts the value using the repository public key.
    # Supply the token via stdin, not an argument or action log.
    for attempt in range(3):
        try:
            result = subprocess.run(
                ['gh', 'secret', 'set', name, '--repo', repo],
                input=value, text=True, capture_output=True, timeout=30,
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        if attempt < 2:
            time.sleep(2 ** (attempt + 1))
    raise SyncError('GitHub: impossible d’enregistrer le secret de synchronisation. Vérifier les permissions.')


def save_refresh(repo, token):
    save_secret(repo, 'TRAKT_REFRESH_TOKEN', token)


def refresh_trakt(repo, client_id, refresh_token, client_secret=None):
    # Verify secret-write permission BEFORE spending the single-use token.
    required('GH_TOKEN')
    # A queued run may have received an obsolete secret snapshot. Never
    # overwrite the current refresh token until a new grant succeeds.
    save_secret(repo, 'TRAKT_SECRETS_WRITE_PROBE', 'ok')
    body = {'client_id': client_id, 'refresh_token': refresh_token,
            'grant_type': 'refresh_token'}
    if client_secret:
        body['client_secret'] = client_secret
    auth = API('Trakt OAuth', 'https://auth.trakt.tv', {'trakt-api-version': '2'})
    data, _ = auth.call('/oauth/token', body=body, retry_safe=False)
    if not isinstance(data, dict):
        raise SyncError('Trakt OAuth: réponse invalide.')
    access, refresh = data.get('access_token'), data.get('refresh_token')
    if not all(isinstance(t, str) and t.strip() for t in (access, refresh)):
        raise SyncError('Trakt OAuth: jetons absents.')
    # Persist the new refresh token immediately, before any sync.
    save_refresh(repo, refresh)
    return trakt_api(client_id, access)


def latest_history(api, username, kind, cutoff):
    rows = read_history(api, username, kind + 's', cutoff)
    items, skipped = normalize(rows, kind)
    return {i['ids']['tmdb']: precision(watched_date(i['watched_at'], 'Trakt'))
            for i in items}, skipped


def make_plan(source, destination, cutoff):
    """Only back up titles missing in Trakt; never create another play for an existing title."""
    pending = []
    skipped_dates = newer_in_trakt = 0
    for tmdb, state in source.items():
        date = state['last_watched_at']
        if tmdb in destination:
            newer_in_trakt += 1
            continue
        if date is None or date > cutoff:
            skipped_dates += 1
            continue
        date = precision(date)
        pending.append({'ids': {'tmdb': tmdb},
                        'watched_at': date.isoformat(timespec='seconds')})
    return pending, skipped_dates, newer_in_trakt


def add_watches(api, kind, items):
    """Never automatically retry non-idempotent POSTs; next run checks history."""
    for batch in chunks(items):
        data, _ = api.call('/sync/history', body={kind + 's': batch}, retry_safe=False)
        if not isinstance(data, dict) or not isinstance(data.get('added'), dict):
            raise SyncError('Trakt: réponse d’écriture inattendue. Relancer après vérification.')
        # The authoritative validation is the fresh history snapshot after all writes.
        if not isinstance(data.get('not_found', {}), dict):
            raise SyncError('Trakt: réponse de correspondances invalide.')


def unconfirmed(items, destination):
    return sum(i['ids']['tmdb'] not in destination for i in items)



KINDS = ('movie', 'episode')
STATE_SECRET = 'MDBLIST_TRAKT_SYNC_STATE'


def empty_source():
    return {kind: {} for kind in KINDS}


def state_account(api_key, username):
    return hashlib.sha256((api_key + '\0' + username.casefold()).encode()).hexdigest()


def decode_state(raw, account):
    """Only reuse a complete, validated checkpoint for the same account pair."""
    if not raw:
        return None
    try:
        payload = json.loads(raw)
        if payload['version'] not in (1, 2) or payload['account'] != account:
            return None
        since = watched_date(payload['since'], 'MDBList').isoformat()
        pending = empty_source()
        if set(payload['pending']) != set(KINDS):
            return None
        for kind in KINDS:
            for key, date in payload['pending'][kind].items():
                item_id = int(key)
                if item_id <= 0 or str(item_id) != key:
                    return None
                if payload['version'] == 1:
                    state = {'last_watched_at': watched_date(date, 'MDBList')}
                else:
                    state = {'last_watched_at': watched_date(date['date'], 'MDBList')}
                    if kind == 'episode':
                        state.update(episode_context(date))
                pending[kind][item_id] = state
        return since, pending
    except (AttributeError, KeyError, TypeError, ValueError, SyncError):
        return None


def encode_state(account, since, pending):
    payload = {'version': 2, 'account': account, 'since': since,
               'pending': {kind: {str(key): {'date': value['last_watched_at'].isoformat(),
                                            **(episode_context(value) if kind == 'episode' else {})}
                                  for key, value in pending[kind].items()} for kind in KINDS}}
    result = json.dumps(payload, separators=(',', ':'), sort_keys=True)
    # Actions secrets have a 48 KB limit. Never advance if pending work cannot
    # safely be recorded; the previous checkpoint remains authoritative.
    if len(result.encode()) > 48 * 1024:
        raise SyncError('État de synchronisation trop volumineux ; point de reprise précédent conservé.')
    return result


def episode_context(state):
    """Keep only validated episode identifiers and context in the private checkpoint."""
    result = {}
    for key in ('show', 'episode', 'tvdb'):
        value = state.get(key)
        if type(value) is int and value > 0:
            result[key] = value
    season = state.get('season')
    if type(season) is int and season >= 0:
        result['season'] = season
    imdb = state.get('imdb')
    if isinstance(imdb, str) and re.fullmatch(r'tt\d+', imdb):
        result['imdb'] = imdb
    if state.get('context_checked') is True:
        result['context_checked'] = True
    return result


def sync_time(payload):
    if not isinstance(payload, dict):
        raise SyncError('MDBList : réponse de synchronisation invalide.')
    return watched_date(payload.get('server_time'), 'MDBList').isoformat()


def watched_journal(mdb, since):
    """Read every page, retaining the FIRST server timestamp for the next run."""
    params, seen, entries, server_time = {'since': since, 'limit': 1000}, set(), [], None
    for _ in range(10000):
        data, _ = mdb.call('/sync/journal', params=params, accepted_statuses=(409,))
        if not isinstance(data, dict):
            raise SyncError('MDBList : format du journal invalide.')
        if data.get('requires_full_sync') is True:
            if data.get('reason') != 'sync_window_expired':
                raise SyncError('MDBList : état du journal inconnu.')
            print('MDBList : journal expiré (sync_window_expired) ; lecture complète nécessaire.', flush=True)
            return None, sync_time(data)
        if not isinstance(data.get('journal'), list):
            raise SyncError('MDBList : format du journal invalide.')
        if server_time is None:
            server_time = sync_time(data)
            if watched_date(server_time, 'MDBList') < watched_date(since, 'MDBList'):
                raise SyncError('MDBList : heure de synchronisation incohérente.')
        entries.extend(data['journal'])
        page = data.get('pagination')
        if not isinstance(page, dict):
            raise SyncError('MDBList : pagination du journal invalide.')
        cursor = page.get('next_cursor')
        if page.get('has_more') is False and not cursor:
            return entries, server_time
        if (page.get('has_more') is not True or not isinstance(cursor, str)
                or not cursor or cursor in seen or not data['journal']):
            raise SyncError('MDBList : pagination du journal invalide.')
        seen.add(cursor)
        params = {'cursor': cursor, 'limit': 1000}
    raise SyncError('MDBList : trop de pages du journal.')


def apply_journal(source, entries):
    """Latest retained positive states only. Removals cancel pending work,
    never remove anything from Trakt. Journal ids.tmdb on episodes is the SHOW.
    """
    next_source = {kind: dict(source[kind]) for kind in KINDS}
    changes = []
    for row in entries:
        if (not isinstance(row, dict) or row.get('category') not in ('watched', 'rated')
                or row.get('item_type') not in ('movie', 'show', 'season', 'episode')):
            raise SyncError('MDBList : entrée du journal invalide.')
        kind = row['item_type']
        if row['category'] != 'watched' or kind not in KINDS:
            continue
        if row.get('status') not in ('added', 'removed') or not isinstance(row.get('ids'), dict):
            raise SyncError('MDBList : état de visionnage invalide dans le journal.')
        action = watched_date(row.get('action_at'), 'MDBList')
        # Never mistake parent series ID for TMDb episode ID. If this API row
        # cannot identify the exact item, safely fall back to a full snapshot.
        item_id = row['ids'].get('tmdb') if kind == 'movie' else row.get('episode_tmdb_id')
        if type(item_id) is not int or item_id <= 0:
            print('MDBList : entrée de journal sans identifiant TMDb de film/épisode exploitable ; lecture complète nécessaire.', flush=True)
            return None
        date = None
        if row['status'] == 'added':
            if row.get('value_at') is None:
                print('MDBList : entrée de journal ajoutée sans date value_at ; lecture complète nécessaire.', flush=True)
                return None
            date = watched_date(row['value_at'], 'MDBList')
        context = episode_context({'show': row['ids'].get('tmdb'),
                                   'season': row.get('season'), 'episode': row.get('episode'),
                                   'tvdb': row.get('episode_tvdb_id')}) if kind == 'episode' else {}
        changes.append((action, kind, item_id, date, context))
    for _, kind, item_id, date, context in sorted(changes, key=lambda row: row[0]):
        if date is None:
            next_source[kind].pop(item_id, None)
        else:
            previous = next_source[kind].get(item_id, {})
            next_source[kind][item_id] = {'last_watched_at': date,
                                         **(episode_context(previous) if kind == 'episode' else {}),
                                         **context}
    return next_source


def full_source(mdb, anchor=None):
    """Anchor on MDBList's clock before reading; reconcile concurrent changes."""
    since = anchor if anchor is not None else sync_time(mdb.call('/sync/last_activities')[0])
    for _ in range(3):
        snapshot = {kind: watched_snapshot(mdb, kind) for kind in KINDS}
        rows, next_since = watched_journal(mdb, since)
        if rows is not None:
            source = apply_journal(snapshot, rows)
            if source is not None:
                return source, next_since
        # Expired journal or unidentifiable concurrent row: retry from the
        # server timestamp before the next snapshot, never skip over changes.
        since = next_since
    raise SyncError('MDBList : impossible de confirmer un historique complet cohérent.')


def read_source(mdb, checkpoint=None, force_full=False):
    if checkpoint is None:
        print('MDBList : lecture complète nécessaire ; aucun point de reprise valide.', flush=True)
        return full_source(mdb)
    if force_full:
        print('MDBList : lecture complète forcée (--full).', flush=True)
        return full_source(mdb)
    since, pending = checkpoint
    rows, server_time = watched_journal(mdb, since)
    if rows is None:
        return full_source(mdb, server_time)
    source = apply_journal(pending, rows)
    if source is None:
        return full_source(mdb, server_time)
    print('MDBList : journal incrémental et reprises en attente.', flush=True)
    return source, server_time


def search_trakt_id(trakt, kind, provider, item_id):
    """Return one exact canonical Trakt ID; never use a fuzzy or ambiguous hit."""
    try:
        rows, _ = trakt.call(f'/search/{provider}/{item_id}', params={'type': kind})
    except SyncError as error:
        if 'erreur HTTP 404.' in str(error):
            return None
        raise
    if not isinstance(rows, list):
        raise SyncError('Trakt : réponse de recherche inattendue.')
    hits = set()
    for row in rows:
        if not isinstance(row, dict):
            raise SyncError('Trakt : résultat de recherche invalide.')
        media = row.get(kind)
        if row.get('type') != kind or not isinstance(media, dict):
            continue
        ids = media.get('ids')
        if not isinstance(ids, dict):
            raise SyncError('Trakt : identifiants de recherche absents.')
        trakt_id = ids.get('trakt')
        if ids.get(provider) == item_id and type(trakt_id) is int and trakt_id > 0:
            hits.add(trakt_id)
    return next(iter(hits)) if len(hits) == 1 else None


def history_present(trakt, kind, trakt_id):
    """Check the targeted history using a canonical Trakt ID, not its TMDb alias."""
    rows, _ = trakt.call(f'/sync/history/{kind}s/{trakt_id}', params={'limit': 1})
    if not isinstance(rows, list):
        raise SyncError('Trakt : réponse historique ciblée invalide.')
    if not rows:
        return False
    media = rows[0].get(kind) if isinstance(rows[0], dict) else None
    ids = media.get('ids') if isinstance(media, dict) else None
    if not isinstance(ids, dict) or ids.get('trakt') != trakt_id:
        raise SyncError('Trakt : identifiant historique ciblé incohérent.')
    return True


def tmdb_context_complete(state):
    return all(key in state for key in ('show', 'season', 'episode'))


def tmdb_external_ids(tmdb, token, item_id, state):
    if tmdb is None or not tmdb_context_complete(state):
        return {}
    params = {'append_to_response': 'external_ids'}
    if re.fullmatch(r'[0-9a-fA-F]{32}', token):
        params['api_key'] = token
    try:
        data, _ = tmdb.call(f"/tv/{state['show']}/season/{state['season']}/episode/{state['episode']}", params=params)
    except SyncError as error:
        if 'erreur HTTP 404.' in str(error):
            return {}
        raise
    if not isinstance(data, dict):
        raise SyncError('TMDb : réponse épisode invalide.')
    # Numbering alone is not proof: confirm the source episode ID first.
    if data.get('id') != item_id:
        return {}
    ids = data.get('external_ids')
    if not isinstance(ids, dict):
        return {}
    return episode_context({'tvdb': ids.get('tvdb_id'), 'imdb': ids.get('imdb_id')})


def resolve_alternate(trakt, tmdb, tmdb_token, item_id, state):
    """Resolve via independently identified episode IDs, never just numbering."""
    external = {key: state[key] for key in ('tvdb', 'imdb') if key in state}
    searched = {}
    for provider, value in external.items():
        searched[provider] = search_trakt_id(trakt, 'episode', provider, value)
    hits = {hit for hit in searched.values() if hit is not None}
    if not hits and tmdb is not None:
        extra = tmdb_external_ids(tmdb, tmdb_token, item_id, state)
        for provider, value in extra.items():
            if provider in external and external[provider] != value:
                # Conflicting provider metadata: do not make a guess.
                return None
            if provider not in external:
                state[provider] = value
                hit = search_trakt_id(trakt, 'episode', provider, value)
                if hit is not None:
                    hits.add(hit)
    return next(iter(hits)) if len(hits) == 1 else None


def prepare_targets(mdb, trakt, tmdb, tmdb_token, kind, source, items):
    """Plan a unique write only after a targeted read confirms it is not seen."""
    matches = {}
    unresolved = {}
    for item in items:
        item_id = item['ids']['tmdb']
        canonical = search_trakt_id(trakt, kind, 'tmdb', item_id)
        if canonical is None:
            unresolved[item_id] = dict(source[item_id])
        else:
            matches[item_id] = canonical
    if kind == 'episode' and unresolved:
        # Legacy checkpoints contain dates only. Enrich them with a single
        # scan of episode metadata, then keep the context for future retries.
        legacy = {key for key, state in unresolved.items()
                  if 'tvdb' not in state and 'imdb' not in state
                  and not tmdb_context_complete(state) and not state.get('context_checked')}
        if legacy:
            print('MDBList : récupération unique du contexte des anciens épisodes en attente.', flush=True)
            details = watched_snapshot(mdb, 'episode', episode_details=True)
            for key in legacy:
                unresolved[key].update(episode_context(details.get(key, {})))
                unresolved[key]['context_checked'] = True
        for item_id, state in list(unresolved.items()):
            canonical = resolve_alternate(trakt, tmdb, tmdb_token, item_id, state)
            if canonical is not None:
                matches[item_id] = canonical
                source[item_id] = state
                del unresolved[item_id]
    grouped = {}
    for item in items:
        item_id = item['ids']['tmdb']
        if item_id not in matches:
            continue
        canonical = matches[item_id]
        entry = grouped.setdefault(canonical, {'source_ids': [], 'watched_at': item['watched_at']})
        entry['source_ids'].append(item_id)
        if watched_date(item['watched_at'], 'MDBList') > watched_date(entry['watched_at'], 'MDBList'):
            entry['watched_at'] = item['watched_at']
    targets = {}
    already = 0
    for canonical, entry in grouped.items():
        if history_present(trakt, kind, canonical):
            already += len(entry['source_ids'])
        else:
            targets[canonical] = entry
    return targets, unresolved, already


def synchronize(mdb, trakt, username, apply=False, checkpoint=None,
                persist=None, force_full=False, tmdb_token=''):
    # Finish source and destination reads and mapping before any history write.
    cutoff = datetime.now(timezone.utc)
    confirm_account(trakt, username)
    source, next_since = read_source(mdb, checkpoint, force_full)
    tmdb = None
    if tmdb_token:
        headers = {} if re.fullmatch(r'[0-9a-fA-F]{32}', tmdb_token) else {'Authorization': 'Bearer ' + tmdb_token}
        tmdb = API('TMDb', 'https://api.themoviedb.org/3', headers=headers)
    plans, targets = {}, {}
    pending = empty_source()
    out = ['## MDBList → Trakt — ' + ('synchronisation' if apply else 'simulation')]
    for kind, label in [('movie', 'Films'), ('episode', 'Épisodes')]:
        src = source[kind]
        # Large snapshots benefit from bulk history; small deltas use direct
        # canonical lookups and avoid re-reading the entire Trakt history.
        dst, _ = latest_history(trakt, username, kind, cutoff.isoformat()) if len(src) >= 500 else ({}, 0)
        items, missing, already = make_plan(src, dst, cutoff)
        target, unresolved, existing = prepare_targets(mdb, trakt, tmdb, tmdb_token, kind, src, items)
        targets[kind] = target
        plans[kind] = [{'ids': {'trakt': key}, 'watched_at': entry['watched_at']} for key, entry in target.items()]
        pending[kind].update(unresolved)
        pending[kind].update({item_id: value for item_id, value in src.items()
                              if item_id not in dst and value['last_watched_at'] is not None
                              and value['last_watched_at'] > cutoff})
        line = (f'{label} : {len(src)} éléments MDBList à contrôler ; {len(target)} à ajouter ; '
                f'{already + existing} déjà vus (date indifférente) ; {len(unresolved)} sans correspondance exacte ; '
                f'{missing} dates absentes/futures.')
        out.append('- ' + line)
        print(line, flush=True)
    failed = 0
    if apply:
        for kind, items in plans.items():
            if not items:
                continue
            add_watches(trakt, kind, items)
            unverified = 0
            for canonical, entry in targets[kind].items():
                if not history_present(trakt, kind, canonical):
                    unverified += 1
                    for item_id in entry['source_ids']:
                        pending[kind][item_id] = dict(source[kind][item_id])
            failed += unverified
            line = f'{kind} : {len(items)-unverified}/{len(items)} ajouts confirmés ; {unverified} non confirmés.'
            out.append('- ' + line)
            print(line, flush=True)
        if persist is not None:
            persist(next_since, pending)
    unknown = sum(len(pending[kind]) for kind in KINDS)
    if unknown:
        line = f'{unknown} éléments restent en attente (non identifiés, dates futures ou non confirmés).'
        out.append('- ' + line)
        print('AVERTISSEMENT : ' + line, flush=True)
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
            summary.write('\n'.join(out) + '\n')
    if failed:
        retry = 'conservés pour une prochaine tentative' if persist is not None else 'relancer la synchronisation complète'
        raise SyncError(f'Trakt : {failed} ajouts non confirmés ; {retry}.')
    return plans


def diagnose_pending(trakt, username, checkpoint):
    """Read-only diagnostic of private pending items, without contacting MDBList.

    Only aggregate counters are emitted. Never print titles, IDs, dates, or API bodies.
    """
    if checkpoint is None:
        raise SyncError('Diagnostic : aucun point de reprise valide.')
    confirm_account(trakt, username)
    _, pending = checkpoint
    reports = {}
    for kind in KINDS:
        counts = dict(total=len(pending[kind]), not_found=0, ambiguous=0,
                      mapped=0, history_confirmed=0, history_older=0,
                      history_absent=0, history_without_tmdb=0,
                      before_release=0, older_by_day_or_less=0)
        for tmdb, item in pending[kind].items():
            # The search ID is a TMDb ID; targeted history requires a Trakt ID.
            try:
                rows, _ = trakt.call(f'/search/tmdb/{tmdb}',
                                     params={'type': kind, 'extended': 'full'})
            except SyncError as error:
                if 'erreur HTTP 404.' not in str(error):
                    raise
                rows = []
            if not isinstance(rows, list):
                raise SyncError('Trakt : réponse de recherche inattendue.')
            matches = {}
            for row in rows:
                if not isinstance(row, dict):
                    raise SyncError('Trakt : résultat de recherche invalide.')
                media = row.get(kind)
                if row.get('type') != kind or not isinstance(media, dict):
                    continue
                ids = media.get('ids')
                if not isinstance(ids, dict):
                    raise SyncError('Trakt : identifiants de recherche absents.')
                trakt_id = ids.get('trakt')
                if ids.get('tmdb') == tmdb and type(trakt_id) is int and trakt_id > 0:
                    matches[trakt_id] = media
            if not matches:
                counts['not_found'] += 1
                continue
            if len(matches) != 1:
                counts['ambiguous'] += 1
                continue
            trakt_id, media = next(iter(matches.items()))
            counts['mapped'] += 1
            date = precision(item['last_watched_at'])
            released = media.get('released') if kind == 'movie' else media.get('first_aired')
            if isinstance(released, str) and len(released) >= 10:
                try:
                    release_day = datetime.fromisoformat(released[:10]).date()
                except ValueError:
                    release_day = None
                if release_day is not None and date.date() < release_day:
                    counts['before_release'] += 1
            history, _ = trakt.call(f'/sync/history/{kind}s/{trakt_id}', params={'limit': 1})
            if not isinstance(history, list):
                raise SyncError('Trakt : réponse historique ciblée invalide.')
            if not history:
                counts['history_absent'] += 1
                continue
            row = history[0]
            current = row.get(kind) if isinstance(row, dict) else None
            ids = current.get('ids') if isinstance(current, dict) else None
            if not isinstance(ids, dict) or ids.get('trakt') != trakt_id:
                raise SyncError('Trakt : identifiant historique ciblé incohérent.')
            if ids.get('tmdb') != tmdb:
                counts['history_without_tmdb'] += 1
            latest = precision(watched_date(row.get('watched_at'), 'Trakt'))
            if latest >= date:
                counts['history_confirmed'] += 1
            else:
                counts['history_older'] += 1
                if (date - latest).total_seconds() <= 86400:
                    counts['older_by_day_or_less'] += 1
        reports[kind] = counts
        print(f'DIAGNOSTIC {kind}: ' + json.dumps(counts, sort_keys=True), flush=True)
    return reports


def main():
    parser = argparse.ArgumentParser(description='Sauvegarder les visionnages MDBList dans Trakt.')
    parser.add_argument('--apply', action='store_true', help='Appliquer les ajouts (sinon simulation).')
    parser.add_argument('--full', action='store_true', help='Forcer une lecture complète.')
    parser.add_argument('--diagnose', action='store_true', help='Analyser uniquement les éléments en attente (aucune écriture de visionnage, aucun appel MDBList).')
    args = parser.parse_args()
    if args.diagnose and (args.apply or args.full):
        parser.error('--diagnose est incompatible avec --apply et --full')
    username = required('TRAKT_USERNAME')
    client_id = required('TRAKT_CLIENT_ID')
    mdb_key = required('MDBLIST_API_KEY')
    account = state_account(mdb_key, username)
    checkpoint = decode_state(os.getenv(STATE_SECRET, '').strip(), account)
    if args.diagnose and checkpoint is None:
        raise SyncError('Diagnostic : aucun point de reprise valide.')
    # For local use, an already valid short-lived access token can be supplied.
    access = os.getenv('TRAKT_ACCESS_TOKEN', '').strip()
    if access:
        trakt = trakt_api(client_id, access)
    else:
        trakt = refresh_trakt(required('GITHUB_REPOSITORY'), client_id,
                              required('TRAKT_REFRESH_TOKEN'), os.getenv('TRAKT_CLIENT_SECRET'))
    if args.diagnose:
        diagnose_pending(trakt, username, checkpoint)
        return
    mdb = API('MDBList', 'https://api.mdblist.com', key=mdb_key)
    persist = None
    if args.apply and os.getenv('GITHUB_ACTIONS') == 'true':
        repo = required('GITHUB_REPOSITORY')
        required('GH_TOKEN')
        persist = lambda since, pending: save_secret(repo, STATE_SECRET, encode_state(account, since, pending))
    synchronize(mdb, trakt, username, args.apply, checkpoint, persist, args.full,
                os.getenv('TMDB_API_TOKEN', '').strip())


if __name__ == '__main__':
    try:
        main()
    except SyncError as exc:
        print(f'ERREUR : {exc}', file=sys.stderr)
        sys.exit(1)
    except Exception:
        print('ERREUR : réponse inattendue ; arrêt sans afficher de données privées.', file=sys.stderr)
        sys.exit(1)
