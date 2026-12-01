"""Regression tests for the CI gates themselves — holes were found in
ci/gates.py (FIX-G1/G2), ci/mine_gates.py and scripts/development/update_readme.py
(FIX-UR1). Each gate is imported as a module and driven against a
synthetic tree."""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _boom():
    raise RuntimeError("generator exploded")


@pytest.mark.parametrize("module_name", ["mcs_worker", "mcs_adapter"])
@pytest.mark.parametrize("operation", ["api", "download", "cdp_json", "cdp_eval"])
def test_mcs_worker_guard_blocks_production_child(module_name, operation):
    import importlib
    module = importlib.import_module(module_name)
    # Even without the guard, zero timeout prevents a child from spawning.
    with pytest.raises(RuntimeError, match="live MCS/CDP workers are disabled"):
        module.bounded_call({"operation": operation}, timeout=0)


def test_shadow_driver_bootstraps_its_runtime_outside_repository(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", "-c",
         "import runpy, sys; runpy.run_path(sys.argv[1]); "
         "from semantic_transport import llm_chat; "
         "from semantic_evaluation_shadow import run_shadow_e2e; "
         "assert callable(llm_chat) and callable(run_shadow_e2e)",
         str(ROOT / "scripts" / "evaluation" / "semantic_shadow_e2e.py")],
        cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_readme_generator_bootstraps_outside_repository(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts/development/update_readme.py"), "--check"],
        cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


# ---------- FIX-UR1: generator failure must fail the run ----------


def test_update_readme_check_fails_when_generator_fails(monkeypatch, capsys):
    ur = _load("update_readme_check", "scripts/development/update_readme.py")
    monkeypatch.setitem(ur.GENERATORS, "signals", _boom)
    monkeypatch.setattr(sys, "argv", ["update_readme.py", "--check"])
    assert ur.main() == 1
    assert "signals" in capsys.readouterr().err


def test_update_readme_write_fails_without_partial_write(
        monkeypatch, tmp_path):
    ur = _load("update_readme_write", "scripts/development/update_readme.py")
    readme = tmp_path / "README.md"
    readme.write_text(
        "x\n<!-- BEGIN GENERATED:signals -->\nold\n"
        "<!-- END GENERATED:signals -->\n")
    monkeypatch.setattr(ur, "README", readme)
    monkeypatch.setattr(ur, "DEV_DOC", tmp_path / "absent.md")
    monkeypatch.setitem(ur.GENERATORS, "signals", _boom)
    monkeypatch.setattr(sys, "argv", ["update_readme.py"])
    assert ur.main() == 1
    assert "old" in readme.read_text()   # untouched — no partial write


# ---------- generated blocks moved out of README into docs/ ----------

def _dev_doc_only(ur, monkeypatch, tmp_path, body="STALE"):
    readme = tmp_path / "README.md"
    readme.write_text("no markers — user doc only\n")
    dev = tmp_path / "DEVELOPMENT.md"
    dev.write_text(
        f"manual\n<!-- BEGIN GENERATED:signals -->\n{body}\n"
        "<!-- END GENERATED:signals -->\n")
    monkeypatch.setattr(ur, "README", readme)
    monkeypatch.setattr(ur, "DEV_DOC", dev)
    monkeypatch.setitem(ur.GENERATORS, "signals", lambda: "FRESH")
    return dev


def test_update_readme_check_leaves_dev_doc_freshness_to_main_sync(monkeypatch, tmp_path):
    # PRs do not commit DEVELOPMENT.md's tables; main-sync regenerates them on main.
    ur = _load("update_readme_dev_check", "scripts/development/update_readme.py")
    _dev_doc_only(ur, monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", ["update_readme.py", "--check"])
    assert ur.main() == 0
    monkeypatch.setattr(sys, "argv", ["update_readme.py", "--check", "--dev-doc"])
    assert ur.main() == 1


def test_update_readme_write_touches_dev_doc_only_with_dev_doc(monkeypatch, tmp_path):
    ur = _load("update_readme_dev_write", "scripts/development/update_readme.py")
    dev = _dev_doc_only(ur, monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", ["update_readme.py"])
    assert ur.main() == 0
    assert "STALE" in dev.read_text()
    monkeypatch.setattr(sys, "argv", ["update_readme.py", "--dev-doc"])
    assert ur.main() == 0
    assert "FRESH" in dev.read_text() and dev.read_text().startswith("manual\n")


def test_update_readme_check_still_runs_dev_doc_generators(monkeypatch, tmp_path):
    ur = _load("update_readme_dev_gen", "scripts/development/update_readme.py")
    _dev_doc_only(ur, monkeypatch, tmp_path)
    monkeypatch.setitem(ur.GENERATORS, "signals", _boom)
    monkeypatch.setattr(sys, "argv", ["update_readme.py", "--check"])
    assert ur.main() == 1


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                    "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True, timeout=30)


@pytest.mark.parametrize("edit, expected", [
    ("manual line changed", 0),       # hand-written text stays reviewable in PRs
    ("generated block changed", 1),   # the conflict source: left to main-sync
])
def test_update_readme_base_rejects_pr_edits_to_dev_doc_tables(
        monkeypatch, tmp_path, capsys, edit, expected):
    ur = _load("update_readme_base", "scripts/development/update_readme.py")
    dev = _dev_doc_only(ur, monkeypatch, tmp_path, body="FROM MAIN")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.setattr(ur, "ROOT", tmp_path)
    text = dev.read_text()
    dev.write_text(text.replace("manual", "edited") if edit.startswith("manual")
                   else text.replace("FROM MAIN", "FROM PR"))
    monkeypatch.setattr(sys, "argv", ["update_readme.py", "--check", "--base", "HEAD"])
    assert ur.main() == expected
    if expected:
        err = capsys.readouterr().err
        assert "signals" in err and "git checkout HEAD -- docs/development/DEVELOPMENT.md" in err


def test_update_readme_unknown_base_fails_closed(monkeypatch, tmp_path, capsys):
    ur = _load("update_readme_base_bad", "scripts/development/update_readme.py")
    _dev_doc_only(ur, monkeypatch, tmp_path)
    _git(tmp_path, "init", "-q")
    monkeypatch.setattr(ur, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["update_readme.py", "--check", "--base", "nosuch"])
    assert ur.main() == 1
    assert "base revision not found" in capsys.readouterr().err


def test_update_readme_base_allows_a_new_block():
    ur = _load("update_readme_new_block", "scripts/development/update_readme.py")
    base = "<!-- BEGIN GENERATED:signals -->\nold rows\n<!-- END GENERATED:signals -->\n"
    pr = base + "<!-- BEGIN GENERATED:stats -->\nnew rows\n<!-- END GENERATED:stats -->\n"
    assert ur.touched_dev_blocks(pr, base) == []
    assert ur.touched_dev_blocks(pr, None) == []
    assert ur.touched_dev_blocks(pr.replace("old rows", "pr rows"), base) == ["signals"]


# ---------- FIX-G1: sqlite connect must carry mode=ro on ITS line ------


def test_snapshot_gate_flags_connect_line_without_mode_ro(
        monkeypatch, tmp_path):
    gates = _load("ci_gates_ro", "ci/gates.py")
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import sqlite3\n"
        "from pathlib import Path\n"
        "uri = Path(p).as_uri() + '?mode=ro'\n"      # ro hidden elsewhere
        "db = sqlite3.connect(uri, uri=True)\n")     # connect lacks it
    ok = tmp_path / "ok.py"
    ok.write_text(
        "import sqlite3\n"
        "db = sqlite3.connect(Path(p).as_uri() + '?mode=ro', uri=True)\n")
    monkeypatch.setattr(gates, "_py_files", lambda *a: [bad, ok])
    bads = gates.gate_snapshot_readonly()
    assert any("bad.py" in b for b in bads)
    assert not any("ok.py" in b for b in bads)


@pytest.mark.parametrize(("call", "allowed"), [
    ("sqlite3.connect(':memory:')", True),
    ("sqlite3.connect(database=':memory:')", True),
    ("sqlite3.connect(':memory:' + path)", False),
    ("sqlite3.connect('/tmp/:memory:')", False),
    ("sqlite3.connect(\n 'file:synthetic?mode=ro', uri=True)", True),
    ("sqlite3.connect(\n f'file:{path}?mode=ro', uri=True)", True),
    ("sqlite3.connect('file:synthetic?mode=ro')", False),
    ("sqlite3.connect(path, uri=True) # mode=ro", False),
    ("sqlite3.connect('file:synthetic?mode=rw&cache=mode=ro', uri=True)", False),
    ("sqlite3.connect('file:synthetic?mode=ro&mode=rw', uri=True)", False),
])
def test_snapshot_gate_checks_the_uri_argument(monkeypatch, tmp_path, call, allowed):
    gates = _load("ci_uri", "ci/gates.py")
    path = tmp_path / "reader.py"
    path.write_text("db = " + call + "\n")
    monkeypatch.setattr(gates, "_py_files", lambda *args: [path])
    assert bool(gates.gate_snapshot_readonly()) is not allowed


@pytest.mark.parametrize("relative,function", [
    ("semantic/semantic_jev.py", "_reserve_live_usage"),
    ("ops/cloud_cli.py", "command"),
])
def test_cloud_writer_exemption_stays_inside_locked_function(monkeypatch, tmp_path, relative, function):
    gates = _load("ci_cloud_writer", "ci/gates.py")
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(f"def {function}():\n return Ledger('synthetic.db')\n")
    monkeypatch.setattr(gates, "MCS", tmp_path)
    monkeypatch.setattr(gates, "_py_files", lambda *args: [path])
    assert not gates.gate_snapshot_readonly()
    with path.open("a") as out:
        out.write("def unrelated():\n return Ledger('synthetic.db')\n")
    assert len(gates.gate_snapshot_readonly()) == 1


def test_platform_gates_distinguish_provisioning_and_uri_encoding(monkeypatch, tmp_path):
    gates = _load("ci_platform", "ci/gates.py")
    mcs = tmp_path / "mcs"
    setup = mcs / "ops" / "mcs_setup.py"
    setup.parent.mkdir(parents=True)
    setup.write_text('def _apply_plugin_integration():\n'
                     ' return os.environ.get("DISCORD_BOT_TOKEN")\n')
    monkeypatch.setattr(gates, "MCS", mcs)
    monkeypatch.setattr(gates, "_py_files", lambda *args: [setup])
    assert gates.gate_no_direct_platform_api() == []
    setup.write_text('def _hermes_config_set(key, value):\n'
                     ' return key == "DISCORD_BOT_TOKEN"\n')
    assert gates.gate_no_direct_platform_api() == []
    setup.write_text('def collector():\n return os.environ.get("DISCORD_BOT_TOKEN")\n')
    assert gates.gate_no_direct_platform_api()
    setup.write_text('def _apply_plugin_integration():\n return "https://discord.com/api"\n')
    assert gates.gate_no_direct_platform_api()
    setup.write_text('def _apply_standalone_credentials():\n return resolved["SLACK_BOT_TOKEN"]\n')
    assert gates.gate_no_direct_platform_api() == []
    helper = mcs / "ops" / "hermes_credential_setup.py"
    monkeypatch.setattr(gates, "_py_files", lambda *args: [helper])
    helper.write_text('TOKENS = {"slack": (("SLACK_BOT_TOKEN", "", "xoxb-"),)}\n')
    assert gates.gate_no_direct_platform_api() == []
    # only the TOKENS table is exempt: any other token use or URL in the helper still fails
    for body in ('def read():\n return os.environ.get("SLACK_APP_TOKEN")\n',
                 'OTHER = "DISCORD_BOT_TOKEN"\n',
                 'TOKENS = {"x": "https://slack.com/api/chat.postMessage"}\n'):
        helper.write_text(body)
        assert gates.gate_no_direct_platform_api()
    monkeypatch.setattr(gates, "_py_files", lambda *args: [setup])
    for source, allowed in [("from urllib.parse import quote\n", True),
                            ("from urllib.request import urlopen\n", False),
                            ("import urllib\n", False)]:
        setup.write_text(source)
        assert bool(gates.gate_plugin_sandbox()) is not allowed


# ---------- FIX-G2 / mine_gates: nested records must be scanned --------


def test_records_isolation_audits_nested_files(monkeypatch, tmp_path):
    gates = _load("ci_gates_iso", "ci/gates.py")
    rec = tmp_path / "docs" / "dev-records" / "sub"
    rec.mkdir(parents=True)
    (rec / "evil.py").write_text("print(1)")
    monkeypatch.setattr(gates, "ROOT", tmp_path)
    assert any("evil.py" in b for b in gates.gate_records_isolation())


def test_mine_gates_extracts_ids_from_nested_records(monkeypatch, tmp_path):
    mg = _load("ci_mine_nested", "ci/mine_gates.py")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "record.md").write_text("fix: FIX-NEST9 landed here")
    monkeypatch.setattr(mg, "RECORDS", tmp_path)
    assert "FIX-NEST9" in mg.extract_ids()["defects"]


@pytest.mark.parametrize("decoy", [
    "# def test_synthetic_decoy(): pass\n",
    'text = "def test_synthetic_decoy(): pass"\n',
    '"""def test_synthetic_decoy(): pass"""\n',
])
def test_mine_gates_requires_test_definitions_instead_of_text(monkeypatch, tmp_path, decoy):
    mg = _load("ci_mine_real_defs", "ci/mine_gates.py")
    (tmp_path / "test_synthetic.py").write_text(
        decoy + "def test_synthetic_real(): pass\n"
        "class TestSynthetic:\n def test_synthetic_method(self): pass\n")
    monkeypatch.setattr(mg, "TESTS", tmp_path)
    assert mg.test_names() == {"test_synthetic_real", "test_synthetic_method"}


@pytest.mark.parametrize(("relative", "source", "allowed"), [
    ("mcs_discord/cards.py", "def make():\n import discord\n return discord.ui.View()\n", True),
    ("mcs_discord/cards.py", "def make():\n import discord\n return discord.Embed(description='synthetic')\n", True),
    ("mcs_discord/cards.py", "import discord\nx = discord.Embed()\n", False),
    ("mcs_discord/actions.py", "def make():\n import discord\n return discord.Embed()\n", False),
    ("mcs_discord/cards.py", "import discord\n", False),
    ("other.py", "def make():\n import discord\n", False),
    ("mcs_discord/actions.py", "def make():\n import discord\n return discord.Client()\n", False),
    ("mcs_discord/actions.py", "def make():\n from discord import Client as Bot\n return Bot()\n", False),
    ("mcs_discord/actions.py", "def make():\n import discord as d\n return getattr(d, 'Client')()\n", False),
])
def test_sdk_gate_allows_only_lazy_host_ui(monkeypatch, tmp_path, relative, source, allowed):
    gates = _load("ci_sdk", "ci/gates.py")
    plugin = tmp_path / "plugin"
    path = plugin / relative
    path.parent.mkdir(parents=True)
    path.write_text(source)
    monkeypatch.setattr(gates, "PLUGIN", plugin)
    monkeypatch.setattr(gates, "_py_files", lambda *args: [path])
    assert bool(gates.gate_stdlib_only()) is not allowed


@pytest.mark.parametrize(("relative", "source", "allowed"), [
    ("mcs_discord/tasks.py", "import asyncio\nasync def poll():\n await asyncio.sleep(1)\n", True),
    ("other.py", "import asyncio\n", False),
    ("mcs_discord/actions.py", "import asyncio as a\nasync def run():\n await a.create_subprocess_exec('bad')\n", False),
    ("mcs_discord/delivery.py", "import asyncio\nasync def run():\n await asyncio.open_connection('host', 80)\n", False),
    ("mcs_discord/tasks.py", "import asyncio\nrun = getattr(asyncio, 'create_subprocess_exec')\n", False),
    ("mcs_discord/tasks.py", "from asyncio import create_subprocess_exec\n", False),
    ("mcs_discord/tasks.py", "import subprocess\n", False),
])
def test_adapter_async_gate_keeps_process_and_network_blocked(monkeypatch, tmp_path, relative, source, allowed):
    gates = _load("ci_async", "ci/gates.py")
    plugin = tmp_path / "plugin"
    path = plugin / relative
    path.parent.mkdir(parents=True)
    path.write_text(source)
    monkeypatch.setattr(gates, "PLUGIN", plugin)
    monkeypatch.setattr(gates, "_py_files", lambda *args: [path])
    assert bool(gates.gate_plugin_sandbox()) is not allowed


@pytest.mark.parametrize(("relative", "source", "allowed"), [
    ("discord/standalone.py", "def make():\n from discord.ext import commands\n return commands.Bot()\n", True),
    ("discord/standalone.py", "def make():\n from discord import Client\n return Client()\n", False),
    ("discord/standalone.py", "def make():\n from discord.ext import commands\n return commands.Cog()\n", False),
    ("discord/standalone.py", "def make():\n from discord import app_commands as a\n return a.Group()\n", False),
    # The independent file gets only the surface it uses.
    ("discord/standalone.py", "def make():\n from discord import app_commands\n"
     " return app_commands.command(name='synthetic')\n", False),
    ("discord/standalone.py", "def make():\n import discord\n return discord\n", True),
    ("discord/standalone.py", "def make():\n import discord\n from discord.ext import commands\n"
     " return discord, commands\n", True),
    # A bare from-imported name gets no wider access than the module form.
    ("discord/standalone.py", "def make():\n from discord import Intents\n"
     " return Intents(guilds=True)\n", False),
    ("discord/standalone.py", "def make():\n from discord import app_commands\n return app_commands\n", False),
    ("discord/standalone.py", "def make():\n from discord import Intents\n return Intents.none()\n", True),
    ("slack/standalone.py", "from asyncio import sleep\n", True),
    ("slack/standalone.py", "from asyncio import create_subprocess_exec\n", False),
    ("lineworks/actions.py", "from asyncio import open_connection as connect\n", False),
])
def test_from_import_cannot_bypass_sdk_and_asyncio_surface(monkeypatch, tmp_path, relative, source, allowed):
    gates = _load("ci_from_surface", "ci/gates.py")
    adapters = tmp_path / "adapters"
    path = adapters / relative
    path.parent.mkdir(parents=True)
    path.write_text(source)
    monkeypatch.setattr(gates, "ADAPTERS", adapters)
    monkeypatch.setattr(gates, "STANDALONE", tmp_path / "mcs_standalone")
    monkeypatch.setattr(gates, "_py_files", lambda *args: [path])
    assert bool(gates.gate_stdlib_only() + gates.gate_plugin_sandbox()) is not allowed


@pytest.mark.parametrize(("source", "hardcoded"), [
    ('target = cfg.get("notify_target") or "slack:C0123ABCDEF"\n', True),
    ('THREAD = "slack:G0123ABCDEF:1700000000.000100"\n', True),
    ('DM = "slack:W0123ABCDEF"\n', True),
    ('target = cfg.get("notify_target") or "discord:123456789012"\n', True),
    ('HELP = "hermes send target (e.g. slack:C0CHANNELID, discord:1234)"\n', False),
    ('HELP = "slack:C0CHANNELID: the channel to post to"\n', False),
    ('def same(target, cid):\n return target == "slack:" + cid\n', False),
    ('def build(cid):\n return f"slack:{cid}"\n', False),
])
def test_notify_gate_catches_baked_in_slack_destination(monkeypatch, tmp_path, source, hardcoded):
    gates = _load("ci_notify_literal", "ci/gates.py")
    path = tmp_path / "synthetic_notify.py"
    path.write_text(source)
    monkeypatch.setattr(gates, "_py_files", lambda *args: [path])
    assert bool(gates.gate_notify_fail_closed()) is hardcoded


def test_notify_gate_scans_independent_entry_points(monkeypatch):
    gates = _load("ci_notify_scope", "ci/gates.py")
    seen = []
    monkeypatch.setattr(gates, "_py_files", lambda *dirs: seen.extend(dirs) or [])
    gates.gate_notify_fail_closed()
    assert {gates.STANDALONE, gates.ROOT / "lineworks_adapter"} <= set(seen)


@pytest.mark.parametrize("filename", ["standalone.py"])
def test_independent_sdk_exception_keeps_core_and_ambient_secrets_blocked(monkeypatch, tmp_path, filename):
    gates = _load("ci_standalone_sdk", "ci/gates.py")
    adapters = tmp_path / "adapters"
    standalone = tmp_path / "mcs_standalone"
    path = adapters / "slack" / filename
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(gates, "ADAPTERS", adapters)
    monkeypatch.setattr(gates, "STANDALONE", standalone)
    monkeypatch.setattr(gates, "_py_files", lambda *args: [path])
    deferred = "def connect():\n from slack_sdk.web.async_client import AsyncWebClient\n"
    guard = ('import os\nasync def connect():\n'
             ' if "SLACK_CLIENT_ID" in os.environ and "SLACK_CLIENT_SECRET" in os.environ:\n'
             '  raise ValueError("slack_ambient_oauth_not_allowed")\n')
    path.write_text(deferred)
    assert gates.gate_stdlib_only() == []
    path.write_text("from slack_sdk.web.async_client import AsyncWebClient\n")
    assert gates.gate_stdlib_only()  # SDKs cannot load on core/plugin import
    path.write_text(guard)
    assert gates.gate_plugin_sandbox() == []
    path.write_text(guard + ' secret = os.environ["SLACK_BOT_TOKEN"]\n')
    assert gates.gate_plugin_sandbox()
    path.write_text(deferred)
    forbidden = adapters / "slack" / "actions.py"
    forbidden.write_text(deferred)
    monkeypatch.setattr(gates, "_py_files", lambda *args: [forbidden])
    assert gates.gate_stdlib_only()  # regular Hermes adapters gain no SDK ownership


@pytest.mark.parametrize(("source", "locked"), [
    ('"acquire_run_lock"\ndef write():\n return Ledger("synthetic.db")\n', False),
    ('def unused():\n acquire_run_lock()\n'
     'def write():\n return Ledger("synthetic.db")\n', False),
    ('def write():\n return Ledger("synthetic.db")\n'
     'def main():\n write()\n'
     'def locked():\n acquire_run_lock()\n write()\n', False),
    ('def write():\n acquire_run_lock()\n'
     ' return Ledger("synthetic.db")\n', True),
    ('def write():\n return Ledger("synthetic.db")\n'
     'def main():\n acquire_run_lock()\n return write()\n', True),
    ('def _lock():\n return acquire_run_lock()\n'
     'def write():\n return ledger.Ledger("synthetic.db")\n'
     'def main():\n _lock()\n return write()\n', True),
])
def test_writer_gate_checks_lock_on_each_caller_path(
        monkeypatch, tmp_path, source, locked):
    gates = _load("ci_writer", "ci/gates.py")
    path = tmp_path / "synthetic_writer.py"
    path.write_text(source)
    monkeypatch.setattr(gates, "_py_files", lambda *args: [path])
    assert bool(gates.gate_writer_lock()) is not locked


def test_suite_guard_denies_any_path_on_live_llm_authority():
    """/slots, /v1/models and a localhost spelling of the production
    llama-server are as live as the chat endpoint."""
    import bounded_http
    for url in ("http://127.0.0.1:8080/slots",
                "http://localhost:8080/v1/models"):
        with pytest.raises(RuntimeError, match="live LLM/Jev"):
            bounded_http.bounded_http_request(url, "GET", None, 1)


# ---------- module table: whole first sentence, subject included ----------

def test_update_readme_module_description_keeps_subject_and_hyphens(tmp_path):
    ur = _load("update_readme_docline", "scripts/development/update_readme.py")
    cases = {
        "a.py": ('"""Durable medication-event detail assessment."""',
                 "Durable medication-event detail assessment."),
        "b.py": ('"""Auto-metrics benchmark for the pipeline."""',
                 "Auto-metrics benchmark for the pipeline."),
        "c.py": ('"""MCS self-update — detection, apply, rollback."""',
                 "MCS self-update — detection, apply, rollback."),
        "d.py": ('"""Semantic audit gates: code-level checks and\n'
                 'the status decision."""',
                 "Semantic audit gates: code-level checks and the status "
                 "decision."),
    }
    for name, (src, expected) in cases.items():
        path = tmp_path / name
        path.write_text(src + "\n")
        assert ur._clean(ur._mod_docline(path)) == expected


def test_generated_module_table_publishes_docstring_subject(monkeypatch, tmp_path):
    ur = _load("update_readme_table", "scripts/development/update_readme.py")
    mcs = tmp_path / "mcs"
    mcs.mkdir()
    (mcs / "synthetic_render.py").write_text('"""Synthetic cards — display model."""\n')
    monkeypatch.setattr(ur, "ROOT", tmp_path)
    monkeypatch.setattr(ur, "MCS_DIR", mcs)
    monkeypatch.setattr(ur, "TESTS_DIR", tmp_path / "tests")
    assert "| `mcs/synthetic_render.py` | Synthetic cards — display model. |" in ur.gen_modules()


def test_generated_summary_is_cut_at_a_word_boundary():
    ur = _load("update_readme_cut", "scripts/development/update_readme.py")
    long = ("Synthetic drain engine (spec §1): the durable worker — claiming jobs, "
            "staged extraction and summary, retries, receipts and the final decision table.")
    cut = ur._first_sentence(long)
    assert len(cut) <= 120 and cut.endswith("…")
    assert cut.startswith("Synthetic drain engine (spec §1):")
    assert long.startswith(cut[:-1]) and not long[len(cut) - 1].isalnum()
    assert ur._first_sentence("Short synthetic summary.") == "Short synthetic summary."
    # Unspaced text after an early space must not collapse to the first word.
    cjk = "MCS の" + "合成" * 65
    assert ur._first_sentence(cjk) == cjk[:118] + "…"


def test_snapshot_write_exemption_is_only_preparation(monkeypatch, tmp_path):
    gates = _load("ci_snapshot_writer", "ci/gates.py")
    path = tmp_path / "core" / "snapshots.py"
    path.parent.mkdir()
    path.write_text("def _prepare_snapshot():\n sqlite3.connect('candidate')\n"
                    "def adjacent():\n sqlite3.connect('ledger')\n")
    monkeypatch.setattr(gates, "MCS", tmp_path)
    monkeypatch.setattr(gates, "_py_files", lambda *args: [path])
    errors = gates.gate_snapshot_readonly()
    assert len(errors) == 1 and ":4 " in errors[0]


@pytest.mark.parametrize('style', ['from_alias', 'module_alias', 'reexport'])
@pytest.mark.parametrize('unlocked', [False, True])
def test_writer_gate_resolves_split_aliases_without_hiding_unlocked_callers(monkeypatch, tmp_path, style, unlocked):
    gates = _load('ci_split_writer', 'ci/gates.py')
    writer = tmp_path / 'writer.py'
    writer.write_text('def write():\n return Ledger("synthetic.db")\n')
    caller = tmp_path / 'caller.py'
    files = [writer, caller]
    if style == 'module_alias':
        source = 'import writer as target\ndef main():\n acquire_run_lock()\n target.write()\n'
    elif style == 'reexport':
        facade = tmp_path / 'facade.py'
        facade.write_text('from writer import write as write\n')
        files.append(facade)
        source = 'from facade import write as save\ndef main():\n acquire_run_lock()\n save()\n'
    else:
        source = 'from writer import write as save\ndef main():\n acquire_run_lock()\n save()\n'
    caller.write_text(source)
    if unlocked:
        other = tmp_path / 'other.py'
        other.write_text('from writer import write as save\ndef unlocked():\n save()\n')
        files.append(other)
    monkeypatch.setattr(gates, '_py_files', lambda *args: files)
    assert bool(gates.gate_writer_lock()) is unlocked


@pytest.mark.parametrize('shadow', [
    'def acquire_run_lock():\n pass\n',
    'from unrelated import pretend as acquire_run_lock\n',
])
def test_writer_gate_does_not_treat_an_unrelated_lock_name_as_authority(monkeypatch, tmp_path, shadow):
    gates = _load('ci_shadow_lock', 'ci/gates.py')
    path = tmp_path / 'writer.py'
    path.write_text(shadow + 'def write():\n acquire_run_lock()\n return Ledger("synthetic.db")\n')
    monkeypatch.setattr(gates, '_py_files', lambda *args: [path])
    assert gates.gate_writer_lock()


def test_split_snapshot_writer_permission_stays_inside_the_moved_owner(monkeypatch, tmp_path):
    gates = _load('ci_split_snapshot', 'ci/gates.py')
    path = tmp_path / 'ops/update/update_restore.py'
    path.parent.mkdir(parents=True)
    path.write_text('def _reconcile_restored():\n return Ledger("synthetic.db")\n'
                    'def _cancel_unsent_notices():\n return sqlite3.connect("synthetic.db")\n')
    monkeypatch.setattr(gates, 'MCS', tmp_path)
    monkeypatch.setattr(gates, '_py_files', lambda *args: [path])
    assert gates.gate_snapshot_readonly() == []
    with path.open('a') as out:
        out.write('def unrelated():\n Ledger("synthetic.db")\n sqlite3.connect("synthetic.db")\n')
    assert len(gates.gate_snapshot_readonly()) == 2


def test_split_provisioning_permission_stays_inside_three_moved_functions(monkeypatch, tmp_path):
    gates = _load('ci_split_platform', 'ci/gates.py')
    path = tmp_path / 'ops/setup/setup_integration.py'
    path.parent.mkdir(parents=True)
    path.write_text('def _apply_standalone_credentials():\n return "SLACK_BOT_TOKEN"\n')
    monkeypatch.setattr(gates, 'MCS', tmp_path)
    monkeypatch.setattr(gates, '_py_files', lambda *args: [path])
    assert gates.gate_no_direct_platform_api() == []
    with path.open('a') as out:
        out.write('def unrelated():\n return "SLACK_BOT_TOKEN"\n')
    assert gates.gate_no_direct_platform_api()
