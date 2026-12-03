"""Settings changed from the UI: overrides of the environment defaults (docs/design.md §10).

- Only the keys of EDITABLE can be changed; secrets, paths and the Anki sync account never.
- Each value is validated with the same rules as the environment (Settings field constraints).
- effective(base, overrides) is the configuration in force: app.state.settings, applied at once
  (apply_settings in main.py also hands it to the background components).
- Worker settings (worker_*) are sent to the worker with each heartbeat answer; a value pinned in the
  worker's own worker.env wins over the UI.
"""

import json
import os
import sqlite3
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import TypeAdapter, ValidationError

from app.config import Settings


@dataclass(frozen=True)
class Spec:
    section: str
    group: str  # subsection of the page
    label: str
    help: str = ""
    choices: tuple[str, ...] = ()
    unit: str = ""


# In the order of the page: sections, then subsections, then settings.
EDITABLE: dict[str, Spec] = {
    "generation_model": Spec("generation", "Modèle et profil", "Modèle", "nom du modèle dans le moteur (ollama list)"),
    "default_profile": Spec("generation", "Modèle et profil", "Profil proposé par défaut",
                            "nom d'un profil ; vide : le premier, hors exemples"),
    "generation_max_ctx": Spec("generation", "Limites du modèle", "Contexte maximal",
                               "texte envoyé et réponse compris ; plus haut : plus de mémoire GPU", unit="tokens"),
    "generation_think_max_tokens": Spec("generation", "Limites du modèle", "Réponse maximale avec raisonnement",
                                        "choix des faits à retenir, raisonnement compris", unit="tokens"),
    "generation_max_tokens": Spec("generation", "Limites du modèle", "Réponse maximale sans raisonnement",
                                  "rédaction des cartes", unit="tokens"),
    "max_upload_mb": Spec("documents", "Import", "Taille maximale d'un PDF", unit="Mo"),
    "max_pages": Spec("documents", "Import", "Nombre maximal de pages"),
    "chunk_target_tokens": Spec("documents", "Découpage", "Taille cible des morceaux",
                                "s'applique au prochain découpage", unit="tokens"),
    "extract_timeout": Spec("documents", "Extraction du texte", "Durée maximale", unit="s"),
    "extract_max_memory_mb": Spec("documents", "Extraction du texte", "Mémoire maximale", "0 : sans limite", unit="Mo"),
    "purge_after_days": Spec("documents", "Conservation", "Purge des PDF après l'envoi dans Anki",
                             "s'applique aux documents envoyés ensuite", unit="jours"),
    "similar_cards": Spec("similar", "Signalement", "Signaler les cartes proches",
                          "pendant la relecture ; rien n'est supprimé", ("on", "off")),
    "similar_threshold": Spec("similar", "Signalement", "Ressemblance minimale",
                              "plus bas : plus de cartes signalées, parfois à tort", unit="%"),
    "embedding_model": Spec("similar", "Modèle de comparaison", "Modèle d'empreintes",
                            "à installer sur la machine du worker (ollama pull) ; en changer fait tout recalculer"),
    # worker_*: sent to the worker; None = the worker's own default
    "worker_gpu_check": Spec("worker", "Surveillance du GPU", "Outil de contrôle",
                             "auto : l'outil installé (rocm-smi ou nvidia-smi)", ("auto", "amd", "nvidia", "off")),
    "worker_gpu_card": Spec("worker", "Surveillance du GPU", "Carte contrôlée",
                            "card0… (AMD) ou 0… (NVIDIA) ; vide : la plus grande"),
    "worker_min_free_vram_mb": Spec("worker", "Quand travailler", "Mémoire GPU libre minimale",
                                    "en dessous, le worker attend", unit="Mo"),
    "worker_max_gpu_use": Spec("worker", "Quand travailler", "Occupation maximale du GPU",
                               "au-dessus, le worker attend", unit="%"),
    "worker_poll_interval": Spec("worker", "Quand travailler", "Intervalle entre deux demandes",
                                 "quand il n'y a rien à faire", unit="s"),
    "lease_seconds": Spec("worker", "File de tâches", "Durée de réservation d'une tâche",
                          "passé ce délai sans réponse, la tâche est redonnée", unit="s"),
    "max_attempts": Spec("worker", "File de tâches", "Essais par tâche", "ensuite, elle est en échec"),
    "session_idle_hours": Spec("sessions", "Sessions", "Déconnexion après inactivité", unit="h"),
    "session_max_days": Spec("sessions", "Sessions", "Durée de vie maximale d'une session", unit="jours"),
}
SECTIONS = {"generation": "Génération", "documents": "Documents", "similar": "Cartes proches", "worker": "Worker et GPU",
            "sessions": "Connexion"}
WORKER_PREFIX = "worker_"


class SettingError(ValueError):
    pass


def _adapter(key: str) -> TypeAdapter:
    field = Settings.model_fields[key]
    if not field.metadata:
        return TypeAdapter(field.annotation)
    return TypeAdapter(Annotated[field.annotation, *field.metadata])


def validate(key: str, value: Any) -> Any:
    if key not in EDITABLE:
        raise SettingError(f"réglage inconnu ou non modifiable : {key}")
    if isinstance(value, str):
        value = value.strip()
        if value == "" and key in ("worker_gpu_card", "default_profile"):
            return None
    try:
        return _adapter(key).validate_python(value)
    except ValidationError as exc:
        raise SettingError(f"{EDITABLE[key].label} : {exc.errors()[0]['msg']}") from None


def load(conn: sqlite3.Connection) -> dict[str, Any]:
    """Stored overrides; a key no longer editable, or a value no longer valid, is ignored."""
    out = {}
    for row in conn.execute("SELECT key, value_json FROM settings"):
        try:
            out[row["key"]] = validate(row["key"], json.loads(row["value_json"]))
        except SettingError:
            continue
    return out


def save(conn: sqlite3.Connection, changes: dict[str, Any], now: int) -> dict[str, Any]:
    """Validate every change first (all or nothing); None removes the override (back to the default)."""
    checked = {k: (None if v is None else validate(k, v)) for k, v in changes.items()}
    unknown = [k for k in checked if k not in EDITABLE]
    if unknown:
        raise SettingError(f"réglage inconnu ou non modifiable : {', '.join(unknown)}")
    for key, value in checked.items():
        if value is None:  # back to the environment default
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            conn.execute(
                "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                (key, json.dumps(value), now),
            )
    return load(conn)


def effective(base: Settings, overrides: dict[str, Any]) -> Settings:
    """The configuration in force: the environment, then the UI overrides (already validated)."""
    return base.model_copy(update=overrides)


def worker_config(settings: Settings) -> dict[str, Any]:
    """Worker settings set on the server (UI or environment), without the prefix; None values left out."""
    return {k[len(WORKER_PREFIX):]: getattr(settings, k) for k in EDITABLE
            if k.startswith(WORKER_PREFIX) and getattr(settings, k) is not None}


def describe(base: Settings, overrides: dict[str, Any], env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """For the settings page: value in force, default, and where it comes from."""
    env = os.environ if env is None else env
    out = []
    for key, spec in EDITABLE.items():
        default = getattr(base, key)
        origin = "ui" if key in overrides else ("env" if key.upper() in env else "default")
        field = Settings.model_fields[key]
        bounds = {}
        for m in field.metadata:
            for attr in ("ge", "gt", "le", "lt"):
                if getattr(m, attr, None) is not None:
                    bounds[attr] = getattr(m, attr)
        out.append({
            "key": key, "section": spec.section, "section_label": SECTIONS[spec.section], "group": spec.group,
            "label": spec.label,
            "help": spec.help, "unit": spec.unit, "choices": list(spec.choices),
            "type": "int" if field.annotation in (int, int | None) else "str",
            "value": overrides.get(key, default), "default": default, "origin": origin, **bounds,
        })
    return out
