#!/usr/bin/env python3
"""Add the latest MDBList watches to Trakt; never delete from either service."""
import argparse
import hashlib
import json
import os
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
    """Use the precise episode TMDB ID, not show ID or season/episode numbering."""
    pending = []
    skipped_dates = newer_in_trakt = 0
    for tmdb, state in source.items():
        date = state['last_watched_at']
        if date is None or date > cutoff:
            skipped_dates += 1
            continue
        date = precision(date)
        current = destination.get(tmdb)
        if current is None or date > current:
            pending.append({'ids': {'tmdb': tmdb},
                            'watched_at': date.isoformat(timespec='seconds')})
        elif current > date:
            # Trakt is an archive: never erase a newer existing play.
            newer_in_trakt += 1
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
    return sum(destination.get(i['ids']['tmdb'], datetime.min.replace(tzinfo=timezone.utc))
               < precision(watched_date(i['watched_at'], 'MDBList')) for i in items)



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
        if payload['version'] != 1 or payload['account'] != account:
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
                pending[kind][item_id] = {'last_watched_at': watched_date(date, 'MDBList')}
        return since, pending
    except (AttributeError, KeyError, TypeError, ValueError, SyncError):
        return None


def encode_state(account, since, pending):
    payload = {'version': 1, 'account': account, 'since': since,
               'pending': {kind: {str(key): value['last_watched_at'].isoformat()
                                  for key, value in pending[kind].items()} for kind in KINDS}}
    result = json.dumps(payload, separators=(',', ':'), sort_keys=True)
    # Actions secrets have a 48 KB limit. Never advance if pending work cannot
    # safely be recorded; the previous checkpoint remains authoritative.
    if len(result.encode()) > 48 * 1024:
        raise SyncError('État de synchronisation trop volumineux ; point de reprise précédent conservé.')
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
            return None
        date = None
        if row['status'] == 'added':
            if row.get('value_at') is None:
                return None
            date = watched_date(row['value_at'], 'MDBList')
        changes.append((action, kind, item_id, date))
    for _, kind, item_id, date in sorted(changes, key=lambda row: row[0]):
        if date is None:
            next_source[kind].pop(item_id, None)
        else:
            next_source[kind][item_id] = {'last_watched_at': date}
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
    if checkpoint is None or force_full:
        print('MDBList : lecture initiale complète (puis journal de rattrapage).', flush=True)
        return full_source(mdb)
    since, pending = checkpoint
    rows, server_time = watched_journal(mdb, since)
    if rows is not None:
        source = apply_journal(pending, rows)
        if source is not None:
            print('MDBList : journal incrémental et reprises en attente.', flush=True)
            return source, server_time
    print('MDBList : journal expiré ou identifiants incomplets ; reprise complète.', flush=True)
    return full_source(mdb, server_time)


def synchronize(mdb, trakt, username, apply=False, checkpoint=None,
                persist=None, force_full=False):
    # All source and destination pages must be read successfully before any history write.
    cutoff = datetime.now(timezone.utc)
    confirm_account(trakt, username)
    source, next_since = read_source(mdb, checkpoint, force_full)
    plans = {}
    pending = empty_source()
    out = ['## MDBList → Trakt — ' + ('synchronisation' if apply else 'simulation')]
    for kind, label in [('movie', 'Films'), ('episode', 'Épisodes')]:
        src = source[kind]
        dst, skipped = latest_history(trakt, username, kind, cutoff.isoformat()) if src else ({}, 0)
        items, missing, newer = make_plan(src, dst, cutoff)
        plans[kind] = items
        # A future-dated watch may become eligible later without a journal row.
        pending[kind].update({item_id: value for item_id, value in src.items()
                              if value['last_watched_at'] is not None and value['last_watched_at'] > cutoff})
        line = (f'{label} : {len(src)} éléments MDBList à contrôler ; {len(items)} à ajouter ; '
                f'{newer} déjà plus récents dans Trakt ; {missing} dates absentes/futures ; '
                f'{skipped} visionnages Trakt sans ID TMDB.')
        out.append('- ' + line)
        print(line, flush=True)
    failed = 0
    if apply:
        for kind, items in plans.items():
            if not items:
                continue
            add_watches(trakt, kind, items)
            fresh, _ = latest_history(trakt, username, kind, datetime.now(timezone.utc).isoformat())
            remaining = []
            for item in items:
                item_id = item['ids']['tmdb']
                date = precision(watched_date(item['watched_at'], 'MDBList'))
                if fresh.get(item_id, datetime.min.replace(tzinfo=timezone.utc)) < date:
                    remaining.append(item)
                    pending[kind][item_id] = {'last_watched_at': date}
            failed += len(remaining)
            line = f'{kind} : {len(items)-len(remaining)}/{len(items)} ajouts confirmés ; {len(remaining)} non confirmés.'
            out.append('- ' + line)
            print(line, flush=True)
        # Keep the new point AND every unconfirmed watch together, privately.
        # If any read/write interrupted above, this is never reached; retry
        # from the previous successful checkpoint.
        if persist is not None:
            persist(next_since, pending)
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
    synchronize(mdb, trakt, username, args.apply, checkpoint, persist, args.full)


if __name__ == '__main__':
    try:
        main()
    except SyncError as exc:
        print(f'ERREUR : {exc}', file=sys.stderr)
        sys.exit(1)
    except Exception:
        print('ERREUR : réponse inattendue ; arrêt sans afficher de données privées.', file=sys.stderr)
        sys.exit(1)
