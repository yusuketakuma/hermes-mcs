"""通知本文の配達範囲の証明と手動確認の証跡を検証する。"""
from __future__ import annotations

import hashlib
import re
from mcs_util import positive
from mcs_util import loads_dict,  payload_hash,  strict_json,  text_sha256,  valid_hash,  valid_text
from notify_scope import render_row,  scope_fields,  scope_matches


_BODY_GROUP = re.compile(r"((?:m:[1-9][0-9]{0,18}|s:[0-9a-f]{16})(?::header)?)#([1-9][0-9]{0,3})")


_LENGTH_ERRORS = ("msg_too_long", "body_part_wire_too_long")


# Only fixed keys, an integer version and SHA-256 triples can survive PHI GC.
_BODY_COVERAGE_CORE_SQL = """(
    json_type(r.spec_json,'$.body_delivery_coverage')='object'
    AND (SELECT COUNT(*) FROM json_each(r.spec_json,'$.body_delivery_coverage'))=3
    AND json_type(r.spec_json,'$.body_delivery_coverage.version')='integer'
    AND json_extract(r.spec_json,'$.body_delivery_coverage.version')=1
    AND json_extract(r.spec_json,'$.body_delivery_coverage.payload_hash')=r.payload_hash
    AND length(r.payload_hash)=64 AND r.payload_hash NOT GLOB '*[^0-9a-f]*'
    AND json_type(r.spec_json,'$.body_delivery_coverage.proofs')='array'
    AND json_array_length(r.spec_json,'$.body_delivery_coverage.proofs')>0
    AND (SELECT COUNT(DISTINCT
           json_extract(CASE WHEN proof.type='array' THEN proof.value ELSE '[]' END,'$[0]') ||
           json_extract(CASE WHEN proof.type='array' THEN proof.value ELSE '[]' END,'$[1]') ||
           json_extract(CASE WHEN proof.type='array' THEN proof.value ELSE '[]' END,'$[2]'))
         FROM json_each(r.spec_json,'$.body_delivery_coverage.proofs') proof)
        =json_array_length(r.spec_json,'$.body_delivery_coverage.proofs')
    AND NOT EXISTS (
      SELECT 1 FROM json_each(r.spec_json,'$.body_delivery_coverage.proofs') proof
      WHERE proof.type!='array'
        OR json_array_length(CASE WHEN proof.type='array' THEN proof.value ELSE '[]' END)!=3
        OR EXISTS (
          SELECT 1 FROM json_each(CASE WHEN proof.type='array' THEN proof.value ELSE '[]' END) item
          WHERE item.type!='text' OR length(item.value)!=64 OR item.value GLOB '*[^0-9a-f]*'))
)"""


_ATTACHMENT_IDENTITY_CORE_SQL = """(
    json_type(r.spec_json,'$.attachment_identity')='object'
    AND (SELECT COUNT(*) FROM json_each(r.spec_json,'$.attachment_identity'))=3
    AND json_type(r.spec_json,'$.attachment_identity.version')='integer'
    AND json_extract(r.spec_json,'$.attachment_identity.version')=1
    AND json_extract(r.spec_json,'$.attachment_identity.payload_hash')=r.payload_hash
    AND length(r.payload_hash)=64 AND r.payload_hash NOT GLOB '*[^0-9a-f]*'
    AND json_type(r.spec_json,'$.attachment_identity.proofs')='array'
    AND json_array_length(r.spec_json,'$.attachment_identity.proofs')>0
    AND (SELECT COUNT(DISTINCT proof.value) FROM json_each(r.spec_json,'$.attachment_identity.proofs') proof)
        =json_array_length(r.spec_json,'$.attachment_identity.proofs')
    AND NOT EXISTS (
      SELECT 1 FROM json_each(r.spec_json,'$.attachment_identity.proofs') proof
      WHERE proof.type!='text' OR length(proof.value)!=64 OR proof.value GLOB '*[^0-9a-f]*')
)"""


_WITNESS_KEYS_SQL = """(
    (SELECT COUNT(*) FROM json_each(r.spec_json)) IN (1,2)
    AND NOT EXISTS (SELECT 1 FROM json_each(r.spec_json)
                    WHERE key NOT IN ('body_delivery_coverage','attachment_identity'))
    AND (SELECT COUNT(DISTINCT key) FROM json_each(r.spec_json))=(SELECT COUNT(*) FROM json_each(r.spec_json))
)"""


BODY_COVERAGE_WITNESS_SQL = f"""COALESCE(({_WITNESS_KEYS_SQL} AND {_BODY_COVERAGE_CORE_SQL}
    AND (json_type(r.spec_json,'$.attachment_identity') IS NULL OR {_ATTACHMENT_IDENTITY_CORE_SQL})),0)"""


ATTACHMENT_IDENTITY_WITNESS_SQL = f"""COALESCE(({_WITNESS_KEYS_SQL} AND {_ATTACHMENT_IDENTITY_CORE_SQL}
    AND (json_type(r.spec_json,'$.body_delivery_coverage') IS NULL OR {_BODY_COVERAGE_CORE_SQL})),0)"""


def _body_groups_metadata(rows, *, delivered=False):
    groups = {}
    for row in rows:
        match = _BODY_GROUP.fullmatch(row['name']) if isinstance(row['name'], str) else None
        if match:
            groups.setdefault(match[1], []).append((int(match[2]), row))
    out = {}
    for group, members in groups.items():
        members.sort(key=lambda member: member[0])
        if [number for number, _ in members] != list(range(1, len(members) + 1)):
            continue
        metadata = []
        for _, row in members:
            if (type(row['bytes']) is not int or row['bytes'] <= 0
                    or not valid_hash(row['payload_sha256'])):
                break
            entry = [row['name'], row['bytes'], row['payload_sha256']]
            if delivered:
                if (row['state'] != 'delivered' or not isinstance(row['remote_id'], str)
                        or not row['remote_id'].strip() or type(row['idx']) is not int
                        or row['idx'] < 0 or not isinstance(row['part_id'], str)
                        or re.fullmatch(r'body:[0-9]{4}', row['part_id']) is None):
                    break
                entry += [row['part_id'], row['idx'], row['remote_id']]
            metadata.append(entry)
        else:
            out[group] = metadata
    return out


def _body_witness_proofs(raw, render, *, _check_manual=True):
    try:
        spec = strict_json(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if (not isinstance(spec, dict) or 'body_delivery_coverage' not in spec
            or set(spec) - {'body_delivery_coverage', 'attachment_identity'}
            or _check_manual and 'attachment_identity' in spec
            and _attachment_identity_witness_proofs(raw, render) is None):
        return None
    witness = spec['body_delivery_coverage']
    if (not isinstance(witness, dict)
            or set(witness) != {'version', 'payload_hash', 'proofs'}
            or type(witness['version']) is not int or witness['version'] != 1
            or not valid_hash(witness['payload_hash'])
            or witness['payload_hash'] != render['payload_hash']
            or not isinstance(witness['proofs'], list) or not witness['proofs']):
        return None
    proofs = set()
    for proof in witness['proofs']:
        if (not isinstance(proof, list) or len(proof) != 3
                or not all(valid_hash(value) for value in proof)):
            return None
        proofs.add(tuple(proof))
    return proofs if len(proofs) == len(witness['proofs']) else None


def _attachment_identity_witness_proofs(raw, render):
    try:
        spec = strict_json(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if (not isinstance(spec, dict) or 'attachment_identity' not in spec
            or set(spec) - {'body_delivery_coverage', 'attachment_identity'}
            or 'body_delivery_coverage' in spec and _body_witness_proofs(raw, render, _check_manual=False) is None):
        return None
    witness = spec['attachment_identity']
    if (not isinstance(witness, dict) or set(witness) != {'version', 'payload_hash', 'proofs'}
            or type(witness['version']) is not int or witness['version'] != 1
            or not valid_hash(witness['payload_hash']) or witness['payload_hash'] != render['payload_hash']
            or not isinstance(witness['proofs'], list) or not witness['proofs']
            or not all(valid_hash(proof) for proof in witness['proofs'])):
        return None
    proofs = set(witness['proofs'])
    return proofs if len(proofs) == len(witness['proofs']) else None


def _sealed_body_bytes(render, rows, groups):
    spec = loads_dict(render['spec_json'])
    if spec is None:
        return {}
    try:
        if (payload_hash(spec) != render['payload_hash']
                or any(spec.get(key) != render[key] for key in
                       ('delivery_id', 'render_rev', 'op'))
                or any(spec['delivery'].get(key) != render[key]
                       for key in ('route_epoch', 'correlation'))
                or not scope_matches(render, spec.get('delivery'))):
            return {}
        parts = spec['parts']
        manifest = [part for part in parts['manifest'] if part['kind'] == 'body_part']
        chunks = parts['thread_body_parts']
        saved = {row['part_id']: row for row in rows}
        if (not isinstance(chunks, list) or len(manifest) != len(chunks)
                or len(saved) != len(rows) or len(saved) != len(manifest)):
            return {}
        texts = {}
        for index, (part, chunk) in enumerate(zip(manifest, chunks, strict=True), 1):
            if not isinstance(chunk, str) or part['part_id'] != f'body:{index:04d}':
                return {}
            row = saved.get(part['part_id'])
            if (row is None or any(row[key] != part.get(field) for key, field in (
                    ('kind', 'kind'), ('idx', 'index'), ('name', 'name'),
                    ('bytes', 'bytes'), ('payload_sha256', 'sha256')))
                    or part['sha256'] != text_sha256(chunk)
                    or part['bytes'] != len(chunk.encode('utf-8'))
                    or part['name'] in texts):
                return {}
            texts[part['name']] = chunk.encode('utf-8')
        return {group: b''.join(texts[entry[0]] for entry in metadata)
                for group, metadata in groups.items()}
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return {}


def _body_render_identity(render):
    if (render is None or render['transport'] != 'slack'
            or render['state'] != 'delivered' or render['guild_id'] is not None
            or render['op'] not in ('create', 'update', 'revoke', 'notice')
            or not valid_hash(render['payload_hash'])
            or any(not positive(render[key]) for key in ('card_id', 'render_rev', 'route_epoch'))
            or (render['manifest_id'] is not None and not positive(render['manifest_id']))
            or any(not valid_text(render[key], 128)
                   for key in ('delivery_id', 'correlation', *scope_fields('slack')))):
        return None
    return {key: render[key] for key in (
        'delivery_id', 'card_id', 'op', 'render_rev', 'manifest_id', 'route_epoch', 'correlation',
        'transport', 'profile', 'application_id', 'guild_id', 'team_id', 'channel_id', 'payload_hash')}


def _body_delivery_coverage(db, render, cache):
    identity = _body_render_identity(render)
    if identity is None or render['op'] != 'update':
        return None, set()
    scope = tuple(render[key] for key in scope_fields('slack'))
    key = (render['card_id'], scope)
    if key not in cache:
        old_groups = []
        for old in db.execute(
                "SELECT r.* FROM notification_renders r WHERE r.card_id=? "
                "AND r.transport='slack' AND r.state='delivered' AND r.guild_id IS NULL "
                "AND r.profile=? AND r.application_id=? AND r.team_id=? AND r.channel_id=? "
                "AND EXISTS(SELECT 1 FROM notification_render_parts p WHERE p.delivery_id=r.delivery_id "
                "AND p.kind='body_part' AND p.state='not_sent' "
                "AND p.error_code IN ('msg_too_long','body_part_wire_too_long'))",
                (render['card_id'], *scope)).fetchall():
            if _body_render_identity(old) is None:
                continue
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM notification_render_parts WHERE delivery_id=? AND kind='body_part'",
                (old['delivery_id'],))]
            for group, metadata in _body_groups_metadata(rows).items():
                names = {entry[0] for entry in metadata}
                targets = {(old['delivery_id'], row['part_id']) for row in rows
                           if row['state'] == 'not_sent' and row['error_code'] in _LENGTH_ERRORS
                           and row['name'] in names}
                if targets:
                    old_groups.append((old['render_rev'], group, metadata, targets))
        cache[key] = old_groups
    if not cache[key]:
        return None, set()
    rows = [dict(row) for row in db.execute(
        "SELECT * FROM notification_render_parts WHERE delivery_id=? AND kind='body_part'",
        (render['delivery_id'],))]
    remotes = [row['remote_id'] for row in rows if row['state'] == 'delivered']
    if len(remotes) != len(set(remotes)):
        return None, set()
    groups = _body_groups_metadata(rows, delivered=True)
    saved_proofs = _body_witness_proofs(render['spec_json'], render)
    bodies = _sealed_body_bytes(render, rows, groups) if saved_proofs is None else {}
    try:
        bindings = {group: payload_hash({'render': identity, 'group': group}) for group in groups}
        delivered_hashes = {group: payload_hash(metadata) for group, metadata in groups.items()}
    except (TypeError, ValueError, RecursionError):
        return None, set()
    proofs, covered = set(), set()
    for revision, group, old, targets in cache[key]:
        if revision >= render['render_rev'] or group not in groups:
            continue
        proof = (bindings[group], payload_hash(old), delivered_hashes[group])
        if saved_proofs is not None:
            matches = proof in saved_proofs
        else:
            body = bodies.get(group, b'')
            offset = 0
            matches = len(body) == sum(entry[1] for entry in old)
            for _, size, digest in old:
                if not matches or hashlib.sha256(body[offset:offset + size]).hexdigest() != digest:
                    matches = False
                    break
                offset += size
        if matches:
            proofs.add(proof)
            covered.update(targets)
    witness = ({'body_delivery_coverage': {'version': 1, 'payload_hash': render['payload_hash'],
                                         'proofs': [list(proof) for proof in sorted(proofs)]}}
               if proofs else None)
    return witness, covered


def body_coverage_witness(db, delivery_id, cache):
    """Keep only hash-bound evidence of fully delivered split-body repairs."""
    return _body_delivery_coverage(db, render_row(db, delivery_id), cache)[0]


def _discord_group_proof(db, delivery_id, group, *, delivered=False):
    """Read persisted surface and exact file identities, including after spec GC."""
    surface = db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                         (delivery_id, group['name'])).fetchone()
    if (surface is None or group['kind'] != 'file_group'
            or group['part_id'] != f"file_group:{surface['part_id']}"
            or type(surface['idx']) is not int or type(group['idx']) is not int
            or not 0 <= surface['idx'] < group['idx']
            or not valid_hash(group['payload_sha256'])):
        return None
    if surface['kind'] == 'card' and surface['part_id'] == 'card':
        source = ('card',)
    elif (surface['kind'] == 'body_part' and isinstance(surface['name'], str)
          and _BODY_GROUP.fullmatch(surface['name'])):
        source = ('body_part', surface['name'])
    else:
        return None
    # An intervening body/group would make the persisted interval ambiguous.
    if db.execute("SELECT 1 FROM notification_render_parts WHERE delivery_id=? AND idx>? AND idx<? "
                  "AND kind IN ('body_part','file_group','card') LIMIT 1",
                  (delivery_id, surface['idx'], group['idx'])).fetchone():
        return None
    members = db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? "
                         "AND kind='attachment_part' AND idx>? AND idx<? ORDER BY idx LIMIT 11",
                         (delivery_id, surface['idx'], group['idx'])).fetchall()
    if not 1 <= len(members) <= 10:
        return None
    identities, file_ids, indexes = set(), set(), set()
    for member in members:
        identity = tuple(member[k] for k in ('attachment_id', 'payload_sha256', 'bytes', 'name'))
        if (not positive(member['attachment_id']) or not valid_hash(member['payload_sha256'])
                or type(member['bytes']) is not int or member['bytes'] < 0
                or not isinstance(member['name'], str) or not member['name'].strip()
                or identity in identities or member['idx'] in indexes):
            return None
        identities.add(identity)
        indexes.add(member['idx'])
        if delivered:
            fid = member['remote_file_id']
            if not isinstance(fid, str) or not fid.strip() or fid in file_ids:
                return None
            file_ids.add(fid)
    if delivered:
        if (not isinstance(surface['remote_id'], str) or not surface['remote_id'].strip()
                or not isinstance(surface['attempt_id'], str) or not surface['attempt_id'].strip()
                or any(row['state'] != 'delivered' or row['remote_id'] != surface['remote_id']
                       or row['attempt_id'] != surface['attempt_id']
                       for row in (surface, group, *members))):
            return None
    return source, identities


def _discord_group_covered(db, row):
    old = render_row(db, row['delivery_id'])
    if old is None or old['transport'] != 'discord':
        return False
    fields = (*scope_fields('discord'), 'team_id')
    if any(not isinstance(old[k], str) or not old[k].strip() for k in scope_fields('discord')):
        return False
    group = db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                       (row['delivery_id'], row['part_id'])).fetchone()
    proof = _discord_group_proof(db, old['delivery_id'], group)
    if proof is None:
        return False
    for newer in db.execute("SELECT * FROM notification_renders WHERE card_id=? AND render_rev>? "
                            "AND transport='discord' AND state='delivered'",
                            (old['card_id'], old['render_rev'])):
        if any(newer[k] != old[k] for k in fields):
            continue
        for candidate in db.execute("SELECT * FROM notification_render_parts WHERE delivery_id=? "
                                    "AND kind='file_group' AND state='delivered'", (newer['delivery_id'],)):
            current = _discord_group_proof(db, newer['delivery_id'], candidate, delivered=True)
            if current is not None and current[0] == proof[0] and proof[1] <= current[1]:
                return True
    return False
