"""Hybrid keyword/BM25 retrieval for the memory store: FTS5 candidates reranked with
Jaccard similarity and HRR vector similarity, trust-weighted (ported from KIK memory_agent.py).
The three signals fuse by weighted blend (default) or reciprocal-rank fusion (fusion="rrf",
LIA-1366 — scale-free, no weight redistribution when a signal drops out)."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import MemoryStore

from . import holographic as hrr
from .store import _parse_since

_FACT_COLUMNS = "fact_id, content, category, tags, trust_score, retrieval_count, helpful_count, created_at, updated_at"
# Reciprocal-rank fusion constant (LIA-1366, fusion="rrf" only): the standard RRF k,
# flattening rank gaps so a candidate at rank 1 isn't catastrophically better than rank 2.
_RRF_K = 60
_ROLE_ENTITY, _ROLE_CONTENT = hrr.ROLE_ENTITY, hrr.ROLE_CONTENT
_PUNCT = ".,;:!?\"'()[]{}#@<>"
_FTS_OPERATORS = str.maketrans("", "", '"()*^:-+')
# Stopwords dropped before FTS5 OR-expansion: short English function words that
# carry no retrieval signal and force false-negative AND matches.
_FTS_STOPWORDS = frozenset("""
    a about above after again all am an and any are as at be because been before being between both but by can could
    did do does doing don down during each few for from further had has have having he her here hers herself him himself
    his how i if in into is it its itself just me more most my myself no nor not now of off on once only or other our
    ours ourselves out over own same she should so some such than that the their theirs them themselves then there these
    they this those through to too under until up very was we were what when where which while who whom why will with
    would you your yours yourself yourselves""".split())


logger = logging.getLogger(__name__)


# Filler gate (docs/filler-gate.md): the per-turn recall paths (context injection,
# prefetch) run on EVERY user message, and one-word acknowledgements ("sure", "yes",
# "ok") cannot produce meaningful results — they only inflate the zero-pool rate
# and leak noise toward extraction. The gate is narrow by construction: a message
# is filler ONLY when every token is in this closed set (or the whole normalized
# string is a known phrase). Ambiguous short words ("revert", "block", "no",
# "deploy") are deliberately absent, so anything carrying possible signal passes
# through to the real search.
_FILLER_WORDS = frozenset("""
    ok okay oke k kk mhm mm hmm sure yes yeah yep yea
    thanks ty thx nice great good cool perfect awesome sweet
    hi hello hey yo sup lol lmao roger done
""".split())

_FILLER_PHRASES = frozenset((
    "thank you", "thanks a lot", "thanks mate", "sounds good", "got it", "gotcha",
    "good job", "nice work", "ok thanks", "ok thank you", "okay thanks", "yes please",
    "all good", "no worries", "cool cool",
))


def is_filler_message(text: str | None, extra_words: frozenset[str] = frozenset()) -> bool:
    """True when a user message carries no recall signal: empty, punctuation/emoji-only,
    or composed ENTIRELY of filler acknowledgement tokens ("sure", "ok thanks", "yes").
    Word-boundary exact matching only — a filler word inside a longer message
    ("yes, but use card1") is never filler. `extra_words` extends the closed set for
    callers with a local vocabulary; the default set stays deliberately narrow."""
    if text is None:
        return True
    norm = " ".join(text.lower().split())
    if not norm:
        return True
    if norm in _FILLER_PHRASES:
        return True
    tokens = re.findall(r"[a-z0-9']+", norm)
    if not tokens:  # no word characters at all — punctuation/emoji-only
        return True
    words = _FILLER_WORDS | extra_words
    return all(tok.strip("'") in words for tok in tokens)


def _shift(sim: float) -> float:
    """Cosine similarity [-1, 1] -> [0, 1]."""
    return (sim + 1.0) / 2.0


class FactRetriever:
    """Multi-strategy fact retrieval with trust-weighted scoring."""

    def __init__(self, store: MemoryStore, temporal_decay_half_life: int = 0,  # days, 0 = disabled
                 fts_weight: float = 0.4, jaccard_weight: float = 0.3, hrr_weight: float = 0.3,
                 hrr_dim: int | None = None, telemetry: bool = True, fusion: str = "blend"):
        self.store, self.half_life = store, temporal_decay_half_life
        # Telemetry (pool recording + retrieval-count updates) is primary-store only:
        # read-only shared stores (docs/cross-store.md) must not be written by recall.
        # A default retriever over a read-only store is refused here, at the one
        # place where the combination could be made.
        self.telemetry = telemetry and not store.read_only
        self.hrr_dim = hrr_dim if hrr_dim is not None else store.hrr_dim  # store dim is the truth for existing blobs
        # Score fusion (LIA-1366): "blend" (default) is the historical weighted score
        # blend; "rrf" fuses per-signal ranks (scale-free — see _rrf_rerank). The knob
        # defaults to today's blend: zero behavior change unless a config opts in.
        if fusion not in ("blend", "rrf"):
            raise ValueError(f"unknown fusion mode: {fusion!r} (expected 'blend' or 'rrf')")
        self.fusion = fusion
        if fusion == "blend" and hrr_weight > 0 and not hrr._HAS_NUMPY:  # redistribute weights without numpy
            fts_weight, jaccard_weight, hrr_weight = 0.6, 0.4, 0.0
        self.fts_weight, self.jaccard_weight, self.hrr_weight = fts_weight, jaccard_weight, hrr_weight
        # The HRR term contributes only when it can actually be computed (numpy present
        # and weight set). blend relies on the redistribution above to force it off;
        # rrf keeps the weights as given and simply leaves the signal out of the fusion
        # when this is False — no redistribution needed (the mode-agnostic property).
        self._hrr_active = self.hrr_weight > 0 and hrr._HAS_NUMPY
        self._role_content = hrr.encode_atom(hrr.ROLE_CONTENT, self.hrr_dim) if self._hrr_active else None
        self._last_pool = 0  # set by _search_impl before the _search wrapper records telemetry
        self._last_fallback = False  # set by the recall entry points (fallback-counter.md)
        self._last_query = None  # set by the _search wrapper; zero-pool miss log (docs/query-misses.md)

    def _phases(self, blob: bytes):
        try:
            return hrr.bytes_to_phases(blob, dim=self.hrr_dim)
        except ValueError:
            return None  # blob written under a different hrr_dim (config drift) — treat as unvectorized, don't crash

    def _canonical(self, name: str) -> str:
        """Resolve an entity name or alias to its canonical stored name (entities.aliases, comma-separated)."""
        row = self.store._one(
            "SELECT name FROM entities WHERE name = ? COLLATE NOCASE OR ',' || aliases || ',' LIKE '%,' || ? || ',%'",
            (name, name))
        return row["name"] if row else name

    def search(self, query: str, category: str | None = None, min_trust: float = 0.3, limit: int = 10,
               since: str | None = None, categories: list[str] | None = None,
               exclude_category: str | None = None, origin: str | None = None,
               exclude_origin: str | None = None, filler_gate: bool = True,
               project: str | None = None, exclude_project: str | None = None,
               _fallback: bool = False) -> list[dict]:
        """Public keyword search: _search plus retrieval recording. probe/related/reason fallbacks
        call _search directly so each recall counts its returned facts exactly once.
        since (the store._parse_since forms) window the candidate pool on created_at, so limit
        sees the windowed pool — omitted = unfiltered, as before.
        categories (IN list) / exclude_category filter the candidate pool; categories takes
        precedence over the singular category (docs/search-categories.md).
        origin includes only one writer's rows; exclude_origin drops one writer but keeps
        legacy NULL-origin rows (docs/provenance.md).
        project includes only one project's rows; exclude_project drops one project but keeps
        legacy NULL-project rows (docs/project-facet.md).
        filler_gate (default on) short-circuits pure-filler queries ("sure", "ok thanks")
        to an empty result and counts the skip in filler_stats — the search never runs,
        so the query never lands in pool telemetry or query_misses (docs/filler-gate.md).
        _fallback marks a degraded keyword-only call (the probe/related/reason FTS fallback);
        search also counts as fallback when the HRR term is disabled (no numpy). Both feed
        the daily fallback_searches counter (docs/fallback-counter.md)."""
        if filler_gate and is_filler_message(query):
            self._record_filler_skip()
            return []
        self._last_fallback = _fallback or (self.hrr_weight == 0)
        return self._recorded(self._search(query, category, min_trust, limit, since=since,
                                           categories=categories, exclude_category=exclude_category,
                                           origin=origin, exclude_origin=exclude_origin,
                                           project=project, exclude_project=exclude_project))

    def _record_filler_skip(self) -> None:
        """Count one filler-gated search in filler_stats. Rides the telemetry flag
        (read-only shared stores never write) and swallows failures — telemetry
        never fails recall (same ceiling as record_pool)."""
        if not self.telemetry:
            return
        try:
            self.store.record_filler_skip()
        except Exception:
            pass

    def match_count(self, query: str, category: str | None = None, min_trust: float = 0.3,
                    since: str | None = None, categories: list[str] | None = None,
                    exclude_category: str | None = None, origin: str | None = None,
                    exclude_origin: str | None = None,
                    project: str | None = None, exclude_project: str | None = None) -> int:
        """How many facts match a query at or above min_trust — the prefetch coverage counter.
        Counts the FTS candidate pool (same exact-then-prefix fallback as _search, same
        category/exclude/origin/project filters) with no HRR rerank and no retrieval recording,
        so the usage signal stays clean. Takes the same since window as search so a windowed
        caller's 'N of M' marker describes the window.
        ponytail: counts the FTS pool, not the reranked _search output; if _search ever filters
        by score, recount through it."""
        with self.store._lock:
            expanded = self._expand_aliases(query)
            n = len(self._fts_candidates(expanded, category, min_trust, 10_000, since=since,
                                         categories=categories, exclude_category=exclude_category,
                                         origin=origin, exclude_origin=exclude_origin,
                                         project=project, exclude_project=exclude_project))
            if n == 0:
                n = len(self._fts_candidates(expanded, category, min_trust, 10_000, prefix=True, since=since,
                                             categories=categories, exclude_category=exclude_category,
                                             origin=origin, exclude_origin=exclude_origin,
                                             project=project, exclude_project=exclude_project))
            return n

    def find_duplicates(self, content: str, new_id: int, threshold: float = 0.5, limit: int = 3) -> list[dict]:
        """Near-duplicate candidates for a just-added fact (report-only — the caller decides;
        a memory store must never silently refuse to save). Candidate generation reuses the FTS
        pipeline at min_trust=0.0 (a low-trust near-duplicate is exactly the junk to surface);
        ranking is raw token Jaccard, not search's trust-weighted score, so trust cannot hide a
        near-identical row. Calls _search_impl (not the _search wrapper) so the check doesn't
        inflate retrieval_count or the pool telemetry.
        candidate pool is the FTS top-5 — a near-duplicate buried past rank 5 is missed;
        widen the pool or scan all facts if misses become measurable."""
        query_tokens = self._tokenize(content)
        out = []
        for row in self._search_impl(content, min_trust=0.0, limit=5):
            if row["fact_id"] == new_id:
                continue
            score = self._jaccard_similarity(query_tokens, self._tokenize(row["content"]))
            if score >= threshold:
                out.append({"fact_id": row["fact_id"], "content": row["content"], "score": round(score, 3)})
            if len(out) >= limit:
                break
        return out

    def hygiene(self, limit: int = 20, max_words: int = 200, min_trust: float = 0.45) -> dict:
        """Store health report (docs/hygiene.md) — read-only: what is the mess, and how
        big is it? Four debt sections, each capped at `limit` items with its total
        count alongside: orphan entities (fact_count <= 1), near-duplicate clusters
        (the same FTS + Jaccard detector `add` runs, threshold 0.5), oversized facts
        (live rows over `max_words` words), low-trust facts (live rows below
        `min_trust` with no helpful feedback). Superseded rows are history: excluded
        from the fact sections, counted separately. Writes nothing — the only write
        in hygiene is the separate `prune_orphan_entities` apply."""
        s = self.store
        with s._lock:
            orphans = s._conn.execute(
                "SELECT e.entity_id, e.name, COUNT(fe.fact_id) AS n FROM entities e "
                "LEFT JOIN fact_entities fe ON fe.entity_id = e.entity_id "
                "GROUP BY e.entity_id HAVING n <= 1 ORDER BY n ASC, e.name ASC").fetchall()
            live = s._conn.execute(
                "SELECT fact_id, content, trust_score, helpful_count FROM facts "
                "WHERE superseded_by IS NULL ORDER BY fact_id").fetchall()
            superseded = s._conn.execute(
                "SELECT COUNT(*) FROM facts WHERE superseded_by IS NOT NULL").fetchone()[0]
        oversized = [{"fact_id": r["fact_id"], "words": len(r["content"].split())}
                     for r in live if len(r["content"].split()) > max_words]
        low_trust = [{"fact_id": r["fact_id"], "trust_score": round(r["trust_score"], 3)}
                     for r in live if r["trust_score"] < min_trust and r["helpful_count"] == 0]
        # Near-duplicate clusters: run the add-time detector once per live fact and fold
        # the undirected pairs it reports into connected clusters. Superseded rows are
        # skipped (history can't be merged), and each pair is counted once (a < b).
        # ponytail: O(N) detector runs (one FTS pass per live fact) — fine at store
        # scale; swap for a single pairwise pass if hygiene is ever run over 10k facts.
        pairs: set[tuple[int, int]] = set()
        for r in live:
            for dup in self.find_duplicates(r["content"], r["fact_id"]):
                a, b = sorted((r["fact_id"], dup["fact_id"]))
                pairs.add((a, b))
        parent = {}
        def find(x: int) -> int:
            while parent.setdefault(x, x) != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for a, b in pairs:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb
        clusters: dict[int, list[int]] = {}
        for a, b in pairs:
            clusters.setdefault(find(a), set()).update((a, b))
        by_id = {r["fact_id"]: r["content"] for r in live}
        cluster_rows = [
            [{"fact_id": fid, "content": by_id[fid][:80]} for fid in sorted(members)]
            for members in sorted(clusters.values(), key=lambda m: min(m))]
        limit = max(1, limit)
        return {
            "orphan_entities": {"count": len(orphans),
                                "items": [{"entity_id": r[0], "name": r[1], "fact_count": r[2]}
                                          for r in orphans[:limit]]},
            "near_duplicates": {"count": len(cluster_rows),
                                "clusters": cluster_rows[:limit]},
            "oversized_facts": {"count": len(oversized), "items": oversized[:limit]},
            "low_trust": {"count": len(low_trust), "items": low_trust[:limit]},
            "superseded_count": superseded,
        }

    def _search(self, query: str, category: str | None = None, min_trust: float = 0.3, limit: int = 10,
                since: str | None = None, categories: list[str] | None = None,
                exclude_category: str | None = None, origin: str | None = None,
                exclude_origin: str | None = None,
                project: str | None = None, exclude_project: str | None = None) -> list[dict]:
        """The recall chokepoint for FTS search: rank via _search_impl, then count the
        final candidate pool into the daily telemetry row (docs/pool-counters.md).
        probe/related/reason use the entity path (no FTS pool); find_duplicates
        (add-time duplicate detection and the hygiene scan) bypasses this so
        maintenance passes don't pollute pool stats; match_count counts its own
        pool on purpose and bypasses this too."""
        results = self._search_impl(query, category, min_trust, limit, since=since,
                                    categories=categories, exclude_category=exclude_category,
                                    origin=origin, exclude_origin=exclude_origin,
                                    project=project, exclude_project=exclude_project)
        if self.telemetry:
            self._last_query = query
            self._record_pool()
        return results

    def _record_pool(self) -> None:
        """Write the most recent _search_impl pool size (final candidates, after the
        prefix fallback, capped at its limit*3) and the query to the daily telemetry
        row; a zero-pool search also logs its miss row (docs/query-misses.md).
        Telemetry never fails recall: failures are swallowed, log-only."""
        try:
            self.store.record_pool(self._last_pool, self._last_fallback, self._last_query)
        except Exception:
            pass  # ponytail: no logger in the store layer; a swallowed telemetry write is the ceiling

    def _search_impl(self, query: str, category: str | None = None, min_trust: float = 0.3, limit: int = 10,
                since: str | None = None, categories: list[str] | None = None,
                exclude_category: str | None = None, origin: str | None = None,
                exclude_origin: str | None = None,
                project: str | None = None, exclude_project: str | None = None) -> list[dict]:
        with self.store._lock:  # retriever reads must not interleave with a store writer on the shared connection
            """FTS5 candidates (limit*3) → Jaccard + HRR rerank (fused by weighted blend, or by
            reciprocal-rank fusion when fusion="rrf" — LIA-1366) → trust weighting → optional
            temporal decay 0.5^(age_days / half_life). Returns fact dicts with 'score', sorted desc."""
            # Discovery passes — candidate generation only. Ranking still scores the ORIGINAL
            # query (Jaccard + HRR), and the prefix fallback fires only when the exact pass
            # found nothing, so a working candidate set is never diluted.
            expanded = self._expand_aliases(query)
            candidates = self._fts_candidates(expanded, category, min_trust, limit * 3, since=since,
                                              categories=categories, exclude_category=exclude_category,
                                              origin=origin, exclude_origin=exclude_origin,
                                              project=project, exclude_project=exclude_project)
            if not candidates:
                # Exact tokens miss inflections (backup/backups, rotation/rotate): retry with
                # prefix tokens ("tok"*) when — and only when — the exact pass returned nothing.
                candidates = self._fts_candidates(expanded, category, min_trust, limit * 3, prefix=True, since=since,
                                                  categories=categories, exclude_category=exclude_category,
                                                  origin=origin, exclude_origin=exclude_origin,
                                                  project=project, exclude_project=exclude_project)
            # Final candidate pool (after the prefix fallback, capped at limit*3) — the size
            # the daily telemetry row counts (docs/pool-counters.md).
            self._last_pool = len(candidates)
            query_tokens = self._tokenize(query)
            if self.fusion == "rrf":
                self._rrf_rerank(candidates, query, query_tokens)
            else:
                # Query vector is loop-invariant; encode lazily on the first candidate that carries an HRR vector
                # so stores whose hrr_vector was never backfilled don't pay for it.
                query_vec = None
                for fact in candidates:
                    jaccard = self._jaccard_similarity(query_tokens, self._tokenize(fact["content"]) | self._tokenize(fact.get("tags", "")))
                    hrr_sim = 0.5  # neutral
                    if self.hrr_weight > 0 and fact.get("hrr_vector"):
                        fact_vec = self._phases(fact["hrr_vector"])
                        if fact_vec is not None:
                            if query_vec is None:
                                query_vec = hrr.encode_text(query, self.hrr_dim)
                            # Compare the query to the fact's content component (unbind the ROLE_CONTENT binding) —
                            # same convention as probe(). Against the full role-structured vector the HRR term is
                            # systematically diluted by entity-role components a bare query can never share.
                            hrr_sim = _shift(hrr.similarity(query_vec, hrr.unbind(fact_vec, self._role_content)))
                    relevance = self.fts_weight * fact.get("fts_rank", 0.0) + self.jaccard_weight * jaccard + self.hrr_weight * hrr_sim
                    fact["score"] = relevance * fact["trust_score"]
                    if self.half_life > 0:
                        fact["score"] *= self._temporal_decay(fact.get("updated_at") or fact.get("created_at"))
            results = sorted(candidates, key=lambda x: x["score"], reverse=True)[:limit]
            for fact in results:
                fact.pop("hrr_vector", None)  # callers expect JSON-serializable dicts
            return results

    def _rrf_rerank(self, candidates: list, query: str, query_tokens: list) -> None:
        """Reciprocal-rank fusion (LIA-1366): rank each signal over the candidate pool, fuse by
        sum of 1/(k+rank), then trust × decay — the same post-multiplication blend applies.
        Scale-free by construction: the three signal scales (normalized FTS rank, token Jaccard,
        HRR cosine) never meet, so there is nothing to normalize and no weight redistribution
        when a signal drops out — an inactive signal simply contributes no term. Unweighted:
        fts/jaccard/hrr_weight are blend-mode knobs; hrr_weight > 0 still gates whether the HRR
        signal participates at all. Facts without an HRR vector get the same neutral 0.5 the
        blend uses, so the two modes differ only in aggregation. Sets fact["score"] in place."""
        signals = [
            [f.get("fts_rank", 0.0) for f in candidates],
            [self._jaccard_similarity(query_tokens, self._tokenize(f["content"]) | self._tokenize(f.get("tags", "")))
             for f in candidates],
        ]
        if self._hrr_active:
            hrr_vals = [0.5] * len(candidates)  # neutral where no vector — same convention as blend
            query_vec = None  # lazy, loop-invariant (see the blend path)
            for i, fact in enumerate(candidates):
                if fact.get("hrr_vector"):
                    fact_vec = self._phases(fact["hrr_vector"])
                    if fact_vec is not None:
                        if query_vec is None:
                            query_vec = hrr.encode_text(query, self.hrr_dim)
                        # Same content-component comparison convention as the blend path and probe()
                        # (unbind ROLE_CONTENT; the role-structured vector dilutes a bare query's term).
                        hrr_vals[i] = _shift(hrr.similarity(query_vec, hrr.unbind(fact_vec, self._role_content)))
            signals.append(hrr_vals)
        fused = [0.0] * len(candidates)
        for vals in signals:
            # Rank descending by signal value; ties keep candidate order (FTS rank order) —
            # sorted() is stable and stable under reverse=True.
            order = sorted(range(len(candidates)), key=vals.__getitem__, reverse=True)
            for rank, i in enumerate(order, 1):
                fused[i] += 1.0 / (_RRF_K + rank)
        for fact, score in zip(candidates, fused):
            fact["score"] = score * fact["trust_score"]
            if self.half_life > 0:
                fact["score"] *= self._temporal_decay(fact.get("updated_at") or fact.get("created_at"))

    def _recorded(self, results: list) -> list:
        """Record returned facts as retrievals (retrieval_count) and pass them through unchanged."""
        if self.telemetry:
            self._record_retrievals(results)
        return results

    def _record_retrievals(self, facts: list) -> None:
        """Count the facts a recall surfaced, one batched UPDATE per call. retrieval_count is the
        usage signal — which facts the agent actually pulls (input to any future trust/decay tuning)."""
        if not facts:
            return
        self.store._write(
            "UPDATE facts SET retrieval_count = retrieval_count + 1 WHERE fact_id IN ({})".format(",".join("?" * len(facts))),
            [f["fact_id"] for f in facts])

    def _entity_fact_ids(self, entity: str, category: str | None) -> set:
        """Fact IDs structurally linked to an entity name (case-insensitive), optionally within a category."""
        sql = ("SELECT DISTINCT fe.fact_id FROM fact_entities fe "
               "JOIN entities e ON e.entity_id = fe.entity_id WHERE e.name = ? COLLATE NOCASE")
        params: list = [entity]
        if category:
            sql += " AND fe.fact_id IN (SELECT fact_id FROM facts WHERE category = ?)"
            params.append(category)
        return {row[0] for row in self.store._conn.execute(sql, params)}

    def _rows_by_ids(self, ids: set, category: str | None, origin: str | None = None,
                     exclude_origin: str | None = None,
                     project: str | None = None, exclude_project: str | None = None) -> list:
        qmarks = ",".join("?" * len(ids))
        where = f"WHERE f.fact_id IN ({qmarks}) AND f.superseded_by IS NULL"
        params: list = sorted(ids)
        if category:
            where += " AND f.category = ?"
            params.append(category)
        if origin is not None:
            where += " AND f.origin = ?"
            params.append(origin)
        if exclude_origin:
            where += " AND (f.origin IS NULL OR f.origin != ?)"
            params.append(exclude_origin)
        if project is not None:
            where += " AND f.project = ?"
            params.append(project)
        if exclude_project:
            where += " AND (f.project IS NULL OR f.project != ?)"
            params.append(exclude_project)
        return self.store._conn.execute(
            f"SELECT {_FACT_COLUMNS}, hrr_vector FROM facts f {where}", params).fetchall()

    def _ctx_bundle(self, rows: list):
        """Content context of a fact set: bundle of the decodable fact vectors (None if none)."""
        # re-decodes each blob (once for ctx, again in _rank_by_vector); cache if this shows in a profile
        vecs = [self._phases(r["hrr_vector"]) for r in rows]
        vecs = [v for v in vecs if v is not None]
        return hrr.bundle(*vecs) if vecs else None

    def probe(self, entity: str | list[str], category: str | None = None, limit: int = 10,
              origin: str | None = None, exclude_origin: str | None = None,
              project: str | None = None, exclude_project: str | None = None) -> list[dict]:
        """Compositional entity query: facts where the entity is a linked subject, ranked by content
        centrality to the entity's fact set. Pass a list of names for the union — facts linked to ANY
        of them, ranked against the union's own set (the OR counterpart of `reason`, which requires ALL).
        A single name goes through the same path (union of one set is the set). Entity structure lives in
        fact_entities (SQL); the HRR is used only to rank within the set — unbinding a key from a bundled
        fact vector is algebraically meaningless (a bundle is lossy), which made the old per-fact unbind
        return noise. Falls back to FTS5 when nothing is structurally linked or without numpy.
        project/exclude_project filter the result set like search does (docs/project-facet.md)."""
        with self.store._lock:  # retriever reads must not interleave with a store writer on the shared connection
            names = [self._canonical(e) for e in (entity if isinstance(entity, list) else [entity])]  # alias -> canonical, so either AKA name works
            self._last_fallback = False  # entry-point reset; a fallback branch below re-sets it via search(_fallback=True)
            if not hrr._HAS_NUMPY:
                return self.search(" ".join(names), category=category, limit=limit,
                                   origin=origin, exclude_origin=exclude_origin,
                                   project=project, exclude_project=exclude_project, _fallback=True)
            ids = set.union(*[self._entity_fact_ids(n, category) for n in names])  # one name: its own set
            if not ids:
                return self.search(" ".join(names), category=category, limit=limit,
                                   origin=origin, exclude_origin=exclude_origin,
                                   project=project, exclude_project=exclude_project, _fallback=True)
            rows = self._rows_by_ids(ids, category, origin, exclude_origin, project, exclude_project)
            if not rows:
                return self.search(" ".join(names), category=category, limit=limit,
                                   origin=origin, exclude_origin=exclude_origin,
                                   project=project, exclude_project=exclude_project, _fallback=True)
            ctx = self._ctx_bundle(rows)
            return self._recorded(self._rank_by_ctx(rows, ctx, limit))

    def related(self, entity: str, category: str | None = None, limit: int = 10,
                origin: str | None = None, exclude_origin: str | None = None) -> list[dict]:
        """Facts structurally connected to an entity: its own facts plus 1-hop neighbors (facts sharing any
        of its entities), ranked by content centrality to the entity's own fact set. Falls back to FTS5
        when nothing is linked or without numpy."""
        with self.store._lock:
            entity = self._canonical(entity)  # alias -> canonical
            self._last_fallback = False  # entry-point reset; a fallback branch below re-sets it via search(_fallback=True)
            if not hrr._HAS_NUMPY:
                return self.search(entity, category=category, limit=limit,
                                   origin=origin, exclude_origin=exclude_origin, _fallback=True)
            own_ids = self._entity_fact_ids(entity, category)
            if not own_ids:
                return self.search(entity, category=category, limit=limit,
                                   origin=origin, exclude_origin=exclude_origin, _fallback=True)
            own = self._rows_by_ids(own_ids, category, origin, exclude_origin)
            # 1-hop: facts linked to any of the entity's entities, excluding the entity's own facts
            qmarks = ",".join("?" * len(own_ids))
            hop_ids = {row[0] for row in self.store._conn.execute(
                f"SELECT DISTINCT fe2.fact_id FROM fact_entities fe1 "
                f"JOIN fact_entities fe2 ON fe2.entity_id = fe1.entity_id AND fe2.fact_id != fe1.fact_id "
                f"WHERE fe1.fact_id IN ({qmarks})", sorted(own_ids))} - own_ids  # own facts come from `own`; without this subtraction every own fact of a multi-fact entity also lands in hop (sharing the queried entity with its siblings) and is returned twice
            if category or origin is not None or exclude_origin:  # hop set bypasses the filters above
                where = "SELECT 1 FROM facts WHERE fact_id = ?"
                hop_params: list = []
                if category:
                    where += " AND category = ?"
                    hop_params.append(category)
                if origin is not None:
                    where += " AND origin = ?"
                    hop_params.append(origin)
                if exclude_origin:
                    where += " AND (origin IS NULL OR origin != ?)"
                    hop_params.append(exclude_origin)
                hop_ids = {fid for fid in hop_ids if self.store._conn.execute(
                    where, [fid] + hop_params).fetchone()}
            rows = own + (self._rows_by_ids(hop_ids, category, origin, exclude_origin) if hop_ids else [])
            ctx = self._ctx_bundle(own)  # centrality to the entity's own facts, not the neighborhood
            return self._recorded(self._rank_by_vector(rows, lambda _f, v: hrr.similarity(v, ctx) if ctx is not None else 0.0, limit))

    def reason(self, entities: list[str], category: str | None = None, limit: int = 10,
               origin: str | None = None, exclude_origin: str | None = None) -> list[dict]:
        """Multi-entity compositional query (entity-graph JOIN): facts linked to ALL entities, ranked by
        content centrality to the intersection. Falls back to FTS5 on empty intersection or without numpy."""
        with self.store._lock:
            self._last_fallback = False  # entry-point reset; a fallback branch below re-sets it via search(_fallback=True)
            if not hrr._HAS_NUMPY or not entities:
                return self.search(" ".join(entities), category=category, limit=limit,
                                   origin=origin, exclude_origin=exclude_origin, _fallback=True)
            ids = set.intersection(*(self._entity_fact_ids(self._canonical(e), category) for e in entities))
            if not ids:
                return self.search(" ".join(entities), category=category, limit=limit,
                                   origin=origin, exclude_origin=exclude_origin, _fallback=True)
            rows = self._rows_by_ids(ids, category, origin, exclude_origin)
            ctx = self._ctx_bundle(rows)
            return self._recorded(self._rank_by_vector(rows, lambda _f, v: hrr.similarity(v, ctx) if ctx is not None else 0.0, limit))

    def _rank_by_ctx(self, rows: list, ctx, limit: int) -> list[dict]:
        return self._rank_by_vector(rows, lambda _f, v: hrr.similarity(v, ctx) if ctx is not None else 0.0, limit)

    def contradict(self, category: str | None = None, threshold: float = 0.3, limit: int = 10) -> list[dict]:
        with self.store._lock:  # retriever reads must not interleave with a store writer on the shared connection
            """Pairs of facts sharing entities (same subject) with low content-vector similarity (different claims). Empty without numpy."""
            if not hrr._HAS_NUMPY:
                return []
            rows = self._vector_rows(category, columns="fact_id, content, category, tags, trust_score, created_at, updated_at, hrr_vector")
            if len(rows) < 2:
                return []
            if len(rows) > 500:  # O(n²) guard: only compare the most recently updated facts
                rows = sorted(rows, key=lambda r: r["updated_at"] or r["created_at"], reverse=True)[:500]
            facts = []  # (public dict, lower-cased entity names, phase vector)
            # One entity lookup for all rows (a per-row query would be N round-trips).
            qmarks = ",".join("?" * len(rows))
            entities_by_fact: dict = {}
            for er in self.store._conn.execute(
                    "SELECT fe.fact_id, e.name FROM entities e JOIN fact_entities fe ON fe.entity_id = e.entity_id "
                    f"WHERE fe.fact_id IN ({qmarks})", [r["fact_id"] for r in rows]):
                entities_by_fact.setdefault(er["fact_id"], set()).add(er["name"].lower())
            for row in rows:
                fact = dict(row)
                vec = self._phases(fact.pop("hrr_vector"))
                if vec is None:
                    continue  # wrong-dim blob — skip rather than crash the whole pass
                facts.append((fact, entities_by_fact.get(fact["fact_id"], set()), vec))
            contradictions = []
            for i, (f1, ents1, vec1) in enumerate(facts):
                for f2, ents2, vec2 in facts[i + 1:]:
                    if not ents1 or not ents2:
                        continue
                    entity_overlap = len(ents1 & ents2) / len(ents1 | ents2)
                    if entity_overlap < 0.3:
                        continue  # not enough shared subject to be contradictory
                    content_sim = hrr.similarity(vec1, vec2)
                    contradiction_score = entity_overlap * (1.0 - _shift(content_sim))  # high overlap + low similarity
                    if contradiction_score >= threshold:
                        contradictions.append({
                            "fact_a": f1, "fact_b": f2,
                            "entity_overlap": round(entity_overlap, 3),
                            "content_similarity": round(content_sim, 3),
                            "contradiction_score": round(contradiction_score, 3),
                            "shared_entities": sorted(ents1 & ents2),
                        })
            return sorted(contradictions, key=lambda x: x["contradiction_score"], reverse=True)[:limit]

    def _vector_rows(self, category: str | None, columns: str = _FACT_COLUMNS + ", hrr_vector") -> list:
        """All facts that carry an HRR vector, optionally filtered by category."""
        where = "WHERE hrr_vector IS NOT NULL" + (" AND category = ?" if category else "")
        return self.store._conn.execute(f"SELECT {columns} FROM facts {where}", [category] if category else []).fetchall()

    def _rank_by_vector(self, rows: list, sim_fn: Callable[[dict, object], float], limit: int) -> list[dict]:
        """Score each row as (sim + 1) / 2 * trust_score (sim shifted to [0, 1]), sorted desc. Rows whose
        blob doesn't decode under the current dim (config drift) are skipped, not fatal."""
        scored = []
        for row in rows:
            vec = self._phases(row["hrr_vector"])
            if vec is None:
                continue
            fact = dict(row)
            fact.pop("hrr_vector", None)
            fact["score"] = _shift(sim_fn(fact, vec)) * fact["trust_score"]
            scored.append(fact)
        return sorted(scored, key=lambda x: x["score"], reverse=True)[:limit]

    def _expand_aliases(self, query: str) -> str:
        """Append the entity name set for every entity the query names (canonical name or alias,
        case-insensitive, word-boundary), so a query that names an entity by one name also
        matches facts that mention only the other ("KVStore ..." reaches a fact that says only
        "Redis ..."). Candidate generation only — Jaccard/HRR still score the original query.
        full entity scan per search — fine at single-user store sizes (dozens of
        entities, one small SELECT); widen to an index/limit if that ever shows in a profile."""
        q = query.lower()
        extra: list[str] = []
        seen: set = set()
        rows = self.store._conn.execute("SELECT name, aliases FROM entities").fetchall()
        for row in rows:
            names = [row["name"]] + [a.strip() for a in (row["aliases"] or "").split(",") if a.strip()]
            if not any(re.search(rf"(?<![a-z0-9]){re.escape(n.lower())}(?![a-z0-9])", q) for n in names):
                continue
            for n in names:
                key = n.lower()
                if key not in seen:
                    seen.add(key)
                    extra.append(n)
        return f"{query} {' '.join(extra)}".strip() if extra else query

    def _fts_candidates(self, query: str, category: str | None, min_trust: float, limit: int,
                        prefix: bool = False, since: str | None = None,
                        categories: list[str] | None = None,
                        exclude_category: str | None = None, origin: str | None = None,
                        exclude_origin: str | None = None,
                        project: str | None = None, exclude_project: str | None = None) -> list[dict]:
        """Raw FTS5 MATCH candidates with rank normalized to [0, 1] as 'fts_rank'.
        prefix=True turns each token into a prefix match ("tok"*), used as the zero-candidate fallback.
        since (the store._parse_since forms) filters the pool on created_at — facts created at or
        after it — so the caller's limit/budget is consumed from the windowed pool.
        categories (IN list) takes precedence over the singular category; exclude_category drops
        one value on top of whatever inclusion won (docs/search-categories.md).
        origin includes only one writer's rows; exclude_origin drops one writer but keeps legacy
        NULL-origin rows (docs/provenance.md). project includes only one project's rows;
        exclude_project drops one project but keeps legacy NULL-project rows (docs/project-facet.md)."""
        if categories:
            category_clause = f"AND f.category IN ({','.join('?' * len(categories))}) "
        elif category:
            category_clause = "AND f.category = ? "
        else:
            category_clause = ""
        exclude_clause = "AND f.category != ? " if exclude_category else ""
        origin_clause = "AND f.origin = ? " if origin is not None else ""
        exclude_origin_clause = "AND (f.origin IS NULL OR f.origin != ?) " if exclude_origin else ""
        project_clause = "AND f.project = ? " if project is not None else ""
        exclude_project_clause = "AND (f.project IS NULL OR f.project != ?) " if exclude_project else ""
        since_clause = "AND f.created_at >= ? " if since else ""
        params = [self._sanitize_fts_query(query, prefix=prefix)] \
                 + (list(categories) if categories else ([category] if category else [])) \
                 + ([exclude_category] if exclude_category else []) \
                 + ([origin] if origin is not None else []) \
                 + ([exclude_origin] if exclude_origin else []) \
                 + ([project] if project is not None else []) \
                 + ([exclude_project] if exclude_project else []) \
                 + ([_parse_since(since)] if since else []) + [min_trust, limit]
        sql = ("SELECT f.*, facts_fts.rank as fts_rank_raw FROM facts_fts JOIN facts f ON f.fact_id = facts_fts.rowid "
               f"WHERE facts_fts MATCH ? {category_clause}{exclude_clause}{origin_clause}{exclude_origin_clause}"
               f"{project_clause}{exclude_project_clause}{since_clause}"
               "AND f.superseded_by IS NULL AND f.trust_score >= ? ORDER BY facts_fts.rank LIMIT ?")
        try:
            results = [dict(row) for row in self.store._conn.execute(sql, params).fetchall()]
        except Exception as exc:
            # FTS5 MATCH can fail on malformed queries; a persistent failure here
            # means a corrupt index — log it so it is not invisible.
            logger.warning("tiberius FTS5 search failed for %r: %s", query, exc)
            return []
        # FTS5 rank is negative (lower = better); normalize |rank| / max to [0, 1] (1e-6 floor avoids div by zero)
        max_rank = max([abs(f["fts_rank_raw"]) for f in results] + [1e-6])
        for fact in results:
            fact["fts_rank"] = abs(fact.pop("fts_rank_raw")) / max_rank
        return results

    @staticmethod
    def _tokenize(text: str) -> set[str]:
        """Lowercase whitespace tokens with surrounding punctuation stripped (no stemming)."""
        return {c for c in (w.strip(_PUNCT) for w in text.lower().split()) if c} if text else set()

    @staticmethod
    def _sanitize_fts_query(query: str, prefix: bool = False) -> str:
        """Natural-language query -> FTS5-safe OR expression of quoted tokens. FTS5 AND-joins a multi-word
        MATCH by default, which tanks recall on prose: drop stopwords and <2-char tokens, strip FTS5 operator
        chars, phrase-quote each survivor. If nothing survives, return the raw query (zero results, not a SQL
        error). prefix=True appends FTS5's prefix operator to each token ("tok"*), so inflected stored
        tokens (fetch/fetches) still match — used only as the zero-candidate fallback."""
        if not query:
            return ""
        suffix = "*" if prefix else ""
        tokens = [f'"{c}"{suffix}' for c in (raw.strip(_PUNCT).translate(_FTS_OPERATORS) for raw in query.lower().split())
                  if len(c) >= 2 and c not in _FTS_STOPWORDS]
        return " OR ".join(tokens) if tokens else query

    @staticmethod
    def _jaccard_similarity(set_a: set, set_b: set) -> float:
        """Jaccard similarity coefficient: |A ∩ B| / |A ∪ B|."""
        return len(set_a & set_b) / len(set_a | set_b) if set_a and set_b else 0.0

    def _temporal_decay(self, timestamp_str: str | None) -> float:
        """0.5^(age_days / half_life); 1.0 if disabled, missing, unparseable, or in the future."""
        if not self.half_life or not timestamp_str:
            return 1.0
        try:
            ts = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00")) if isinstance(timestamp_str, str) else timestamp_str
            age_days = (datetime.now(timezone.utc) - (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc))).total_seconds() / 86400
            return 1.0 if age_days < 0 else math.pow(0.5, age_days / self.half_life)
        except (ValueError, TypeError):
            return 1.0
