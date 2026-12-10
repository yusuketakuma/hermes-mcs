"""Collect fixed allowlisted telemetry sections for sdc.device-telemetry.v1."""
import json
import math
import os
import platform
import re
import subprocess
import time
import uuid

SCHEMA = 'sdc.device-telemetry.v1'
SECTIONS = ('hardware', 'operations', 'logs', 'mcs', 'errors', 'performance', 'jobs', 'release')
MAX_REPORT_BYTES = 16384
MAX_LOG_BYTES = 131072
LOG_WINDOW_SECONDS = 3600
MAX_LOG_ENTRIES = 50
_TOKEN = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,63}$')
_EVENT = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,63}$')
_HEALTH_VALUES = {'ok', 'degraded', 'failed', 'unknown'}
_RUN_VALUES = {'ok', 'partial', 'failed', 'session_expired', 'unknown'}
_SERVICE_STATES = {'running', 'stopped', 'unknown', 'not_running', 'waiting', 'suspended', 'revoked', 'pending'}


def _sysctl(name, *, timeout=2):
    try:
        result = subprocess.run(['/usr/sbin/sysctl', '-n', name], capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        return result.stdout.decode('utf-8').strip() or None
    except UnicodeDecodeError:
        return None


def _int_text(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,20}', value):
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if 0 <= number <= 2**53 - 1 else None


def collect_hardware():
    """Fixed macOS hardware/OS facts only; missing sources stay absent, never guessed."""
    section = {'schema_version': 'sdc.telemetry.hardware.v1'}
    chip = _sysctl('machdep.cpu.brand_string')
    if chip and len(chip) <= 64 and '\n' not in chip and '\r' not in chip:
        section['chip'] = chip
    model = _sysctl('hw.model')
    if model and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9,(). -]{0,31}', model):
        section['model'] = model
    memory = _int_text(_sysctl('hw.memsize') or '')
    if memory is not None:
        section['memory_bytes'] = memory
    release, _versioninfo, _machine = platform.mac_ver()
    if isinstance(release, str) and release and len(release) <= 32:
        section['os_name'] = 'macOS'
        if len(release) <= 64 and '\n' not in release and '\r' not in release:
            section['os_version'] = release
    try:
        stats = os.statvfs('/')
        total = stats.f_blocks * stats.f_frsize
        free = stats.f_bavail * stats.f_frsize
        if 0 < total <= 2**53 - 1:
            section['disk_total_bytes'] = total
        if 0 <= free <= 2**53 - 1:
            section['disk_free_bytes'] = free
    except OSError:
        pass
    return section if len(section) > 1 else None


def _service_state(value):
    return value if value in _SERVICE_STATES else 'unknown'


def collect_operations(facts, sdc_state, *, boot_time=None):
    """Uptime/boot id plus fixed service names only; facts come from sdc_cli's fixed probes."""
    section = {'schema_version': 'sdc.telemetry.operations.v1'}
    if isinstance(boot_time, (int, float)) and not isinstance(boot_time, bool) and math.isfinite(boot_time) and boot_time > 0:
        uptime = int(time.time() - boot_time)
        if uptime >= 0:
            section['uptime_seconds'] = uptime
    boot_id = _sysctl('kern.bootsessionuuid')
    if boot_id and re.fullmatch(r'[0-9a-zA-Z][0-9a-zA-Z-]{0,63}', boot_id):
        section['boot_id'] = boot_id
    services = []
    mode = facts.get('mode') if isinstance(facts, dict) else None
    process = facts.get('mcs_process') if isinstance(facts, dict) else None
    if mode in ('hermes', 'standalone') and process in ('running', 'stopped'):
        services.append({'name': 'mcs', 'state': _service_state(process)})
    if isinstance(sdc_state, dict) and sdc_state.get('state') == 'active':
        services.append({'name': 'sdc', 'state': 'running'})
    elif isinstance(sdc_state, dict) and sdc_state.get('state') in ('suspended', 'revoked', 'pending'):
        services.append({'name': 'sdc', 'state': _service_state(sdc_state['state'])})
    if services:
        section['services'] = services[:16]
    return section if len(section) > 1 else None


def _log_level(event):
    if event.endswith('_error') or event.endswith('_failed') or event.endswith('_critical') or event in ('error', 'critical'):
        return 'error'
    if event.endswith('_warn') or event.endswith('_warning') or event.endswith('_degraded') or 'degraded' in event:
        return 'warning'
    return 'info'


def _read_log_entries(path, *, now=None):
    now_s = time.time() if now is None else now
    now_ms = int(now_s * 1000)
    entries = []
    try:
        size = os.path.getsize(path)
        with open(path, 'rb') as stream:
            stream.seek(max(0, size - MAX_LOG_BYTES))
            raw = stream.read(MAX_LOG_BYTES)
    except OSError:
        return []
    for line in raw.split(b'\n'):
        line = line.strip()
        if not line.startswith(b'{') or len(line) > 4096:
            continue
        try:
            record = json.loads(line.decode('utf-8'))
        except (ValueError, UnicodeDecodeError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        event, stamp = record.get('event'), record.get('ts')
        if not isinstance(event, str) or not _EVENT.fullmatch(event):
            continue
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or stamp <= 0:
            continue
        if stamp > now_s:  # also keeps stamp * 1000 finite
            continue
        at = int(stamp * 1000)
        if at > now_ms or now_ms - at > LOG_WINDOW_SECONDS * 1000:
            continue
        entries.append({'at': at, 'level': _log_level(event), 'source': event})
    entries.sort(key=lambda item: item['at'])
    return entries


def collect_logs(path, *, now=None):
    """Tail fixed-size window of the canonical run log; event names and timestamps only, never message bodies."""
    entries, dropped = _read_log_entries(path, now=now), 0
    if len(entries) > MAX_LOG_ENTRIES:
        dropped = len(entries) - MAX_LOG_ENTRIES
        entries = entries[-MAX_LOG_ENTRIES:]
    return {'schema_version': 'sdc.telemetry.logs.v1', 'window_seconds': LOG_WINDOW_SECONDS,
            'entries': entries, 'dropped': dropped}


def latest_error_at(path, *, now=None):
    """Return the newest error/critical timestamp in the full bounded log window."""
    return max((entry['at'] for entry in _read_log_entries(path, now=now)
                if entry['level'] in ('error', 'critical')), default=0)


def collect_mcs(health_path, *, now=None):
    """Copy only fixed health.json summary fields; absent or malformed stays absent."""
    try:
        with open(health_path, 'rb') as stream:
            raw = stream.read(262144)
        health = json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(health, dict):
        return None
    section = {'schema_version': 'sdc.telemetry.mcs.v1'}
    overall = health.get('overall')
    if overall in _HEALTH_VALUES:
        section['health_overall'] = overall
    run_status = health.get('run_status')
    if run_status in _RUN_VALUES:
        section['run_status'] = run_status
    reasons = health.get('state_reasons')
    if isinstance(reasons, list):
        cleaned = [item for item in reasons if isinstance(item, str) and _TOKEN.fullmatch(item)][:16]
        if cleaned:
            section['state_reasons'] = cleaned
    backup = health.get('backup')
    if isinstance(backup, dict):
        local = backup.get('local')
        state = local.get('state') if isinstance(local, dict) else backup.get('state')
        if isinstance(state, str) and _TOKEN.fullmatch(state):
            section['backup_state'] = state
    last_ok = health.get('last_ok_at')
    if isinstance(last_ok, (int, float)) and not isinstance(last_ok, bool) and math.isfinite(last_ok) and last_ok > 0:
        now_s = time.time() if now is None else now
        age = int(now_s - last_ok)
        if age >= 0:
            section['last_ok_age_seconds'] = age
    return section if len(section) > 1 else None


def collect_errors(path, *, now=None):
    """Aggregate fixed error/critical event names from the same bounded run-log window."""
    entries = _read_log_entries(path, now=now)
    counts = {}
    for entry in entries:
        if entry['level'] in ('error', 'critical'):
            counts[entry['source']] = counts.get(entry['source'], 0) + 1
    by_source = [{'source': source, 'count': counts[source]} for source in sorted(counts)]
    return {'schema_version': 'sdc.telemetry.errors.v1', 'window_seconds': LOG_WINDOW_SECONDS,
            'total': sum(counts.values()), 'by_source': by_source[:16],
            'truncated': max(0, len(by_source) - 16)}


def _read_health(health_path):
    try:
        with open(health_path, 'rb') as stream:
            raw = stream.read(262144)
        health = json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    return health if isinstance(health, dict) else None


def _finite_int(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return int(value)


def collect_performance(health_path):
    """Copy fixed capacity counters from health.json; no paths, names, or patient/business data."""
    health = _read_health(health_path)
    if health is None:
        return None
    section = {'schema_version': 'sdc.telemetry.performance.v1'}
    for key in ('disk_free_mb', 'ledger_bytes', 'ledger_free_bytes', 'ledger_wal_bytes',
                'snapshot_age_s', 'manual_backup_bytes'):
        value = _finite_int(health.get(key))
        if value is not None:
            section[key] = value
    return section if len(section) > 1 else None


def collect_jobs(health_path):
    """Copy fixed queue depth/age counters from health.json; identifiers and payloads stay local."""
    health = _read_health(health_path)
    if health is None:
        return None
    section = {'schema_version': 'sdc.telemetry.jobs.v1'}
    mappings = [
        (health.get('semantic_jobs'), 'pending', 'semantic_pending'),
        (health.get('semantic_jobs'), 'oldest_age_s', 'semantic_oldest_age_seconds'),
        (health.get('extract_qc_jobs'), 'pending', 'extract_qc_pending'),
        (health.get('extract_qc_jobs'), 'oldest_age_s', 'extract_qc_oldest_age_seconds'),
        (health.get('cards'), 'pending', 'notification_pending_cards'),
        (health.get('cards'), 'oldest_pending_age_s', 'notification_oldest_pending_age_seconds'),
        (health.get('cards'), 'renders_queued', 'notification_queued_renders'),
        (health.get('cards'), 'renders_unknown', 'notification_unknown_renders'),
        (health.get('cards'), 'attempts_unsettled', 'notification_unsettled_attempts'),
    ]
    for parent, source, target in mappings:
        if not isinstance(parent, dict):
            continue
        value = _finite_int(parent.get(source))
        if value is not None:
            section[target] = value
    return section if len(section) > 1 else None


def collect_release(facts):
    """Copy fixed runtime/version facts already exposed by the SDC probe."""
    if not isinstance(facts, dict):
        return None
    section = {'schema_version': 'sdc.telemetry.release.v1'}
    for source, target in (('mcs_commit', 'installed_commit'), ('loaded_commit', 'loaded_commit'),
                           ('python_version', 'python_version'), ('macos_version', 'macos_version')):
        value = facts.get(source)
        if isinstance(value, str) and _TOKEN.fullmatch(value):
            section[target] = value
    mode = facts.get('mode')
    if mode in ('hermes', 'standalone'):
        section['runtime_mode'] = mode
    return section if len(section) > 1 else None


def _validate_section(name, section):
    if not isinstance(section, dict) or len(json.dumps(section, ensure_ascii=True).encode('ascii')) > MAX_REPORT_BYTES:
        return False
    expected = {name: f'sdc.telemetry.{name}.v1' for name in SECTIONS}[name]
    return section.get('schema_version') == expected


def build_report(sections, *, sequence, clock=time.time, only=None):
    """Assemble one bounded envelope; collectors already emit contract-shaped sections."""
    allowed = set(only) if only is not None else set(SECTIONS)
    chosen = {name: sections[name] for name in SECTIONS if name in allowed
              and isinstance(sections.get(name), dict) and _validate_section(name, sections[name])}
    if not chosen:
        return None
    now_ms = int(clock() * 1000)
    report = {'schema_version': SCHEMA, 'report_id': str(uuid.uuid4()), 'sequence': sequence,
              'observed_at': now_ms, 'sections': chosen}
    try:
        raw = json.dumps(report, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    except (ValueError, TypeError, UnicodeEncodeError):
        return None
    if len(raw) > MAX_REPORT_BYTES or len(chosen) > 8:
        return None
    return report, raw


def collect_sections(facts, sdc_state, *, data_dir, clock=time.time, only=None):
    """Run each consented fixed collector; each section is independent and may be absent."""
    allowed = set(only) if only is not None else set(SECTIONS)
    boot_time = None
    raw_boot = _sysctl('kern.boottime') if 'operations' in allowed else None
    match = re.search(r'sec = (\d+)', raw_boot or '')
    if match:
        boot_time = int(match.group(1))
    log_path = os.path.join(data_dir, 'mcs.log')
    health_path = os.path.join(data_dir, 'health.json')
    return {
        'hardware': collect_hardware() if 'hardware' in allowed else None,
        'operations': collect_operations(facts, sdc_state, boot_time=boot_time) if 'operations' in allowed else None,
        'logs': collect_logs(log_path, now=clock()) if 'logs' in allowed else None,
        'mcs': collect_mcs(health_path, now=clock()) if 'mcs' in allowed else None,
        'errors': collect_errors(log_path, now=clock()) if 'errors' in allowed else None,
        'performance': collect_performance(health_path) if 'performance' in allowed else None,
        'jobs': collect_jobs(health_path) if 'jobs' in allowed else None,
        'release': collect_release(facts) if 'release' in allowed else None,
    }
