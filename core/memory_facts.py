"""Render recalled interaction records as project-scoped, labeled evidence."""

from __future__ import annotations

import re
from collections import defaultdict

PROJECT = re.compile(r"\bProject\s+([A-Z][A-Za-z0-9_-]*)\b")
WEEKDAY = r"Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"


class PromptWithEvidence(str):
    """Carry the retained memory evidence alongside the prompt text."""

    def __new__(cls, prompt: str, retrieved_evidence: str | None = None):
        instance = super().__new__(cls, prompt)
        instance.retrieved_evidence = retrieved_evidence
        return instance


def _user_text(record: str) -> str:
    """Use the user's saved statement, excluding any model-generated reply."""
    match = re.search(
        r"\buser:\s*(.*?)(?=\nBot:\s|$)", record, flags=re.IGNORECASE | re.DOTALL
    )
    return (match.group(1) if match else record).strip()


# Split on a new project clause while keeping multi-sentence patterns intact.
_CLAUSE_BREAK = re.compile(r"(?<=[.!?])\s+|[;\n]+\s*")
_PROJECT_BREAK = re.compile(
    r"(?:,\s*(?:and\s+|but\s+)?|\s+(?:and|but)\s+)"
    r"(?=(?:(?i:For)\s+)?Project\s+[A-Z])"
)
_PROJECT_SUBJECT = re.compile(
    r"(?:For\s+)?(?:both\s+)?Project\s+[\w-]+"
    r"(?:(?:,\s*(?:and\s+)?|\s+and\s+)Project\s+[\w-]+)*",
    re.IGNORECASE,
)
_SUBJECT = r"(?:For\s+Project\s+[\w-]+,?\s+|Project\s+[\w-]+(?:'s)?\s+)?"
_FACT_PATTERNS = (
    ("PREFERENCE", r"I\s+prefer\s+([^.;!?]+)", "Preferred response style: {}"),
    ("WORKSPACE", r"(?:My\s+|The\s+)?workspace\s+is\s+([^.;!?]+)", "Workspace: {}"),
    (
        "DECISION: EXPORT FORMAT",
        r"(?:will\s+ship\s+as|uses|will\s+use)\s+(?:an?\s+)?([A-Za-z][A-Za-z0-9_-]*)\s+export\b",
        "Current export format: {}",
    ),
    (
        "TASK PROGRESSION",
        r"([^.,]+),\s*([^.,]+),\s*then\s+([^.,]+)\.\s*([^.,]+?)\s+is\s+complete\.\s*([^.,]+?)\s+is\s+the\s+next\s+unfinished\s+step\b",
        "Sequence: {} → {} → {}; completed: {}; next unfinished: {}",
    ),
    (
        "correction",
        rf"delivery\s+moved\s+to\s+({WEEKDAY})\s*\.\s*This\s+supersedes\s+({WEEKDAY})\b",
        "",
    ),
    ("initial", rf"(?:The\s+)?delivery\s+day\s+is\s+({WEEKDAY})\b", ""),
)
_CLASSIFIERS = [
    (label, re.compile(rf"\b{_SUBJECT}{pattern}", re.IGNORECASE), template)
    for label, pattern, template in _FACT_PATTERNS
]


def _project_clauses(text):
    # A projectless continuation can inherit a scope only when the record
    # names one project. Explicit project clauses still stand on their own.
    mentioned = set(PROJECT.findall(text))
    fallback = next(iter(mentioned)) if len(mentioned) == 1 else None
    for sentence in _CLAUSE_BREAK.split(text):
        start = 0
        clauses = []
        for boundary in _PROJECT_BREAK.finditer(sentence):
            preceding = sentence[start : boundary.start()].strip()
            # "Project A and Project B use ..." has a shared subject.
            if _PROJECT_SUBJECT.fullmatch(preceding):
                continue
            clauses.append(preceding)
            start = boundary.end()
        clauses.append(sentence[start:].strip())
        for clause in filter(None, clauses):
            names = set(PROJECT.findall(clause))
            yield (next(iter(names)) if len(names) == 1 else fallback), clause


def _current_deadline(links):
    """Return the end of one unambiguous supersession chain, if present."""
    next_days = defaultdict(set)
    for old, new in links:
        next_days[old].add(new)
    if any(len(targets) != 1 for targets in next_days.values()):
        return None
    terminals = set()
    for start in next_days:
        visited = set()
        while start in next_days:
            if start in visited:
                return None
            visited.add(start)
            start = next(iter(next_days[start]))
        terminals.add(start)
    return next(iter(terminals)) if len(terminals) == 1 else None


def _project_facts(
    records: list[str],
) -> tuple[dict[str, dict[str, list[str]]], list[str]]:
    projects: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    unclassified: list[str] = []
    initials: dict[str, tuple[str, int]] = {}
    corrections: dict[str, dict[tuple[str, str], int]] = defaultdict(dict)

    for record_index, record in enumerate(records, 1):
        text = _user_text(record)
        if not PROJECT.search(text):
            unclassified.append(f"[RECORD {record_index}] {text}")
            continue
        clauses = list(_project_clauses(text))
        index = 0
        while index < len(clauses):
            project, clause = clauses[index]
            if project is None:
                unclassified.append(f"[RECORD {record_index}] {clause}")
                index += 1
                continue

            # Deadline corrections and progress reports contain continuation
            # sentences. Include only the sentences the pattern actually spans.
            for label, pattern, template in _CLASSIFIERS:
                count = {"correction": 2, "TASK PROGRESSION": 3}.get(label, 1)
                parts = clauses[index : index + count]
                if len(parts) != count or any(
                    PROJECT.search(part) for _, part in parts[1:]
                ):
                    continue
                candidate = " ".join(part for _, part in parts)
                match = pattern.match(candidate)
                if not match:
                    continue
                values = [value.strip() for value in match.groups()]
                if label == "correction":
                    new, old = (value.capitalize() for value in values)
                    corrections[project].setdefault((old, new), record_index)
                elif label == "initial":
                    initials.setdefault(project, (values[0].capitalize(), record_index))
                else:
                    if label == "DECISION: EXPORT FORMAT":
                        values[0] = values[0].upper()
                    projects[project][label].append(
                        f"{template.format(*values)} (record {record_index})"
                    )
                if candidate[match.end() :].strip(" .!?"):
                    projects[project]["OTHER USER EVIDENCE"].append(
                        f"{candidate} (record {record_index})"
                    )
                index += count
                break
            else:
                projects[project]["OTHER USER EVIDENCE"].append(
                    f"{clause} (record {record_index})"
                )
                index += 1

    for project in sorted(initials.keys() | corrections.keys()):
        facts = projects[project]
        links = corrections.get(project, {})
        if links:
            current = _current_deadline(links)
            for (old, new), record_index in sorted(links.items()):
                facts["DECISION: SUPERSEDED DELIVERY DAY"].append(
                    f"{old} (superseded by {new}; record {record_index})"
                )
            if current:
                record_index = min(
                    idx for (_, new), idx in links.items() if new == current
                )
                facts["DECISION: CURRENT DELIVERY DAY"].append(
                    f"{current} (record {record_index})"
                )
        else:
            day, record_index = initials[project]
            facts["DECISION: DELIVERY DAY"].append(f"{day} (record {record_index})")

    return projects, unclassified


def format_memory_facts(context: str) -> str:
    """Group recalled records into labeled facts while preserving provenance."""
    records = [
        part.strip() for part in re.split(r"\n---\n", context or "") if part.strip()
    ]
    projects, unclassified = _project_facts(records)
    lines = ["<retrieved_memory_evidence>", "SOURCE: retrieved saved user records"]
    if not projects and not unclassified:
        lines.append("No project facts were retrieved.")
    for project in sorted(projects, key=str.casefold):
        lines.append(f"PROJECT: {project}")
        for label, values in projects[project].items():
            lines.append(f"[{label}]")
            lines.extend(f"- {value}" for value in values)
    if unclassified:
        lines.append("[OTHER RETRIEVED USER EVIDENCE]")
        lines.extend(f"- {value}" for value in unclassified)
    lines.append("</retrieved_memory_evidence>")
    return "\n".join(lines)
