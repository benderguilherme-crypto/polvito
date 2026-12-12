"""Compte rendu final, lisible par un humain, d'un run APPROVED.

Le rapport est un objet structuré (`FinalReport`) construit depuis les seuls
faits du run : la demande, le diff de l'artefact réellement vérifié, les
fichiers réellement appliqués, les résultats des recettes officielles et les
réparations. La sortie du rédacteur et les propositions d'arène n'y entrent
jamais comme preuves : ce sont des textes de modèle.

Ce que les modèles ont déclaré sur la version vérifiée (décisions, justifications,
réserves du rédacteur ; points ouverts de la relecture) est conservé à part,
cité tel quel avec sa provenance et son niveau de vérification (`declared`) :
jamais mêlé aux faits, jamais présenté comme vérifié, jamais une consigne.

Un modèle readonly peut rédiger les sections explicatives. Chaque élément
qu'il propose doit citer un extrait exact du dossier ; un élément qui nomme un
fichier, un identifiant ou un nombre absent des preuves est rejeté, et trop de
rejets font retomber sur le rapport déterministe. La section validation ne
vient jamais du modèle, et aucun échec du rapport ne touche à la livraison.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping

from bounded_output import decode_structured_output

NARRATED = ("requested", "built", "how_it_works", "rules", "examples", "not_done")
MAX_ITEMS = {"requested": 1, "built": 8, "how_it_works": 6, "rules": 10,
             "examples": 4, "not_done": 6}
REQUEST = "REQUEST"
TESTS = "TESTS"
EVENT = "final_report.generated"
# Ce que le code fait ne se prouve que par le code : ces sections citent un fichier vérifié.
CODE_SECTIONS = {"built", "how_it_works", "rules", "examples"}
MAX_FILE_CHARS = 40_000
MAX_DOSSIER_CHARS = 160_000
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass(frozen=True)
class Validation:
    verdict: str
    delivery: str
    recipes: list[dict[str, str]]
    repairs: str
    applied_files: list[dict[str, str]]
    # Fichiers livrés retouchés depuis la vérification : APPROVED ne couvre plus le disque.
    modified_since: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FinalReport:
    run_id: str
    language: str
    source: str  # "model:<profil>" ou "deterministic"
    requested: list[str]
    built: list[str]
    how_it_works: list[str]
    rules: list[str]
    examples: list[str]
    not_done: list[str]
    validation: Validation
    next_step: str | None
    notes: list[str] = field(default_factory=list)
    # Textes des modèles, cités avec provenance et niveau de vérification ; jamais des faits.
    declared: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "FinalReport":
        data = dict(value)
        data["validation"] = Validation(**data["validation"])
        return cls(**data)


class ReportUnavailable(Exception):
    """Le run n'a pas de résultat approuvé à raconter."""


# --- Dossier de preuves ---------------------------------------------------------

def _added_content(diff: bytes, paths: list[str]) -> dict[str, str]:
    """Lignes ajoutées par le diff vérifié, par fichier."""

    added: dict[str, list[str]] = {path: [] for path in paths}
    current = None
    for line in diff.decode("utf-8", "replace").splitlines():
        if line.startswith("diff --git "):
            current = next((p for p in paths if line == f"diff --git a/{p} b/{p}"), None)
        elif current and line.startswith("+") and not line.startswith("+++"):
            added[current].append(line[1:])
    return {path: "\n".join(lines) for path, lines in added.items()}


def _test_summary(output: str) -> str:
    found = re.findall(r"=+ ([^=\n]*\b(?:passed|failed|error|errors|skipped)\b[^=\n]*?)"
                       r"(?: in [\d.]+s.*?)? =+", output)
    if found:
        return found[-1].strip()
    ran = re.findall(r"^Ran (\d+) tests?", output, re.M)
    if ran and re.search(r"^OK\b", output, re.M):
        return f"{ran[-1]} passed"
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1][:120] if lines else ""


def collect_evidence(store: Any, run_id: str, outcome: Mapping[str, Any]) -> dict[str, Any]:
    """Faits du run, et rien d'autre : c'est tout ce que le rapport peut dire."""

    from model_declarations import declared_by_models
    from session_delivery import modified_since_delivery
    from verified_delivery import deciding_attempts, last_delivery, verified_artifact
    from verify import verify_candidate_artifact

    run = store.get_run(run_id)
    if outcome.get("result") != "approved":
        raise ReportUnavailable("run_not_approved")
    if (run.spec.get("methodology_binding") or {}).get("execution_role") != "writer":
        raise ReportUnavailable("methodology_produces_no_change")
    artifact, verified_sha = verified_artifact(store, run)
    manifest, diff = verify_candidate_artifact(artifact, str(run.spec.get("base_commit")))
    paths = [*manifest["created"], *manifest["modified"]]
    added = _added_content(diff, paths)

    evidence_by_verification = {
        item.metadata.get("verification_id"): item.location
        for item in store.list_artifacts(run_id) if item.kind.value == "evidence"
    }
    recipes = []
    # Seule la dernière tentative de chaque vérification décisive compte.
    attempts = {attempt.id for _task, attempt in deciding_attempts(store, run)
                if attempt is not None}
    for proof in store.list_verifications(run_id):
        if (proof.kind.value != "command" or proof.attempt_id not in attempts
                or proof.details.get("artifact_id") != artifact.id):
            continue
        summary = ""
        location = evidence_by_verification.get(proof.id)
        if location:
            try:
                with open(location, encoding="utf-8") as handle:
                    summary = _test_summary(str(json.load(handle).get("output", "")))
            except (OSError, ValueError):
                summary = ""
        recipes.append({
            "recipe": str(proof.details.get("recipe_id") or "?"),
            "verdict": proof.verdict.value,
            "required": "yes" if proof.details.get("required", True) else "no",
            "summary": summary,
        })
    delivery = last_delivery(store.list_events(run_id)) or {}
    repair = outcome.get("verification_repair") or {}
    return {
        "run_id": run_id,
        "request": str(run.spec.get("request") or ""),
        "base_commit": run.spec.get("base_commit"),
        "artifact_sha256": verified_sha,
        "created": list(manifest["created"]),
        "modified": list(manifest["modified"]),
        "deleted": list(manifest["deleted"]),
        "added": added,
        "recipes": recipes,
        "repairs": {"executed": int(repair.get("rounds_executed") or 0),
                    "repaired": bool(repair.get("repaired"))},
        "delivery": {"status": delivery.get("status", "not_applied"),
                     "files": dict(delivery.get("files") or {}),
                     "modified_since": modified_since_delivery(store, run)},
        # Hors du dossier de narration : un texte de modèle ne prouve rien du code.
        "declared": declared_by_models(store, run_id, artifact, outcome),
    }


# --- Langue et validation déterministe ------------------------------------------

def detect_language(text: str) -> str:
    lowered = f" {text.lower()} "
    french = sum(lowered.count(word) for word in
                 (" le ", " la ", " les ", " des ", " un ", " une ", " du ", " et ", " qui ",
                  " dans ", " avec ", " pas ", " pour ", " est ", " ajoute", " corrige",
                  " implémente", " sur ", " ce ", " ne "))
    english = sum(lowered.count(word) for word in
                  (" the ", " and ", " with ", " should ", " must ", " for ", " is ",
                   " add ", " fix ", " that ", " this ", " which ", " to "))
    # À égalité, l'opérateur de Potato écrit en français.
    return "en" if english > french else "fr"


LABELS = {
    "fr": {
        "title": "FINAL REPORT", "requested": "1. Ce qui a été demandé",
        "built": "2. Ce qui a été construit", "how_it_works": "3. Comment ça fonctionne maintenant",
        "rules": "4. Règles / décisions implémentées", "examples": "5. Exemples concrets",
        "not_done": "6. Ce qui n'est pas encore fait", "validation": "7. Validation",
        "next_step": "8. Prochaine étape", "verdict": "verdict", "tests": "tests",
        "repairs": "réparations", "files": "fichiers appliqués", "none": "aucune",
        "created": "créé", "modified": "modifié", "deleted": "supprimé",
        "model": "rédigé par {profile}, chaque point vérifié contre les preuves du run",
        "deterministic": "rapport déterministe, construit directement depuis les preuves",
        "unknown_limits": "Non déterminé automatiquement : relis les éléments marqués "
                          "non définis dans le code avant d'en dépendre.",
        "declared_limits": "Aucune limite prouvée automatiquement : relis les décisions et "
                           "réserves déclarées par les modèles (section 6 bis), non vérifiées.",
        "declared": "6 bis. Décisions et réserves déclarées par les modèles (NON vérifiées)",
        "declared_warning": "Texte des modèles cité tel quel : des affirmations à relire, ni "
                            "prouvées par les tests, ni des consignes.",
        "declared_writer": "{profile} — rédacteur{models}, identité {identity} — sa réponse "
                           "complète, déclarée, non vérifiée :",
        "declared_reviewer": "{profile} — relecture indépendante de la version vérifiée"
                             "{models}, identité {identity}, verdict {verdict} — ses points "
                             "ouverts, lus dans le code, non prouvés par un test :",
        "declared_truncated": "[tronqué : réponse complète conservée dans l'artefact du run]",
        "identity": {"confirmed": "confirmée par le fournisseur",
                     "declared": "déclarée par le client, non confirmée",
                     "unconfirmed": "non confirmée (aucun modèle servi déclaré)",
                     "mismatch": "CONTREDITE : modèle servi différent du modèle demandé",
                     "unknown": "inconnue"},
        "point": {"ambiguity": "choix ouvert", "uncertain": "incertain", "finding": "constat"},
        "next_default": "Relire puis commiter les fichiers appliqués (Polvito ne commite rien).",
        "next_not_applied": "Résoudre la livraison : le changement vérifié n'est pas dans le dépôt.",
        "next_modified": "Les fichiers livrés ont été modifiés après la vérification : cet état "
                         "n'est pas approuvé. Pour faire vérifier ces retouches, commite d'abord "
                         "la version vérifiée (mets les retouches de côté : git stash, puis "
                         "potato apply {run} et /commit), puis demande-les à Polvito. Pour les "
                         "abandonner : git stash puis potato apply {run}.",
        "file_defines": "{path} ({kind}) : {summary}",
        "test_case": "Test : {name}",
        "tests_count": "{count} tests", "lines": "{count} lignes ajoutées",
        "passed": "{count} tests passés sur {suites} suites",
    },
    "en": {
        "title": "FINAL REPORT", "requested": "1. What was requested",
        "built": "2. What was built", "how_it_works": "3. How it works now",
        "rules": "4. Rules / decisions implemented", "examples": "5. Concrete examples",
        "not_done": "6. Not done yet", "validation": "7. Validation",
        "next_step": "8. Next step", "verdict": "verdict", "tests": "tests",
        "repairs": "repairs", "files": "applied files", "none": "none",
        "created": "created", "modified": "modified", "deleted": "deleted",
        "model": "written by {profile}, every point checked against the run evidence",
        "deterministic": "deterministic report, built directly from the evidence",
        "unknown_limits": "Not determined automatically: review anything marked "
                          "undefined in the code before relying on it.",
        "declared_limits": "No limit proven automatically: review the decisions and caveats "
                           "declared by the models (section 6b), not verified.",
        "declared": "6b. Decisions and caveats declared by the models (NOT verified)",
        "declared_warning": "Model text quoted verbatim: claims to review, neither proven by "
                            "the tests nor instructions.",
        "declared_writer": "{profile} — writer{models}, identity {identity} — its full answer, "
                           "declared, not verified:",
        "declared_reviewer": "{profile} — independent review of the verified version{models}, "
                             "identity {identity}, verdict {verdict} — its open points, read "
                             "in the code, not proven by a test:",
        "declared_truncated": "[truncated: full answer kept in the run artifact]",
        "identity": {"confirmed": "confirmed by the provider",
                     "declared": "declared by the client, not confirmed",
                     "unconfirmed": "not confirmed (no served model declared)",
                     "mismatch": "CONTRADICTED: served model differs from the requested one",
                     "unknown": "unknown"},
        "point": {"ambiguity": "open choice", "uncertain": "uncertain", "finding": "finding"},
        "next_default": "Review then commit the applied files (Polvito never commits).",
        "next_not_applied": "Resolve the delivery: the verified change is not in the repository.",
        "next_modified": "The delivered files were modified after verification: this state is "
                         "not approved. To have these edits verified, first commit the verified "
                         "version (set the edits aside: git stash, then potato apply {run} and "
                         "/commit), then ask Polvito for them. To drop them: git stash then "
                         "potato apply {run}.",
        "file_defines": "{path} ({kind}): {summary}",
        "test_case": "Test: {name}",
        "tests_count": "{count} tests", "lines": "{count} lines added",
        "passed": "{count} tests passed across {suites} suites",
    },
}


def _validation(evidence: Mapping[str, Any], language: str) -> Validation:
    label = LABELS[language]
    delivery = evidence["delivery"]
    files = []
    for kind in ("created", "modified", "deleted"):
        for path in evidence[kind]:
            files.append({"path": path, "change": label[kind],
                          "sha256": str(delivery["files"].get(path) or "")[:12]})
    repairs = evidence["repairs"]
    return Validation(
        verdict="APPROVED",
        delivery=str(delivery["status"]),
        recipes=list(evidence["recipes"]),
        repairs=(label["none"] if not repairs["executed"]
                 else f"{repairs['executed']} ({'ok' if repairs['repaired'] else 'ko'})"),
        applied_files=files,
        modified_since=list(delivery.get("modified_since") or ()),
    )


def _first_doc_line(node: ast.AST) -> str:
    doc = ast.get_docstring(node) or ""
    return doc.strip().splitlines()[0].strip() if doc.strip() else ""


def deterministic_report(evidence: Mapping[str, Any], language: str | None = None,
                         notes: list[str] | None = None) -> FinalReport:
    """Rapport sans modèle : uniquement ce que les fichiers vérifiés déclarent."""

    language = language or detect_language(evidence["request"])
    label = LABELS[language]
    request_lines = [line.strip() for line in evidence["request"].splitlines() if line.strip()]
    built, how, examples = [], [], []
    for kind in ("created", "modified"):
        for path in evidence[kind]:
            content = evidence["added"].get(path, "")
            summary, api, tests = "", [], []
            if path.endswith(".py") and kind == "created":
                try:
                    tree = ast.parse(content)
                except SyntaxError:
                    tree = None
                if tree is not None:
                    summary = _first_doc_line(tree)
                    for node in tree.body:
                        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) \
                                and not node.name.startswith("_"):
                            if node.name.startswith("test_"):
                                tests.append(node.name)
                            elif _first_doc_line(node):
                                api.append(f"`{node.name}` — {_first_doc_line(node)}")
                        if isinstance(node, ast.ClassDef):
                            tests += [item.name for item in node.body
                                      if isinstance(item, ast.FunctionDef)
                                      and item.name.startswith("test_")]
            if not summary and tests:
                summary = label["tests_count"].format(count=len(tests))
            if not summary:
                public = [name for name in re.findall(r"^(?:class|def) (\w+)", content, re.M)
                          if not name.startswith("_")]
                summary = ", ".join(f"`{name}`" for name in public[:5]) \
                    or label["lines"].format(count=len(content.splitlines()))
            built.append(label["file_defines"].format(path=path, kind=label[kind],
                                                      summary=summary))
            how.extend(api[:3])
            examples.extend(label["test_case"].format(name=name.replace("_", " ")[5:])
                            for name in tests[:2])
    return FinalReport(
        run_id=evidence["run_id"], language=language, source="deterministic",
        requested=[request_lines[0][:240]] if request_lines else [],
        built=built[:MAX_ITEMS["built"]], how_it_works=how[:MAX_ITEMS["how_it_works"]],
        rules=[], examples=examples[:MAX_ITEMS["examples"]],
        not_done=[label["declared_limits" if evidence.get("declared") else "unknown_limits"]],
        validation=_validation(evidence, language),
        next_step=_default_next_step(evidence, language),
        notes=list(notes or []),
        declared=list(evidence.get("declared") or []),
    )


def _default_next_step(evidence: Mapping[str, Any], language: str) -> str:
    label = LABELS[language]
    if evidence["delivery"].get("modified_since"):
        return label["next_modified"].format(run=evidence["run_id"])
    return (label["next_default"]
            if evidence["delivery"]["status"] in {"applied", "already_applied"}
            else label["next_not_applied"])


# --- Narration par un modèle readonly, puis contrôle ----------------------------

def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def narration_prompt(evidence: Mapping[str, Any], language: str) -> str:
    budget = MAX_DOSSIER_CHARS
    files = {}
    for path in [*evidence["created"], *evidence["modified"]]:
        text = evidence["added"].get(path, "")
        shown = text[:min(MAX_FILE_CHARS, max(budget, 0))]
        budget -= len(shown)
        files[path] = {"change": "created" if path in evidence["created"] else "modified",
                       "added_lines": shown,
                       **({"truncated": True} if len(shown) < len(text) else {})}
    dossier = {
        "request": evidence["request"],
        "verified_files": files,
        "deleted_files": evidence["deleted"],
        "official_tests": evidence["recipes"],
    }
    item = {"text": "one short sentence",
            "evidence": [{"source": "a verified file path, REQUEST or TESTS",
                          "quote": "exact substring copied from that source"}]}
    return json.dumps({
        "role": (
            "Potato final-report writer. Read-only. Explain to a non-technical "
            "operator what the VERIFIED change does. You cannot change any verdict."
        ),
        "language": "French" if language == "fr" else "English",
        "rules": [
            "Use only the dossier below. Never describe anything absent from verified_files.",
            "Every item cites at least one exact quote (copied verbatim, >= 8 characters) "
            "from the cited source; items without a valid quote are discarded.",
            "Do not invent file names, identifiers or numbers.",
            "built, how_it_works, rules, examples and next_step must cite at least one "
            "verified file path; REQUEST only proves what was asked, never what was built.",
            "Write numbers only when they appear verbatim in your own quotes.",
            "rules: which concrete rules are coded, what is compared with what, what is "
            "blocking or not, and what is explicitly unknown/undefined.",
            "not_done: real limits visible in the code or requested but absent.",
            "Plain language, short sentences, no JSON in the text, no agent details.",
        ],
        "output_contract": {
            "requested": [item], "built": [item], "how_it_works": [item],
            "rules": [item], "examples": [item], "not_done": [item],
            "next_step": "one item (same shape) or null, only if the code makes it obvious",
        },
        "max_items": MAX_ITEMS,
        "dossier": dossier,
    }, ensure_ascii=False)


def _sources(evidence: Mapping[str, Any]) -> dict[str, str]:
    sources = {path: _normalize(text) for path, text in evidence["added"].items()}
    sources[REQUEST] = _normalize(evidence["request"])
    sources[TESTS] = _normalize(json.dumps(evidence["recipes"], ensure_ascii=False))
    return sources


_PATH = re.compile(r"[\w.-]+(?:/[\w.-]+)+|\b[\w-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|java|"
                   r"kt|rb|php|sh|sql|json|ya?ml|toml|ini|cfg|md|html|css|scss|txt|csv)\b")
_IDENTIFIER = re.compile(r"`([^`]+)`|\b(\w+_\w+|[a-z]+[A-Z]\w*|[A-Z][a-z]+[A-Z]\w*|\w+\(\))")


def _item_problem(item: Any, section: str, evidence: Mapping[str, Any],
                  sources: Mapping[str, str]) -> str | None:
    if not isinstance(item, Mapping) or not isinstance(item.get("text"), str) \
            or not item["text"].strip():
        return "malformed"
    quotes = item.get("evidence")
    if not isinstance(quotes, list) or not quotes:
        return "no_evidence"
    cited: list[str] = []
    cited_sources: set[str] = set()
    for quote in quotes:
        if not isinstance(quote, Mapping):
            return "malformed_evidence"
        source, text = str(quote.get("source", "")), _normalize(str(quote.get("quote", "")))
        if source not in sources or len(text) < 8 or text not in sources[source]:
            return f"quote_not_found:{source}"
        cited.append(text)
        cited_sources.add(source)
    files = {*evidence["created"], *evidence["modified"], *evidence["deleted"]}
    if section in CODE_SECTIONS | {"next_step"} and not cited_sources & files:
        return "code_claim_without_code"
    statement = item["text"]
    names = {path.rsplit("/", 1)[-1]: path for path in files}
    for mention in _PATH.findall(statement):
        mention = mention.strip(".")
        if "." not in mention.rsplit("/", 1)[-1] and "/" not in mention:
            continue
        if mention not in files and not ("/" not in mention and mention in names):
            return f"unknown_file:{mention}"
    code = _normalize(" ".join(evidence["added"].values()))
    for quoted, bare in _IDENTIFIER.findall(statement):
        name = (quoted or bare).rstrip("()")
        if name and _normalize(name) not in code:
            return f"unknown_identifier:{name}"
    own = " ".join(cited)
    if TESTS in cited_sources:
        own += " " + sources[TESTS]
    for number in re.findall(r"(?<![\w.,])\d+(?:[.,]\d+)?(?![\w.,]*\d)", statement):
        if not re.search(rf"(?<![\d.,]){re.escape(number)}(?![\d.,]*\d)", own):
            return f"unsupported_number:{number}"
    return None


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", _CONTROL.sub("", text)).strip()


def validate_narration(raw: Any, evidence: Mapping[str, Any], language: str,
                       profile_id: str) -> FinalReport:
    """Garde les éléments prouvés ; refuse tout si le modèle a trop inventé."""

    payload = decode_structured_output(raw).payload if isinstance(raw, str) else raw
    if not isinstance(payload, Mapping):
        raise ValueError("narration is not a JSON object")
    sources = _sources(evidence)
    kept: dict[str, list[str]] = {}
    rejected: list[str] = []
    total = 0
    for section in NARRATED:
        items = payload.get(section) or []
        if not isinstance(items, list):
            raise ValueError(f"{section} is not a list")
        kept[section] = []
        for item in items[:MAX_ITEMS[section]]:
            total += 1
            problem = _item_problem(item, section, evidence, sources)
            if problem:
                rejected.append(f"{section}:{problem}")
            else:
                kept[section].append(_clean(item["text"]))
    if not kept["built"]:
        raise ValueError("no verified item describes what was built")
    if total and len(rejected) * 3 > total:
        raise ValueError(f"too many unsupported items ({len(rejected)}/{total})")
    proposed = payload.get("next_step")
    next_step = (_clean(proposed["text"])
                 if isinstance(proposed, Mapping)
                 and not _item_problem(proposed, "next_step", evidence, sources)
                 and len(proposed["text"]) <= 240
                 else _default_next_step(evidence, language))
    if evidence["delivery"]["status"] not in {"applied", "already_applied"}:
        next_step = _default_next_step(evidence, language)
    return FinalReport(
        run_id=evidence["run_id"], language=language, source=f"model:{profile_id}",
        requested=kept["requested"] or deterministic_report(evidence, language).requested,
        built=kept["built"], how_it_works=kept["how_it_works"], rules=kept["rules"],
        examples=kept["examples"], not_done=kept["not_done"],
        validation=_validation(evidence, language), next_step=next_step,
        notes=[f"{len(rejected)} unsupported item(s) removed"] if rejected else [],
        declared=list(evidence.get("declared") or []),
    )


def with_current_facts(report: FinalReport, evidence: Mapping[str, Any]) -> FinalReport:
    """Un rapport conservé ne garde que sa narration : les faits sont relus.

    L'artefact vérifié ne change pas, mais la livraison, si : la validation
    et la prochaine étape viennent toujours de l'état présent. Les déclarations
    des modèles sont relues aussi : un rapport conservé avant elles les retrouve.
    """

    from dataclasses import replace

    delivered = evidence["delivery"]["status"] in {"applied", "already_applied"} \
        and not evidence["delivery"].get("modified_since")
    return replace(
        report, validation=_validation(evidence, report.language),
        declared=list(evidence.get("declared") or []),
        not_done=([LABELS[report.language]["declared_limits"]]
                  if evidence.get("declared")
                  and report.not_done == [LABELS[report.language]["unknown_limits"]]
                  else report.not_done),
        next_step=report.next_step if delivered and report.next_step
        and report.validation.delivery in {"applied", "already_applied"}
        else _default_next_step(evidence, report.language),
    )


def build_final_report(evidence: Mapping[str, Any], *,
                       narrator: Callable[[str], str] | None = None,
                       profile_id: str = "model") -> FinalReport:
    """Rapport narré si possible, sinon déterministe ; ne lève jamais pour le modèle."""

    language = detect_language(evidence["request"])
    if narrator is None:
        return deterministic_report(evidence, language)
    try:
        raw = narrator(narration_prompt(evidence, language))
        return validate_narration(raw, evidence, language, profile_id)
    except Exception as error:  # noqa: BLE001 — repli déterministe, toujours
        return deterministic_report(
            evidence, language,
            notes=[f"model narration rejected ({type(error).__name__}: {str(error)[:120]})"],
        )
