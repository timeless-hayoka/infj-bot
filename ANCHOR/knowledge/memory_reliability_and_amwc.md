# AI Memory Reliability, DMU Decay & AMWC (M001-M015)

## 1. SQLite as Authoritative Source of Truth
Vector indexes are lossy acceleration structures—not durable transaction logs. Every memory write must commit to SQLite first (WAL mode, `synchronous=FULL`, SHA-256 content digest) and then mirror to the vector store. On startup or after any crash (`SIGKILL`, power loss), the vector store must reconcile from SQLite so SQLite always wins.

## 2. Dynamic Memory Units (DMU) & Supersession
DMU scoring balances semantic relevance, importance/salience, reinforcement count, and time decay. Crucially:
- **Supersession (`v1 -> v2`):** When a newer authoritative record explicitly supersedes a prior value (`SUPERSEDES: <old_token>`), the stale record is retired and stripped from the active prompt (including stripping inline `SUPERSEDES:` clauses so retired tokens never leak back into generation).
- **Unresolved Contradiction:** When two unretired, equal-version records disagree on the same `state_key` with no supersession, the system must NOT silently pick whichever row arrived last—it must flag the conflict and halt with uncertainty.

## 3. AI Memory Weakness Catalog (AMWC M001-M015)
Standardized defect classes diagnosed by Memory Doctor:
- `M001` Stale memory influence | `M002` Contradictory memory | `M003` Duplicate memory
- `M004` Memory persistence failure | `M005` Context truncation | `M006` Retrieval omission
- `M007` Identity contamination | `M008` Unverified inference reinforcement | `M009` Deleted memory resurrection
- `M010` Memory corruption | `M011` Correction retention failure | `M012` Strategy state contamination
- `M013` Memory compaction information loss | `M014` Provenance failure | `M015` Unauthorized memory access

## 4. Recall Receipts
Every memory evaluation should emit a SHA-256 signed Recall Receipt recording inputs, retrieved IDs, filtered stale IDs, active claims, and verdict so failures are independently reproducible and convertible into regression tests.
