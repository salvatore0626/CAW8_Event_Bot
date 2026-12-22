"""Livery schema, one-time seed import, requests, and artwork reconciliation."""
from __future__ import annotations
import json
import re
import time
import os
import tempfile
import threading
import logging
from pathlib import Path
from database import get_connection
from services.display_name_service import prune_display_name
from services.livery_priority_service import score_livery_changes

EMOJI_PATH = Path(__file__).resolve().parents[1] / 'data/livery/squadron_emojis.json'
_EMOJI_LOCK = threading.RLock()
log = logging.getLogger(__name__)

STATUSES = ('unassigned', 'needs_updated', 'in_progress', 'current')
CREW_COLUMNS = {'pilot_discord_id': 'pilot', 'second_crew_discord_id': 'ewo'}


def dumps(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def member_snapshot(conn, discord_id):
    row = conn.execute('SELECT rank, display_name, discord_username FROM users WHERE discord_id=?', (discord_id,)).fetchone()
    if row is None:
        raise ValueError(f'Member {discord_id} is missing from users.')
    display = row['display_name'] or row['discord_username'] or discord_id
    callsigns = re.findall(r'"([^"\n]*)"|“([^”\n]*)”|\'([^\'\n]*)\'|‘([^’\n]*)’', display)
    awards = {r['award_type']: r['n'] for r in conn.execute(
        "SELECT award_type, COUNT(*) AS n FROM player_awards WHERE discord_id=? AND status='active' GROUP BY award_type", (discord_id,))}
    return dict(rank=row['rank'], display_name=display, name=prune_display_name(display),
                callsign=' / '.join(next(x for x in match if x) for match in callsigns if any(match)), awards=awards)


def current_snapshot(conn, record):
    return {str(did): member_snapshot(conn, str(did)) for did in
            (record['pilot_discord_id'], record['second_crew_discord_id']) if did}


def saved_snapshot(conn, record, timestamp):
    return dumps({**current_snapshot(conn, record), '_saved_at': timestamp, '_modex': record['modex']})


def _initialize(seed_path=None):
    """Import once in an atomic transaction. Never replace existing registry rows."""
    path = Path(seed_path) if seed_path else Path(__file__).resolve().parents[1] / 'data/livery_seed.json'
    seed = json.loads(path.read_text(encoding='utf-8'))
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        existed = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='livery_registry'").fetchone()
        conn.execute('''CREATE TABLE IF NOT EXISTS livery_squadrons (
            id INTEGER PRIMARY KEY AUTOINCREMENT, designation TEXT NOT NULL UNIQUE,
            name TEXT, active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), notes TEXT,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS livery_registry (
            id INTEGER PRIMARY KEY AUTOINCREMENT, squadron_id INTEGER NOT NULL REFERENCES livery_squadrons(id),
            airframe TEXT NOT NULL, multi_crew INTEGER NOT NULL DEFAULT 0 CHECK(multi_crew IN (0,1)),
            modex TEXT NOT NULL, bureau_number TEXT,
            pilot_discord_id TEXT REFERENCES users(discord_id), second_crew_discord_id TEXT REFERENCES users(discord_id),
            crew_chief TEXT, origin TEXT,
            status TEXT NOT NULL CHECK(status IN ('unassigned','needs_updated','in_progress','current')),
            assigned_artist_id TEXT, admin_notes TEXT, livery_notes TEXT, artwork_snapshot TEXT NOT NULL DEFAULT '{}',
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, last_completed_at INTEGER,
            UNIQUE(squadron_id, airframe, modex))''')
        if 'livery_notes' not in {r['name'] for r in conn.execute('PRAGMA table_info(livery_registry)')}:
            conn.execute('ALTER TABLE livery_registry ADD COLUMN livery_notes TEXT')
        conn.execute('''CREATE TABLE IF NOT EXISTS livery_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, request_type TEXT NOT NULL CHECK(request_type IN ('new','update')),
            source TEXT NOT NULL DEFAULT 'member' CHECK(source IN ('member','automatic')),
            requested_by_id TEXT NOT NULL, livery_id INTEGER REFERENCES livery_registry(id),
            squadron_id INTEGER REFERENCES livery_squadrons(id), airframe TEXT, second_crew_discord_id TEXT,
            crew_chief TEXT, origin TEXT, notes TEXT NOT NULL DEFAULT '', reasons_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','in_progress','completed','rejected','cancelled')),
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, completed_at INTEGER, completed_by_id TEXT)''')
        if 'changes_json' not in {r['name'] for r in conn.execute('PRAGMA table_info(livery_requests)')}:
            conn.execute("ALTER TABLE livery_requests ADD COLUMN changes_json TEXT NOT NULL DEFAULT '{}'")
        conn.execute('CREATE INDEX IF NOT EXISTS livery_pilot_idx ON livery_registry(pilot_discord_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS livery_second_crew_idx ON livery_registry(second_crew_discord_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS livery_request_idx ON livery_requests(livery_id,status)')
        if existed:
            return
        ts = int(time.time())
        for item in seed:
            if item['squadron'] == 'VFC-111':
                continue
            conn.execute('INSERT OR IGNORE INTO livery_squadrons(designation,created_at,updated_at) VALUES(?,?,?)', (item['squadron'],ts,ts))
            squad_id = conn.execute('SELECT id FROM livery_squadrons WHERE designation=?',(item['squadron'],)).fetchone()['id']
            occupied = bool(item.get('pilot_discord_id') or item.get('second_crew_discord_id'))
            snapshot = current_snapshot(conn, item)
            conn.execute('''INSERT INTO livery_registry(squadron_id,airframe,multi_crew,modex,bureau_number,
                pilot_discord_id,second_crew_discord_id,crew_chief,origin,status,artwork_snapshot,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (squad_id,item['airframe'],item['multi_crew'],item['modex'],item['bureau_number'],
                 item['pilot_discord_id'],item['second_crew_discord_id'],item['crew_chief'],item['origin'],
                 'current' if occupied else 'unassigned',dumps({**snapshot, '_saved_at': ts, '_modex': str(item['modex'])}) if occupied else '{}',ts,ts))


def initialize(seed_path=None):
    _initialize(seed_path)
    with get_connection() as conn:
        # Numeric identifiers such as 001 and 1 denote the same MODEX slot.
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS livery_squadron_modex_unique ON livery_registry(squadron_id, CAST(modex AS INTEGER))")
    try:
        ensure_squadron_emojis()
    except (ValueError,OSError):
        log.exception('Could not update squadron emoji settings; existing JSON was preserved.')


def scan_for_updates():
    """Explicit admin scan. Preserve completed artwork baselines; initialize missing ones."""
    ts = int(time.time())
    counts=dict(scanned=0,initialized=0,flagged=0)
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        for row in conn.execute("SELECT * FROM livery_registry WHERE pilot_discord_id IS NOT NULL OR second_crew_discord_id IS NOT NULL").fetchall():
            counts['scanned']+=1
            baseline=json.loads(row['artwork_snapshot'] or '{}')
            if not baseline or not any(not key.startswith('_') for key in baseline):
                conn.execute('UPDATE livery_registry SET artwork_snapshot=?,updated_at=? WHERE id=?',
                             (saved_snapshot(conn,row,ts),ts,row['id']))
                counts['initialized']+=1
                continue
            score = score_livery_changes(baseline, current_snapshot(conn,row),
                                          previous_modex=baseline.get('_modex'), current_modex=row['modex'],
                                          crew_roles={str(row[column]): role for column, role in CREW_COLUMNS.items()
                                                      if row[column]})
            reasons = score['reasons']
            existing = conn.execute("SELECT id FROM livery_requests WHERE livery_id=? AND source='automatic' AND status IN ('pending','in_progress')",(row['id'],)).fetchone()
            if reasons:
                counts['flagged']+=1
                notes = '\n'.join(
                    (f"{r['member_id']}: " if r['member_id'] else '') + f"{r['detail']} (+{r['points']})"
                    for r in reasons
                )
                if existing:
                    conn.execute('UPDATE livery_requests SET notes=?,reasons_json=?,updated_at=? WHERE id=?',(notes,dumps(reasons),ts,existing['id']))
                else:
                    conn.execute('''INSERT INTO livery_requests(request_type,source,requested_by_id,livery_id,notes,reasons_json,created_at,updated_at)
                        VALUES('update','automatic',?,?,?,?,?,?)''',(row['pilot_discord_id'] or row['second_crew_discord_id'],row['id'],notes,dumps(reasons),ts,ts))
                if row['status']=='current':
                    conn.execute("UPDATE livery_registry SET status='needs_updated',updated_at=? WHERE id=?",(ts,row['id']))
            elif existing:
                # A reverted change needs no artwork work; retain its history.
                conn.execute("UPDATE livery_requests SET status='cancelled',updated_at=? WHERE id=?",(ts,existing['id']))
            if not reasons and row['status']=='needs_updated':
                pending = conn.execute("SELECT 1 FROM livery_requests WHERE livery_id=? AND status IN ('pending','in_progress')",(row['id'],)).fetchone()
                if not pending:
                    conn.execute("UPDATE livery_registry SET status='current',updated_at=? WHERE id=?",(ts,row['id']))

    return counts


def record_score_reasons(conn, livery_id):
    # Reading a panel must not perform a fresh scan or change its priority.
    requests = conn.execute("""SELECT reasons_json FROM livery_requests
        WHERE livery_id=? AND source='automatic' AND status IN ('pending','in_progress') ORDER BY id""",
        (livery_id,))
    return [reason for request in requests for reason in json.loads(request['reasons_json'])]


def personal_liveries(discord_id):
    with get_connection() as conn:
        rows=[dict(r) for r in conn.execute("""SELECT l.*,s.designation,s.active,
            COALESCE(NULLIF(crew.display_name,''),NULLIF(crew.discord_username,''),l.second_crew_discord_id) AS second_name,
            EXISTS(SELECT 1 FROM livery_requests r WHERE r.livery_id=l.id AND r.source='member'
                   AND r.status IN ('pending','in_progress')) AS pending_request
            FROM livery_registry l JOIN livery_squadrons s ON s.id=l.squadron_id
            LEFT JOIN users crew ON crew.discord_id=l.second_crew_discord_id
            WHERE l.pilot_discord_id=? OR l.second_crew_discord_id=?
            ORDER BY s.designation,l.airframe,CAST(l.modex AS INTEGER),l.id""",(str(discord_id),str(discord_id)))]
        for row in rows:
            row['pending_updates'] = pending_livery_updates(conn, row['id'])
            row['new_artwork'] = conn.execute("""SELECT 1 FROM livery_requests
                WHERE livery_id=? AND request_type='new' AND status IN ('pending','in_progress')""",
                (row['id'],)).fetchone() is not None
        # Show new requests before allocation, too, without pretending a slot exists.
        for r in conn.execute("""SELECT r.*,s.designation,s.active FROM livery_requests r
            JOIN livery_squadrons s ON s.id=r.squadron_id
            WHERE r.request_type='new' AND r.livery_id IS NULL AND r.status IN ('pending','in_progress')
              AND (r.requested_by_id=? OR r.second_crew_discord_id=?) ORDER BY r.created_at,r.id""",(str(discord_id),str(discord_id))):
            rows.append(dict(id=None,request_id=r['id'],designation=r['designation'],airframe=r['airframe'],
                             modex='Pending',status='pending',pending_request=1,active=r['active'],
                             new_artwork=True, pending_updates=[]))
        return rows


def pending_livery_updates(conn, livery_id):
    updates = []
    for request in conn.execute("""SELECT * FROM livery_requests WHERE livery_id=?
        AND request_type='update' AND source='member' AND status IN ('pending','in_progress')
        ORDER BY created_at,id""", (livery_id,)):
        changes = json.loads(request['changes_json'])
        fields = []
        for key, label in (('second_crew_discord_id', 'EWO/WSO/Gunner'), ('crew_chief', 'Chief'), ('origin', 'City, State')):
            if key in changes:
                value = changes[key]
                if key == 'second_crew_discord_id' and value:
                    value = display_name(conn, value)
                fields.append((label, value or 'Not set'))
        updates.append(dict(id=request['id'], fields=fields, notes=request['notes']))
    return updates


def request_options():
    with get_connection() as conn:
        return [dict(r) for r in conn.execute('''SELECT DISTINCT s.id,s.designation,l.airframe,l.multi_crew
            FROM livery_squadrons s JOIN livery_registry l ON l.squadron_id=s.id
            WHERE s.active=1 ORDER BY s.designation,l.airframe,l.multi_crew''')]


def create_request(requester, *, livery_id=None, squadron_id=None, airframe=None,
                   second_crew_id=None, crew_chief=None, origin=None, notes='', changes=None):
    ts = int(time.time())
    requester = str(requester)
    changes=dict(changes or {})
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        if livery_id is not None:
            row = conn.execute('SELECT * FROM livery_registry WHERE id=?',(livery_id,)).fetchone()
            if not row or requester not in (row['pilot_discord_id'],row['second_crew_discord_id']):
                raise ValueError('You can request updates only for your own liveries.')
            if not row['multi_crew']:
                changes.pop('second_crew_discord_id',None)
            if set(changes)-{'second_crew_discord_id','crew_chief','origin'}:
                raise ValueError('Unsupported update field.')
            changes={key:(str(value).strip() or None) if value is not None else None for key,value in changes.items()}
            changes={key:value for key,value in changes.items() if value!=row[key]}
            if 'second_crew_discord_id' in changes:
                validate_second_crew(conn,row,changes['second_crew_discord_id'])
            if not notes.strip() and not changes:
                raise ValueError('Describe the update or change one of the fields.')
            kind='update'
            squadron_id=row['squadron_id'];airframe=row['airframe']
        else:
            squad = conn.execute('SELECT active FROM livery_squadrons WHERE id=?',(squadron_id,)).fetchone()
            if not squad or not squad['active']:
                raise ValueError('That squadron is no longer accepting requests.')
            variants=conn.execute('SELECT multi_crew FROM livery_registry WHERE squadron_id=? AND airframe=?',(squadron_id,airframe)).fetchall()
            if not variants:
                raise ValueError('Select an available squadron/airframe combination.')
            if not any(r['multi_crew'] for r in variants):
                second_crew_id=None
            if second_crew_id and str(second_crew_id)==requester:
                raise ValueError('WSO/Gunner must be another member.')
            if not str(crew_chief or '').strip():
                raise ValueError('Crew chief text is required.')
            kind='new'
            if conn.execute('''SELECT 1 FROM livery_registry WHERE squadron_id=? AND airframe=?
                AND (pilot_discord_id=? OR second_crew_discord_id=?)''',(squadron_id,airframe,requester,requester)).fetchone():
                raise ValueError('You already have a livery for this squadron and airframe.')
        if conn.execute('''SELECT 1 FROM livery_requests WHERE requested_by_id=? AND request_type=?
            AND squadron_id=? AND airframe=? AND livery_id IS ? AND status IN ('pending','in_progress') AND source='member' ''',
            (requester,kind,squadron_id,airframe,livery_id)).fetchone():
            raise ValueError('You already have an open request here. Contact an artist to amend it.')
        cur=conn.execute('''INSERT INTO livery_requests(request_type,requested_by_id,livery_id,squadron_id,airframe,
            second_crew_discord_id,crew_chief,origin,notes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            (kind,requester,livery_id,squadron_id,airframe,str(second_crew_id) if second_crew_id else None,crew_chief,origin,notes.strip(),ts,ts))
        conn.execute('UPDATE livery_requests SET changes_json=? WHERE id=?',(dumps(changes),cur.lastrowid))
        if livery_id:
            conn.execute("UPDATE livery_registry SET status=CASE WHEN status='in_progress' THEN status ELSE 'needs_updated' END,updated_at=? WHERE id=?",(ts,livery_id))
        return cur.lastrowid


def admin_requests():
    with get_connection() as conn:
        rows=[dict(r) for r in conn.execute('''SELECT r.*,s.designation,l.modex,l.status AS livery_status,
            l.artwork_snapshot,l.pilot_discord_id,l.second_crew_discord_id AS existing_second_crew,
            COALESCE(u.display_name,u.discord_username,r.requested_by_id) AS requester_name
            FROM livery_requests r LEFT JOIN livery_squadrons s ON s.id=r.squadron_id
            LEFT JOIN livery_registry l ON l.id=r.livery_id LEFT JOIN users u ON u.discord_id=r.requested_by_id
            WHERE r.status IN ('pending','in_progress')''')]
        for row in rows:
            livery = conn.execute('SELECT * FROM livery_registry WHERE id=?',(row['livery_id'],)).fetchone() if row['livery_id'] else None
            pilot_id = livery['pilot_discord_id'] if livery else row['requested_by_id']
            row['display_name'] = display_name(conn, pilot_id)
            second_id = livery['second_crew_discord_id'] if livery else row['second_crew_discord_id']
            row['ewo_display_name'] = display_name(conn, second_id) if second_id else 'None'
            row['bureau_number'] = livery['bureau_number'] if livery else None
            row['pending_updates'] = pending_livery_updates(conn, row['livery_id']) if livery else []
            row['new_artwork'] = row['request_type'] == 'new' or bool(livery and conn.execute(
                """SELECT 1 FROM livery_requests WHERE livery_id=? AND request_type='new'
                AND status IN ('pending','in_progress')""", (row['livery_id'],)).fetchone())
            row['filter_squadron_id'] = livery['squadron_id'] if livery else row['squadron_id']
            proposed=json.loads(row['changes_json'])
            if livery:
                row['crew_chief'] = livery['crew_chief']
                row['origin'] = livery['origin']
                row['airframe'] = livery['airframe']
                row['designation'] = conn.execute('SELECT designation FROM livery_squadrons WHERE id=?',(livery['squadron_id'],)).fetchone()[0]
                if 'crew_chief' in proposed:row['crew_chief']=proposed['crew_chief']
                if 'origin' in proposed:row['origin']=proposed['origin']
                if 'second_crew_discord_id' in proposed:
                    row['ewo_display_name']=display_name(conn,proposed['second_crew_discord_id']) if proposed['second_crew_discord_id'] else 'None'
                if proposed:
                    summaries=[]
                    for key,value in proposed.items():
                        old=display_name(conn,livery[key]) if key=='second_crew_discord_id' and livery[key] else livery[key]
                        new=display_name(conn,value) if key=='second_crew_discord_id' and value else value
                        summaries.append(f"{key}: {old or 'None'} -> {new or 'None'}")
                    row['notes']='\n'.join(summaries)+('\n'+row['notes'] if row['notes'] else '')
            awards = {r['award_type']: r['n'] for r in conn.execute(
                "SELECT award_type,COUNT(*) AS n FROM player_awards WHERE discord_id=? AND status='active' GROUP BY award_type",(pilot_id,))}
            row['safety_s_total'] = awards.get('SAFETY_S',0)
            row['golden_wrench_total'] = awards.get('GOLDEN_WRENCH',0)
            # Same completed Normal-op attendance definition used by /lookup.
            row['attends'] = conn.execute("""SELECT COUNT(DISTINCT oe.event_id) FROM attendance a
                JOIN op_events oe ON oe.event_id=a.scheduled_op_id
                JOIN op_templates ot ON ot.id=oe.op_template_id
                WHERE a.discord_id=? AND LOWER(oe.status)='complete' AND LOWER(ot.type)='normal'
                  AND a.status IN ('submitted','complete')""",(pilot_id,)).fetchone()[0]
            if row['request_type']=='new':
                reasons = score_livery_changes({}, {}, new_livery=True)['reasons']
            else:
                reasons = record_score_reasons(conn, row['livery_id'])
            row['score'] = sum(int(reason['points']) for reason in reasons)
            row['point_breakdown'] = [
                dict(reason, member_name=display_name(conn, reason['member_id']) if reason.get('member_id') else None)
                for reason in reasons
            ]
            # Token covers the precise artwork and requests shown to the artist.
            row['completion_token']=completion_token(conn,row['livery_id']) if row['livery_id'] else None
        return sorted(rows,key=lambda r:(-r['score'],r['created_at'],r['id']))


def completion_token(conn,livery_id):
    row=conn.execute('SELECT * FROM livery_registry WHERE id=?',(livery_id,)).fetchone()
    requests=[tuple(r) for r in conn.execute("SELECT id,notes,reasons_json,changes_json FROM livery_requests WHERE livery_id=? AND status IN ('pending','in_progress') ORDER BY id",(livery_id,))]
    return dumps(dict(snapshot=current_snapshot(conn,row),requests=requests,assignment={k:row[k] for k in ('squadron_id','airframe','modex','bureau_number','pilot_discord_id','second_crew_discord_id','crew_chief','origin')}))


def start_request(request_id,artist):
    with get_connection() as conn:
        row=conn.execute("SELECT * FROM livery_requests WHERE id=? AND status IN ('pending','in_progress')",(request_id,)).fetchone()
        if not row:raise ValueError('This request is no longer open.')
        ts=int(time.time())
        conn.execute("UPDATE livery_requests SET status='in_progress',updated_at=? WHERE id=?",(ts,request_id))
        if row['livery_id']:
            conn.execute("UPDATE livery_registry SET status='in_progress',assigned_artist_id=?,updated_at=? WHERE id=?",(str(artist),ts,row['livery_id']))


def mark_current(request_id,artist,expected_token):
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        request=conn.execute("SELECT * FROM livery_requests WHERE id=? AND status IN ('pending','in_progress')",(request_id,)).fetchone()
        if not request or not request['livery_id']:
            raise ValueError('New requests need allocation first. Allocation tools are a later step.')
        lid=request['livery_id']
        if expected_token != completion_token(conn,lid):
            raise ValueError('Member details or requests changed. Refresh and review them before marking current.')
        row=conn.execute('SELECT * FROM livery_registry WHERE id=?',(lid,)).fetchone()
        changes=json.loads(request['changes_json'])
        if 'second_crew_discord_id' in changes:
            validate_second_crew(conn,row,changes['second_crew_discord_id'])
        for key,value in changes.items():
            if key not in {'second_crew_discord_id','crew_chief','origin'}:raise ValueError('Unsupported update field.')
            conn.execute(f'UPDATE livery_registry SET {key}=? WHERE id=?',(value,lid))
        row=conn.execute('SELECT * FROM livery_registry WHERE id=?',(lid,)).fetchone()
        ts=int(time.time())
        # Confirming completed artwork refreshes this slot's full baseline and
        # resolves its scan findings. Other member requests remain independently open.
        conn.execute("UPDATE livery_requests SET status='completed',completed_at=?,completed_by_id=?,updated_at=? WHERE livery_id=? AND source='automatic' AND status IN ('pending','in_progress')",(ts,str(artist),ts,lid))
        others=conn.execute("SELECT id FROM livery_requests WHERE livery_id=? AND id<>? AND status IN ('pending','in_progress')",(lid,request_id)).fetchall()
        snapshot=saved_snapshot(conn,row,ts)
        conn.execute("UPDATE livery_registry SET status=?,artwork_snapshot=?,last_completed_at=?,updated_at=?,assigned_artist_id=NULL WHERE id=?",
                     ('needs_updated' if others else 'current',snapshot,ts,ts,lid))
        conn.execute("UPDATE livery_requests SET status='completed',completed_at=?,completed_by_id=?,updated_at=? WHERE id=?",(ts,str(artist),ts,request_id))


def display_name(conn, discord_id):
    row = conn.execute('SELECT display_name,discord_username FROM users WHERE discord_id=?',(discord_id,)).fetchone()
    return (row['display_name'] or row['discord_username'] or str(discord_id)) if row else str(discord_id or 'None')


def format_ranges(values):
    numbers=sorted({int(v) for v in values})
    if not numbers:return 'No slots'
    chunks=[];start=last=numbers[0]
    for value in numbers[1:]:
        if value==last+1:last=value;continue
        chunks.append(str(start) if start==last else f'{start}-{last}')
        start=last=value
    chunks.append(str(start) if start==last else f'{start}-{last}')
    return ', '.join(chunks)


def squadron_summary(squadron_id):
    with get_connection() as conn:
        conn.execute('BEGIN')
        slots = conn.execute('SELECT * FROM livery_registry WHERE squadron_id=?', (squadron_id,)).fetchall()
        members = conn.execute("""SELECT DISTINCT u.discord_id, u.status
            FROM users u JOIN livery_registry l
              ON u.discord_id=l.pilot_discord_id OR u.discord_id=l.second_crew_discord_id
            WHERE l.squadron_id=?""", (squadron_id,)).fetchall()
        # An allocated request belongs to its actual destination squadron.
        requests = conn.execute("""SELECT r.request_type,r.livery_id
            FROM livery_requests r LEFT JOIN livery_registry l ON l.id=r.livery_id
            WHERE COALESCE(l.squadron_id,r.squadron_id)=? AND r.status IN ('pending','in_progress')""",
            (squadron_id,)).fetchall()
        new_slots = {r['livery_id'] for r in requests if r['request_type'] == 'new'}
        update_slots = {r['livery_id'] for r in requests
                        if r['request_type'] == 'update' and r['livery_id'] is not None}
        update_slots.update(row['id'] for row in slots if row['status'] in {'needs_updated', 'in_progress'})
        return dict(
            available=sum(row['status'] == 'unassigned' and not (row['pilot_discord_id'] or row['second_crew_discord_id'])
                          for row in slots),
            total=len(slots),
            active=sum(str(row['status']).casefold() == 'active' for row in members),
            retired=sum(str(row['status']).casefold() == 'retired' for row in members),
            updates=len(update_slots - new_slots),
            new=sum(row['request_type'] == 'new' for row in requests),
        )


def squadrons():
    with get_connection() as conn:
        squads=conn.execute('SELECT * FROM livery_squadrons ORDER BY designation').fetchall()
        result=[]
        for squad in squads:
            groups={}
            for row in conn.execute('SELECT airframe,modex FROM livery_registry WHERE squadron_id=? ORDER BY airframe,CAST(modex AS INTEGER)',(squad['id'],)):
                groups.setdefault(row['airframe'],[]).append(row['modex'])
            for airframe,values in groups.items() or [('Not configured',[])]:
                result.append(dict(squad,airframe=airframe,modex_range=format_ranges(values)))
        return result


def configured_airframes():
    import config
    return list(dict.fromkeys(str(row['name'] if isinstance(row,dict) else row[0] if isinstance(row,(tuple,list)) else row)
                             for row in config.AIRCRAFT_OPTIONS))


def parse_modex_range(value):
    match=re.fullmatch(r'\s*(\d{1,5})\s*(?:-\s*(\d{1,5}))?\s*',str(value))
    if not match:raise ValueError('Use a numeric MODEX range such as 100-199, or one number.')
    first=int(match[1]);last=int(match[2] or match[1])
    if last<first or last-first+1>1000:raise ValueError('Range must be ascending and contain at most 1,000 slots.')
    return list(range(first,last+1))


def save_squadron(designation,modex_range,airframe,multi_crew,notes):
    designation=designation.strip().upper()
    if not designation or len(designation)>40:raise ValueError('Squadron designation must be 1–40 characters.')
    if airframe not in configured_airframes():raise ValueError('Choose an airframe from config.py.')
    if multi_crew not in (0,1):raise ValueError('Choose Yes or No for multi-crew.')
    numbers=parse_modex_range(modex_range);ts=int(time.time())
    load_squadron_emojis()  # Validate before creating slots; never overwrite malformed settings.
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        squad=conn.execute('SELECT id FROM livery_squadrons WHERE designation=?',(designation,)).fetchone()
        if squad:
            squad_id=squad['id']
            used={int(r['modex']) for r in conn.execute('SELECT modex FROM livery_registry WHERE squadron_id=?',(squad_id,))}
            collision=used.intersection(numbers)
            if collision:raise ValueError(f"MODEX {min(collision)} already exists in {designation}. Airframe ranges cannot overlap.")
        else:
            squad_id=conn.execute('INSERT INTO livery_squadrons(designation,notes,created_at,updated_at) VALUES(?,?,?,?)',
                                  (designation,notes,ts,ts)).lastrowid
        for number in numbers:
            conn.execute("""INSERT INTO livery_registry(squadron_id,airframe,multi_crew,modex,status,admin_notes,created_at,updated_at)
                VALUES(?,?,?,?,'unassigned',?,?,?)""",(squad_id,airframe,multi_crew,str(number),notes,ts,ts))
        conn.execute('UPDATE livery_squadrons SET updated_at=? WHERE id=?',(ts,squad_id))
    ensure_squadron_emojis([designation])


def assignment_options(request_id):
    with get_connection() as conn:
        request=conn.execute("SELECT * FROM livery_requests WHERE id=? AND status IN ('pending','in_progress')",(request_id,)).fetchone()
        if not request or request['livery_id']:raise ValueError('This request is already assigned or no longer open.')
        rows=[dict(r) for r in conn.execute("""SELECT s.id,s.designation,s.active,l.airframe,
            MAX(l.multi_crew) AS multi_crew,
            SUM(CASE WHEN l.status='unassigned' AND l.pilot_discord_id IS NULL AND l.second_crew_discord_id IS NULL THEN 1 ELSE 0 END) AS free_count
            FROM livery_squadrons s JOIN livery_registry l ON l.squadron_id=s.id
            WHERE s.active=1 OR s.id=? GROUP BY s.id,l.airframe ORDER BY s.designation,l.airframe""",(request['squadron_id'],))]
        for row in rows:
            row['requested']=row['id']==request['squadron_id'] and row['airframe']==request['airframe']
        return sorted(rows,key=lambda r:(not r['requested'],r['free_count']==0,r['designation'],r['airframe']))


class NoFreeLiverySlot(ValueError):
    pass


def open_assignment_request(conn, request_id, squadron_id):
    request = conn.execute("""SELECT * FROM livery_requests WHERE id=? AND request_type='new'
        AND livery_id IS NULL AND status IN ('pending','in_progress')""", (request_id,)).fetchone()
    if not request:
        raise ValueError('This request is already assigned or no longer available.')
    squad = conn.execute('SELECT active FROM livery_squadrons WHERE id=?', (squadron_id,)).fetchone()
    if not squad or not squad['active']:
        raise ValueError('That squadron is inactive.')
    return request


def first_free_slot(conn, squadron_id, airframe):
    return conn.execute("""SELECT * FROM livery_registry WHERE squadron_id=? AND airframe=? AND status='unassigned'
        AND pilot_discord_id IS NULL AND second_crew_discord_id IS NULL
        ORDER BY CAST(modex AS INTEGER),id LIMIT 1""", (squadron_id, airframe)).fetchone()


def assign_request(request_id, squadron_id, airframe, artist):
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        request = open_assignment_request(conn, request_id, squadron_id)
        slot = first_free_slot(conn, squadron_id, airframe)
        if not slot:
            raise NoFreeLiverySlot('No free slots remain in this squadron and airframe.')
        allocate_request(conn, request, slot, artist)
        return dict(slot)


def replacement_crew(conn, slot):
    crew = []
    for role, member_id in (('Pilot', slot['pilot_discord_id']), ('WSO/Gunner', slot['second_crew_discord_id'])):
        if member_id:
            last_op = conn.execute("""SELECT MAX(oe.scheduled_at) FROM attendance a
                JOIN op_events oe ON oe.event_id=a.scheduled_op_id
                WHERE a.discord_id=? AND a.status IN ('submitted','complete') AND oe.status='Complete'""",
                (member_id,)).fetchone()[0]
            crew.append(dict(role=role, name=display_name(conn, member_id), last_op=last_op))
    return crew


def replacement_candidates(request_id, squadron_id, airframe):
    with get_connection() as conn:
        conn.execute('BEGIN')
        request = open_assignment_request(conn, request_id, squadron_id)
        slots = conn.execute("""SELECT * FROM livery_registry WHERE squadron_id=? AND airframe=?
            AND (pilot_discord_id IS NOT NULL OR second_crew_discord_id IS NOT NULL)""",
            (squadron_id, airframe)).fetchall()
        candidates = []
        for slot in slots:
            crew = replacement_crew(conn, slot)
            last_op = max((member['last_op'] for member in crew if member['last_op'] is not None), default=None)
            candidates.append(dict(id=slot['id'], modex=slot['modex'], crew=crew, last_op=last_op,
                                   token=clear_token(conn, slot['id'])))
        return display_name(conn, request['requested_by_id']), sorted(
            candidates, key=lambda row: (row['last_op'] is not None, row['last_op'] or 0, int(row['modex'])))


def replace_assignment(request_id, squadron_id, airframe, candidate, artist):
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        request = open_assignment_request(conn, request_id, squadron_id)
        if first_free_slot(conn, squadron_id, airframe):
            raise ValueError('A slot is now free. Go back and assign the request again.')
        slot = conn.execute("""SELECT * FROM livery_registry WHERE id=? AND squadron_id=? AND airframe=?
            AND (pilot_discord_id IS NOT NULL OR second_crew_discord_id IS NOT NULL)""",
            (candidate['id'], squadron_id, airframe)).fetchone()
        if not slot or candidate['token'] != clear_token(conn, slot['id']) or candidate['crew'] != replacement_crew(conn, slot):
            raise ValueError('The assignment, attendance, or open requests changed. Go back and review the slot again.')
        removed_requests = vacate_slot(conn, slot['id'], int(time.time()))
        allocate_request(conn, request, slot, artist)
        assigned = dict(conn.execute('SELECT * FROM livery_registry WHERE id=?', (slot['id'],)).fetchone())
        log_assignment_change(conn, 'livery_slot_replaced', slot['pilot_discord_id'] or slot['second_crew_discord_id'],
                              artist, [slot], [assigned],
                              'Replaced to assign a new livery request in a full squadron and airframe',
                              cancelled_requests=removed_requests)
        return assigned


def allocate_request(conn, request, slot, artist):
    second_crew_id = request['second_crew_discord_id'] if slot['multi_crew'] else None
    pilot_id = request['requested_by_id']
    if pilot_id == second_crew_id:
        raise ValueError('Pilot and second crew must be different members.')
    for member_id in filter(None, (pilot_id, second_crew_id)):
        if not conn.execute('SELECT 1 FROM users WHERE discord_id=?', (member_id,)).fetchone():
            raise ValueError(f'Member {member_id} is not in the users table yet. Have them use a bot command or wait for member sync.')
        if conn.execute("""SELECT 1 FROM livery_registry WHERE squadron_id=? AND airframe=?
            AND (pilot_discord_id=? OR second_crew_discord_id=?)""",
            (slot['squadron_id'], slot['airframe'], member_id, member_id)).fetchone():
            raise ValueError('A crew member already has a livery for this squadron and airframe.')
    ts = int(time.time())
    snapshot = saved_snapshot(conn, dict(slot, pilot_discord_id=pilot_id, second_crew_discord_id=second_crew_id), ts)
    conn.execute("""UPDATE livery_registry SET pilot_discord_id=?,second_crew_discord_id=?,crew_chief=?,origin=?,
        status='in_progress',assigned_artist_id=?,artwork_snapshot=?,updated_at=? WHERE id=?""",
        (pilot_id, second_crew_id, request['crew_chief'], request['origin'], str(artist), snapshot, ts, slot['id']))
    conn.execute("UPDATE livery_requests SET livery_id=?,status='in_progress',updated_at=? WHERE id=?",
                 (slot['id'], ts, request['id']))


def assign_slot(livery_id, pilot_id, artist):
    """Allocate a specific free slot, reusing an existing matching request."""
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        slot = conn.execute("""SELECT l.*,s.active FROM livery_registry l
            JOIN livery_squadrons s ON s.id=l.squadron_id WHERE l.id=?""", (livery_id,)).fetchone()
        if not slot or slot['status'] != 'unassigned' or slot['pilot_discord_id'] or slot['second_crew_discord_id']:
            raise ValueError('This MODEX slot is no longer free.')
        if not slot['active']:
            raise ValueError('That squadron is inactive.')
        request = conn.execute("""SELECT * FROM livery_requests
            WHERE requested_by_id=? AND squadron_id=? AND airframe=? AND request_type='new'
            AND livery_id IS NULL AND status IN ('pending','in_progress')
            ORDER BY id LIMIT 1""", (str(pilot_id), slot['squadron_id'], slot['airframe'])).fetchone()
        if not request:
            ts = int(time.time())
            request_id = conn.execute("""INSERT INTO livery_requests
                (request_type,requested_by_id,squadron_id,airframe,notes,created_at,updated_at)
                VALUES ('new',?,?,?,'Assigned manually from the squadron inspector.',?,?)""",
                (str(pilot_id), slot['squadron_id'], slot['airframe'], ts, ts)).lastrowid
            request = conn.execute('SELECT * FROM livery_requests WHERE id=?', (request_id,)).fetchone()
        allocate_request(conn, request, slot, artist)
        assigned = dict(conn.execute('SELECT * FROM livery_registry WHERE id=?', (livery_id,)).fetchone())
        log_assignment_change(conn, 'livery_slot_assigned', pilot_id, artist, [slot], [assigned],
                              'Assigned from squadron inspector')
        return assigned


def move_preview(livery_id, modex):
    if not re.fullmatch(r'[0-9]{1,5}', modex.strip()):
        raise ValueError('Enter the destination MODEX number.')
    with get_connection() as conn:
        conn.execute('BEGIN')
        source = conn.execute('SELECT * FROM livery_registry WHERE id=?', (livery_id,)).fetchone()
        if not source or not (source['pilot_discord_id'] or source['second_crew_discord_id']):
            raise ValueError('The selected slot is no longer assigned.')
        target = conn.execute("""SELECT * FROM livery_registry
            WHERE squadron_id=? AND airframe=? AND CAST(modex AS INTEGER)=?""",
            (source['squadron_id'], source['airframe'], int(modex))).fetchone()
        if not target or target['multi_crew'] != source['multi_crew']:
            raise ValueError('Select a MODEX in the same squadron and airframe with the same crew configuration.')
        if target['id'] == source['id']:
            raise ValueError('Choose a different MODEX.')
        return [
            dict(row, move_token=clear_token(conn, row['id']),
                 crew_names=' / '.join(display_name(conn, row[key])
                                       for key in ('pilot_discord_id', 'second_crew_discord_id') if row[key]))
            for row in (source, target)
        ]


def move_slot(source_id, target_id, artist, source_token, target_token):
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        if source_id == target_id or clear_token(conn, source_id) != source_token or clear_token(conn, target_id) != target_token:
            raise ValueError('The assignment or requests changed. Go back and review both slots again.')
        source, target = [conn.execute('SELECT * FROM livery_registry WHERE id=?', (slot_id,)).fetchone()
                          for slot_id in (source_id, target_id)]
        if (source['squadron_id'], source['airframe'], source['multi_crew']) != (target['squadron_id'], target['airframe'], target['multi_crew']):
            raise ValueError('The two slots are not compatible.')
        if not (source['pilot_discord_id'] or source['second_crew_discord_id']):
            raise ValueError('The selected slot is no longer assigned.')
        ts = int(time.time())
        for previous, destination in ((source, target), (target, source)):
            snapshot = json.loads(previous['artwork_snapshot'] or '{}')
            if previous['pilot_discord_id'] or previous['second_crew_discord_id']:
                if not any(not key.startswith('_') for key in snapshot):
                    snapshot = json.loads(saved_snapshot(conn, previous, ts))
                # Older snapshots have no MODEX metadata. Preserve the artwork's
                # original number across repeated moves until it is confirmed.
                snapshot.setdefault('_modex', previous['modex'])
            conn.execute("""UPDATE livery_registry SET pilot_discord_id=?,second_crew_discord_id=?,
                crew_chief=?,origin=?,livery_notes=?,status=?,assigned_artist_id=?,artwork_snapshot=?,
                last_completed_at=?,updated_at=? WHERE id=?""",
                (previous['pilot_discord_id'], previous['second_crew_discord_id'],
                 previous['crew_chief'], previous['origin'], previous['livery_notes'], previous['status'], previous['assigned_artist_id'],
                 dumps(snapshot), previous['last_completed_at'], ts, destination['id']))
        conn.execute("""UPDATE livery_requests SET livery_id=CASE WHEN livery_id=? THEN ? ELSE ? END,
            updated_at=? WHERE livery_id IN (?,?) AND status IN ('pending','in_progress')""",
            (source_id, target_id, source_id, ts, source_id, target_id))
        after = [dict(conn.execute('SELECT * FROM livery_registry WHERE id=?', (slot_id,)).fetchone())
                 for slot_id in (source_id, target_id)]
        swapped = bool(target['pilot_discord_id'] or target['second_crew_discord_id'])
        log_assignment_change(conn, 'livery_slots_swapped' if swapped else 'livery_slot_moved',
                              source['pilot_discord_id'] or source['second_crew_discord_id'], artist,
                              [source, target], after, 'Moved from squadron inspector')
        return swapped


def log_assignment_change(conn, action, member_id, artist, before, after, reason, *, cancelled_requests=()):
    def slot_details(record):
        squadron = conn.execute('SELECT designation FROM livery_squadrons WHERE id=?',
                                (record['squadron_id'],)).fetchone()
        names = {str(record[column]): display_name(conn, record[column])
                 for column in CREW_COLUMNS if record[column]}
        return dict(record, designation=squadron['designation'], crew_names=names)

    before_data = dict(command='/livery', slots=[slot_details(row) for row in before])
    if cancelled_requests:
        before_data['requests'] = cancelled_requests
    after_data = dict(command='/livery', slots=[slot_details(row) for row in after])
    # Use the assignment transaction so the action and its audit row commit together.
    conn.execute("""INSERT INTO admin_log(action,user_discord_id,performed_by_id,before_json,after_json,reason,created_at)
        VALUES (?,?,?,?,?,?,?)""",
        (action, str(member_id), str(artist), dumps(before_data), dumps(after_data), reason, int(time.time())))


def toggle_squadron(squadron_id):
    with get_connection() as conn:
        conn.execute('UPDATE livery_squadrons SET active=1-active,updated_at=? WHERE id=?',(int(time.time()),squadron_id))



def squadron_slots(squadron_id,sort='modex',*,airframe=None):
    with get_connection() as conn:
        rows=[dict(r) for r in conn.execute("""SELECT l.*,s.designation,
            COALESCE(NULLIF(u.display_name,''),NULLIF(u.discord_username,''),l.pilot_discord_id,'Unassigned') AS display_name,
            u.status AS member_status,
            (SELECT MAX(COALESCE(a.logged_at,a.created_at,a.updated_at,0)) FROM attendance a
             WHERE a.discord_id=l.pilot_discord_id) AS last_attend,
            COALESCE(NULLIF(e.display_name,''),NULLIF(e.discord_username,''),l.second_crew_discord_id) AS second_name,
            e.status AS second_status
            FROM livery_registry l JOIN livery_squadrons s ON s.id=l.squadron_id
            LEFT JOIN users u ON u.discord_id=l.pilot_discord_id
            LEFT JOIN users e ON e.discord_id=l.second_crew_discord_id
            WHERE l.squadron_id=? AND (? IS NULL OR l.airframe=?)""",(squadron_id,airframe,airframe))]
        if sort=='last_attend':
            rows.sort(key=lambda r:(not bool(r['pilot_discord_id'] or r['second_crew_discord_id']),r['last_attend'] or 0,int(r['modex']),r['id']))
        else:
            rows.sort(key=lambda r:(int(r['modex']),r['id']))
        for row in rows:
            row['clear_token']=clear_token(conn,row['id'])
        return rows


def clear_token(conn,livery_id):
    row=conn.execute('SELECT * FROM livery_registry WHERE id=?',(livery_id,)).fetchone()
    if not row:raise ValueError('This slot no longer exists.')
    crew=[]
    for did in (row['pilot_discord_id'],row['second_crew_discord_id']):
        if did:
            user=conn.execute('SELECT status FROM users WHERE discord_id=?',(did,)).fetchone()
            last=conn.execute('SELECT MAX(COALESCE(logged_at,created_at,updated_at,0)) FROM attendance WHERE discord_id=?',(did,)).fetchone()[0]
            crew.append((did,user['status'] if user else None,last))
    pending=[tuple(r) for r in conn.execute("SELECT id,status,notes,changes_json FROM livery_requests WHERE livery_id=? AND status IN ('pending','in_progress') ORDER BY id",(livery_id,))]
    return dumps(dict(record=dict(row),crew=crew,pending=pending))


def clear_slot(livery_id,artist,expected_token):
    """Keep the slot/bureau number, audit old assignment, and cancel open work."""
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row=conn.execute('SELECT * FROM livery_registry WHERE id=?',(livery_id,)).fetchone()
        if not row or not (row['pilot_discord_id'] or row['second_crew_discord_id']):
            raise ValueError('This slot is already unassigned.')
        if expected_token!=clear_token(conn,livery_id):
            raise ValueError('The assignment, activity, or requests changed. Go back and review the slot again.')
        pending = vacate_slot(conn, livery_id, int(time.time()))
        after = dict(conn.execute('SELECT * FROM livery_registry WHERE id=?', (livery_id,)).fetchone())
        log_assignment_change(conn, 'livery_slot_cleared', row['pilot_discord_id'] or row['second_crew_discord_id'],
                              artist, [row], [after], 'Cleared from squadron inspector', cancelled_requests=pending)


def vacate_slot(conn, livery_id, timestamp):
    pending = [dict(r) for r in conn.execute("""SELECT * FROM livery_requests
        WHERE livery_id=? AND status IN ('pending','in_progress')""", (livery_id,))]
    conn.execute("""UPDATE livery_requests SET status='cancelled',updated_at=?
        WHERE livery_id=? AND status IN ('pending','in_progress')""", (timestamp, livery_id))
    conn.execute("""UPDATE livery_registry SET pilot_discord_id=NULL,second_crew_discord_id=NULL,
        crew_chief=NULL,origin=NULL,livery_notes=NULL,status='unassigned',assigned_artist_id=NULL,
        artwork_snapshot='{}',last_completed_at=NULL,updated_at=? WHERE id=?""", (timestamp, livery_id))
    return pending


def edit_livery_slot(livery_id, expected_token, *, second_crew_id, crew_chief, origin, notes):
    with get_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM livery_registry WHERE id=?', (livery_id,)).fetchone()
        if not row or not (row['pilot_discord_id'] or row['second_crew_discord_id']):
            raise ValueError('The slot is no longer occupied.')
        if expected_token != clear_token(conn, livery_id):
            raise ValueError('The slot changed. Refresh the inspector before editing it again.')
        if not row['pilot_discord_id'] and not second_crew_id:
            raise ValueError('Use Clear to remove the only crew member from this slot.')
        if second_crew_id != row['second_crew_discord_id']:
            validate_second_crew(conn, row, second_crew_id)
        conn.execute("""UPDATE livery_registry SET second_crew_discord_id=?,crew_chief=?,origin=?,
            livery_notes=?,updated_at=? WHERE id=?""",
            (second_crew_id, crew_chief.strip() or None, origin.strip() or None, notes.strip() or None,
             int(time.time()), livery_id))


def owned_livery(livery_id,discord_id):
    with get_connection() as conn:
        row=conn.execute('SELECT * FROM livery_registry WHERE id=?',(livery_id,)).fetchone()
        if not row or str(discord_id) not in (row['pilot_discord_id'],row['second_crew_discord_id']):
            raise ValueError('Select one of your assigned liveries.')
        return dict(row)


def validate_second_crew(conn,record,discord_id):
    if discord_id is None:return
    if not record['multi_crew']:raise ValueError('This livery does not use a WSO/Gunner.')
    if str(discord_id)==record['pilot_discord_id']:raise ValueError('Pilot and WSO/Gunner must be different members.')
    if not conn.execute('SELECT 1 FROM users WHERE discord_id=?',(str(discord_id),)).fetchone():
        raise ValueError('That WSO/Gunner is not in the bot database yet. Please wait for member sync.')
    if conn.execute("""SELECT 1 FROM livery_registry WHERE squadron_id=? AND airframe=? AND id<>?
        AND (pilot_discord_id=? OR second_crew_discord_id=?)""",(record['squadron_id'],record['airframe'],record['id'],str(discord_id),str(discord_id))).fetchone():
        raise ValueError('That member already has a livery for this squadron and airframe.')



def load_squadron_emojis():
    """Read on demand so changing IDs doesn't require a bot restart."""
    if not EMOJI_PATH.exists():return {}
    try:
        data=json.loads(EMOJI_PATH.read_text(encoding='utf-8'))
    except (json.JSONDecodeError,UnicodeError) as exc:
        raise ValueError('Fix invalid JSON in data/livery/squadron_emojis.json before creating squadrons.') from exc
    if not isinstance(data,dict):raise ValueError('Squadron emoji JSON must be an object mapping squadron designations to emoji IDs.')
    return data


def ensure_squadron_emojis(designations=None):
    with _EMOJI_LOCK:
        data=load_squadron_emojis()
        if designations is None:
            with get_connection() as conn:
                designations=[r['designation'] for r in conn.execute('SELECT designation FROM livery_squadrons')]
        changed=not EMOJI_PATH.exists()
        for designation in designations:
            if designation not in data:
                data[designation]=''
                changed=True
        if not changed:return
        EMOJI_PATH.parent.mkdir(parents=True,exist_ok=True)
        temporary=None
        try:
            with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=EMOJI_PATH.parent,delete=False) as out:
                temporary=out.name
                json.dump(data,out,indent=2,ensure_ascii=False,sort_keys=True)
                out.write('\n')
            os.replace(temporary,EMOJI_PATH)
        finally:
            if temporary and os.path.exists(temporary):os.unlink(temporary)
