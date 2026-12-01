"""Hook PostToolUse (legion) : projette chaque battle dans l'index fleet
global a chaque ecriture de son battle.json.

Multi-repo : chaque depot est autonome (etat local `.legion/`). L'index global
vit dans `~/.claude/legion/fleet.d/` (base surchargeable via env var
`LEGION_FLEET`, regle unique dans `scripts/fleet_paths.py` : dossier de base, ou
dossier parent d'une valeur en `.json`), lu par `/fleet` et par toute UI.

Declencheur : un Edit/Write/MultiEdit dont le `file_path` se termine par
`battle.json` sous `.legion/battles/<id>/`. On (re)calcule la phase courante et
on ecrit l'entree. Cle = `<repo_path>::<battle_id>` (deux depots peuvent partager
un meme id date-ticket).

Concurrence (multi-Claude) : **un fichier shard par battle** dans `fleet.d/`
(`<sha1(cle)>.json`), ecrit atomiquement (temp + os.replace). Aucun
read-modify-write partage => pas de lost update, meme si N sessions ecrivent en
parallele : chacune ne touche QUE son propre shard. Les lecteurs (`read_fleet`,
`/fleet`) agregent les shards a la lecture. L'ancien fichier unique `fleet.json`
est migre en shards puis supprime (best-effort, idempotent).

Tests CLI :
    py fleet_sync.py --self-test
    py fleet_sync.py --migrate-legacy   # eclate un ancien fleet.json en shards
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

WRITE_TOOLS = ("Edit", "Write", "MultiEdit")
# Liste des phases : source unique `scripts/battle_state.py` (GH#69), pas de copie de repli.
# Chemin resolu depuis `__file__` (jamais le cwd). Si l'import echoue (installation
# incomplete), le hook ne fait rien (exit 0 + stderr) et son --self-test echoue (exit 1) :
# un hook ne doit jamais planter la session, mais la panne doit se voir.
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
_IMPORT_ERROR: str | None = None
try:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    from battle_state import PHASES as _PHASES, is_aborted as _is_aborted
    import fleet_paths as _fleet_paths  # regle unique LEGION_FLEET (stdlib seule)
    PHASE_ORDER = list(_PHASES)
except Exception as _exc:  # ImportError, SyntaxError du module... jamais planter a l'import
    _IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"
    PHASE_ORDER = []

    def _is_aborted(battle) -> bool:  # repli (GH#75) : même règle que battle_state.is_aborted
        return isinstance(battle, dict) and battle.get("aborted") is not None

    class _FleetPathsUnavailable:  # installation incomplete : main() sort avant tout appel
        def __getattr__(self, name):
            raise RuntimeError(f"fleet_paths indisponible ({_IMPORT_ERROR})")

    _fleet_paths = _FleetPathsUnavailable()


def _state_base() -> Path:
    """Racine du state global (`LEGION_FLEET`, regle de `scripts/fleet_paths.py`)."""
    return _fleet_paths.fleet_base()


def _fleet_dir() -> Path:
    """Dossier des shards (un fichier JSON par battle)."""
    return _fleet_paths.fleet_dir()


def _legacy_fleet_path() -> Path:
    """Ancien fichier unique, lu/migre puis supprime."""
    return _fleet_paths.legacy_fleet_path()


def _repo_key_path(repo_root: Path) -> str:
    """`repo_path` canonique de la cle de shard (B23) : chemin absolu resolu, pour que
    `--repo .` et le chemin absolu d'un meme depot visent le meme shard."""
    try:
        return str(Path(repo_root).resolve())
    except OSError:
        return str(Path(repo_root).absolute())


def _shard_name(key: str) -> str:
    """Nom de fichier stable et sur pour une cle `<repo_path>::<id>` (qui contient
    `:` et `\\`, illegaux sous Windows). Deterministe => meme battle, meme shard."""
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16] + ".json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _current_phase(phases: dict) -> tuple[str, str]:
    """Retourne (phase, status) : la phase in_progress si elle existe, sinon la
    derniere phase done, sinon la premiere. Status de cette phase."""
    in_progress = [p for p in PHASE_ORDER if (phases.get(p) or {}).get("status") == "in_progress"]
    if in_progress:
        p = in_progress[-1]
        return p, "in_progress"
    blocked = [p for p in PHASE_ORDER if (phases.get(p) or {}).get("status") == "blocked"]
    if blocked:
        p = blocked[-1]
        return p, "blocked"
    done = [p for p in PHASE_ORDER if (phases.get(p) or {}).get("status") == "done"]
    if done:
        p = done[-1]
        return p, "done"
    return PHASE_ORDER[0], (phases.get(PHASE_ORDER[0]) or {}).get("status", "pending")


def _battle_status(phases: dict, aborted: bool = False) -> str:
    """État GLOBAL de la battle (vs phase courante), pour filtrer terminé/en cours :
    `aborted` si la battle est abandonnée (prime sur `closed`),
    `closed` si la rétro est faite, sinon `blocked` si la phase courante l'est,
    sinon `active`. Dérivé des phases — jamais stocké en double dans battle.json."""
    if aborted:
        return "aborted"
    if (phases.get("reflect") or {}).get("status") == "done":
        return "closed"
    _, status = _current_phase(phases)
    return "blocked" if status == "blocked" else "active"


def _battle_dir_from_path(file_path: str) -> Path | None:
    """Si file_path pointe un battle.json sous .legion/battles/<id>/, retourne
    le dossier de la battle, sinon None."""
    p = Path(file_path.replace("\\", "/"))
    if p.name != "battle.json":
        return None
    if p.parent.parent.name != "battles":
        return None
    return p.parent


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        if os.path.exists(tmp):
            os.remove(tmp)


def upsert(battle_dir: Path, repo_root: Path, fleet_dir: Path) -> bool:
    """Ecrit le shard de CETTE battle (un fichier dedie). Aucune lecture/reecriture
    d'un index partage => sur en concurrence multi-sessions. Retourne True si ecrit.
    Projette aussi `slices_done` / `slices_total` quand la battle declare des slices, et
    `pr_state` / `ci` quand `delivery` porte ces cles (absentes pour une battle legacy)."""
    battle = _read_json(battle_dir / "battle.json")
    if battle is None:
        return False
    battle_id = battle.get("id") or battle_dir.name
    repo_path = _repo_key_path(repo_root)
    phases = battle.get("phases") or {}
    phase, status = _current_phase(phases)
    delivery = battle.get("delivery")
    if not isinstance(delivery, dict):
        delivery = {}
    key = f"{repo_path}::{battle_id}"

    entry = {
        "id": battle_id,
        "repo": battle.get("repo") or Path(repo_path).name,
        "repo_path": repo_path,
        "ticket": battle.get("ticket"),
        "title": battle.get("title"),
        "profile": battle.get("profile"),
        "phase": phase,
        "status": status,
        "battle_status": _battle_status(phases, aborted=_is_aborted(battle)),
        "pr_url": delivery.get("pr_url"),
        "updated": _now_iso(),
    }
    for k in ("pr_state", "ci"):  # GH#74 : projetes des que la cle existe (meme a null)
        if k in delivery:
            entry[k] = delivery[k]
    entry.update(_slice_counts(battle.get("slices")))  # absent si pas de slices
    entry.update(_read_usage(battle_dir))  # tokens_total, tokens, skills (snapshot)
    _atomic_write(fleet_dir / _shard_name(key), entry)
    return True


def _slice_counts(slices) -> dict:
    """Compteurs de slices pour le shard (lecture defensive, jamais d'exception).
    Liste non vide -> {slices_total, slices_done} sur les seules entrees dict ; sinon {}."""
    if not isinstance(slices, list) or not slices:
        return {}
    entries = [s for s in slices if isinstance(s, dict)]
    return {
        "slices_total": len(entries),
        "slices_done": sum(1 for s in entries if s.get("status") == "done"),
    }


def _read_usage(battle_dir: Path) -> dict:
    """Agrege `usage.jsonl` (ecrit par usage_track.py) : tokens cumules + skills
    uniques. Snapshot rafraichi a chaque ecriture de battle.json. {} si absent.
    L'entete `tokens_total` = somme des 4 compteurs (input, output, cache_read,
    cache_creation) : avec le prompt caching, input seul est quasi nul (GH#180)."""
    tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
    skills, seen = [], set()
    try:
        with open(battle_dir / "usage.jsonl", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                for k in tokens:
                    tokens[k] += (rec.get("tokens") or {}).get(k) or 0
                for sk in rec.get("skills") or []:
                    if sk not in seen:
                        seen.add(sk)
                        skills.append(sk)
    except OSError:
        return {}
    return {"tokens_total": sum(tokens.values()), "tokens": tokens, "skills": skills}


def read_fleet(fleet_dir: Path) -> list:
    """Agrege tous les shards en une liste d'entrees. Ignore les shards illisibles
    (best-effort). C'est la lecture que `/fleet` et une UI doivent reproduire."""
    if not fleet_dir.is_dir():
        return []
    out = {}
    for shard in sorted(fleet_dir.glob("*.json")):
        entry = _read_json(shard)
        if isinstance(entry, dict) and entry.get("id"):
            out[f"{entry.get('repo_path')}::{entry['id']}"] = entry
    return list(out.values())


def _migrate_legacy(fleet_dir: Path, legacy_path: Path) -> None:
    """Eclate un ancien `fleet.json` unique en shards, puis le supprime. Idempotent
    (cle deterministe ; on n'ecrase pas un shard plus recent) et tolerant aux
    courses (best-effort)."""
    if not legacy_path.is_file():
        return
    legacy = _read_json(legacy_path) or {}
    for entry in legacy.get("battles", []):
        key = f"{entry.get('repo_path')}::{entry.get('id')}"
        shard = fleet_dir / _shard_name(key)
        if not shard.exists():
            _atomic_write(shard, entry)
    try:
        legacy_path.unlink()
    except OSError:
        pass


def main() -> int:
    if "--self-test" in sys.argv:
        return _self_test()

    if _IMPORT_ERROR is not None:
        print(
            "fleet_sync: installation legion incomplete (scripts/battle_state.py "
            f"introuvable) : synchro fleet ignoree ({_IMPORT_ERROR})",
            file=sys.stderr,
        )
        return 0

    fleet_dir = _fleet_dir()
    try:
        _migrate_legacy(fleet_dir, _legacy_fleet_path())  # best-effort, idempotent
    except OSError:
        pass
    if "--migrate-legacy" in sys.argv:
        return 0  # migration ponctuelle a la demande (pas de lecture stdin)

    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError, UnicodeDecodeError):
        return 0

    # B26 : JSON valide mais pas de la forme attendue (`[]`, `null`, `tool_input` chaine,
    # `file_path` null...) -> on ignore, jamais d'exception (exit 0).
    if not isinstance(data, dict) or data.get("tool_name") not in WRITE_TOOLS:
        return 0
    tool_input = data.get("tool_input")
    file_path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if not isinstance(file_path, str) or not file_path:
        return 0
    battle_dir = _battle_dir_from_path(file_path)
    if battle_dir is None:
        return 0

    # Racine repo = parent de .legion. battle_dir = <repo>/.legion/battles/<id>
    repo_root = battle_dir.parent.parent.parent
    try:
        upsert(battle_dir, repo_root, fleet_dir)
    except OSError:
        pass  # best-effort : ne jamais casser l'edition pour un sync d'index
    return 0


def _t_battle_status_aborted() -> None:
    assert _battle_status({"build": {"status": "in_progress"}}, aborted=True) == "aborted"
    assert _battle_status({"reflect": {"status": "done"}}, aborted=True) == "aborted"
    assert _battle_status({"reflect": {"status": "done"}}) == "closed"


def _t_upsert_aborted() -> None:
    with tempfile.TemporaryDirectory() as d:
        base = Path(d)
        bp = base / "r" / ".legion" / "battles" / "b9"
        bp.mkdir(parents=True)
        (bp / "battle.json").write_text(json.dumps(
            {"id": "b9", "phases": {"build": {"status": "in_progress"}},
             "aborted": {"at": "T", "reason": None}}), encoding="utf-8")
        assert upsert(bp, base / "r", base / "fleet.d")
        shard = next(e for e in read_fleet(base / "fleet.d") if e["id"] == "b9")
        assert shard["battle_status"] == "aborted", shard


def _t_upsert_pr_fields() -> None:
    with tempfile.TemporaryDirectory() as d:
        base = Path(d)

        def shard_for(bid: str, delivery) -> dict:
            bp = base / "r" / ".legion" / "battles" / bid
            bp.mkdir(parents=True)
            (bp / "battle.json").write_text(json.dumps(
                {"id": bid, "phases": {"build": {"status": "in_progress"}},
                 "delivery": delivery}), encoding="utf-8")
            assert upsert(bp, base / "r", base / "fleet.d")
            return next(e for e in read_fleet(base / "fleet.d") if e["id"] == bid)

        s = shard_for("b1", {"pr_url": "u", "pr_state": "merged", "ci": "pass"})
        assert s["pr_state"] == "merged" and s["ci"] == "pass", s
        s = shard_for("b2", {"pr_url": "u"})   # legacy : cles absentes
        assert "pr_state" not in s and "ci" not in s, s
        s = shard_for("b3", {"pr_url": "u", "pr_state": "open", "ci": None})
        assert s["pr_state"] == "open" and "ci" in s and s["ci"] is None, s
        s = shard_for("b4", "chaine")   # delivery malforme : jamais d'exception
        assert s["pr_url"] is None and "ci" not in s, s


def _t_repo_key_normalized() -> None:
    """B23 : `--repo .` (relatif) et chemin absolu d'un meme depot -> UN seul shard."""
    with tempfile.TemporaryDirectory() as d:
        base = Path(d).resolve()
        repo = base / "r"
        bp = repo / ".legion" / "battles" / "b1"
        bp.mkdir(parents=True)
        (bp / "battle.json").write_text(json.dumps(
            {"id": "b1", "phases": {"build": {"status": "in_progress"}}}), encoding="utf-8")
        fleet_dir = base / "fleet.d"
        cwd = os.getcwd()
        try:
            os.chdir(repo)
            assert upsert(Path(".legion/battles/b1"), Path("."), fleet_dir)
        finally:
            os.chdir(cwd)
        assert upsert(bp, repo, fleet_dir)
        assert upsert(bp, base / "r" / ".." / "r", fleet_dir)
        shards = list(fleet_dir.glob("*.json"))
        assert len(shards) == 1, shards
        entry = _read_json(shards[0])
        assert entry["repo_path"] == str(repo) and entry["repo"] == "r", entry


def _run_main(stdin_text: str) -> int:
    _argv, sys.argv = sys.argv, [sys.argv[0]]
    _stdin, sys.stdin = sys.stdin, io.StringIO(stdin_text)
    try:
        return main()
    finally:
        sys.stdin, sys.argv = _stdin, _argv


def _t_stdin_not_object() -> None:
    """B26 : JSON valide mais pas de la forme attendue -> exit 0, rien d'ecrit."""
    prev = os.environ.get("LEGION_FLEET")
    try:
        with tempfile.TemporaryDirectory() as d:
            os.environ["LEGION_FLEET"] = d
            for raw in ("[]", "null", "42", '"x"',
                        '{"tool_name": "Write", "tool_input": "chaine"}',
                        '{"tool_name": "Write", "tool_input": {"file_path": null}}',
                        '{"tool_name": "Write", "tool_input": {"file_path": 3}}',
                        '{"tool_name": "Write", "tool_input": null}'):
                assert _run_main(raw) == 0, raw
            assert not list(Path(d).rglob("*.json")), list(Path(d).rglob("*"))
    finally:
        if prev is None:
            os.environ.pop("LEGION_FLEET", None)
        else:
            os.environ["LEGION_FLEET"] = prev


def _t_cross_readers_same_base() -> None:
    """Contrat partage : sous une meme valeur de LEGION_FLEET (dossier canonique ou ancien
    chemin de fleet.json), le hook ecrit le shard la ou eval.py le lit, et plugin_retex.py
    ecrit son journal sous la meme base. CLI reels (subprocess)."""
    import subprocess
    scripts = _SCRIPTS_DIR
    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve()
        bp = root / "repo" / ".legion" / "battles" / "bx"
        bp.mkdir(parents=True)
        (bp / "battle.json").write_text(json.dumps(
            {"id": "bx", "phases": {"reflect": {"status": "done"}}}), encoding="utf-8")
        entries = root / "entries.json"
        entries.write_text(json.dumps([{"plugin": "legion", "observation": "o",
                                        "suggestion": "s"}]), encoding="utf-8")
        for value, base in ((root / "b0", root / "b0"),
                            (root / "b1" / "fleet.json", root / "b1")):
            env = dict(os.environ, LEGION_FLEET=str(value))
            hook = subprocess.run(
                [sys.executable, str(Path(__file__).resolve())],
                input=json.dumps({"tool_name": "Write",
                                  "tool_input": {"file_path": str(bp / "battle.json")}}),
                capture_output=True, text=True, env=env, timeout=60)
            assert hook.returncode == 0, hook.stderr
            shards = list((base / "fleet.d").glob("*.json"))
            assert len(shards) == 1, (value, list(root.rglob("*")))
            probe = subprocess.run(
                [sys.executable, "-c",
                 "import sys; sys.path.insert(0, sys.argv[1]); import eval as e; "
                 "print(len(e._iter_shards()))", str(scripts)],
                capture_output=True, text=True, env=env, timeout=60)
            assert probe.returncode == 0 and probe.stdout.strip() == "1", (value, probe)
            retex = subprocess.run(
                [sys.executable, str(scripts / "plugin_retex.py"), "append",
                 "--file", str(entries)],
                capture_output=True, text=True, env=env, timeout=60)
            assert retex.returncode == 0, retex.stderr
            assert (base / "plugin-retex.jsonl").is_file(), (value, list(root.rglob("*")))


def _self_test() -> int:
    global _IMPORT_ERROR
    if _IMPORT_ERROR is not None:
        print(f"FAIL: import de scripts/battle_state.py impossible ({_IMPORT_ERROR})", file=sys.stderr)
        return 1
    import battle_state
    assert PHASE_ORDER == list(battle_state.PHASES), PHASE_ORDER  # source unique
    assert _current_phase({"plan": {"status": "done"}, "build": {"status": "in_progress"}}) == ("build", "in_progress")
    assert _current_phase({"plan": {"status": "done"}}) == ("plan", "done")
    assert _current_phase({"review": {"status": "blocked"}}) == ("review", "blocked")
    # lint (tete de cascade) : un blocage lint est la phase courante, pas « build done »
    assert _current_phase({"build": {"status": "done"}, "lint": {"status": "blocked"}}) == ("lint", "blocked")
    assert _current_phase({"build": {"status": "done"}, "lint": {"status": "done"}}) == ("lint", "done")
    # security (optionnelle, fin de cascade) : un blocage securite est visible
    assert _current_phase({"test": {"status": "done"}, "security": {"status": "blocked"}}) == ("security", "blocked")
    assert _battle_status({"reflect": {"status": "done"}}) == "closed"
    assert _battle_status({"review": {"status": "blocked"}}) == "blocked"
    assert _battle_status({"build": {"status": "in_progress"}}) == "active"
    assert _battle_status({}) == "active"
    assert _current_phase({"deliver": {"status": "done"}}) == ("deliver", "done")
    # address (optionnelle, post-deliver) : in_progress => phase courante
    assert _current_phase({"deliver": {"status": "done"}, "address": {"status": "in_progress"}}) == ("address", "in_progress")
    # address jamais jouée (absente) : transparente, reflect=done => closed
    assert _battle_status({"deliver": {"status": "done"}, "reflect": {"status": "done"}}) == "closed"
    _t_battle_status_aborted()
    assert _battle_dir_from_path("x/.legion/battles/b1/battle.json").name == "b1"
    assert _battle_dir_from_path("x/src/foo.cs") is None
    assert _shard_name("a::b") == _shard_name("a::b") and _shard_name("a::b").endswith(".json")
    assert _shard_name("a::b") != _shard_name("a::c")

    with tempfile.TemporaryDirectory() as d:
        base = Path(d)
        fleet_dir = base / "fleet.d"
        legacy = base / "fleet.json"
        legacy.write_text(json.dumps({"battles": [
            {"id": "old", "repo_path": "R", "phase": "reflect", "status": "done"}]}), encoding="utf-8")
        _migrate_legacy(fleet_dir, legacy)
        assert not legacy.exists()                       # legacy consommé
        # deux battles distinctes -> deux shards, aucun n'écrase l'autre
        for bid in ("b1", "b2"):
            bp = base / bid / ".legion" / "battles" / bid
            bp.mkdir(parents=True)
            (bp / "battle.json").write_text(
                json.dumps({"id": bid, "phases": {"build": {"status": "in_progress"}}}), encoding="utf-8")
            upsert(bp, base / bid, fleet_dir)
        ids = {e["id"] for e in read_fleet(fleet_dir)}
        assert {"old", "b1", "b2"} <= ids, ids           # rien de perdu

        # usage.jsonl -> tokens/skills agrégés dans le shard
        bp1 = base / "b1" / ".legion" / "battles" / "b1"
        (bp1 / "usage.jsonl").write_text(
            json.dumps({"scope": "subagent", "skills": ["scaffold"], "tokens": {"input": 100, "output": 20,
                                                                         "cache_read": 1000, "cache_creation": 200}}) + "\n"
            + json.dumps({"scope": "main", "skills": ["scaffold", "build-fix"], "tokens": {"input": 10, "output": 5}}) + "\n",
            encoding="utf-8")
        usage = _read_usage(bp1)
        assert usage["tokens_total"] == 1335, usage         # 100+20+1000+200+10+5 (GH#180 : cache compris)
        assert usage["skills"] == ["scaffold", "build-fix"], usage  # dédupliqué, ordre conservé
        upsert(bp1, base / "b1", fleet_dir)
        b1 = next(e for e in read_fleet(fleet_dir) if e["id"] == "b1")
        assert b1["tokens_total"] == 1335 and b1["skills"] == ["scaffold", "build-fix"]
        assert b1["battle_status"] == "active", b1
        assert "slices_total" not in b1 and "slices_done" not in b1, b1  # pas de slices -> absents

        # slices -> compteurs dans le shard (entrees malformees ignorees)
        bj = json.loads((bp1 / "battle.json").read_text(encoding="utf-8"))
        bj["slices"] = [{"id": "slice-1", "status": "done"}, {"id": "slice-2", "status": "pending"}, "x"]
        (bp1 / "battle.json").write_text(json.dumps(bj), encoding="utf-8")
        upsert(bp1, base / "b1", fleet_dir)
        b1 = next(e for e in read_fleet(fleet_dir) if e["id"] == "b1")
        assert b1["slices_total"] == 2 and b1["slices_done"] == 1, b1
        bj["slices"] = "slice-1"  # type invalide -> cles absentes, aucune exception
        (bp1 / "battle.json").write_text(json.dumps(bj), encoding="utf-8")
        upsert(bp1, base / "b1", fleet_dir)
        b1 = next(e for e in read_fleet(fleet_dir) if e["id"] == "b1")
        assert "slices_total" not in b1 and "slices_done" not in b1, b1

    # repli simule (import echoue) : main() ne fait rien, exit 0, avertit sur stderr, n'ecrit rien
    saved, _IMPORT_ERROR = _IMPORT_ERROR, "ImportError: simule"
    _argv, sys.argv = sys.argv, [sys.argv[0]]
    _stderr, sys.stderr = sys.stderr, io.StringIO()
    _stdin, sys.stdin = sys.stdin, io.StringIO(json.dumps(
        {"tool_name": "Write", "tool_input": {"file_path": "x/.legion/battles/z/battle.json"}}))
    try:
        with tempfile.TemporaryDirectory() as d2:
            prev = os.environ.get("LEGION_FLEET")
            os.environ["LEGION_FLEET"] = str(Path(d2) / "fleet.json")
            try:
                rc = main()
            finally:
                if prev is None:
                    os.environ.pop("LEGION_FLEET", None)
                else:
                    os.environ["LEGION_FLEET"] = prev
            wrote = list(Path(d2).rglob("*"))
        warned = sys.stderr.getvalue()
    finally:
        sys.stderr, sys.stdin, sys.argv, _IMPORT_ERROR = _stderr, _stdin, _argv, saved
    assert rc == 0 and not wrote and "installation legion incomplete" in warned, (rc, wrote, warned)

    _t_upsert_aborted()
    _t_upsert_pr_fields()
    _t_repo_key_normalized()
    _t_stdin_not_object()
    _t_cross_readers_same_base()
    print("OK: fleet_sync self-test passed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
