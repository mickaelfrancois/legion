"""Emplacement du state global de legion (index fleet + journal RETEX) : source unique
de la lecture de la variable d'environnement `LEGION_FLEET`.

Tous les lecteurs et écrivains Python passent par ce module : le hook `fleet_sync.py`
(écrivain des shards), `eval.py` (lecteur des shards), `plugin_retex.py` (journal RETEX).
L'UI Legatus (`ui/legatus/.../LegionPaths.cs`) applique la même règle, à l'identique.

Règle (doc `docs/ui-integration.md` §2) — la **base** du state global vaut :
- `LEGION_FLEET` absente ou vide → `~/.claude/legion` ;
- valeur terminée par `.json` (casse ignorée ; l'ancien chemin du fichier `fleet.json`)
  → son **dossier parent** ;
- valeur contenant un glob (`*`, `?`, `[` ; ancien motif d'`eval.py`, ex.
  `<base>/fleet.d/*.json`) → le premier ancêtre sans glob, puis son parent s'il se nomme
  `fleet.d` ;
- sinon → la valeur elle-même est le **dossier de base** (forme canonique).

Le test porte sur le **suffixe**, jamais sur l'existence du chemin : la règle est la même
avant et après la création du dossier. Aucune expansion de `~` (le shell s'en charge).

Dérivés : shards dans `<base>/fleet.d/*.json`, journal RETEX `<base>/plugin-retex.jsonl`,
ancien index unique `<base>/fleet.json` (ou la valeur elle-même si elle finit par `.json`).

Module sans dépendance hors stdlib et sans effet de bord à l'import.

    python fleet_paths.py            # affiche base, fleet.d et journal résolus
    python fleet_paths.py --self-test
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ENV_VAR = "LEGION_FLEET"
FLEET_DIRNAME = "fleet.d"
RETEX_FILENAME = "plugin-retex.jsonl"
LEGACY_FILENAME = "fleet.json"
_GLOB_CHARS = ("*", "?", "[")
_UNSET = object()


def _raw(value=_UNSET) -> str:
    """Valeur brute de la variable (ou `value` passée explicitement), vide si absente."""
    v = os.environ.get(ENV_VAR) if value is _UNSET else value
    return (v or "").strip()


def _has_glob(text: str) -> bool:
    return any(c in text for c in _GLOB_CHARS)


def _is_json_file(text: str) -> bool:
    return text.lower().endswith(".json")


def default_base() -> Path:
    return Path.home() / ".claude" / "legion"


def fleet_base(value=_UNSET) -> Path:
    """Dossier de base du state global, selon la règle du module."""
    v = _raw(value)
    if not v:
        return default_base()
    p = Path(v)
    if _has_glob(v):
        while _has_glob(str(p)) and p.parent != p:
            p = p.parent
        return p.parent if p.name == FLEET_DIRNAME else p
    if _is_json_file(v):
        return p.parent
    return p


def fleet_dir(value=_UNSET) -> Path:
    """Dossier des shards (un JSON par battle)."""
    return fleet_base(value) / FLEET_DIRNAME


def legacy_fleet_path(value=_UNSET) -> Path:
    """Ancien index unique (migré en shards puis supprimé par `fleet_sync`)."""
    v = _raw(value)
    if v and _is_json_file(v) and not _has_glob(v):
        return Path(v)
    return fleet_base(value) / LEGACY_FILENAME


def shard_glob(value=_UNSET) -> str:
    """Motif des shards pour un lecteur. Un motif glob explicite est rendu tel quel
    (compat `eval.py`) ; sinon `<base>/fleet.d/*.json`."""
    v = _raw(value)
    if v and _has_glob(v):
        return v
    return str(fleet_dir(value) / "*.json")


def retex_journal(explicit: str | None = None, value=_UNSET) -> Path:
    """Journal RETEX outillage : `--journal` explicite prioritaire, sinon sous la base."""
    if explicit:
        return Path(explicit)
    return fleet_base(value) / RETEX_FILENAME


def _self_test() -> int:
    home = default_base()
    d = Path("/tmp") / "x"
    # absente / vide / blanche -> defaut
    for v in (None, "", "   "):
        assert fleet_base(v) == home, v
        assert fleet_dir(v) == home / "fleet.d", v
        assert legacy_fleet_path(v) == home / "fleet.json", v
        assert retex_journal(None, v) == home / "plugin-retex.jsonl", v
        assert shard_glob(v) == str(home / "fleet.d" / "*.json"), v
    # forme canonique : un dossier (existant ou non)
    assert fleet_base(str(d)) == d
    assert fleet_dir(str(d)) == d / "fleet.d"
    assert legacy_fleet_path(str(d)) == d / "fleet.json"
    assert retex_journal(None, str(d)) == d / "plugin-retex.jsonl"
    assert shard_glob(str(d)) == str(d / "fleet.d" / "*.json")
    # compat : ancien chemin de fleet.json (casse ignoree)
    for name in ("fleet.json", "FLEET.JSON", "autre.json"):
        v = str(d / name)
        assert fleet_base(v) == d, v
        assert fleet_dir(v) == d / "fleet.d", v
        assert legacy_fleet_path(v) == d / name, v
        assert retex_journal(None, v) == d / "plugin-retex.jsonl", v
    # compat : motif glob (ancien eval.py) -> rendu tel quel, base deduite
    g = str(d / "fleet.d" / "*.json")
    assert shard_glob(g) == g
    assert fleet_base(g) == d
    assert fleet_dir(g) == d / "fleet.d"
    assert legacy_fleet_path(g) == d / "fleet.json"
    assert fleet_base(str(d / "sh*")) == d
    # --journal explicite prioritaire
    assert retex_journal("j.jsonl", str(d)) == Path("j.jsonl")
    # lecture de l'environnement reel
    prev = os.environ.get(ENV_VAR)
    try:
        os.environ[ENV_VAR] = str(d)
        assert fleet_dir() == d / "fleet.d"
        os.environ.pop(ENV_VAR)
        assert fleet_base() == home
    finally:
        if prev is None:
            os.environ.pop(ENV_VAR, None)
        else:
            os.environ[ENV_VAR] = prev
    print("OK: fleet_paths self-test passed", file=sys.stderr)
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return _self_test()
    print(json.dumps({"base": str(fleet_base()), "fleet_dir": str(fleet_dir()),
                      "retex_journal": str(retex_journal())}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
