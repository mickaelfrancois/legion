"""Hook PreToolUse (legion) : mode `careful` -- avertit sur les commandes
destructrices SANS bloquer.

Active uniquement si une battle est active et que son `guard.careful` est vrai
(pose par `/careful`). Dans ce mode, une commande Bash/PowerShell qui matche un
motif destructeur declenche un avertissement JSON stdout (systemMessage + additionalContext, exit 0 -- jamais de blocage,
contrairement a `guard.py`). Objectif : faire reflechir, pas empecher.

Analyse par segment de commande (B30) : options separees ou longues (`rm -r -f`,
`--recursive --force`), options globales de git, refspec `+branche`, `checkout .`,
`restore` sans `--staged` ; un segment de recherche (`grep`, `rg`, `git grep`/`log`) n'est
jamais signale. Entree illisible ou de forme inattendue (B9) : exit 0 silencieux.

Tests CLI :
    py careful.py --self-test
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

# Lecteur partage de la battle active (source unique : scripts/battle_state.py, GH#85).
# Chemin resolu depuis `__file__` (jamais le cwd). Si l'import echoue (installation
# incomplete), le hook ne plante pas : il se desactive (jamais de blocage) et son
# --self-test echoue (exit 1).
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
_IMPORT_ERROR: str | None = None
try:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    from battle_state import guard_of, resolve_battle, resolve_state_root
except Exception as _exc:  # ImportError, SyntaxError du module... jamais planter a l'import
    _IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

SHELL_TOOLS = ("Bash", "PowerShell")

# Motifs destructeurs (regex, libelle). Defauts -- ajustables selon la pratique.
DESTRUCTIVE = [
    (re.compile(r"\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r", re.I), "rm -rf"),
    (re.compile(r"\bgit\s+reset\s+--hard", re.I), "git reset --hard"),
    (re.compile(r"\bgit\s+push\b.*(--force|\s-f\b)", re.I), "git push --force"),
    (re.compile(r"\bgit\s+clean\s+-[a-z]*f", re.I), "git clean -f"),
    (re.compile(r"\bgit\s+checkout\s+--\s", re.I), "git checkout -- (discard)"),
    (re.compile(r"Remove-Item\b.*-Recurse\b.*-Force|Remove-Item\b.*-Force\b.*-Recurse", re.I), "Remove-Item -Recurse -Force"),
    (re.compile(r"\bdotnet\s+ef\s+database\s+drop", re.I), "dotnet ef database drop"),
    (re.compile(r"\bDROP\s+(TABLE|DATABASE|SCHEMA)\b", re.I), "DROP TABLE/DATABASE"),
    (re.compile(r"\bTRUNCATE\s+TABLE\b", re.I), "TRUNCATE TABLE"),
]


# Analyse par segment (B30) : options separees (`rm -r -f`), longues (`--recursive --force`),
# options globales de git (`git -C . reset --hard`), refspec forcee (`+main`), `checkout .`,
# `restore` sans `--staged`. Les motifs SQL sont ignores dans un segment de recherche
# (`grep -rn "DROP TABLE" src` n'est pas destructeur).
_SQL_PATTERNS = [p for p in DESTRUCTIVE if p[1] in ("DROP TABLE/DATABASE", "TRUNCATE TABLE")]
_SEARCH_TOOLS = frozenset({"grep", "egrep", "fgrep", "rg", "ag", "ack", "findstr", "select-string",
                           "sls", "git-grep"})
_SEGMENT_PREFIXES = frozenset({"sudo", "doas", "env", "nice", "nohup", "time", "command", "builtin",
                               "exec", "xargs", "timeout", "noglob", "nocorrect", "setsid", "ionice",
                               "stdbuf", "!", "{", "(", "if", "then", "else", "elif", "do", "while",
                               "until"})
_GIT_GLOBAL_ARG = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _segments(command: str) -> list[list[str]] | None:
    """Segments de commande (mots) separes par `;`, `|`, `&&`, `||`, `&`, saut de ligne.
    None si la commande n'est pas decoupable (quote non fermee...)."""
    import shlex
    try:
        lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return None
    segs: list[list[str]] = [[]]
    for w in words:
        if w and set(w) <= set(";&|()"):
            segs.append([])
        else:
            segs[-1].append(w)
    return [s for s in segs if s]


def _segment_name(words: list[str]) -> tuple[str | None, list[str]]:
    """(nom de commande, arguments) d'un segment, prefixes (`sudo`, `env`...) et affectations sautes."""
    i = 0
    while i < len(words):
        w = words[i]
        name = w.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if _ASSIGN.match(w) or (i > 0 and w.startswith("-") and words[i - 1].replace("\\", "/")
                                .rsplit("/", 1)[-1].casefold() in _SEGMENT_PREFIXES):
            i += 1
        elif name in _SEGMENT_PREFIXES:
            i += 1
        else:
            return name.removesuffix(".exe"), words[i + 1:]
    return None, []


def _short_flags(args: list[str]) -> set[str]:
    return {ch for a in args if a.startswith("-") and not a.startswith("--") for ch in a[1:]}


def _segment_label(words: list[str]) -> str | None:
    name, args = _segment_name(words)
    if name == "rm":
        flags = _short_flags(args)
        recursive = bool(flags & {"r", "R"}) or "--recursive" in args
        force = "f" in flags or "--force" in args
        if recursive and force:
            return "rm -rf"
    if name == "git":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in _GIT_GLOBAL_ARG else 1
        sub, rest = (args[i], args[i + 1:]) if i < len(args) else (None, [])
        flags = _short_flags(rest)
        if sub == "reset" and "--hard" in rest:
            return "git reset --hard"
        if sub == "push" and ("f" in flags or any(a.startswith("--force") or a == "--mirror"
                                                  for a in rest)
                              or any(a.startswith("+") for a in rest)):
            return "git push --force"
        if sub == "clean" and ("f" in flags or "--force" in rest):
            return "git clean -f"
        if sub == "checkout" and ("--" in rest or "." in rest or "f" in flags or "--force" in rest):
            return "git checkout -- (discard)"
        if sub == "restore" and not ({"--staged", "-S"} & set(rest) and not {"--worktree", "-W"} & set(rest)):
            return "git restore (discard)"
    return None


def _careful_active(repo_root: Path, data: dict | None = None) -> bool:
    """Battle de la session du payload (GH#170) : liaison de session, sinon pointeur ;
    session `foreign` ou sans battle -> inactif."""
    _bid, battle, _source = resolve_battle(repo_root, data if isinstance(data, dict) else {})
    if battle is None:
        return False
    guard, valid = guard_of(battle)  # GH#104 : bloc invalide -> careful inactif
    return valid and bool(guard.get("careful"))


def _command_text(data: dict) -> str:
    inp = data.get("tool_input")
    return str(inp.get("command", "")) if isinstance(inp, dict) else ""


def _match(command: str):
    segs = _segments(command)
    if segs is None:   # non decoupable : motifs bruts sur toute la commande
        for pattern, label in DESTRUCTIVE:
            if pattern.search(command):
                return label
        return None
    for words in segs:
        name, args = _segment_name(words)
        sub = next((a for a in args if not a.startswith("-")), None) if name == "git" else None
        if name in _SEARCH_TOOLS or sub in ("grep", "log"):
            continue   # recherche : `grep -rn "DROP TABLE" src` ne detruit rien
        label = _segment_label(words)
        if label:
            return label
        text = " ".join(words)
        for pattern, label in DESTRUCTIVE:
            if pattern.search(text):
                return label
    return None


def _handle(data, repo_root: Path) -> tuple[int, str]:
    """Decision du hook : (exit_code, message stderr). Ne bloque jamais (exit 0)."""
    if not isinstance(data, dict) or data.get("tool_name") not in SHELL_TOOLS:
        return 0, ""
    if _IMPORT_ERROR is not None:
        return 0, f"[careful] careful desactive : installation legion incomplete ({_IMPORT_ERROR})."
    if not _careful_active(repo_root, data):
        return 0, ""
    label = _match(_command_text(data))
    if label:
        return 0, (
            f"[careful] Commande destructrice detectee : {label}.\n"
            f"Mode `careful` actif sur la battle -- verifie l'intention avant de "
            f"valider. (Cet avertissement ne bloque pas.)"
        )
    return 0, ""


def _t_careful_match() -> None:
    assert _match("rm -rf build") == "rm -rf"
    assert _match("git push --force origin main") == "git push --force"
    assert _match("dotnet build") is None
    assert _match("Remove-Item -Recurse -Force .\\bin") is not None


def _t_careful_patterns_b30() -> None:
    """B30 : variantes destructrices detectees ; recherche d'un motif SQL/rm non signalee."""
    detected = {
        "rm -r -f x": "rm -rf", "rm --recursive --force x": "rm -rf", "rm -R -f x": "rm -rf",
        "sudo rm -fr x": "rm -rf", "ls && rm -r --force x": "rm -rf",
        "git -C . reset --hard": "git reset --hard", "git reset --hard HEAD~1": "git reset --hard",
        "git push origin +main": "git push --force", "git push -f": "git push --force",
        "git push --force-with-lease": "git push --force",
        "git checkout .": "git checkout -- (discard)", "git checkout -- f": "git checkout -- (discard)",
        "git restore .": "git restore (discard)", "git restore --worktree --staged f": "git restore (discard)",
        "git clean -fd": "git clean -f", "sqlcmd -Q 'DROP TABLE x'": "DROP TABLE/DATABASE",
        "dotnet ef database drop -f": "dotnet ef database drop",
        "echo 'unclosed rm -rf x": "rm -rf",   # non decoupable : motifs bruts
    }
    for cmd, label in detected.items():
        assert _match(cmd) == label, (cmd, _match(cmd))
    for cmd in ('grep -rn "DROP TABLE" src', "rg 'rm -rf' docs", "git grep 'TRUNCATE TABLE'",
                "git log -S 'DROP TABLE'", "git restore --staged f", "git push origin main",
                "git checkout main", "rm -r x", "rm -f x", "dotnet build"):
        assert _match(cmd) is None, (cmd, _match(cmd))


def _t_careful_bad_input_b9() -> None:
    """B9 : stdin non objet, `tool_input` non objet, JSON trop imbrique -> exit 0, stderr vide."""
    import subprocess
    with tempfile.TemporaryDirectory() as d:
        root = _make_repo(d, "b1", '{"guard":{"careful":true}}')
        for raw in ("[1]", '"x"', "5", '{"tool_name":"Bash","tool_input":"rm -rf x"}',
                    '{"tool_name":"Bash","tool_input":["rm -rf x"]}', "[" * 100000, "{oops", ""):
            proc = subprocess.run([sys.executable, str(Path(__file__).resolve())], input=raw,
                                  cwd=str(root), capture_output=True, text=True, timeout=30)
            assert proc.returncode == 0 and proc.stderr == "", (raw[:40], proc.returncode, proc.stderr)
        assert _handle([1], root) == (0, "")
        assert _handle({"tool_name": "Bash", "tool_input": "rm -rf x"}, root) == (0, "")


def _make_repo(d: str, pointer: str | None, battle_json: str | None = None) -> Path:
    import battle_state
    root = Path(d)
    if pointer is not None:
        battle_state._write_pointer(root, pointer)
    if battle_json is not None:
        bdir = root / ".legion" / "battles" / "b1"
        bdir.mkdir(parents=True)
        (bdir / "battle.json").write_text(battle_json, encoding="utf-8")
    return root


def _t_careful_pointer_blank() -> None:
    rm = {"tool_name": "Bash", "tool_input": {"command": "rm -rf x"}}
    for value in ("", "  \n"):
        with tempfile.TemporaryDirectory() as d:
            root = _make_repo(d, value)
            assert _careful_active(root) is False
            assert _handle(rm, root) == (0, "")


def _t_careful_invalid_id() -> None:
    with tempfile.TemporaryDirectory() as d:
        assert _careful_active(_make_repo(d, "../x")) is False


def _t_careful_nominal() -> None:
    rm = {"tool_name": "Bash", "tool_input": {"command": "rm -rf x"}}
    with tempfile.TemporaryDirectory() as d:
        root = _make_repo(d, "b1", '{"guard":{"careful":true}}')
        assert _careful_active(root) is True
        code, msg = _handle(rm, root)
        assert code == 0 and "rm -rf" in msg, (code, msg)
        assert _handle({"tool_name": "Bash", "tool_input": {"command": "ls"}}, root) == (0, "")
    with tempfile.TemporaryDirectory() as d:
        root = _make_repo(d, "b1", '{"guard":{"careful":false}}')
        assert _careful_active(root) is False
        assert _handle(rm, root) == (0, "")


def _t_careful_invalid_guard() -> None:
    rm = {"tool_name": "Bash", "tool_input": {"command": "rm -rf x"}}
    for raw in ('["x"]', '"x"', '{"allow":"s","careful":true}'):
        with tempfile.TemporaryDirectory() as d:
            root = _make_repo(d, "b1", '{"guard":' + raw + '}')
            assert _careful_active(root) is False, raw
            assert _handle(rm, root) == (0, ""), raw


def _t_careful_json_stdout() -> None:
    """Payload reel en sous-processus : un seul objet JSON stdout, stderr vide ; surrogate toleré."""
    rm = {"tool_name": "Bash", "tool_input": {"command": "rm -rf x"}}
    with tempfile.TemporaryDirectory() as d:
        root = _make_repo(d, "b1", '{"guard":{"careful":true}}')
        proc = _run_hook(root, rm)
        assert proc.returncode == 0 and proc.stderr == "", (proc.returncode, proc.stderr)
        obj = json.loads(proc.stdout)
        assert proc.stdout.count("\n") == 1, proc.stdout
        msg = obj["systemMessage"]
        assert "[careful]" in msg and "rm -rf" in msg, msg
        assert obj["hookSpecificOutput"] == {"hookEventName": "PreToolUse", "additionalContext": msg}, obj
        quiet = _run_hook(root, {"tool_name": "Bash", "tool_input": {"command": "ls"}})
        assert quiet.returncode == 0 and quiet.stdout == "" and quiet.stderr == ""
    sur = "a" + chr(0xDCFF) + chr(0xE9)
    assert json.loads(_warning_json(sur))["systemMessage"] == sur
    assert chr(0xE9) in _warning_json(chr(0xE9))


def _t_careful_import_fallback() -> None:
    global _IMPORT_ERROR
    saved, _IMPORT_ERROR = _IMPORT_ERROR, "ImportError: simule"
    try:
        with tempfile.TemporaryDirectory() as d:
            code, msg = _handle({"tool_name": "Bash", "tool_input": {"command": "rm -rf x"}}, Path(d))
            assert code == 0 and "desactive" in msg, (code, msg)
    finally:
        _IMPORT_ERROR = saved


def _run_hook(cwd: Path, payload: dict):
    import subprocess
    return subprocess.run([sys.executable, str(Path(__file__).resolve())], input=json.dumps(payload),
                          cwd=str(cwd), capture_output=True, text=True, timeout=30)


def _careful_worktree(careful: bool):
    import battle_state
    rm = {"tool_name": "Bash", "tool_input": {"command": "rm -rf x"}}
    with tempfile.TemporaryDirectory() as tmp:
        fx = battle_state._git_worktree_fixture(Path(tmp))
        if fx is None:
            print("SKIP: careful worktree (git absent ou inutilisable)", file=sys.stderr)
            return
        main, wt, _ = fx
        bdir = main / ".legion" / "battles" / "B"
        bdir.mkdir(parents=True)
        (bdir / "battle.json").write_text(json.dumps({"guard": {"careful": careful}}), encoding="utf-8")
        proc = _run_hook(wt, rm)
        assert proc.returncode == 0, proc
        if careful:
            assert "[careful]" in proc.stdout and proc.stderr == "", (proc.stdout, proc.stderr)  # C1
        else:
            assert proc.stdout == "" and proc.stderr == "", (proc.stdout, proc.stderr)  # C2


def _t_careful_worktree_on() -> None:  # C1
    _careful_worktree(True)


def _t_careful_worktree_off() -> None:  # C2
    _careful_worktree(False)


def _t_careful_session() -> None:  # K-S1 / K-S2
    import battle_state
    rm = {"tool_name": "Bash", "tool_input": {"command": "rm -rf x"}}
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        for bid, careful in (("A", True), ("B", False)):
            bdir = root / ".legion" / "battles" / bid
            bdir.mkdir(parents=True)
            (bdir / "battle.json").write_text(json.dumps({"guard": {"careful": careful}}), encoding="utf-8")
        battle_state._write_pointer(root, "B")
        battle_state.bind_session(root, "sidA", "A")
        code, msg = _handle(dict(rm, session_id="sidA"), root)
        assert code == 0 and "rm -rf" in msg, (code, msg)  # K-S1 : careful de A malgre le pointeur sur B
        assert _handle(dict(rm, session_id="sidB"), root) == (0, "")  # K-S2 : autre session, pas de careful


def _t_careful_not_git() -> None:  # C3
    rm = {"tool_name": "Bash", "tool_input": {"command": "rm -rf x"}}
    with tempfile.TemporaryDirectory() as d:
        assert _handle(rm, Path(d)) == (0, "")
        assert _run_hook(Path(d), rm).returncode == 0


def _self_test() -> int:
    if _IMPORT_ERROR is not None:
        print(f"FAIL: import de scripts/battle_state.py impossible ({_IMPORT_ERROR})", file=sys.stderr)
        return 1
    _t_careful_match()
    _t_careful_patterns_b30()
    _t_careful_bad_input_b9()
    _t_careful_pointer_blank()
    _t_careful_invalid_id()
    _t_careful_nominal()
    _t_careful_invalid_guard()
    _t_careful_import_fallback()
    _t_careful_json_stdout()
    _t_careful_worktree_on()
    _t_careful_worktree_off()
    _t_careful_session()
    _t_careful_not_git()
    print("OK: careful self-test passed", file=sys.stderr)
    return 0


def _warning_json(message: str) -> str:
    """Objet JSON PreToolUse (exit 0) : `systemMessage` (utilisateur) + `additionalContext` (modele).

    stderr est invisible en exit 0 ; ensure_ascii=False, repli ensure_ascii=True si surrogate."""
    obj = {"systemMessage": message,
           "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": message}}
    text = json.dumps(obj, ensure_ascii=False)
    try:
        text.encode("utf-8")
        return text
    except UnicodeError:
        return json.dumps(obj, ensure_ascii=True)


def _emit_warning(message: str) -> None:
    """Un seul objet JSON sur stdout (exit 0)."""
    sys.stdout.write(_warning_json(message) + "\n")
    sys.stdout.flush()


def main() -> int:
    if "--self-test" in sys.argv:
        return _self_test()

    # B9 : entree illisible, non-objet, `tool_input` non-objet, JSON trop imbrique, erreur interne
    # -> exit 0 silencieux (careful n'avertit que ; il ne doit jamais sortir en 1 avec une trace).
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            return 0
        # GH#68 : depuis un worktree lie, la battle vit dans le depot principal (racine d'etat).
        cwd = Path.cwd()
        root = cwd if _IMPORT_ERROR is not None else resolve_state_root(cwd)
        code, message = _handle(data, root)
        if message:
            _emit_warning(message)
        return code  # ne bloque jamais
    except BaseException as exc:  # noqa: BLE001 - y compris RecursionError
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return 0


if __name__ == "__main__":
    sys.exit(main())
